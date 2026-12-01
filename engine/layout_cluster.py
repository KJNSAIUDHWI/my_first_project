# -*- coding: utf-8 -*-
"""试卷批次前置过滤、自动版面聚类（两级特征）、Medoid 代表选页与跨页匈牙利槽位映射。

职责：
1. 识别并隔离异常页（`outlier:error`）与空白/无答题区背面（`outlier:empty`）。
2. 基于离散版面拓扑（M1 区域数量）+ 归一化几何分布 + 16×16 视觉结构缩略图余弦相似度，
   自动将同批试卷聚成若干版面簇（无需用户手动输入 K），为每个簇选出 Medoid 代表页。
3. 将代表页上选中的 M1 非选答题区槽位（`z1`, `z2`, ...）通过匈牙利最优指派精确映射到簇内所有页，
   确保即使多栏坐标抖动或 YOLO 输出顺序颠倒，也绝不把 `a` 区和 `b` 区张冠李戴。
4. 构建并持久化 `recognized/routing_plan.json`（默认全部走免费本地 YOLO，0 API 调用）。
"""
from __future__ import annotations

import json
import math
import sys
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageFilter

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from engine.api_pricing import lookup_model_price  # noqa: E402
from engine.paths import ROOT  # noqa: E402
from engine.vlm_client import load_vlm_config, save_json  # noqa: E402

try:
    from scipy.optimize import linear_sum_assignment as _scipy_lsa
except Exception:  # pragma: no cover
    _scipy_lsa = None

DEFAULT_M3_TOKENS = (1100, 140)  # (prompt_tokens, completion_tokens) per M3 zone call
DEFAULT_M4_TOKENS = (750, 110)   # per M4 question call
FP_SIZE = 16


def compute_structure_fingerprint(im: Image.Image) -> list[float]:
    """计算 16x16 归一视觉结构指纹（灰度对比 + 边缘轮廓混合，抗手写墨迹干扰）。"""
    gray = im.convert("L")
    small = gray.resize((FP_SIZE, FP_SIZE), Image.Resampling.BILINEAR)
    edges = gray.filter(ImageFilter.FIND_EDGES).resize((FP_SIZE, FP_SIZE), Image.Resampling.BILINEAR)
    g_vals = [float(v) / 255.0 for v in small.tobytes()]
    e_vals = [float(v) / 255.0 for v in edges.tobytes()]
    # 混合 0.65 灰度结构 + 0.35 边缘结构，零均值单位化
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


def _is_two_column_zones(norm_boxes: list[list[float]], aspect: float = 0.0) -> bool:
    """判断页面非选答题区是否呈左右双栏排布（如横版 A3/8K 双栏试卷，阅读顺序应先左栏后右栏）。"""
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
    # 左右双栏版面按阅读顺序：先左栏从上到下，再右栏从上到下；常规单栏按 y 从上到下、同行从左到右
    if two_column:
        cx = (nbox[0] + nbox[2]) * 0.5
        col = 0 if cx < 0.50 else 1
        return (col, round(nbox[1] / 0.04) * 0.04, nbox[0])
    return (0, round(nbox[1] / 0.06) * 0.06, nbox[0])


def build_prefilter_entry(page: dict, img_path: Path | None = None, compute_fp: bool = True) -> dict:
    """从单页识别结果提取前置过滤与版面聚类所需紧凑特征。"""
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
    # 几何位置主导（0.65），视觉纹理辅助（0.25），宽高比兜底（0.10）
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
    # 纯 Python 回溯最优指派（每页 M1 非选区通常 <= 6 个，微秒完成）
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
        # 若行数多于列数，允许跳过当前行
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
    page_m1_fill_boxes: list[dict],
    page_w: float,
    page_h: float,
    cluster_slots: list[dict],
) -> dict[str, dict]:
    """用匈牙利算法把一页的 M1 非选答题区框 (cls=4) 精确对齐到簇槽位 `slot_id`。"""
    if not page_m1_fill_boxes or not cluster_slots or page_w <= 0 or page_h <= 0:
        return {}
    page_norms = [_norm_box(b["box"], page_w, page_h) for b in page_m1_fill_boxes]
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
            matched[cluster_slots[s_idx]["slot_id"]] = page_m1_fill_boxes[p_idx]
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


def _build_cluster_slots(entries: list[dict], medoid: dict, pages_by_id: dict[str, dict]) -> list[dict]:
    """基于 Medoid 代表页建立簇内有序 `cls=4` 槽位，并统计每个槽位的本地 M3 YOLO 平均框数。"""
    med_fills = [z for z in medoid.get("m1_zones") or [] if z["cls"] == 4]
    two_col = _is_two_column_zones([z["norm_box"] for z in med_fills], float(medoid.get("aspect") or 0.0))
    med_fills.sort(key=lambda z: _zone_sort_key(z["norm_box"], two_column=two_col))
    slots: list[dict] = []
    for idx, z in enumerate(med_fills, 1):
        slots.append({
            "slot_id": f"z{idx}",
            "cls": 4,
            "label": f"非选答题区 {idx}",
            "norm_box": list(z["norm_box"]),
            "medoid_box": list(z["box"]),
            "m3_engine": "yolo",
            "m4_engine": "skip",
            "m3_yolo_count_avg": 0.0,
            "matched_pages": 0,
            "ai_reason": "",
            "ai_confidence": None,
        })
    if not slots:
        return slots

    # 统计整个簇内每个槽位匹配到的页数与本地 M3 YOLO 框均值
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


def cluster_batch_pages(
    rec_dir: Path,
    *,
    prefilter_data: dict | None = None,
    distance_threshold: float = 0.145,
) -> dict:
    """对批次 recognized/results.json 执行两级版面自动聚类与异常/空白页隔离。"""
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

    # 一级分桶：按离散答题区拓扑 (n_cls1_choice, n_cls4_fill) 分组
    topo_buckets: dict[tuple[int, int], list[dict]] = {}
    for ent in entries:
        mc = ent.get("m1_counts") or {}
        key = (int(mc.get("1", 0)), int(mc.get("4", 0)))
        topo_buckets.setdefault(key, []).append(ent)

    # 二级细分：在每个拓扑桶内做自适应阈值聚合（贪心最近中心 + 复评合并）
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
        slots = _build_cluster_slots(grp, medoid, pages_by_id)
        mc = medoid.get("m1_counts") or {}
        n_c1, n_c4 = int(mc.get("1", 0)), int(mc.get("4", 0))
        summary = f"选择区×{n_c1} · 非选区×{n_c4}" if (n_c1 or n_c4) else "版面簇"
        clusters.append({
            "cluster_id": cid,
            "label": f"版面簇 {len(clusters) + 1}",
            "summary": summary,
            "page_ids": [e["page_id"] for e in grp],
            "count": len(grp),
            "representative_page_id": medoid["page_id"],
            "m1_signature": {"choice": n_c1, "fill": n_c4},
            "slots": slots,
        })

    outliers: list[dict] = []
    for kind, label, arr in (
        ("outlier:empty", "空白 / 无答题区", outliers_empty),
        ("outlier:error", "异常 / 读图失败", outliers_error),
        ("outlier:layout", "孤立版面", outliers_layout),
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


def estimate_routing_cost(plan: dict, root: Path = ROOT) -> dict:
    """估算当前路由计划下 Switch 1（M3/M4 API 标框）调用次数与预估费用（CNY）。"""
    m3_calls = 0
    m4_calls_est = 0
    selected_slots = 0
    for c in plan.get("clusters") or []:
        n_pages = int(c.get("count") or len(c.get("page_ids") or []))
        for s in c.get("slots") or []:
            m3_eng = str(s.get("m3_engine") or "yolo")
            m4_eng = str(s.get("m4_engine") or "skip")
            if m3_eng == "vlm_api":
                m3_calls += n_pages
                selected_slots += 1
            if m4_eng == "vlm_api":
                avg_q = max(1.0, float(s.get("m3_yolo_count_avg") or 2.0))
                m4_calls_est += int(round(n_pages * avg_q))
                if m3_eng != "vlm_api":
                    selected_slots += 1

    cfg = load_vlm_config(root)
    price = lookup_model_price(cfg.get("model") or "", provider=cfg.get("provider") or "", root=root)
    if not price:
        price = {"input_per_m": 0.8, "output_per_m": 2.7}
    in_r = float(price.get("input_per_m") or 0.8)
    out_r = float(price.get("output_per_m") or 2.7)
    m3_cost = m3_calls * (DEFAULT_M3_TOKENS[0] * in_r + DEFAULT_M3_TOKENS[1] * out_r) / 1_000_000.0
    m4_cost = m4_calls_est * (DEFAULT_M4_TOKENS[0] * in_r + DEFAULT_M4_TOKENS[1] * out_r) / 1_000_000.0
    return {
        "selected_slots": selected_slots,
        "m3_api_calls": m3_calls,
        "m4_api_calls_est": m4_calls_est,
        "est_cost_cny": round(m3_cost + m4_cost, 4),
        "model": cfg.get("model") or "",
    }


def build_initial_routing_plan(
    batch_id: str,
    rec_dir: Path,
    *,
    root: Path = ROOT,
    preserve_existing: bool = False,
) -> dict:
    """运行聚类并生成/保存 recognized/routing_plan.json（默认 100% 本地 YOLO，0 API 调用）。"""
    rec_dir = Path(rec_dir)
    plan_path = rec_dir / "routing_plan.json"
    old_plan = None
    if preserve_existing and plan_path.is_file():
        try:
            old_plan = json.loads(plan_path.read_text(encoding="utf-8"))
        except Exception:
            old_plan = None

    clustered = cluster_batch_pages(rec_dir)
    clusters = clustered["clusters"]

    # 若要求保留已有路由选择，按 cluster_id + slot_id 迁移 m3_engine / m4_engine / ai_reason
    if isinstance(old_plan, dict):
        old_map = {
            (c.get("cluster_id"), s.get("slot_id")): s
            for c in (old_plan.get("clusters") or [])
            for s in (c.get("slots") or [])
        }
        for c in clusters:
            for s in c.get("slots") or []:
                prev = old_map.get((c["cluster_id"], s["slot_id"]))
                if prev:
                    s["m3_engine"] = prev.get("m3_engine") or "yolo"
                    s["m4_engine"] = prev.get("m4_engine") or "skip"
                    s["ai_reason"] = prev.get("ai_reason") or ""
                    s["ai_confidence"] = prev.get("ai_confidence")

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
