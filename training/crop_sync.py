# -*- coding: utf-8 -*-
"""训练数据裁图与 M1/M2/M3/M4 标注日志统一回流模块（唯一数据源）。

合并原 apps/review/store_submit.py 与 apps/workbench/train_bridge.py 的两套重复实现，
统一命名、薄行 M4 补白与伪标注转正闸门：
- 仅将人工已审核（verified=True 或非未核 vlm_api）的框写入 `review` 事件。
- 若存在已审核的 M4 框（7:小题号 / 9:填空行），同步写入 `data/m4/images/` 与 `data/m4/log/`；
  即使暂无 M4 细框，也会将已审核的 M3 单题框（5:单题框）按薄行安全补白切图至 `data/m4/images/`。
- 自动兼容并优先复用历史命名（如 `stem.填空题区` / `stem.填空题区.2` / `stem.填空题区1`），不重复产生副本。
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

from PIL import Image

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from engine.paths import ROOT  # noqa: E402
from training import box_log  # noqa: E402
from training.vlm_box_infer import pad_thin_crop_bounds  # noqa: E402

M1_CLS = {0, 1, 4}
M2_CLS = {2, 3}
M3_CLS = {5, 6}
M4_CLS = {7, 9}


def _normalize_box(coords: list[float] | tuple[float, ...], w: float, h: float) -> list[float] | None:
    if len(coords) != 4 or w <= 0 or h <= 0:
        return None
    x1, y1, x2, y2 = [float(v) for v in coords]
    x1 = max(0.0, min(w, x1))
    y1 = max(0.0, min(h, y1))
    x2 = max(0.0, min(w, x2))
    y2 = max(0.0, min(h, y2))
    if x2 - x1 < 1.0 or y2 - y1 < 1.0:
        return None
    bw = (x2 - x1) / w
    bh = (y2 - y1) / h
    if bw <= 0.001 or bh <= 0.001:
        return None
    cx = (x1 + x2) * 0.5 / w
    cy = (y1 + y2) * 0.5 / h
    return [round(cx, 6), round(cy, 6), round(bw, 6), round(bh, 6)]


def _is_verified_box(b: dict) -> bool:
    """未人工核验的 API 伪标注框绝不允许直接写入训练 review 事件。"""
    if str(b.get("source") or "").strip().lower() == "vlm_api":
        return bool(b.get("verified"))
    return True


def _resolve_zone_crop_stem(img_dir: Path, stem: str, suffix_label: str, z_idx: int) -> str:
    """统一区域裁图命名：优先复用目录中既有命名，新建默认遵循 `stem.区` / `stem.区.2`（兼容所有既有数据与测试）。"""
    dot_name = f"{stem}.{suffix_label}" if z_idx == 1 else f"{stem}.{suffix_label}.{z_idx}"
    num_name = f"{stem}.{suffix_label}{z_idx}"
    if (img_dir / f"{dot_name}.jpg").is_file():
        return dot_name
    if (img_dir / f"{num_name}.jpg").is_file():
        return num_name
    return dot_name


def _write_review_event(data_dir: Path, stage: str, stem: str, boxes: list[list[float]], reviewer: str = ""):
    ev = {"e": "review", "boxes": boxes}
    if reviewer:
        ev["reviewer"] = reviewer
    default_data = (ROOT / "data").resolve()
    target_data = data_dir.resolve()
    if target_data == default_data:
        with box_log.LOCK:
            res = box_log.append_event(stage, stem, ev)
            box_log.sync_progress(stage, stem)
            return res
    # 兼容调用方在测试中 mock 了 box_log.m_dir，或显式传入独立 data_root
    old_m_dir, old_m_prog = box_log.m_dir, box_log.m_progress
    with box_log.LOCK:
        try:
            box_log.m_dir = lambda m, _d=target_data: _d / m
            box_log.m_progress = lambda m, _d=target_data: _d / m / "progress.csv"
            res = box_log.append_event(stage, stem, ev)
            box_log.sync_progress(stage, stem)
            return res
        finally:
            box_log.m_dir = old_m_dir
            box_log.m_progress = old_m_prog


def sync_page_to_training_data(
    src_img: Path,
    stem: str,
    boxes: list[dict],
    *,
    reviewer: str = "",
    data_root: Path | None = None,
    root_dir: Path = ROOT,
    only_verified: bool = True,
    sync_empty_zones: bool = False,
    overwrite_crops: bool = True,
) -> dict:
    """将单页已确认标框统一回流到 data/m1、data/m2、data/m3、data/m4。"""
    stem = str(stem or "").strip()
    if not stem:
        return {"synced": False, "reason": "缺少页名"}
    src_img = Path(src_img)
    if not src_img.is_file():
        return {"synced": False, "reason": "未找到工作图，跳过同步"}

    base_data = Path(data_root) if data_root is not None else (Path(root_dir) / "data")
    created_dirs: list[str] = []

    def _ensure_stage_dirs(stage_name: str) -> tuple[Path, Path]:
        img_dir = base_data / stage_name / "images"
        lg_dir = base_data / stage_name / "log"
        for d in (img_dir, lg_dir):
            if not d.is_dir():
                d.mkdir(parents=True, exist_ok=True)
                try:
                    created_dirs.append(str(d.relative_to(root_dir)).replace("\\", "/"))
                except ValueError:
                    created_dirs.append(str(d))
        return img_dir, lg_dir

    valid_boxes = []
    skipped_unverified = 0
    for b in boxes or []:
        if not isinstance(b, dict):
            continue
        coords = b.get("box")
        if not isinstance(coords, (list, tuple)) or len(coords) != 4:
            continue
        if only_verified and not _is_verified_box(b):
            skipped_unverified += 1
            continue
        valid_boxes.append(b)

    with Image.open(src_img) as raw_im:
        im_rgb = raw_im.convert("RGB")
        pw, ph = im_rgb.size

        # 1) M1 整页同步
        m1_norm: list[list[float]] = []
        choice_zones: list[tuple[float, float, float, float]] = []
        fill_zones: list[tuple[float, float, float, float]] = []
        for b in valid_boxes:
            cid = int(b.get("cls", -1))
            if cid not in M1_CLS:
                continue
            coords = [float(v) for v in b["box"]]
            nb = _normalize_box(coords, pw, ph)
            if not nb:
                continue
            m1_norm.append([cid, *nb])
            if cid == 1:
                choice_zones.append((coords[0], coords[1], coords[2], coords[3]))
            elif cid == 4:
                fill_zones.append((coords[0], coords[1], coords[2], coords[3]))

        m1_img_dir, _ = _ensure_stage_dirs("m1")
        target_m1_img = m1_img_dir / f"{stem}.jpg"
        if not target_m1_img.is_file():
            shutil.copy2(src_img, target_m1_img)
        ev1 = _write_review_event(base_data, "m1", stem, m1_norm, reviewer)
        any_changed = ev1 is not None

        # 2) M2 选择题区裁图与细框（2/3）
        m2_boxes_all = [b for b in valid_boxes if int(b.get("cls", -1)) in M2_CLS]
        m2_crops = 0
        if choice_zones and (m2_boxes_all or sync_empty_zones):
            choice_zones.sort(key=lambda z: (round(z[1], 1), round(z[0], 1)))
            m2_img_dir, _ = _ensure_stage_dirs("m2")
            for z_idx, (zx1, zy1, zx2, zy2) in enumerate(choice_zones, 1):
                ix1 = max(0, min(pw - 1, int(round(zx1))))
                iy1 = max(0, min(ph - 1, int(round(zy1))))
                ix2 = max(ix1 + 1, min(pw, int(round(zx2))))
                iy2 = max(iy1 + 1, min(ph, int(round(zy2))))
                zw, zh = float(ix2 - ix1), float(iy2 - iy1)
                if zw < 12 or zh < 12:
                    continue
                rel_boxes = []
                for cb in m2_boxes_all:
                    bx1, by1, bx2, by2 = [float(v) for v in cb["box"]]
                    bcx, bcy = (bx1 + bx2) * 0.5, (by1 + by2) * 0.5
                    if not (ix1 <= bcx <= ix2 and iy1 <= bcy <= iy2):
                        continue
                    nb = _normalize_box([bx1 - ix1, by1 - iy1, bx2 - ix1, by2 - iy1], zw, zh)
                    if nb:
                        rel_boxes.append([int(cb["cls"]), *nb])
                if not rel_boxes and not sync_empty_zones:
                    continue
                crop_stem = _resolve_zone_crop_stem(m2_img_dir, stem, "选择题区", z_idx)
                crop_path = m2_img_dir / f"{crop_stem}.jpg"
                if overwrite_crops or not crop_path.is_file():
                    im_rgb.crop((ix1, iy1, ix2, iy2)).save(crop_path, format="JPEG", quality=95)
                ev_res = _write_review_event(base_data, "m2", crop_stem, rel_boxes, reviewer)
                if ev_res is not None:
                    any_changed = True
                m2_crops += 1

        # 3) M3 非选答题区裁图与单题框（5/6） + 4) M4 单题裁图与细框（7/9）
        m3_boxes_all = [b for b in valid_boxes if int(b.get("cls", -1)) in M3_CLS]
        m4_boxes_all = [b for b in valid_boxes if int(b.get("cls", -1)) in M4_CLS]
        m3_crops = 0
        m4_cropped = 0
        m4_synced = 0

        if fill_zones and (m3_boxes_all or sync_empty_zones):
            fill_zones.sort(key=lambda z: (round(z[1], 1), round(z[0], 1)))
            m3_img_dir, _ = _ensure_stage_dirs("m3")
            m4_img_dir: Path | None = None
            for z_idx, (zx1, zy1, zx2, zy2) in enumerate(fill_zones, 1):
                ix1 = max(0, min(pw - 1, int(round(zx1))))
                iy1 = max(0, min(ph - 1, int(round(zy1))))
                ix2 = max(ix1 + 1, min(pw, int(round(zx2))))
                iy2 = max(iy1 + 1, min(ph, int(round(zy2))))
                zw, zh = float(ix2 - ix1), float(iy2 - iy1)
                if zw < 12 or zh < 12:
                    continue
                rel_boxes = []
                m3_blocks_in_zone: list[tuple[float, float, float, float]] = []
                for cb in m3_boxes_all:
                    bx1, by1, bx2, by2 = [float(v) for v in cb["box"]]
                    bcx, bcy = (bx1 + bx2) * 0.5, (by1 + by2) * 0.5
                    if not (ix1 <= bcx <= ix2 and iy1 <= bcy <= iy2):
                        continue
                    nb = _normalize_box([bx1 - ix1, by1 - iy1, bx2 - ix1, by2 - iy1], zw, zh)
                    if nb:
                        rel_boxes.append([int(cb["cls"]), *nb])
                        if int(cb["cls"]) == 5:
                            m3_blocks_in_zone.append((bx1, by1, bx2, by2))
                if not rel_boxes and not sync_empty_zones:
                    continue
                crop_stem = _resolve_zone_crop_stem(m3_img_dir, stem, "填空题区", z_idx)
                crop_path = m3_img_dir / f"{crop_stem}.jpg"
                if overwrite_crops or not crop_path.is_file():
                    im_rgb.crop((ix1, iy1, ix2, iy2)).save(crop_path, format="JPEG", quality=95)
                ev_res = _write_review_event(base_data, "m3", crop_stem, rel_boxes, reviewer)
                if ev_res is not None:
                    any_changed = True
                m3_crops += 1

                # M4：按已审核的单题框切单题图（薄行向上补白，保留空白单行题）
                if m3_blocks_in_zone:
                    m3_blocks_in_zone.sort(key=lambda r: (round(r[1], 1), round(r[0], 1)))
                    for qidx, qbox in enumerate(m3_blocks_in_zone, 1):
                        if qbox[2] - qbox[0] < 40 or qbox[3] - qbox[1] < 14:
                            continue
                        qx1, qy1, qx2, qy2 = pad_thin_crop_bounds(
                            qbox, pw, ph, min_h=38, pad_x=4, pad_bottom=4,
                            bounds=(ix1, iy1, ix2, iy2),
                        )
                        qw, qh = float(qx2 - qx1), float(qy2 - qy1)
                        if qw < 40 or qh < 14:
                            continue
                        if m4_img_dir is None:
                            m4_img_dir, _ = _ensure_stage_dirs("m4")
                        m4_stem = f"{crop_stem}.单题{qidx}"
                        m4_path = m4_img_dir / f"{m4_stem}.jpg"
                        if not m4_path.is_file():
                            im_rgb.crop((qx1, qy1, qx2, qy2)).save(m4_path, format="JPEG", quality=95)
                            m4_cropped += 1
                        elif overwrite_crops and m4_boxes_all:
                            im_rgb.crop((qx1, qy1, qx2, qy2)).save(m4_path, format="JPEG", quality=95)

                        # 若本页已有人工审核的 M4 框（7/9）落在当前单题框内，则同步写入 data/m4 review 日志
                        if m4_boxes_all:
                            m4_rel = []
                            for mb in m4_boxes_all:
                                mx1, my1, mx2, my2 = [float(v) for v in mb["box"]]
                                mcx, mcy = (mx1 + mx2) * 0.5, (my1 + my2) * 0.5
                                if not (qx1 <= mcx <= qx2 and qy1 <= mcy <= qy2):
                                    continue
                                mnb = _normalize_box([mx1 - qx1, my1 - qy1, mx2 - qx1, my2 - qy1], qw, qh)
                                if mnb:
                                    m4_rel.append([int(mb["cls"]), *mnb])
                            if m4_rel:
                                ev4 = _write_review_event(base_data, "m4", m4_stem, m4_rel, reviewer)
                                if ev4 is not None:
                                    any_changed = True
                                m4_synced += 1

    stages = (
        ["data/m1"]
        + (["data/m2"] if m2_crops else [])
        + (["data/m3"] if m3_crops else [])
        + (["data/m4"] if (m4_cropped or m4_synced) else [])
    )
    return {
        "synced": True,
        "stem": stem,
        "m1_boxes": len(m1_norm),
        "m2_crops": m2_crops,
        "m3_crops": m3_crops,
        "m4_cropped": m4_cropped,
        "m4_synced": m4_synced,
        "skipped_unverified": skipped_unverified,
        "stages": stages,
        "created_dirs": created_dirs,
        "unchanged": not any_changed,
    }
