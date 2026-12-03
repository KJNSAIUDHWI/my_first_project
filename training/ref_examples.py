# -*- coding: utf-8 -*-
"""API 蒸馏 Few-Shot 参考图管理模块（自动推荐本地金标准 + 用户自定义/批次样图上传）。

设计约束：
1. 读取与自动推荐严格只读（绝不自动创建目录或修改 `data/`），保证改卷模式零副作用。
2. 仅在用户显式上传或保存自定义参考图时，才在 `<training_db>/_distill_refs/<stage>/` 落盘图片与框 JSON。
3. 喂给 VLM 的参考图统一按长边 <= 960px 确定性编码，确保同版面批量执行时字节前缀完全一致，命中 Prefix Cache 缓存价。
4. `config.json -> distill.ref_library` 仅保存轻量样本 ID / 相对路径，绝不写入图片 base64。
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from engine.app_config import get_distill_config, save_distill_config  # noqa: E402
from engine.paths import ROOT, resolve_training_db_dir  # noqa: E402
from training import box_log  # noqa: E402

VALID_STAGES = ("m1", "m2", "m3", "m4")
STAGE_CLASSES: dict[str, tuple[int, ...]] = {
    "m1": (0, 1, 4),
    "m2": (2, 3),
    "m3": (5, 6),
    "m4": (7, 9),
}
CUSTOM_REFS_SUBDIR = "_distill_refs"
REF_MAX_SIDE = 960

# 缩略图框色表（按任务类别区分，互不撞色）
_BOX_COLORS: dict[int, tuple[int, int, int]] = {
    0: (245, 158, 11),  # 姓名学号
    1: (16, 185, 129),  # 选择区
    4: (37, 99, 235),   # 非选区
    2: (239, 68, 68),   # M2 题号
    3: (16, 185, 129),  # M2 选项
    5: (37, 99, 235),   # M3 大题框
    6: (239, 68, 68),   # M3 大题号
    7: (234, 88, 12),   # M4 小题号
    9: (124, 58, 237),  # M4 填空行
}


def _yolo_to_1000(yb: list[float]) -> list[int]:
    cx, cy, bw, bh = float(yb[1]), float(yb[2]), float(yb[3]), float(yb[4])
    x1 = max(0, min(1000, int(round((cx - bw / 2.0) * 1000.0))))
    y1 = max(0, min(1000, int(round((cy - bh / 2.0) * 1000.0))))
    x2 = max(0, min(1000, int(round((cx + bw / 2.0) * 1000.0))))
    y2 = max(0, min(1000, int(round((cy + bh / 2.0) * 1000.0))))
    return [x1, y1, x2, y2]


def format_boxes_as_vlm_json(
    stage: str,
    yolo_boxes: list[list[float]],
    *,
    target_classes: tuple[int, ...] | list[int] | None = None,
) -> str:
    """将标准 YOLO 归一框 [cls, cx, cy, bw, bh] 组装为对应模块与勾选子类的标准 VLM 示范 JSON。"""
    allowed = set(int(c) for c in (target_classes if target_classes else STAGE_CLASSES[stage]))
    filtered = [b for b in (yolo_boxes or []) if len(b) == 5 and int(b[0]) in allowed]
    filtered.sort(key=lambda b: (round(float(b[2]) / 0.04) * 0.04, float(b[1])))

    if stage == "m1":
        out: dict[str, Any] = {}
        if 0 in allowed:
            out["identity"] = [_yolo_to_1000(b) for b in filtered if int(b[0]) == 0]
        if 1 in allowed:
            out["choice_zone"] = [_yolo_to_1000(b) for b in filtered if int(b[0]) == 1]
        if 4 in allowed:
            out["fill_zone"] = [_yolo_to_1000(b) for b in filtered if int(b[0]) == 4]
        return json.dumps(out, ensure_ascii=False, separators=(",", ":"))

    if stage == "m2":
        out = {}
        if 2 in allowed:
            out["q_num"] = [_yolo_to_1000(b) for b in filtered if int(b[0]) == 2]
        if 3 in allowed:
            out["option"] = [_yolo_to_1000(b) for b in filtered if int(b[0]) == 3]
        return json.dumps(out, ensure_ascii=False, separators=(",", ":"))

    if stage == "m3":
        bigs = [_yolo_to_1000(b) for b in filtered if int(b[0]) == 5]
        nums = [_yolo_to_1000(b) for b in filtered if int(b[0]) == 6]
        if 5 not in allowed and 6 in allowed:
            return json.dumps({"num_boxes": nums}, ensure_ascii=False, separators=(",", ":"))
        blocks: list[dict[str, Any]] = []
        used_nums: set[int] = set()
        for idx, bb in enumerate(bigs, 1):
            item: dict[str, Any] = {"q": str(idx), "box": bb}
            if 6 in allowed:
                # 找中心落在此大题框内且距左上角最近的 num_box
                best_j = -1
                best_d = 1e9
                for j, nb in enumerate(nums):
                    if j in used_nums:
                        continue
                    ncx = (nb[0] + nb[2]) * 0.5
                    ncy = (nb[1] + nb[3]) * 0.5
                    if bb[0] - 25 <= ncx <= bb[2] + 25 and bb[1] - 25 <= ncy <= bb[3] + 25:
                        d = abs(ncx - bb[0]) + abs(ncy - bb[1])
                        if d < best_d:
                            best_d = d
                            best_j = j
                if best_j >= 0:
                    used_nums.add(best_j)
                    item["num_box"] = nums[best_j]
            blocks.append(item)
        return json.dumps({"blocks": blocks}, ensure_ascii=False, separators=(",", ":"))

    if stage == "m4":
        out = {}
        if 7 in allowed:
            out["sub_no"] = [_yolo_to_1000(b) for b in filtered if int(b[0]) == 7]
        if 9 in allowed:
            out["blank"] = [_yolo_to_1000(b) for b in filtered if int(b[0]) == 9]
        return json.dumps(out, ensure_ascii=False, separators=(",", ":"))

    raise ValueError(f"不支持的参考图模块：{stage}")


def _read_reviewed_stems_fast(task_dir: Path, max_scan: int = 120) -> list[str]:
    """优先从 progress.csv 快速读取已审核且非特殊样本的 stem 列表，回退扫描 images/*.jpg。"""
    prog = task_dir / "progress.csv"
    img_dir = task_dir / "images"
    if not img_dir.is_dir():
        return []
    stems: list[str] = []
    if prog.is_file():
        try:
            with prog.open("r", encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    stem = str(row.get("图名") or row.get("stem") or "").strip()
                    if not stem:
                        continue
                    rev = str(row.get("已审核") or row.get("reviewed") or "").strip().lower()
                    spec = str(row.get("特殊") or row.get("special") or "").strip().lower()
                    if rev in ("1", "true", "是", "yes") and spec not in ("1", "true", "是", "yes"):
                        if (img_dir / f"{stem}.jpg").is_file():
                            stems.append(stem)
                            if len(stems) >= max_scan:
                                break
        except Exception:
            stems = []
    if not stems:
        for p in sorted(img_dir.glob("*.jpg"))[:max_scan]:
            stems.append(p.stem)
    return stems


def _score_candidate(stage: str, boxes: list[list[float]]) -> float:
    """为自动推荐参考图打分：优先覆盖全部类别、框数适中清晰的金标准样本。"""
    if not boxes:
        return -1.0
    counts: dict[int, int] = {}
    for b in boxes:
        cid = int(b[0])
        counts[cid] = counts.get(cid, 0) + 1
    if stage == "m1":
        cov = sum(1 for c in (0, 1, 4) if counts.get(c, 0) > 0)
        return cov * 10.0 - abs(len(boxes) - 4) * 0.5
    if stage == "m2":
        n2, n3 = counts.get(2, 0), counts.get(3, 0)
        if n2 == 0 or n3 == 0:
            return 1.0
        bal = 10.0 - abs(n2 - n3) * 3.0
        return bal + min(n2, 12) * 0.6
    if stage == "m3":
        n5, n6 = counts.get(5, 0), counts.get(6, 0)
        if n5 == 0:
            return -1.0
        cov = 10.0 if (n5 > 0 and n6 > 0) else 3.0
        bal = max(0.0, 6.0 - abs(n5 - n6) * 2.0)
        ideal = max(0.0, 5.0 - abs(n5 - 4))
        return cov + bal + ideal
    if stage == "m4":
        n7, n9 = counts.get(7, 0), counts.get(9, 0)
        cov = 10.0 if (n7 > 0 and n9 > 0) else 4.0
        ideal = max(0.0, 6.0 - abs((n7 + n9) - 6) * 0.6)
        return cov + ideal
    return float(len(boxes))


def _load_custom_refs(stage: str, eff_data: Path) -> list[dict[str, Any]]:
    cdir = eff_data / CUSTOM_REFS_SUBDIR / stage
    if not cdir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for meta_p in sorted(cdir.glob("*.json"), reverse=True):
        try:
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
        except Exception:
            continue
        stem = meta_p.stem
        img_p = cdir / f"{stem}.jpg"
        if not img_p.is_file():
            continue
        boxes = meta.get("boxes") if isinstance(meta.get("boxes"), list) else []
        cls_cnt: dict[str, int] = {}
        for b in boxes:
            if isinstance(b, list) and len(b) == 5:
                k = str(int(b[0]))
                cls_cnt[k] = cls_cnt.get(k, 0) + 1
        rid = f"custom:{stem}"
        out.append({
            "id": rid,
            "stage": stage,
            "source": "custom",
            "stem": stem,
            "label": str(meta.get("label") or f"自定义样图 {stem}"),
            "img_path": img_p,
            "rel_path": f"{CUSTOM_REFS_SUBDIR}/{stage}/{stem}.jpg",
            "boxes": boxes,
            "box_count": len(boxes),
            "class_counts": cls_cnt,
            "created_at": str(meta.get("created_at") or ""),
        })
    return out


def list_ref_candidates(
    stage: str,
    *,
    root: Path = ROOT,
    data_root: Path | None = None,
    limit: int = 8,
    include_internal: bool = False,
) -> list[dict[str, Any]]:
    """列出某模块（m1/m2/m3/m4）可用的参考图候选（自定义样图优先 + 本地已审金标准自动精选，严格只读）。"""
    if stage not in VALID_STAGES:
        raise ValueError(f"未知参考图模块：{stage}")
    eff_data = resolve_training_db_dir(override=data_root, root_dir=root)
    custom_items = _load_custom_refs(stage, eff_data)

    task_dir = eff_data / stage
    golden_scored: list[tuple[float, dict[str, Any]]] = []
    if (task_dir / "images").is_dir():
        for stem in _read_reviewed_stems_fast(task_dir, max_scan=90):
            st = box_log.load_state_at(eff_data, stage, stem)
            if not st.get("reviewed") or st.get("special"):
                continue
            boxes = [b for b in (st.get("boxes") or []) if len(b) == 5 and int(b[0]) in STAGE_CLASSES[stage]]
            if not boxes:
                continue
            img_p = task_dir / "images" / f"{stem}.jpg"
            if not img_p.is_file():
                continue
            cls_cnt: dict[str, int] = {}
            for b in boxes:
                k = str(int(b[0]))
                cls_cnt[k] = cls_cnt.get(k, 0) + 1
            score = _score_candidate(stage, boxes)
            rid = f"golden:{stem}"
            golden_scored.append((score, {
                "id": rid,
                "stage": stage,
                "source": "golden",
                "stem": stem,
                "label": f"金标准 · {stem[:26]}",
                "img_path": img_p,
                "rel_path": f"{stage}/images/{stem}.jpg",
                "boxes": boxes,
                "box_count": len(boxes),
                "class_counts": cls_cnt,
                "score": round(score, 2),
            }))

    golden_scored.sort(key=lambda pair: (-pair[0], pair[1]["stem"]))
    merged = custom_items + [item for _, item in golden_scored[:max(1, int(limit))]]
    result: list[dict[str, Any]] = []
    for item in merged[:max(1, int(limit) + len(custom_items))]:
        pub = {
            "id": item["id"],
            "stage": item["stage"],
            "source": item["source"],
            "stem": item["stem"],
            "label": item["label"],
            "rel_path": item["rel_path"],
            "box_count": item["box_count"],
            "class_counts": item["class_counts"],
            "thumb_url": f"/api/routing/ref-thumb?stage={stage}&id={item['id']}",
        }
        if include_internal:
            pub["_img_path"] = item["img_path"]
            pub["_boxes"] = item["boxes"]
        result.append(pub)
    return result


def _find_ref_by_id(
    stage: str,
    ref_id: str,
    *,
    root: Path = ROOT,
    data_root: Path | None = None,
) -> dict[str, Any] | None:
    eff_data = resolve_training_db_dir(override=data_root, root_dir=root)
    rid = str(ref_id or "").strip()
    if not rid or rid == "auto":
        cands = list_ref_candidates(stage, root=root, data_root=eff_data, limit=4, include_internal=True)
        return cands[0] if cands else None

    if rid.startswith("custom:"):
        stem = rid[len("custom:"):].strip()
        for item in _load_custom_refs(stage, eff_data):
            if item["stem"] == stem:
                return {**item, "_img_path": item["img_path"], "_boxes": item["boxes"]}
        return None

    if rid.startswith("golden:"):
        stem = rid[len("golden:"):].strip()
        img_p = eff_data / stage / "images" / f"{stem}.jpg"
        if not img_p.is_file():
            return None
        st = box_log.load_state_at(eff_data, stage, stem)
        boxes = [b for b in (st.get("boxes") or []) if len(b) == 5 and int(b[0]) in STAGE_CLASSES[stage]]
        return {
            "id": rid,
            "stage": stage,
            "source": "golden",
            "stem": stem,
            "label": f"金标准 · {stem[:26]}",
            "rel_path": f"{stage}/images/{stem}.jpg",
            "box_count": len(boxes),
            "_img_path": img_p,
            "_boxes": boxes,
        }

    # 兼容直接按 rel_path 查找
    for item in list_ref_candidates(stage, root=root, data_root=eff_data, limit=16, include_internal=True):
        if item["id"] == rid or item["rel_path"] == rid or item["stem"] == rid:
            return item
    return None


def resolve_few_shot_examples(
    stage: str,
    ref_ids: list[str] | None = None,
    *,
    target_classes: tuple[int, ...] | list[int] | None = None,
    use_grid: bool = False,
    max_refs: int = 1,
    root: Path = ROOT,
    data_root: Path | None = None,
) -> list[dict[str, Any]]:
    """将参考图 ID 列表解析为喂给 VLM 的确定性 Few-Shot 示例列表（等比缩放 <= 960px，兼容 Prefix Cache）。"""
    from training.vlm_box_infer import _raw_jpeg_bytes, _render_grid_bytes

    if stage not in VALID_STAGES:
        return []
    req_ids = [str(x).strip() for x in (ref_ids or ["auto"]) if str(x or "").strip()]
    if not req_ids:
        req_ids = ["auto"]

    resolved_items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    cap = max(1, min(3, int(max_refs or 1)))

    for rid in req_ids:
        if len(resolved_items) >= cap:
            break
        if rid == "auto":
            cands = list_ref_candidates(stage, root=root, data_root=data_root, limit=cap + 2, include_internal=True)
            for c in cands:
                if c["id"] not in seen_ids and c.get("_boxes"):
                    seen_ids.add(c["id"])
                    resolved_items.append(c)
                    if len(resolved_items) >= cap:
                        break
        else:
            hit = _find_ref_by_id(stage, rid, root=root, data_root=data_root)
            if hit and hit["id"] not in seen_ids:
                seen_ids.add(hit["id"])
                resolved_items.append(hit)

    examples: list[dict[str, Any]] = []
    for item in resolved_items:
        img_p = Path(item["_img_path"])
        if not img_p.is_file():
            continue
        boxes = item.get("_boxes") or []
        try:
            with Image.open(img_p) as raw_im:
                im = raw_im.convert("RGB")
                if max(im.size) > REF_MAX_SIDE:
                    im.thumbnail((REF_MAX_SIDE, REF_MAX_SIDE), Image.Resampling.BILINEAR)
                img_bytes = _render_grid_bytes(im) if use_grid else _raw_jpeg_bytes(im)
        except Exception:
            continue
        assistant_json = format_boxes_as_vlm_json(stage, boxes, target_classes=target_classes)
        examples.append({
            "id": item["id"],
            "label": item.get("label") or item["id"],
            "image_bytes": img_bytes,
            "assistant_json": assistant_json,
            "box_count": len(boxes),
        })
    return examples


def render_ref_thumbnail(
    stage: str,
    ref_id: str,
    *,
    max_w: int = 380,
    root: Path = ROOT,
    data_root: Path | None = None,
) -> bytes | None:
    """渲染带框缩略图 JPEG 字节，供前端参考图选择器直观预览。"""
    hit = _find_ref_by_id(stage, ref_id, root=root, data_root=data_root)
    if not hit:
        return None
    img_p = Path(hit["_img_path"])
    if not img_p.is_file():
        return None
    with Image.open(img_p) as raw_im:
        im = raw_im.convert("RGB")
        if im.width > max_w:
            im.thumbnail((max_w, int(max_w * 2.2)), Image.Resampling.BILINEAR)
        w, h = im.size
        draw = ImageDraw.Draw(im)
        for b in hit.get("_boxes") or []:
            if len(b) != 5:
                continue
            cid = int(b[0])
            cx, cy, bw, bh = float(b[1]), float(b[2]), float(b[3]), float(b[4])
            x1, y1 = (cx - bw / 2.0) * w, (cy - bh / 2.0) * h
            x2, y2 = (cx + bw / 2.0) * w, (cy + bh / 2.0) * h
            col = _BOX_COLORS.get(cid, (124, 58, 237))
            draw.rectangle([x1, y1, x2, y2], outline=col, width=2)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=85)
        return buf.getvalue()


def save_custom_ref_image(
    stage: str,
    image_bytes: bytes,
    *,
    label: str = "",
    boxes: list[list[float]] | None = None,
    root: Path = ROOT,
    data_root: Path | None = None,
    register_in_config: bool = True,
) -> dict[str, Any]:
    """保存用户上传或从批次提取的自定义参考图至 `<training_db>/_distill_refs/<stage>/`，并登记到 config.json。"""
    if stage not in VALID_STAGES:
        raise ValueError(f"未知参考图模块：{stage}")
    if not image_bytes:
        raise ValueError("参考图内容为空")

    with Image.open(io.BytesIO(image_bytes)) as raw_im:
        im = raw_im.convert("RGB")
        if max(im.size) > 1400:
            im.thumbnail((1400, 1400), Image.Resampling.BILINEAR)
        out_buf = io.BytesIO()
        im.save(out_buf, format="JPEG", quality=90)
        norm_bytes = out_buf.getvalue()

    eff_data = resolve_training_db_dir(override=data_root, root_dir=root)
    cdir = eff_data / CUSTOM_REFS_SUBDIR / stage
    cdir.mkdir(parents=True, exist_ok=True)

    digest_short = hashlib.sha256(norm_bytes).hexdigest()[:10]
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_lbl = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff_-]+", "_", str(label or "").strip())[:24].strip("_")
    stem = f"{ts}_{digest_short}" if not safe_lbl else f"{safe_lbl}_{digest_short}"

    allowed = set(STAGE_CLASSES[stage])
    clean_boxes: list[list[float]] = []
    for b in boxes or []:
        if isinstance(b, (list, tuple)) and len(b) == 5:
            try:
                cid = int(b[0])
                if cid in allowed:
                    clean_boxes.append([cid, round(float(b[1]), 6), round(float(b[2]), 6), round(float(b[3]), 6), round(float(b[4]), 6)])
            except (TypeError, ValueError):
                continue

    img_p = cdir / f"{stem}.jpg"
    meta_p = cdir / f"{stem}.json"
    img_p.write_bytes(norm_bytes)
    eff_label = str(label or "").strip()[:60] or f"自定义参考图 ({ts})"
    meta = {
        "stage": stage,
        "label": eff_label,
        "boxes": clean_boxes,
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    meta_p.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    rid = f"custom:{stem}"
    rel_path = f"{CUSTOM_REFS_SUBDIR}/{stage}/{stem}.jpg"
    if register_in_config:
        cur_cfg = get_distill_config(root=root)
        lib = dict(cur_cfg.get("ref_library") or {})
        stage_list = [x for x in (lib.get(stage) or []) if (x.get("id") if isinstance(x, dict) else x) != rid]
        stage_list.insert(0, {"id": rid, "rel_path": rel_path, "label": eff_label, "source": "custom"})
        save_distill_config({"ref_library": {stage: stage_list[:12]}}, root=root)

    return {
        "ok": True,
        "id": rid,
        "stage": stage,
        "source": "custom",
        "stem": stem,
        "label": eff_label,
        "rel_path": rel_path,
        "box_count": len(clean_boxes),
        "thumb_url": f"/api/routing/ref-thumb?stage={stage}&id={rid}",
    }
