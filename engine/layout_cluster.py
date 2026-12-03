# -*- coding: utf-8 -*-
"""试卷批次前置过滤、自动版面分组、1:1 配对体检引擎与 Schema v2 蒸馏路由计划。

职责：
1. 识别并隔离异常页（`outlier:error`）与空白/无答题区背面（`outlier:empty`）。
2. 基于离散版面拓扑（M1 区域数量）+ 归一化几何分布 + 16×16 视觉结构缩略图余弦相似度，
   自动将同批试卷分组为「版面 1 / 版面 2 …」，为每个版面选出 Medoid 代表页。
3. 将代表页上的选择区（`c_z1`, `c_z2`, …）与非选区（`z1`, `z2`, …）通过匈牙利最优指派精确映射到同版面所有页。
4. 零成本本地 1:1 配对体检：
   - M3 非选区：`大题号(6)` ↔ `大题框(5)` 精确 1:1 配对（复用 recognizer_core.pair_fill 几何规则），定位孤儿大题号与孤儿大题框；
   - M2 选择区：`题号(2)` ↔ `选项/涂黑(3)` 精确 1:1 配对（复用 engine/choice_matcher.py），定位孤儿题号与孤儿选项；
   - M1 版面与 M4 细框覆盖率统计，以及同版面少数页配对题数偏离众数的次要弱提示。
5. 构建并持久化 Schema v2 `recognized/routing_plan.json`（默认全部走免费本地 YOLO，0 API 调用，向后兼容 v1）。
"""
from __future__ import annotations

from collections import Counter
import copy
import hashlib
import json
import math
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageFilter

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from engine.api_pricing import lookup_model_price  # noqa: E402
from engine.app_config import get_distill_config  # noqa: E402
from engine.choice_matcher import match_nums_to_options  # noqa: E402
from engine.paths import ROOT  # noqa: E402
from engine.vlm_client import load_vlm_config, save_json  # noqa: E402

try:
    from scipy.optimize import linear_sum_assignment as _scipy_lsa
except Exception:  # pragma: no cover
    _scipy_lsa = None

ROUTING_SCHEMA_VERSION = 2

STAGE_CLASSES: dict[str, tuple[int, ...]] = {
    "m1": (0, 1, 4),
    "m2": (2, 3),
    "m3": (5, 6),
    "m4": (7, 9),
}

DEFAULT_M1_TOKENS = (1400, 180)   # per full-page M1 call
DEFAULT_M2_TOKENS = (1000, 220)   # per M2 choice-zone call
DEFAULT_M3_TOKENS = (1100, 160)   # per M3 fill-zone call
DEFAULT_M4_TOKENS = (750, 110)    # per M4 question-block call
DEFAULT_REF_TOKENS_PER_IMG = 950  # Few-Shot reference image + JSON tokens per image
PREFIX_CACHE_RATE = 0.20          # Prefix Cache discount on repeated calls in same layout
FP_SIZE = 16


def compute_structure_fingerprint(im: Image.Image) -> list[float]:
    """计算 16x16 归一视觉结构指纹（灰度对比 + 边缘轮廓混合，抗手写墨迹干扰）。"""
    gray = im.convert("L")
    small = gray.resize((FP_SIZE, FP_SIZE), Image.Resampling.BILINEAR)
    edges = gray.filter(ImageFilter.FIND_EDGES).resize((FP_SIZE, FP_SIZE), Image.Resampling.BILINEAR)
    g_vals = [float(v) / 255.0 for v in small.tobytes()]
    e_vals = [float(v) / 255.0 for v in edges.tobytes()]
    vec = [0.65 * (1.0 - g) + 0.35 * e for g, e in zip(g_vals, e_vals)]
    mean = sum(vec) / max(1, len(vec))
    centered = [v - mean for v in vec]
    norm = math.sqrt(sum(v * v for v in centered))
    if norm < 1e-6:
        return [0.0] * len(centered)
    return [round(v / norm, 4) for v in centered]


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 1.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na < 1e-6 or nb < 1e-6:
        return 0.0
    return max(-1.0, min(1.0, dot / (na * nb)))


def _norm_box(box: list[float], w: float, h: float) -> list[float]:
    x1, y1, x2, y2 = [float(v) for v in box]
    return [
        round(max(0.0, min(1.0, x1 / max(1.0, w))), 4),
        round(max(0.0, min(1.0, y1 / max(1.0, h))), 4),
        round(max(0.0, min(1.0, x2 / max(1.0, w))), 4),
        round(max(0.0, min(1.0, y2 / max(1.0, h))), 4),
    ]


def _box_iou(a: list[float], b: list[float]) -> float:
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    aa = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    ab = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    return inter / max(1e-9, aa + ab - inter)


def _box_center_dist(a: list[float], b: list[float]) -> float:
    acx, acy = (a[0] + a[2]) * 0.5, (a[1] + a[3]) * 0.5
    bcx, bcy = (b[0] + b[2]) * 0.5, (b[1] + b[3]) * 0.5
    return math.hypot(acx - bcx, acy - bcy)


def _center_in_zone(box: list[float], zone_box: list[float], pad: float = 6.0) -> bool:
    cx = (float(box[0]) + float(box[2])) * 0.5
    cy = (float(box[1]) + float(box[3])) * 0.5
    return (
        float(zone_box[0]) - pad <= cx <= float(zone_box[2]) + pad
        and float(zone_box[1]) - pad <= cy <= float(zone_box[3]) + pad
    )


def _is_two_column_zones(norm_boxes: list[list[float]], aspect: float = 0.0) -> bool:
    """判断页面答题区是否呈左右双栏排布（先左栏从上到下，再右栏从上到下）。"""
    if len(norm_boxes) < 2:
        return False
    left_n = sum(1 for b in norm_boxes if b[2] <= 0.56 and (b[2] - b[0]) < 0.55)
    right_n = sum(1 for b in norm_boxes if b[0] >= 0.44 and (b[2] - b[0]) < 0.55)
    if left_n >= 1 and right_n >= 1:
        return True
    if aspect >= 1.18:
        centers = [(b[0] + b[2]) * 0.5 for b in norm_boxes]
        return any(c < 0.48 for c in centers) and any(c > 0.52 for c in centers)
    return False


def _zone_sort_key(nbox: list[float], *, two_column: bool = False) -> tuple[int, float, float]:
    if two_column:
        cx = (nbox[0] + nbox[2]) * 0.5
        col = 0 if cx < 0.50 else 1
        return (col, round(nbox[1] / 0.04) * 0.04, nbox[0])
    return (0, round(nbox[1] / 0.06) * 0.06, nbox[0])


# ---------------------------------------------------------------------------
# 零成本 1:1 配对体检引擎（纯几何，不加载 PyTorch / PaddleOCR / OpenCV）
# ---------------------------------------------------------------------------

def pair_m3_boxes(boxes: list[dict]) -> dict[str, Any]:
    """对非选区内的 M3 框执行大题号(6) ↔ 大题框(5) 1:1 几何配对（与 recognizer_core.pair_fill 同源）。"""
    big = [(i, [float(v) for v in b["box"]]) for i, b in enumerate(boxes) if int(b.get("cls", -1)) == 5 and len(b.get("box") or []) == 4]
    nums = [(i, [float(v) for v in b["box"]]) for i, b in enumerate(boxes) if int(b.get("cls", -1)) == 6 and len(b.get("box") or []) == 4]
    paired_pairs: list[tuple[int, int]] = []

    if big and nums:
        cost = np.full((len(big), len(nums) + len(big)), 1e6, dtype=np.float64)
        cost[:, len(nums):] = 100.0
        for i, (_, a) in enumerate(big):
            for j, (_, b) in enumerate(nums):
                nw, nh = b[2] - b[0], b[3] - b[1]
                cx, cy = (b[0] + b[2]) * 0.5, (b[1] + b[3]) * 0.5
                inter = max(0.0, min(a[2], b[2]) - max(a[0], b[0])) * max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
                if nw * nh <= 0 or inter / (nw * nh) < 0.5:
                    continue
                if a[0] - nw * 0.5 <= cx <= a[2] + nw * 0.5 and a[1] - nh * 0.5 <= cy <= a[3] + nh * 0.5:
                    cost[i, j] = abs(cx - a[0]) / nw + abs(cy - a[1]) / nh
        if _scipy_lsa is not None:
            rows, cols = _scipy_lsa(cost)
            for i, j in zip(rows, cols):
                if j < len(nums) and cost[i, j] < 100.0:
                    paired_pairs.append((big[int(i)][0], nums[int(j)][0]))
        else:
            for r, c in _solve_assignment(cost.tolist()):
                if c < len(nums) and cost[r, c] < 100.0:
                    paired_pairs.append((big[r][0], nums[c][0]))

    paired_big_idx = {bi for bi, _ in paired_pairs}
    paired_num_idx = {ni for _, ni in paired_pairs}
    unmatched_big_boxes = [box for idx, box in big if idx not in paired_big_idx]
    unmatched_num_boxes = [box for idx, box in nums if idx not in paired_num_idx]
    return {
        "big_cnt": len(big),
        "num_cnt": len(nums),
        "paired": len(paired_pairs),
        "unmatched_num": len(unmatched_num_boxes),
        "unmatched_big": len(unmatched_big_boxes),
        "unmatched_num_boxes": unmatched_num_boxes,
        "unmatched_big_boxes": unmatched_big_boxes,
        "paired_pairs": paired_pairs,
    }


def pair_m2_boxes(boxes: list[dict]) -> dict[str, Any]:
    """对选择区内的 M2 框执行题号(2) ↔ 选项/涂黑(3) 1:1 几何配对（复用 choice_matcher）。"""
    nums = [(i, [float(v) for v in b["box"]]) for i, b in enumerate(boxes) if int(b.get("cls", -1)) == 2 and len(b.get("box") or []) == 4]
    opts = [(i, [float(v) for v in b["box"]]) for i, b in enumerate(boxes) if int(b.get("cls", -1)) == 3 and len(b.get("box") or []) == 4]
    paired_pairs: list[tuple[int, int]] = []

    if nums and opts:
        nums_px = [((b[0] + b[2]) * 0.5, (b[1] + b[3]) * 0.5, b[2] - b[0], b[3] - b[1]) for _, b in nums]
        opts_px = [((b[0] + b[2]) * 0.5, (b[1] + b[3]) * 0.5, b[2] - b[0], b[3] - b[1]) for _, b in opts]
        for ni, oi, _ in match_nums_to_options(nums_px, opts_px):
            paired_pairs.append((nums[ni][0], opts[oi][0]))

    paired_num_idx = {ni for ni, _ in paired_pairs}
    paired_opt_idx = {oi for _, oi in paired_pairs}
    unmatched_num_boxes = [box for idx, box in nums if idx not in paired_num_idx]
    unmatched_opt_boxes = [box for idx, box in opts if idx not in paired_opt_idx]
    return {
        "num_cnt": len(nums),
        "opt_cnt": len(opts),
        "paired": len(paired_pairs),
        "unmatched_num": len(unmatched_num_boxes),
        "unmatched_opt": len(unmatched_opt_boxes),
        "unmatched_num_boxes": unmatched_num_boxes,
        "unmatched_opt_boxes": unmatched_opt_boxes,
        "paired_pairs": paired_pairs,
    }


def _format_m3_zone_reason(num_cnt: int, big_cnt: int, paired: int, unm_num: int, unm_big: int) -> str:
    if num_cnt == 0 and big_cnt == 0:
        return "0 检出（无大题号与大题框）"
    parts = []
    if unm_num > 0:
        parts.append(f"{unm_num} 大题号未配大题框")
    if unm_big > 0:
        parts.append(f"{unm_big} 大题框无对应大题号")
    if parts:
        denom = max(num_cnt, big_cnt, paired)
        return f"配对 {paired}/{denom} · " + "，".join(parts)
    return f"配对完整 {paired}/{paired}"


def _format_m2_zone_reason(num_cnt: int, opt_cnt: int, paired: int, unm_num: int, unm_opt: int) -> str:
    if num_cnt == 0 and opt_cnt == 0:
        return "0 检出（无题号与选项）"
    if unm_num == 0 and num_cnt > 0 and unm_opt > 0:
        return f"题号 {paired}/{num_cnt} 全配对 · 多 {unm_opt} 杂框"
    parts = []
    if unm_num > 0:
        parts.append(f"{unm_num} 题号未配选项")
    if unm_opt > 0:
        parts.append(f"{unm_opt} 选项未配题号")
    if parts:
        denom = max(num_cnt, opt_cnt, paired)
        return f"配对 {paired}/{denom} · " + "，".join(parts)
    return f"配对完整 {paired}/{paired}"


def evaluate_page_health(
    page: dict,
    choice_slots: list[dict] | None = None,
    fill_slots: list[dict] | None = None,
) -> dict[str, Any]:
    """对单页计算 M1/M2/M3/M4 1:1 配对健康体检及孤儿框坐标列表（零成本）。"""
    pw = float(page.get("width") or 0)
    ph = float(page.get("height") or 0)
    err = str(page.get("error") or "").strip()
    boxes = [b for b in (page.get("boxes") or []) if isinstance(b, dict) and len(b.get("box") or []) == 4]

    p_choices = [b for b in boxes if int(b.get("cls", -1)) == 1]
    p_fills = [b for b in boxes if int(b.get("cls", -1)) == 4]
    p_m2 = [b for b in boxes if int(b.get("cls", -1)) in (2, 3)]
    p_m3 = [b for b in boxes if int(b.get("cls", -1)) in (5, 6)]
    p_m4 = [b for b in boxes if int(b.get("cls", -1)) in (7, 9)]

    m1_defect = bool(err or pw < 100 or ph < 100 or (len(p_choices) == 0 and len(p_fills) == 0))
    m1_reason = err or ("未检出任何选择区或非选区" if m1_defect else f"选择区×{len(p_choices)} · 非选区×{len(p_fills)}")

    orphan_boxes: list[dict[str, Any]] = []

    # 1) M2 选择区配对：全部题号均已配对成功、仅多出未配对选项杂框时降级为温和警告(warn)，不误报红灯
    choice_slot_health: dict[str, dict[str, Any]] = {}
    eff_c_slots = choice_slots
    if eff_c_slots is None and p_choices and pw > 0 and ph > 0:
        eff_c_slots = [
            {"slot_id": f"c_z{i}", "display_name": f"选择区 {i}", "norm_box": _norm_box(b["box"], pw, ph)}
            for i, b in enumerate(p_choices, 1)
        ]
    c_mapping = match_page_slots(p_choices, pw, ph, eff_c_slots or []) if (eff_c_slots and pw > 0 and ph > 0) else {}
    m2_num_tot = m2_opt_tot = m2_paired_tot = m2_unm_num = m2_unm_opt = 0
    m2_def_slots: list[str] = []
    m2_warn_slots: list[str] = []
    for slot in (eff_c_slots or []):
        sid = slot["slot_id"]
        zbox = c_mapping.get(sid)
        if not zbox:
            continue
        zb = [float(v) for v in zbox["box"]]
        local_m2 = [b for b in p_m2 if _center_in_zone(b["box"], zb, pad=6.0)]
        pr = pair_m2_boxes(local_m2)
        is_hard_def = bool(pr["unmatched_num"] > 0 or (pr["num_cnt"] == 0 and pr["opt_cnt"] == 0) or (pr["num_cnt"] == 0 and pr["opt_cnt"] > 0))
        is_extra_opt_only = bool(not is_hard_def and pr["unmatched_opt"] > 0)
        slot_status = "defect" if is_hard_def else ("warn" if is_extra_opt_only else "ok")
        reason = _format_m2_zone_reason(pr["num_cnt"], pr["opt_cnt"], pr["paired"], pr["unmatched_num"], pr["unmatched_opt"])
        choice_slot_health[sid] = {
            "status": slot_status,
            "num_cnt": pr["num_cnt"],
            "opt_cnt": pr["opt_cnt"],
            "paired": pr["paired"],
            "unmatched_num": pr["unmatched_num"],
            "unmatched_opt": pr["unmatched_opt"],
            "reason": reason,
        }
        m2_num_tot += pr["num_cnt"]
        m2_opt_tot += pr["opt_cnt"]
        m2_paired_tot += pr["paired"]
        m2_unm_num += pr["unmatched_num"]
        m2_unm_opt += pr["unmatched_opt"]
        if is_hard_def:
            m2_def_slots.append(sid)
        elif is_extra_opt_only:
            m2_warn_slots.append(sid)
        for bx in pr["unmatched_num_boxes"]:
            orphan_boxes.append({"cls": 2, "stage": "m2", "slot_id": sid, "box": bx, "kind": "unmatched_num", "severity": "defect", "reason": "未配对题号"})
        for bx in pr["unmatched_opt_boxes"]:
            orphan_boxes.append({
                "cls": 3, "stage": "m2", "slot_id": sid, "box": bx,
                "kind": "extra_opt" if is_extra_opt_only else "unmatched_opt",
                "severity": "warn" if is_extra_opt_only else "defect",
                "reason": "多余选项杂框" if is_extra_opt_only else "未配对选项",
            })

    # 2) M3 非选区配对
    fill_slot_health: dict[str, dict[str, Any]] = {}
    eff_f_slots = fill_slots
    if eff_f_slots is None and p_fills and pw > 0 and ph > 0:
        eff_f_slots = [
            {"slot_id": f"z{i}", "display_name": f"非选区 {i}", "norm_box": _norm_box(b["box"], pw, ph)}
            for i, b in enumerate(p_fills, 1)
        ]
    f_mapping = match_page_slots(p_fills, pw, ph, eff_f_slots or []) if (eff_f_slots and pw > 0 and ph > 0) else {}
    m3_num_tot = m3_big_tot = m3_paired_tot = m3_unm_num = m3_unm_big = 0
    m3_def_slots: list[str] = []
    for slot in (eff_f_slots or []):
        sid = slot["slot_id"]
        zbox = f_mapping.get(sid)
        if not zbox:
            continue
        zb = [float(v) for v in zbox["box"]]
        local_m3 = [b for b in p_m3 if _center_in_zone(b["box"], zb, pad=8.0)]
        pr = pair_m3_boxes(local_m3)
        is_def = bool(pr["unmatched_num"] > 0 or pr["unmatched_big"] > 0 or (pr["num_cnt"] == 0 and pr["big_cnt"] == 0))
        reason = _format_m3_zone_reason(pr["num_cnt"], pr["big_cnt"], pr["paired"], pr["unmatched_num"], pr["unmatched_big"])
        fill_slot_health[sid] = {
            "status": "defect" if is_def else "ok",
            "num_cnt": pr["num_cnt"],
            "big_cnt": pr["big_cnt"],
            "paired": pr["paired"],
            "unmatched_num": pr["unmatched_num"],
            "unmatched_big": pr["unmatched_big"],
            "reason": reason,
        }
        m3_num_tot += pr["num_cnt"]
        m3_big_tot += pr["big_cnt"]
        m3_paired_tot += pr["paired"]
        m3_unm_num += pr["unmatched_num"]
        m3_unm_big += pr["unmatched_big"]
        if is_def:
            m3_def_slots.append(sid)
        for bx in pr["unmatched_num_boxes"]:
            orphan_boxes.append({"cls": 6, "stage": "m3", "slot_id": sid, "box": bx, "kind": "unmatched_num", "severity": "defect", "reason": "未配对大题号"})
        for bx in pr["unmatched_big_boxes"]:
            orphan_boxes.append({"cls": 5, "stage": "m3", "slot_id": sid, "box": bx, "kind": "unmatched_big", "severity": "defect", "reason": "未配对大题框"})

    # 3) M4 覆盖统计（信息项，不误判 M3 健康）
    big_boxes = [b for b in p_m3 if int(b.get("cls", -1)) == 5]
    m4_covered = 0
    for bb in big_boxes:
        if any(_center_in_zone(m4b["box"], bb["box"], pad=4.0) for m4b in p_m4):
            m4_covered += 1

    m2_status = "defect" if m2_def_slots else ("warn" if m2_warn_slots else "ok")
    overall = "defect" if (m1_defect or m2_def_slots or m3_def_slots) else ("warn" if m2_warn_slots else "ok")
    return {
        "status": overall,
        "m1": {"status": "defect" if m1_defect else "ok", "choice_zones": len(p_choices), "fill_zones": len(p_fills), "reason": m1_reason},
        "m2": {
            "status": m2_status,
            "num_total": m2_num_tot,
            "opt_total": m2_opt_tot,
            "paired": m2_paired_tot,
            "unmatched_num": m2_unm_num,
            "unmatched_opt": m2_unm_opt,
            "defective_slots": m2_def_slots,
            "warn_slots": m2_warn_slots,
        },
        "m3": {
            "status": "defect" if m3_def_slots else "ok",
            "num_total": m3_num_tot,
            "big_total": m3_big_tot,
            "paired": m3_paired_tot,
            "unmatched_num": m3_unm_num,
            "unmatched_big": m3_unm_big,
            "defective_slots": m3_def_slots,
        },
        "m4": {
            "status": "ok" if p_m4 else "empty",
            "box_count": len(p_m4),
            "covered_big": m4_covered,
            "total_big": len(big_boxes),
        },
        "choice_slot_health": choice_slot_health,
        "fill_slot_health": fill_slot_health,
        "orphan_boxes": orphan_boxes,
    }


# ---------------------------------------------------------------------------
# 特征提取、版面分组与匈牙利槽位映射
# ---------------------------------------------------------------------------

def build_prefilter_entry(page: dict, img_path: Path | None = None, compute_fp: bool = True) -> dict:
    """从单页识别结果提取前置过滤与版面分组所需紧凑特征。"""
    pid = str(page.get("id") or "")
    name = str(page.get("name") or pid)
    w = int(page.get("width") or 0)
    h = int(page.get("height") or 0)
    err = str(page.get("error") or "").strip()
    boxes = page.get("boxes") or []

    m1_counts = {"0": 0, "1": 0, "4": 0}
    m1_zones: list[dict] = []
    m3_count = 0
    for idx, b in enumerate(boxes):
        if not isinstance(b, dict) or len(b.get("box") or []) != 4:
            continue
        cid = int(b.get("cls", -1))
        if cid in (0, 1, 4):
            m1_counts[str(cid)] += 1
            if w > 0 and h > 0:
                m1_zones.append({
                    "cls": cid,
                    "box_idx": idx,
                    "box": [float(v) for v in b["box"]],
                    "norm_box": _norm_box(b["box"], w, h),
                })
        elif cid == 5:
            m3_count += 1

    outlier_reason = ""
    if err or w < 100 or h < 100 or (img_path is not None and not img_path.is_file()):
        outlier_reason = "outlier:error"
    elif m1_counts["1"] == 0 and m1_counts["4"] == 0:
        outlier_reason = "outlier:empty"

    fp: list[float] = []
    if compute_fp and not outlier_reason and img_path is not None and img_path.is_file():
        try:
            with Image.open(img_path) as im:
                fp = compute_structure_fingerprint(im)
        except Exception:
            outlier_reason = "outlier:error"

    return {
        "page_id": pid,
        "name": name,
        "width": w,
        "height": h,
        "aspect": round(w / max(1.0, float(h)), 4) if h > 0 else 0.0,
        "error": err,
        "outlier_reason": outlier_reason,
        "m1_counts": m1_counts,
        "m1_zones": m1_zones,
        "m3_count": m3_count,
        "fingerprint": fp,
    }


def _page_distance(a: dict, b: dict) -> float:
    """同拓扑桶内两页的综合版面距离（0 = 完全一致，越大越不像）。"""
    aspect_diff = abs(float(a.get("aspect") or 0.0) - float(b.get("aspect") or 0.0))
    za = sorted([z for z in a.get("m1_zones") or [] if z["cls"] in (1, 4)], key=lambda z: (z["cls"], _zone_sort_key(z["norm_box"])))
    zb = sorted([z for z in b.get("m1_zones") or [] if z["cls"] in (1, 4)], key=lambda z: (z["cls"], _zone_sort_key(z["norm_box"])))
    geom_diff = 0.0
    if za and len(za) == len(zb):
        diffs = []
        for x, y in zip(za, zb):
            l1 = sum(abs(u - v) for u, v in zip(x["norm_box"], y["norm_box"])) / 4.0
            diffs.append(l1)
        geom_diff = sum(diffs) / len(diffs)
    elif za or zb:
        geom_diff = 0.5

    fpa, fpb = a.get("fingerprint") or [], b.get("fingerprint") or []
    vis_dist = (1.0 - _cosine_similarity(fpa, fpb)) * 0.5 if (fpa and fpb) else 0.0
    return 0.65 * geom_diff + 0.25 * vis_dist + 0.10 * min(1.0, aspect_diff)


def _solve_assignment(cost_matrix: list[list[float]]) -> list[tuple[int, int]]:
    """最小权二分匹配（优先 scipy 匈牙利算法，无 scipy 时回退精确小矩阵匹配）。"""
    rows = len(cost_matrix)
    cols = len(cost_matrix[0]) if rows else 0
    if rows == 0 or cols == 0:
        return []
    if _scipy_lsa is not None:
        r_ind, c_ind = _scipy_lsa(cost_matrix)
        return [(int(r), int(c)) for r, c in zip(r_ind, c_ind)]
    best_cost = [float("inf")]
    best_pairs: list[tuple[int, int]] = []
    n_match = min(rows, cols)

    def _dfs(r: int, used_c: set[int], cur_cost: float, cur_pairs: list[tuple[int, int]]):
        if len(cur_pairs) == n_match:
            if cur_cost < best_cost[0]:
                best_cost[0] = cur_cost
                best_pairs[:] = list(cur_pairs)
            return
        if r >= rows or cur_cost >= best_cost[0]:
            return
        if rows - r > n_match - len(cur_pairs):
            _dfs(r + 1, used_c, cur_cost, cur_pairs)
        for c in range(cols):
            if c in used_c:
                continue
            used_c.add(c)
            cur_pairs.append((r, c))
            _dfs(r + 1, used_c, cur_cost + cost_matrix[r][c], cur_pairs)
            cur_pairs.pop()
            used_c.remove(c)

    _dfs(0, set(), 0.0, [])
    return best_pairs


def match_page_slots(
    page_m1_zone_boxes: list[dict],
    page_w: float,
    page_h: float,
    cluster_slots: list[dict],
) -> dict[str, dict]:
    """用匈牙利算法把一页的 M1 区域框（cls=4 非选区或 cls=1 选择区）精确对齐到版面槽位 `slot_id`。"""
    if not page_m1_zone_boxes or not cluster_slots or page_w <= 0 or page_h <= 0:
        return {}
    page_norms = [_norm_box(b["box"], page_w, page_h) for b in page_m1_zone_boxes]
    slot_norms = [s["norm_box"] for s in cluster_slots]

    cost_matrix: list[list[float]] = []
    for sn in slot_norms:
        row = []
        for pn in page_norms:
            iou = _box_iou(sn, pn)
            cd = _box_center_dist(sn, pn)
            row.append((1.0 - iou) + 0.8 * cd)
        cost_matrix.append(row)

    matched: dict[str, dict] = {}
    for s_idx, p_idx in _solve_assignment(cost_matrix):
        sn = slot_norms[s_idx]
        pn = page_norms[p_idx]
        iou = _box_iou(sn, pn)
        cd = _box_center_dist(sn, pn)
        if iou >= 0.35 or cd <= 0.16:
            matched[cluster_slots[s_idx]["slot_id"]] = page_m1_zone_boxes[p_idx]
    return matched


def _select_medoid(entries: list[dict]) -> dict:
    if len(entries) <= 1:
        return entries[0]
    best = entries[0]
    best_sum = float("inf")
    for i, a in enumerate(entries):
        s = 0.0
        for j, b in enumerate(entries):
            if i != j:
                s += _page_distance(a, b)
        if s < best_sum:
            best_sum = s
            best = a
    return best


def _build_choice_slots(entries: list[dict], medoid: dict, pages_by_id: dict[str, dict]) -> list[dict]:
    """基于代表页建立版面内有序选择区槽位（cls=1，展示名「选择区 1/2…」）。"""
    med_choices = [z for z in medoid.get("m1_zones") or [] if z["cls"] == 1]
    two_col = _is_two_column_zones([z["norm_box"] for z in med_choices], float(medoid.get("aspect") or 0.0))
    med_choices.sort(key=lambda z: _zone_sort_key(z["norm_box"], two_column=two_col))
    slots: list[dict] = []
    for idx, z in enumerate(med_choices, 1):
        slots.append({
            "slot_id": f"c_z{idx}",
            "cls": 1,
            "display_name": f"选择区 {idx}",
            "label": f"选择区 {idx}",
            "norm_box": list(z["norm_box"]),
            "medoid_box": list(z["box"]),
            "matched_pages": 0,
            "health": {},
        })
    if not slots:
        return slots

    match_cnt = {s["slot_id"]: 0 for s in slots}
    norm_sums = {s["slot_id"]: [0.0, 0.0, 0.0, 0.0] for s in slots}
    for ent in entries:
        pg = pages_by_id.get(ent["page_id"])
        if not pg:
            continue
        pw, ph = float(pg.get("width") or 1), float(pg.get("height") or 1)
        p_choices = [b for b in (pg.get("boxes") or []) if int(b.get("cls", -1)) == 1 and len(b.get("box") or []) == 4]
        mapping = match_page_slots(p_choices, pw, ph, slots)
        for sid, cbox in mapping.items():
            match_cnt[sid] += 1
            nb = _norm_box(cbox["box"], pw, ph)
            for k in range(4):
                norm_sums[sid][k] += nb[k]

    for s in slots:
        sid = s["slot_id"]
        n = match_cnt[sid]
        s["matched_pages"] = n
        if n > 0:
            s["norm_box"] = [round(norm_sums[sid][k] / n, 4) for k in range(4)]
    return slots


def _build_cluster_slots(entries: list[dict], medoid: dict, pages_by_id: dict[str, dict]) -> list[dict]:
    """基于代表页建立版面内有序非选区槽位（cls=4，展示名「非选区 1/2…」），统计本地 M3 均值。"""
    med_fills = [z for z in medoid.get("m1_zones") or [] if z["cls"] == 4]
    two_col = _is_two_column_zones([z["norm_box"] for z in med_fills], float(medoid.get("aspect") or 0.0))
    med_fills.sort(key=lambda z: _zone_sort_key(z["norm_box"], two_column=two_col))
    slots: list[dict] = []
    for idx, z in enumerate(med_fills, 1):
        slots.append({
            "slot_id": f"z{idx}",
            "cls": 4,
            "display_name": f"非选区 {idx}",
            "label": f"非选区 {idx}",
            "norm_box": list(z["norm_box"]),
            "medoid_box": list(z["box"]),
            "m3_engine": "yolo",
            "m4_engine": "skip",
            "m3_yolo_count_avg": 0.0,
            "matched_pages": 0,
            "ai_reason": "",
            "ai_confidence": None,
            "health": {},
        })
    if not slots:
        return slots

    m3_totals = {s["slot_id"]: 0 for s in slots}
    match_cnt = {s["slot_id"]: 0 for s in slots}
    norm_sums = {s["slot_id"]: [0.0, 0.0, 0.0, 0.0] for s in slots}
    for ent in entries:
        pg = pages_by_id.get(ent["page_id"])
        if not pg:
            continue
        pw, ph = float(pg.get("width") or 1), float(pg.get("height") or 1)
        p_fills = [b for b in (pg.get("boxes") or []) if int(b.get("cls", -1)) == 4 and len(b.get("box") or []) == 4]
        p_m3 = [b for b in (pg.get("boxes") or []) if int(b.get("cls", -1)) == 5 and len(b.get("box") or []) == 4]
        mapping = match_page_slots(p_fills, pw, ph, slots)
        for sid, fbox in mapping.items():
            match_cnt[sid] += 1
            fx1, fy1, fx2, fy2 = [float(v) for v in fbox["box"]]
            nb = _norm_box([fx1, fy1, fx2, fy2], pw, ph)
            for k in range(4):
                norm_sums[sid][k] += nb[k]
            cnt_in = 0
            for mb in p_m3:
                mx1, my1, mx2, my2 = [float(v) for v in mb["box"]]
                mcx, mcy = (mx1 + mx2) * 0.5, (my1 + my2) * 0.5
                if fx1 <= mcx <= fx2 and fy1 <= mcy <= fy2:
                    cnt_in += 1
            m3_totals[sid] += cnt_in

    for s in slots:
        sid = s["slot_id"]
        n = match_cnt[sid]
        s["matched_pages"] = n
        if n > 0:
            s["m3_yolo_count_avg"] = round(m3_totals[sid] / n, 2)
            s["norm_box"] = [round(norm_sums[sid][k] / n, 4) for k in range(4)]
    return slots


def recompute_cluster_health(cluster: dict, pages_by_id: dict[str, dict]) -> dict[str, Any]:
    """基于版面内全部页的 1:1 配对与一致性统计，刷新 choice_slots[*].health、slots[*].health 与 cluster.health。"""
    c_slots = cluster.get("choice_slots") or []
    f_slots = cluster.get("slots") or []
    pids = list(cluster.get("page_ids") or [])
    rep_pid = str(cluster.get("representative_page_id") or (pids[0] if pids else ""))

    c_stats: dict[str, dict[str, Any]] = {
        s["slot_id"]: {
            "paired_counts": [],
            "num_counts": [],
            "opt_counts": [],
            "unm_num_tot": 0,
            "unm_opt_tot": 0,
            "num_tot": 0,
            "opt_tot": 0,
            "paired_tot": 0,
            "defect_pages": 0,
            "warn_pages": 0,
            "defect_page_ids": [],
            "warn_page_ids": [],
            "rep": None,
        }
        for s in c_slots
    }
    f_stats: dict[str, dict[str, Any]] = {
        s["slot_id"]: {
            "paired_counts": [],
            "num_counts": [],
            "big_counts": [],
            "unm_num_tot": 0,
            "unm_big_tot": 0,
            "num_tot": 0,
            "big_tot": 0,
            "paired_tot": 0,
            "defect_pages": 0,
            "missing_big_pages": 0,
            "zero_big_pages": 0,
            "defect_page_ids": [],
            "rep": None,
        }
        for s in f_slots
    }

    total_pages = 0
    m1_def_pages = 0
    m1_def_pids: list[str] = []
    m2_def_pages = 0
    m2_warn_pages = 0
    m2_def_pids: list[str] = []
    m2_warn_pids: list[str] = []
    m3_def_pages = 0
    m3_def_pids: list[str] = []
    m3_page_num_totals: list[int] = []
    m3_page_big_totals: list[int] = []
    m2_page_num_totals: list[int] = []
    m4_box_tot = 0
    m4_pages_with_boxes = 0
    m4_covered_big_tot = 0
    m4_total_big_tot = 0
    rep_eval: dict[str, Any] | None = None

    for pid in pids:
        pg = pages_by_id.get(pid)
        if not pg:
            continue
        total_pages += 1
        ev = evaluate_page_health(pg, c_slots, f_slots)
        if pid == rep_pid or rep_eval is None:
            rep_eval = ev
        if ev["m1"]["status"] == "defect":
            m1_def_pages += 1
            if len(m1_def_pids) < 20:
                m1_def_pids.append(pid)
        if ev["m2"]["status"] == "defect":
            m2_def_pages += 1
            if len(m2_def_pids) < 20:
                m2_def_pids.append(pid)
        elif ev["m2"]["status"] == "warn":
            m2_warn_pages += 1
            if len(m2_warn_pids) < 20:
                m2_warn_pids.append(pid)
        if ev["m3"]["status"] == "defect":
            m3_def_pages += 1
            if len(m3_def_pids) < 20:
                m3_def_pids.append(pid)
        m2_page_num_totals.append(int(ev["m2"]["num_total"] or 0))
        m3_page_num_totals.append(int(ev["m3"]["num_total"] or 0))
        m3_page_big_totals.append(int(ev["m3"]["big_total"] or 0))
        m4_cnt = int(ev["m4"]["box_count"] or 0)
        m4_box_tot += m4_cnt
        if m4_cnt > 0:
            m4_pages_with_boxes += 1
        m4_covered_big_tot += int(ev["m4"]["covered_big"] or 0)
        m4_total_big_tot += int(ev["m4"]["total_big"] or 0)

        for sid, sh in (ev.get("choice_slot_health") or {}).items():
            st = c_stats.get(sid)
            if not st:
                continue
            st["paired_counts"].append(int(sh["paired"]))
            st["num_counts"].append(int(sh["num_cnt"]))
            st["opt_counts"].append(int(sh["opt_cnt"]))
            st["num_tot"] += int(sh["num_cnt"])
            st["opt_tot"] += int(sh["opt_cnt"])
            st["paired_tot"] += int(sh["paired"])
            st["unm_num_tot"] += int(sh["unmatched_num"])
            st["unm_opt_tot"] += int(sh["unmatched_opt"])
            if sh["status"] == "defect":
                st["defect_pages"] += 1
                if len(st["defect_page_ids"]) < 20:
                    st["defect_page_ids"].append(pid)
            elif sh["status"] == "warn":
                st["warn_pages"] += 1
                if len(st["warn_page_ids"]) < 20:
                    st["warn_page_ids"].append(pid)
            if pid == rep_pid or st["rep"] is None:
                st["rep"] = sh

        for sid, sh in (ev.get("fill_slot_health") or {}).items():
            st = f_stats.get(sid)
            if not st:
                continue
            st["paired_counts"].append(int(sh["paired"]))
            st["num_counts"].append(int(sh["num_cnt"]))
            st["big_counts"].append(int(sh["big_cnt"]))
            st["num_tot"] += int(sh["num_cnt"])
            st["big_tot"] += int(sh["big_cnt"])
            st["paired_tot"] += int(sh["paired"])
            st["unm_num_tot"] += int(sh["unmatched_num"])
            st["unm_big_tot"] += int(sh["unmatched_big"])
            if int(sh["unmatched_num"]) > 0:
                st["missing_big_pages"] += 1
            if int(sh["big_cnt"]) == 0:
                st["zero_big_pages"] += 1
            if sh["status"] == "defect":
                st["defect_pages"] += 1
                if len(st["defect_page_ids"]) < 20:
                    st["defect_page_ids"].append(pid)
            if pid == rep_pid or st["rep"] is None:
                st["rep"] = sh

    any_variance_warn = False

    # 汇总选择区槽位体检（严格区分当前页 vs 整批，消除“配对异常 + 配对完整 12/12”自相矛盾）
    m2_def_slots: list[str] = []
    m2_warn_slots: list[str] = []
    for s in c_slots:
        sid = s["slot_id"]
        st = c_stats[sid]
        rep = st["rep"] or {"num_cnt": 0, "opt_cnt": 0, "paired": 0, "unmatched_num": 0, "unmatched_opt": 0, "status": "ok", "reason": ""}
        n_matched = len(st["paired_counts"])
        mode_p = Counter(st["paired_counts"]).most_common(1)[0][0] if st["paired_counts"] else 0
        mode_num = Counter(st["num_counts"]).most_common(1)[0][0] if st["num_counts"] else 0
        num_consistent = sum(1 for v in st["num_counts"] if v == mode_num) if st["num_counts"] else 0
        var_pages = sum(1 for v in st["paired_counts"] if v != mode_p) if n_matched >= 3 else 0
        var_warn = var_pages > 0
        if var_warn:
            any_variance_warn = True
        if st["defect_pages"] > 0:
            status = "defect"
            m2_def_slots.append(sid)
            if rep.get("status") == "defect":
                reason = f"{rep.get('reason') or '存在配对异常'}" + (f"（整批 {st['defect_pages']}/{n_matched} 页）" if n_matched > 1 else "")
            else:
                reason = f"当前页 {rep['paired']}/{max(rep['num_cnt'], 1)} · 整批 {st['defect_pages']}/{n_matched} 页配对异常"
        elif st["warn_pages"] > 0:
            status = "warn"
            m2_warn_slots.append(sid)
            avg_extra = max(1, int(round(st["unm_opt_tot"] / max(1, st["warn_pages"]))))
            if n_matched > 1:
                reason = f"{mode_num}/{mode_num} 全配对 · {st['warn_pages']}/{n_matched} 页多 {avg_extra} 杂框"
            else:
                reason = rep.get("reason") or f"{rep['paired']}/{max(rep['num_cnt'], 1)} 全配对 · 多 {avg_extra} 杂框"
        elif var_warn:
            status = "warn"
            m2_warn_slots.append(sid)
            reason = f"当前页 {rep['paired']}/{rep['paired']} · {var_pages}/{n_matched} 页题数偏离"
        else:
            status = "ok"
            reason = f"全批 {n_matched}/{n_matched} 页配对完整 ({mode_p} 题)" if n_matched > 1 else (rep.get("reason") or f"配对完整 {rep['paired']}/{rep['paired']}")

        s["health"] = {
            "status": status,
            "paired": int(rep["paired"]),
            "num_cnt": int(rep["num_cnt"]),
            "opt_cnt": int(rep["opt_cnt"]),
            "unmatched_num": int(rep["unmatched_num"]),
            "unmatched_opt": int(rep["unmatched_opt"]),
            "unmatched_num_total": st["unm_num_tot"],
            "unmatched_opt_total": st["unm_opt_tot"],
            "defect_pages": st["defect_pages"],
            "warn_pages": st["warn_pages"],
            "defect_page_ids": list(st["defect_page_ids"]),
            "warn_page_ids": list(st["warn_page_ids"]),
            "matched_pages": n_matched,
            "mode_paired": mode_p,
            "mode_num": mode_num,
            "num_consistent_pages": num_consistent,
            "variance_warn": var_warn,
            "variance_pages": var_pages,
            "rep_reason": rep.get("reason") or "",
            "reason": reason,
        }

    # 汇总非选区槽位体检
    m3_def_slots: list[str] = []
    for s in f_slots:
        sid = s["slot_id"]
        st = f_stats[sid]
        rep = st["rep"] or {"num_cnt": 0, "big_cnt": 0, "paired": 0, "unmatched_num": 0, "unmatched_big": 0, "status": "ok", "reason": ""}
        n_matched = len(st["paired_counts"])
        mode_p = Counter(st["paired_counts"]).most_common(1)[0][0] if st["paired_counts"] else 0
        mode_num = Counter(st["num_counts"]).most_common(1)[0][0] if st["num_counts"] else 0
        mode_big = Counter(st["big_counts"]).most_common(1)[0][0] if st["big_counts"] else 0
        num_consistent = sum(1 for v in st["num_counts"] if v == mode_num) if st["num_counts"] else 0
        var_pages = sum(1 for v in st["paired_counts"] if v != mode_p) if n_matched >= 3 else 0
        var_warn = var_pages > 0
        if var_warn:
            any_variance_warn = True
        status = "defect" if st["defect_pages"] > 0 else ("warn" if var_warn else "ok")
        if status == "defect":
            m3_def_slots.append(sid)
        # 顺带更新非选区 M3 均值（避免过滤/重切后过时）
        if st["paired_counts"]:
            s["m3_yolo_count_avg"] = round(st["big_tot"] / max(1, n_matched), 2)

        if status == "defect":
            if n_matched > 1:
                if st["zero_big_pages"] == n_matched:
                    reason = f"大题号 {num_consistent}/{n_matched} 页稳定({mode_num}题) · 全批 0 大题框"
                elif st["missing_big_pages"] > 0:
                    reason = f"大题号 {num_consistent}/{n_matched} 页稳定({mode_num}题) · {st['defect_pages']}/{n_matched} 页漏切大题框"
                else:
                    reason = f"整批 {st['defect_pages']}/{n_matched} 页配对异常（当前页 {rep.get('reason') or '异常'}）"
            else:
                reason = rep.get("reason") or "存在配对异常"
        elif var_warn:
            reason = f"当前页 {rep['paired']}/{rep['paired']} · {var_pages}/{n_matched} 页题数偏离"
        else:
            reason = f"全批 {n_matched}/{n_matched} 页配对完整 ({mode_p} 题)" if n_matched > 1 else (rep.get("reason") or f"配对完整 {rep['paired']}/{rep['paired']}")

        s["health"] = {
            "status": status,
            "paired": int(rep["paired"]),
            "num_cnt": int(rep["num_cnt"]),
            "big_cnt": int(rep["big_cnt"]),
            "unmatched_num": int(rep["unmatched_num"]),
            "unmatched_big": int(rep["unmatched_big"]),
            "unmatched_num_total": st["unm_num_tot"],
            "unmatched_big_total": st["unm_big_tot"],
            "defect_pages": st["defect_pages"],
            "missing_big_pages": st["missing_big_pages"],
            "zero_big_pages": st["zero_big_pages"],
            "defect_page_ids": list(st["defect_page_ids"]),
            "matched_pages": n_matched,
            "mode_paired": mode_p,
            "mode_num": mode_num,
            "mode_big": mode_big,
            "num_consistent_pages": num_consistent,
            "variance_warn": var_warn,
            "variance_pages": var_pages,
            "rep_reason": rep.get("reason") or "",
            "reason": reason,
        }

    rep_m2 = (rep_eval or {}).get("m2") or {}
    rep_m3 = (rep_eval or {}).get("m3") or {}
    m2_status = "defect" if m2_def_slots else ("warn" if (m2_warn_slots or any(s.get("health", {}).get("variance_warn") for s in c_slots)) else "ok")
    m3_status = "defect" if m3_def_slots else ("warn" if any(s.get("health", {}).get("variance_warn") for s in f_slots) else "ok")
    m1_status = "defect" if m1_def_pages > 0 else "ok"

    has_any_warn = bool(any_variance_warn or m2_status == "warn" or m3_status == "warn")
    overall = "defect" if (m1_status == "defect" or m2_status == "defect" or m3_status == "defect") else (
        "warn" if has_any_warn else "ok"
    )
    rep_unm_total = (
        int(rep_m2.get("unmatched_num", 0))
        + int(rep_m3.get("unmatched_num", 0))
        + int(rep_m3.get("unmatched_big", 0))
    )
    if overall == "defect":
        if m3_def_pages > 0 and total_pages > 1:
            summary_badge = f"M3 {m3_def_pages}/{total_pages} 页缺框"
        elif rep_unm_total > 0:
            summary_badge = f"缺 {rep_unm_total} 处配对"
        else:
            def_z = len(m2_def_slots) + len(m3_def_slots)
            summary_badge = f"{max(1, def_z)} 处区域异常"
    elif overall == "warn":
        if m2_warn_pages > 0:
            summary_badge = f"选择全配对 · {m2_warn_pages}/{max(1, total_pages)} 页多杂框"
        else:
            summary_badge = "少数页题数偏离"
    else:
        summary_badge = "配对完整"

    m2_num_mode = Counter(m2_page_num_totals).most_common(1)[0][0] if m2_page_num_totals else 0
    m2_qno_ok = sum(1 for v in m2_page_num_totals if v == m2_num_mode) if m2_page_num_totals else 0
    m3_num_mode = Counter(m3_page_num_totals).most_common(1)[0][0] if m3_page_num_totals else 0
    m3_qno_ok = sum(1 for v in m3_page_num_totals if v == m3_num_mode) if m3_page_num_totals else 0

    m1_short = f"{total_pages - m1_def_pages}/{total_pages} 稳定" if total_pages else "无页"
    if not c_slots:
        m2_short = "无选择区"
    elif m2_def_pages > 0:
        m2_short = f"{m2_def_pages}/{total_pages} 页漏配"
    elif m2_warn_pages > 0:
        m2_short = f"全配对 · {m2_warn_pages}页杂框"
    else:
        m2_short = f"{total_pages}/{total_pages} 完整"

    if not f_slots:
        m3_short = "无非选区"
    elif m3_def_pages > 0:
        m3_short = (
            f"号{m3_qno_ok}/{total_pages}稳 · {m3_def_pages}页缺框"
            if m3_num_mode > 0
            else f"{m3_def_pages}/{total_pages} 页异常"
        )
    else:
        m3_short = f"{total_pages}/{total_pages} 完整"

    m4_short = f"{m4_pages_with_boxes}/{total_pages} 页有细框" if m4_box_tot > 0 else "按需"

    health = {
        "status": overall,
        "summary_badge": summary_badge,
        "page_variance_warn": any_variance_warn,
        "total_pages": total_pages,
        "m1": {
            "status": m1_status,
            "total_pages": total_pages,
            "consistent_pages": max(0, total_pages - m1_def_pages),
            "defect_pages": m1_def_pages,
            "defect_page_ids": m1_def_pids,
            "choice_zones": len(c_slots),
            "fill_zones": len(f_slots),
            "short_stat": m1_short,
        },
        "m2": {
            "status": m2_status,
            "total_pages": total_pages,
            "num_total": sum(st["num_tot"] for st in c_stats.values()),
            "opt_total": sum(st["opt_tot"] for st in c_stats.values()),
            "paired": sum(st["paired_tot"] for st in c_stats.values()),
            "unmatched_num": sum(st["unm_num_tot"] for st in c_stats.values()),
            "unmatched_opt": sum(st["unm_opt_tot"] for st in c_stats.values()),
            "rep_num": int(rep_m2.get("num_total", 0)),
            "rep_opt": int(rep_m2.get("opt_total", 0)),
            "rep_paired": int(rep_m2.get("paired", 0)),
            "rep_unmatched_num": int(rep_m2.get("unmatched_num", 0)),
            "rep_unmatched_opt": int(rep_m2.get("unmatched_opt", 0)),
            "defective_slots": m2_def_slots,
            "warn_slots": m2_warn_slots,
            "defect_pages": m2_def_pages,
            "warn_pages": m2_warn_pages,
            "defect_page_ids": m2_def_pids,
            "warn_page_ids": m2_warn_pids,
            "qno_mode": m2_num_mode,
            "qno_consistent_pages": m2_qno_ok,
            "short_stat": m2_short,
        },
        "m3": {
            "status": m3_status,
            "total_pages": total_pages,
            "num_total": sum(st["num_tot"] for st in f_stats.values()),
            "big_total": sum(st["big_tot"] for st in f_stats.values()),
            "paired": sum(st["paired_tot"] for st in f_stats.values()),
            "unmatched_num": sum(st["unm_num_tot"] for st in f_stats.values()),
            "unmatched_big": sum(st["unm_big_tot"] for st in f_stats.values()),
            "rep_num": int(rep_m3.get("num_total", 0)),
            "rep_big": int(rep_m3.get("big_total", 0)),
            "rep_paired": int(rep_m3.get("paired", 0)),
            "rep_unmatched_num": int(rep_m3.get("unmatched_num", 0)),
            "rep_unmatched_big": int(rep_m3.get("unmatched_big", 0)),
            "defective_slots": m3_def_slots,
            "defect_pages": m3_def_pages,
            "defect_page_ids": m3_def_pids,
            "qno_mode": m3_num_mode,
            "qno_consistent_pages": m3_qno_ok,
            "short_stat": m3_short,
        },
        "m4": {
            "status": "ok" if m4_box_tot > 0 else "empty",
            "total_pages": total_pages,
            "box_count": m4_box_tot,
            "pages_with_boxes": m4_pages_with_boxes,
            "covered_big_total": m4_covered_big_tot,
            "total_big_total": m4_total_big_tot,
            "short_stat": m4_short,
        },
    }
    cluster["health"] = health
    return health


# ---------------------------------------------------------------------------
# 决策树 distill_config 规范化、与旧版 slots 双向同步、Probe 配置签名
# ---------------------------------------------------------------------------

def default_cluster_distill_config(distill_defaults: dict[str, Any] | None = None) -> dict[str, Any]:
    dd = distill_defaults if isinstance(distill_defaults, dict) else {}
    input_mode = str(dd.get("default_input_mode") or "with_ref").strip().lower()
    if input_mode not in ("with_ref", "prompt_only"):
        input_mode = "with_ref"
    def_scope = str(dd.get("default_scope") or "defective_only").strip().lower()
    if def_scope not in ("defective_only", "all_zones"):
        def_scope = "defective_only"
    ref_lib = dd.get("ref_library") if isinstance(dd.get("ref_library"), dict) else {}
    ref_images: dict[str, list[str]] = {}
    for st in ("m1", "m2", "m3", "m4"):
        saved = ref_lib.get(st) if isinstance(ref_lib.get(st), list) else []
        ids = []
        for it in saved[:2]:
            if isinstance(it, str) and it.strip():
                ids.append(it.strip())
            elif isinstance(it, dict) and (it.get("id") or it.get("rel_path")):
                ids.append(str(it.get("id") or it.get("rel_path")))
        ref_images[st] = ids if ids else ["auto"]

    return {
        "input_mode": input_mode,
        "use_grid": bool(dd.get("use_grid", True)),
        "use_yolo_qno_anchor": bool(dd.get("use_yolo_qno_anchor", True)),
        "vlm_profile": "",
        "ref_images": ref_images,
        "tree": {
            "m1": {"engine": "yolo", "classes": []},
            "m2": {"engine": "yolo", "classes": [], "scope": def_scope, "slot_ids": []},
            "m3": {"engine": "yolo", "classes": [], "scope": def_scope, "slot_ids": []},
            "m4": {"engine": "skip", "classes": []},
        },
    }


def normalize_cluster_distill_config(
    raw: dict[str, Any] | None,
    *,
    distill_defaults: dict[str, Any] | None = None,
) -> dict[str, Any]:
    base = default_cluster_distill_config(distill_defaults)
    if not isinstance(raw, dict):
        return base
    mode = str(raw.get("input_mode") or base["input_mode"]).strip().lower()
    base["input_mode"] = mode if mode in ("with_ref", "prompt_only") else "with_ref"
    base["use_grid"] = bool(raw.get("use_grid", base["use_grid"]))
    base["use_yolo_qno_anchor"] = bool(raw.get("use_yolo_qno_anchor", base["use_yolo_qno_anchor"]))
    base["vlm_profile"] = str(raw.get("vlm_profile") or "").strip()[:48]

    raw_refs = raw.get("ref_images") if isinstance(raw.get("ref_images"), dict) else {}
    for st in ("m1", "m2", "m3", "m4"):
        arr = raw_refs.get(st)
        if isinstance(arr, list):
            clean = [str(x).strip()[:240] for x in arr if str(x or "").strip() and not str(x).strip().lower().startswith("data:image")][:3]
            base["ref_images"][st] = clean or ["auto"]

    raw_tree = raw.get("tree") if isinstance(raw.get("tree"), dict) else {}
    for st, allowed_cls in STAGE_CLASSES.items():
        node = raw_tree.get(st) if isinstance(raw_tree.get(st), dict) else {}
        def_eng = "skip" if st == "m4" else "yolo"
        allowed_eng = ("skip", "yolo", "vlm_api") if st == "m4" else ("yolo", "vlm_api")
        eng = str(node.get("engine") or def_eng).strip().lower()
        if eng not in allowed_eng:
            eng = def_eng
        cls_list: list[int] = []
        for c in (node.get("classes") or []):
            try:
                ci = int(c)
            except (TypeError, ValueError):
                continue
            if ci in allowed_cls and ci not in cls_list:
                cls_list.append(ci)
        if eng == "vlm_api" and not cls_list:
            cls_list = list(allowed_cls)
        if eng != "vlm_api":
            cls_list = []
        out_node: dict[str, Any] = {"engine": eng, "classes": cls_list}
        if st in ("m2", "m3"):
            sc = str(node.get("scope") or base["tree"][st]["scope"]).strip().lower()
            out_node["scope"] = sc if sc in ("defective_only", "selected", "all_zones") else "defective_only"
            sids = [str(x).strip() for x in (node.get("slot_ids") or []) if str(x or "").strip()]
            out_node["slot_ids"] = list(dict.fromkeys(sids))
        base["tree"][st] = out_node
    return base


def resolve_stage_target_slots(cluster: dict, stage: str) -> list[str]:
    """根据 scope (`defective_only` / `selected` / `all_zones`) 计算该版面 M2/M3 的目标槽位 ID 列表。"""
    dc = cluster.get("distill_config") or {}
    node = (dc.get("tree") or {}).get(stage) or {}
    if node.get("engine") != "vlm_api":
        return []
    slots = (cluster.get("choice_slots") if stage == "m2" else cluster.get("slots")) or []
    all_ids = [s["slot_id"] for s in slots]
    if not all_ids:
        return []
    valid_set = set(all_ids)
    scope = str(node.get("scope") or "defective_only")
    explicit = [sid for sid in (node.get("slot_ids") or []) if sid in valid_set]
    defective = [sid for sid in ((cluster.get("health") or {}).get(stage) or {}).get("defective_slots") or [] if sid in valid_set]

    if scope == "all_zones":
        return all_ids
    if scope == "selected":
        return explicit if explicit else (defective if defective else all_ids)
    # defective_only: 优先配对异常区；若全部区均配对健康但用户仍主动选了 API，退回显式 slot_ids 或全部区
    if defective:
        return defective
    return explicit if explicit else all_ids


def sync_cluster_tree_and_slots(cluster: dict, *, source: str = "tree") -> None:
    """保持新版 `distill_config.tree` 与旧版 `slots[*].m3_engine / m4_engine` 双向一致。"""
    dc = normalize_cluster_distill_config(cluster.get("distill_config"))
    cluster["distill_config"] = dc
    tree = dc["tree"]
    slots = cluster.get("slots") or []

    if source == "slots":
        m3_ids = [s["slot_id"] for s in slots if s.get("m3_engine") == "vlm_api"]
        m4_ids = [s["slot_id"] for s in slots if s.get("m4_engine") == "vlm_api"]
        if m3_ids:
            prev_cls = tree["m3"].get("classes") or [5, 6]
            tree["m3"] = {
                "engine": "vlm_api",
                "classes": [c for c in prev_cls if c in (5, 6)] or [5, 6],
                "scope": "all_zones" if len(m3_ids) == len(slots) else "selected",
                "slot_ids": m3_ids,
            }
        else:
            tree["m3"]["engine"] = "yolo"
            tree["m3"]["classes"] = []
            tree["m3"]["slot_ids"] = []

        if m4_ids:
            prev_m4 = tree["m4"].get("classes") or [7, 9]
            tree["m4"] = {
                "engine": "vlm_api",
                "classes": [c for c in prev_m4 if c in (7, 9)] or [7, 9],
            }
            if not m3_ids:
                # 仅开 M4 时也记录作用域槽位，方便执行器定位
                tree["m3"]["slot_ids"] = m4_ids
        else:
            tree["m4"] = {"engine": "skip", "classes": []}
    else:
        m3_targets = set(resolve_stage_target_slots(cluster, "m3")) if tree["m3"]["engine"] == "vlm_api" else set()
        m4_on = tree["m4"]["engine"] == "vlm_api"
        # M4 依附在 M3 作用域上：若 M3 已选定目标槽位则同步给 M4；否则作用于全部非选区（或显式 slot_ids）
        if m4_on:
            if m3_targets:
                m4_targets = set(m3_targets)
            else:
                explicit = set(tree["m3"].get("slot_ids") or []) & {s["slot_id"] for s in slots}
                m4_targets = explicit if explicit else {s["slot_id"] for s in slots}
        else:
            m4_targets = set()

        for s in slots:
            sid = s["slot_id"]
            s["m3_engine"] = "vlm_api" if sid in m3_targets else "yolo"
            s["m4_engine"] = "vlm_api" if sid in m4_targets else "skip"
        if tree["m3"]["engine"] == "vlm_api":
            tree["m3"]["slot_ids"] = [s["slot_id"] for s in slots if s["slot_id"] in m3_targets]
        if tree["m2"]["engine"] == "vlm_api":
            tree["m2"]["slot_ids"] = resolve_stage_target_slots(cluster, "m2")


def compute_distill_config_hash(
    distill_config: dict[str, Any],
    *,
    cluster_id: str = "",
    page_id: str = "",
    vlm_model: str = "",
) -> str:
    """计算蒸馏配置确定性指纹，用于校验单图探测结果是否可在批量执行中零重复扣费复用。"""
    payload = {
        "cluster_id": str(cluster_id or ""),
        "page_id": str(page_id or ""),
        "vlm_model": str(vlm_model or ""),
        "config": normalize_cluster_distill_config(distill_config),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def cluster_has_api_tasks(cluster: dict) -> bool:
    dc = cluster.get("distill_config") or {}
    tree = dc.get("tree") or {}
    if any((tree.get(st) or {}).get("engine") == "vlm_api" for st in ("m1", "m2", "m3", "m4")):
        return True
    return any(s.get("m3_engine") == "vlm_api" or s.get("m4_engine") == "vlm_api" for s in (cluster.get("slots") or []))


def summarize_cluster_distill(cluster: dict) -> str:
    """生成版面列表卡片上简短直观的配置摘要（如「M3[大题框] · 参考图」或「全本地 YOLO」）。"""
    cls_short = {
        0: "姓名", 1: "选择区", 4: "非选区",
        2: "题号", 3: "选项",
        5: "大题框", 6: "大题号",
        7: "小题号", 9: "填空行",
    }
    dc = cluster.get("distill_config") or {}
    tree = dc.get("tree") or {}
    parts: list[str] = []
    for st, title in (("m1", "M1"), ("m2", "M2"), ("m3", "M3"), ("m4", "M4")):
        node = tree.get(st) or {}
        if node.get("engine") == "vlm_api":
            cls_names = [cls_short.get(int(c), str(c)) for c in (node.get("classes") or [])]
            parts.append(f"{title}[{'+'.join(cls_names)}]" if cls_names else title)
    if not parts:
        # 兜底兼容旧版仅改 slot
        m3_n = sum(1 for s in (cluster.get("slots") or []) if s.get("m3_engine") == "vlm_api")
        m4_n = sum(1 for s in (cluster.get("slots") or []) if s.get("m4_engine") == "vlm_api")
        if m3_n:
            parts.append(f"M3({m3_n}区)")
        if m4_n:
            parts.append("M4")
    if not parts:
        return "全本地 YOLO"
    mode_tag = "参考图" if dc.get("input_mode", "with_ref") == "with_ref" else "纯提示词"
    probe = cluster.get("probe") or {}
    probe_tag = " · 已探测" if probe.get("status") == "passed" else ""
    return f"{' + '.join(parts)} · {mode_tag}{probe_tag}"


# ---------------------------------------------------------------------------
# 批次版面自动分组与费用估算
# ---------------------------------------------------------------------------

def cluster_batch_pages(
    rec_dir: Path,
    *,
    prefilter_data: dict | None = None,
    distance_threshold: float = 0.145,
) -> dict:
    """对批次 recognized/results.json 执行两级版面自动分组、异常/空白页隔离与 1:1 配对体检。"""
    rec_dir = Path(rec_dir)
    results_path = rec_dir / "results.json"
    if not results_path.is_file():
        raise FileNotFoundError(f"缺少识别结果：{results_path}")
    results = json.loads(results_path.read_text(encoding="utf-8"))
    pages = results.get("pages") or []
    pages_by_id = {str(p.get("id") or ""): p for p in pages}

    pf_by_id: dict[str, dict] = {}
    if prefilter_data is None:
        pf_path = rec_dir / "prefilter.json"
        if pf_path.is_file():
            try:
                prefilter_data = json.loads(pf_path.read_text(encoding="utf-8"))
            except Exception:
                prefilter_data = None
    if isinstance(prefilter_data, dict):
        for ent in prefilter_data.get("pages") or []:
            if isinstance(ent, dict) and ent.get("page_id"):
                pf_by_id[str(ent["page_id"])] = ent

    entries: list[dict] = []
    outliers_error: list[dict] = []
    outliers_empty: list[dict] = []
    for p in pages:
        pid = str(p.get("id") or "")
        img_rel = p.get("image") or ""
        img_path = (rec_dir / img_rel) if img_rel else None
        cached = pf_by_id.get(pid)
        if cached and cached.get("width") == p.get("width") and cached.get("height") == p.get("height") and len(cached.get("m1_zones") or []) == sum(1 for b in (p.get("boxes") or []) if int(b.get("cls", -1)) in (0, 1, 4)):
            ent = cached
        else:
            ent = build_prefilter_entry(p, img_path=img_path, compute_fp=True)
        reason = ent.get("outlier_reason") or ""
        if reason == "outlier:error":
            outliers_error.append(ent)
        elif reason == "outlier:empty":
            outliers_empty.append(ent)
        else:
            entries.append(ent)

    topo_buckets: dict[tuple[int, int], list[dict]] = {}
    for ent in entries:
        mc = ent.get("m1_counts") or {}
        key = (int(mc.get("1", 0)), int(mc.get("4", 0)))
        topo_buckets.setdefault(key, []).append(ent)

    raw_groups: list[list[dict]] = []
    for key in sorted(topo_buckets.keys(), key=lambda k: -len(topo_buckets[k])):
        bucket = topo_buckets[key]
        sub_clusters: list[list[dict]] = []
        sub_reps: list[dict] = []
        for ent in bucket:
            best_idx = -1
            best_dist = float("inf")
            for idx, rep in enumerate(sub_reps):
                d = _page_distance(ent, rep)
                if d < best_dist:
                    best_dist = d
                    best_idx = idx
            if best_idx >= 0 and best_dist <= distance_threshold:
                sub_clusters[best_idx].append(ent)
            else:
                sub_clusters.append([ent])
                sub_reps.append(ent)
        raw_groups.extend(sub_clusters)

    raw_groups.sort(key=lambda g: -len(g))
    total_valid = len(entries)
    min_main_size = max(2, int(math.ceil(total_valid * 0.02))) if total_valid >= 10 else 1

    clusters: list[dict] = []
    outliers_layout: list[dict] = []
    for grp in raw_groups:
        if len(grp) < min_main_size and len(clusters) >= 1:
            outliers_layout.extend(grp)
            continue
        cid = f"c{len(clusters) + 1}"
        medoid = _select_medoid(grp)
        choice_slots = _build_choice_slots(grp, medoid, pages_by_id)
        slots = _build_cluster_slots(grp, medoid, pages_by_id)
        mc = medoid.get("m1_counts") or {}
        n_c1, n_c4 = int(mc.get("1", 0)), int(mc.get("4", 0))
        summary = f"选择区×{n_c1} · 非选区×{n_c4}" if (n_c1 or n_c4) else "常规版面"
        c_obj = {
            "cluster_id": cid,
            "label": f"版面 {len(clusters) + 1}",
            "summary": summary,
            "page_ids": [e["page_id"] for e in grp],
            "count": len(grp),
            "representative_page_id": medoid["page_id"],
            "m1_signature": {"choice": n_c1, "fill": n_c4},
            "choice_slots": choice_slots,
            "slots": slots,
            "health": {},
            "distill_config": default_cluster_distill_config(),
            "probe": None,
        }
        recompute_cluster_health(c_obj, pages_by_id)
        clusters.append(c_obj)

    outliers: list[dict] = []
    for kind, label, arr in (
        ("outlier:empty", "空白 / 无答题区", outliers_empty),
        ("outlier:error", "异常 / 读图失败", outliers_error),
        ("outlier:layout", "少量特殊版面", outliers_layout),
    ):
        if arr:
            outliers.append({
                "outlier_id": kind,
                "label": label,
                "count": len(arr),
                "page_ids": [e["page_id"] for e in arr],
                "representative_page_id": arr[0]["page_id"],
            })

    return {
        "total_pages": len(pages),
        "valid_pages": total_valid,
        "clusters": clusters,
        "outliers": outliers,
    }


def _estimate_cluster_calls_and_cost(
    c: dict,
    *,
    in_r: float,
    out_r: float,
    single_page_only: bool = False,
) -> dict[str, Any]:
    """计算单个版面在批量或单图探测下的 API 调用次数与费用（含参考图 Prefix Cache 估算）。"""
    n_pages = 1 if single_page_only else max(0, int(c.get("count") or len(c.get("page_ids") or [])))
    dc = c.get("distill_config") or {}
    tree = dc.get("tree") or {}
    with_ref = str(dc.get("input_mode") or "with_ref") == "with_ref"
    ref_images = dc.get("ref_images") or {}

    m1_calls = 0
    m2_calls = 0
    m3_calls = 0
    m4_calls = 0
    selected_units = 0

    def _ref_cost(stage: str, calls: int) -> float:
        if not with_ref or calls <= 0:
            return 0.0
        refs = ref_images.get(stage) or ["auto"]
        n_ref = max(1, min(3, len(refs)))
        first_toks = n_ref * DEFAULT_REF_TOKENS_PER_IMG
        cached_toks = max(0, calls - 1) * n_ref * DEFAULT_REF_TOKENS_PER_IMG * PREFIX_CACHE_RATE
        return (first_toks + cached_toks) * in_r / 1_000_000.0

    # M1
    if (tree.get("m1") or {}).get("engine") == "vlm_api":
        m1_calls = n_pages
        selected_units += 1

    # M2
    if (tree.get("m2") or {}).get("engine") == "vlm_api":
        m2_targets = resolve_stage_target_slots(c, "m2")
        m2_calls = n_pages * len(m2_targets)
        selected_units += len(m2_targets)

    # M3 & M4：兼容直接改 slots[*].m3_engine/m4_engine 与新版 tree
    slots = c.get("slots") or []
    tree_m3_on = (tree.get("m3") or {}).get("engine") == "vlm_api"
    tree_m4_on = (tree.get("m4") or {}).get("engine") == "vlm_api"
    m3_target_ids = set(resolve_stage_target_slots(c, "m3")) if tree_m3_on else set()
    for s in slots:
        if s.get("m3_engine") == "vlm_api":
            m3_target_ids.add(s["slot_id"])
    m4_target_ids: set[str] = set()
    if tree_m4_on:
        m4_target_ids = set(m3_target_ids) if m3_target_ids else {s["slot_id"] for s in slots}
    for s in slots:
        if s.get("m4_engine") == "vlm_api":
            m4_target_ids.add(s["slot_id"])

    for s in slots:
        sid = s["slot_id"]
        if sid in m3_target_ids:
            m3_calls += n_pages
            selected_units += 1
        if sid in m4_target_ids:
            avg_q = max(1.0, float(s.get("m3_yolo_count_avg") or (s.get("health") or {}).get("paired") or 2.0))
            m4_calls += int(round(n_pages * avg_q))
            if sid not in m3_target_ids:
                selected_units += 1

    cost = (
        m1_calls * (DEFAULT_M1_TOKENS[0] * in_r + DEFAULT_M1_TOKENS[1] * out_r) / 1_000_000.0
        + m2_calls * (DEFAULT_M2_TOKENS[0] * in_r + DEFAULT_M2_TOKENS[1] * out_r) / 1_000_000.0
        + m3_calls * (DEFAULT_M3_TOKENS[0] * in_r + DEFAULT_M3_TOKENS[1] * out_r) / 1_000_000.0
        + m4_calls * (DEFAULT_M4_TOKENS[0] * in_r + DEFAULT_M4_TOKENS[1] * out_r) / 1_000_000.0
        + _ref_cost("m1", m1_calls)
        + _ref_cost("m2", m2_calls)
        + _ref_cost("m3", m3_calls)
        + _ref_cost("m4", m4_calls)
    )
    return {
        "selected_slots": selected_units,
        "m1_api_calls": m1_calls,
        "m2_api_calls": m2_calls,
        "m3_api_calls": m3_calls,
        "m4_api_calls_est": m4_calls,
        "total_api_calls": m1_calls + m2_calls + m3_calls + m4_calls,
        "est_cost_cny": round(cost, 4),
    }


def estimate_routing_cost(plan: dict, root: Path = ROOT) -> dict:
    """估算当前路由计划下 M1/M2/M3/M4 API 标框调用次数、预估费用及各版面单图探测费用（CNY）。"""
    cfg = load_vlm_config(root)
    price = lookup_model_price(cfg.get("model") or "", provider=cfg.get("provider") or "", root=root)
    if not price:
        price = {"input_per_m": 0.8, "output_per_m": 2.7}
    in_r = float(price.get("input_per_m") or 0.8)
    out_r = float(price.get("output_per_m") or 2.7)

    tot_sel = tot_m1 = tot_m2 = tot_m3 = tot_m4 = 0
    tot_cost = 0.0
    by_cluster: dict[str, dict[str, Any]] = {}
    probe_by_cluster: dict[str, dict[str, Any]] = {}

    for c in plan.get("clusters") or []:
        cid = str(c.get("cluster_id") or "")
        batch_est = _estimate_cluster_calls_and_cost(c, in_r=in_r, out_r=out_r, single_page_only=False)
        probe_est = _estimate_cluster_calls_and_cost(c, in_r=in_r, out_r=out_r, single_page_only=True)
        tot_sel += batch_est["selected_slots"]
        tot_m1 += batch_est["m1_api_calls"]
        tot_m2 += batch_est["m2_api_calls"]
        tot_m3 += batch_est["m3_api_calls"]
        tot_m4 += batch_est["m4_api_calls_est"]
        tot_cost += batch_est["est_cost_cny"]
        if cid:
            by_cluster[cid] = batch_est
            probe_by_cluster[cid] = probe_est

    return {
        "selected_slots": tot_sel,
        "m1_api_calls": tot_m1,
        "m2_api_calls": tot_m2,
        "m3_api_calls": tot_m3,
        "m4_api_calls_est": tot_m4,
        "total_api_calls": tot_m1 + tot_m2 + tot_m3 + tot_m4,
        "est_cost_cny": round(tot_cost, 4),
        "by_cluster": by_cluster,
        "probe_by_cluster": probe_by_cluster,
        "model": cfg.get("model") or "",
    }


def ensure_plan_v2(plan: dict, rec_dir: Path, *, root: Path = ROOT) -> dict:
    """将磁盘旧版 v1 `routing_plan.json` 平滑升级为 Schema v2（补齐健康体检、选择区槽位、决策树与去术语文案）。"""
    if not isinstance(plan, dict):
        return plan
    rec_dir = Path(rec_dir)
    distill_defaults = get_distill_config(root=root)
    pages_by_id: dict[str, dict] = {}
    res_path = rec_dir / "results.json"
    if res_path.is_file():
        try:
            res_doc = json.loads(res_path.read_text(encoding="utf-8"))
            pages_by_id = {str(p.get("id") or ""): p for p in (res_doc.get("pages") or [])}
        except Exception:
            pages_by_id = {}

    for idx, c in enumerate(plan.get("clusters") or [], 1):
        # 去术语化：「版面簇 N」 -> 「版面 N」
        lbl = str(c.get("label") or "")
        if not lbl or lbl.startswith("版面簇"):
            c["label"] = f"版面 {idx}"
        # 补齐 choice_slots
        if "choice_slots" not in c or not isinstance(c.get("choice_slots"), list):
            rep_pg = pages_by_id.get(str(c.get("representative_page_id") or ""))
            if rep_pg:
                med_ent = build_prefilter_entry(rep_pg, compute_fp=False)
                ents = [{"page_id": pid} for pid in (c.get("page_ids") or [])]
                c["choice_slots"] = _build_choice_slots(ents, med_ent, pages_by_id)
            else:
                c["choice_slots"] = []
        for s_idx, s in enumerate(c.get("choice_slots") or [], 1):
            s["display_name"] = f"选择区 {s_idx}"
            s["label"] = f"选择区 {s_idx}"
        for s_idx, s in enumerate(c.get("slots") or [], 1):
            s["display_name"] = f"非选区 {s_idx}"
            s["label"] = f"非选区 {s_idx}"

        # 补齐并同步 distill_config
        had_dc = isinstance(c.get("distill_config"), dict)
        c["distill_config"] = normalize_cluster_distill_config(c.get("distill_config"), distill_defaults=distill_defaults)
        if not had_dc:
            sync_cluster_tree_and_slots(c, source="slots")
        if "probe" not in c:
            c["probe"] = None

        # 补齐或升级 1:1 配对体检与批次级一致性统计
        cur_h = c.get("health") if isinstance(c.get("health"), dict) else {}
        if pages_by_id and (not cur_h or "m3" not in cur_h or "short_stat" not in (cur_h.get("m3") or {})):
            recompute_cluster_health(c, pages_by_id)
        c["distill_summary"] = summarize_cluster_distill(c)

    plan["schema_version"] = ROUTING_SCHEMA_VERSION
    plan["estimate"] = estimate_routing_cost(plan, root=root)
    return plan


def build_initial_routing_plan(
    batch_id: str,
    rec_dir: Path,
    *,
    root: Path = ROOT,
    preserve_existing: bool = False,
) -> dict:
    """运行版面分组 + 1:1 配对体检并生成/保存 Schema v2 `recognized/routing_plan.json`（默认 100% 本地 YOLO）。"""
    rec_dir = Path(rec_dir)
    plan_path = rec_dir / "routing_plan.json"
    old_plan = None
    if preserve_existing and plan_path.is_file():
        try:
            old_plan = json.loads(plan_path.read_text(encoding="utf-8"))
        except Exception:
            old_plan = None

    distill_defaults = get_distill_config(root=root)
    clustered = cluster_batch_pages(rec_dir)
    clusters = clustered["clusters"]

    old_clusters_by_id = {
        str(c.get("cluster_id") or ""): c
        for c in ((old_plan or {}).get("clusters") or [])
        if isinstance(c, dict)
    }
    old_slot_map = {
        (c.get("cluster_id"), s.get("slot_id")): s
        for c in ((old_plan or {}).get("clusters") or [])
        for s in (c.get("slots") or [])
    }

    for c in clusters:
        c["distill_config"] = default_cluster_distill_config(distill_defaults)
        prev_c = old_clusters_by_id.get(c["cluster_id"])
        if isinstance(old_plan, dict):
            if isinstance(prev_c, dict) and isinstance(prev_c.get("distill_config"), dict):
                c["distill_config"] = normalize_cluster_distill_config(prev_c["distill_config"], distill_defaults=distill_defaults)
                c["probe"] = copy.deepcopy(prev_c.get("probe"))
                sync_cluster_tree_and_slots(c, source="tree")
            else:
                for s in c.get("slots") or []:
                    prev = old_slot_map.get((c["cluster_id"], s["slot_id"]))
                    if prev:
                        s["m3_engine"] = prev.get("m3_engine") or "yolo"
                        s["m4_engine"] = prev.get("m4_engine") or "skip"
                        s["ai_reason"] = prev.get("ai_reason") or ""
                        s["ai_confidence"] = prev.get("ai_confidence")
                sync_cluster_tree_and_slots(c, source="slots")
        c["distill_summary"] = summarize_cluster_distill(c)

    first_cid = clusters[0]["cluster_id"] if clusters else (
        clustered["outliers"][0]["outlier_id"] if clustered["outliers"] else ""
    )
    first_pid = clusters[0]["representative_page_id"] if clusters else (
        clustered["outliers"][0]["representative_page_id"] if clustered["outliers"] else ""
    )

    res_doc = {}
    res_path = rec_dir / "results.json"
    if res_path.is_file():
        try:
            res_doc = json.loads(res_path.read_text(encoding="utf-8"))
        except Exception:
            res_doc = {}
    filtered_boxes_cnt = sum(len(p.get("_filtered_unmatched_boxes") or []) for p in (res_doc.get("pages") or []))
    prev_filter_on = bool(
        (old_plan or {}).get("switches", {}).get(
            "filter_unmatched_m3",
            bool((res_doc.get("settings") or {}).get("filter_unmatched_m3", False) or filtered_boxes_cnt > 0),
        )
    )
    plan = {
        "schema_version": ROUTING_SCHEMA_VERSION,
        "batch_id": batch_id,
        "status": "ready",
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "switches": {
            "api_prelabel_enabled": bool((old_plan or {}).get("switches", {}).get("api_prelabel_enabled", False)),
            "ocr_handwriting_enabled": bool((old_plan or {}).get("switches", {}).get("ocr_handwriting_enabled", False)),
            "filter_unmatched_m3": prev_filter_on,
        },
        "filter_stats": {
            "filtered_boxes": filtered_boxes_cnt,
        },
        "total_pages": clustered["total_pages"],
        "valid_pages": clustered["valid_pages"],
        "active_view": {
            "cluster_id": (old_plan or {}).get("active_view", {}).get("cluster_id") or first_cid,
            "page_id": (old_plan or {}).get("active_view", {}).get("page_id") or first_pid,
            "level": (old_plan or {}).get("active_view", {}).get("level") or "m3",
            "highlight_slot": "",
            "actor": "system",
            "message": "",
        },
        "clusters": clusters,
        "outliers": clustered["outliers"],
        "last_execution": (old_plan or {}).get("last_execution") or None,
    }
    plan["estimate"] = estimate_routing_cost(plan, root=root)
    save_json(plan_path, plan)
    return plan
