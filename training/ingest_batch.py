# -*- coding: utf-8 -*-
"""标准化新批次试卷入库工具：自动分配 Bxxx 批次号、转正、SHA-256 查重、登记中文总表与可选 YOLO 预标。

用法示例：
  python -m training.ingest_batch --input "物理试卷照片.zip" --subject 物理 --source-type 手机拍照 --display-name "2026年12月物理月考" --prelabel
  python -m training.ingest_batch --export-report "D:\\temp\\antigravity_xxx\\数据总览.csv"
"""
from __future__ import annotations

import argparse
import hashlib
import io
import os
import re
import sys
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine import data_catalog  # noqa: E402
from engine.paths import ensure_training_db_layout, resolve_training_db_dir  # noqa: E402
from training import box_log  # noqa: E402

_IMG_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
_TS_IMG_RE = re.compile(r"(20\d{6})[_-]?(\d{6})")


def _parse_captured_at(filename: str) -> str:
    m = _TS_IMG_RE.search(filename or "")
    if m:
        d, t = m.groups()
        return f"{d[0:4]}-{d[4:6]}-{d[6:8]} {t[0:2]}:{t[2:4]}:{t[4:6]}"
    return ""


def _iter_input_images(input_path: Path) -> list[tuple[str, bytes]]:
    """从目录或 zip 压缩包读取全部图片 (原始相对名, 字节)。"""
    p = Path(input_path)
    items: list[tuple[str, bytes]] = []
    if p.is_file() and p.suffix.lower() == ".zip":
        with zipfile.ZipFile(p, "r") as zf:
            for info in sorted(zf.infolist(), key=lambda i: i.filename):
                if info.is_dir():
                    continue
                ext = Path(info.filename).suffix.lower()
                if ext in _IMG_EXTS:
                    items.append((f"{p.name}/{Path(info.filename).name}", zf.read(info)))
    elif p.is_dir():
        for f in sorted(p.rglob("*")):
            if f.is_file() and f.suffix.lower() in _IMG_EXTS:
                items.append((str(f.relative_to(p)).replace("\\", "/"), f.read_bytes()))
    else:
        raise FileNotFoundError(f"输入路径不存在或不支持：{p}")
    return items


def _orient_image_bytes(raw: bytes, *, orient_model: Any = None) -> tuple[bytes, int, int, int]:
    """按 EXIF + 可选 orient_page.pt 转正图片，返回 `(输出JPEG字节, 宽, 高, 顺时针旋转角度)`。"""
    with Image.open(io.BytesIO(raw)) as im:
        exif_orient = im.getexif().get(274, 1) if hasattr(im, "getexif") else 1
        upright = ImageOps.exif_transpose(im).convert("RGB")
        deg = 0
        if orient_model is not None:
            res = orient_model.predict(upright, verbose=False)
            if res and getattr(res[0], "probs", None) is not None:
                top1 = int(res[0].probs.top1)
                cls_name = str(res[0].names.get(top1, "0"))
                m = re.search(r"(90|180|270)", cls_name)
                deg = int(m.group(1)) if m else 0
        if deg == 0 and exif_orient == 1 and raw[:2] == b"\xff\xd8":
            w, h = upright.size
            return raw, w, h, 0
        if deg == 90:
            upright = upright.transpose(Image.Transpose.ROTATE_270)
        elif deg == 180:
            upright = upright.transpose(Image.Transpose.ROTATE_180)
        elif deg == 270:
            upright = upright.transpose(Image.Transpose.ROTATE_90)
        buf = io.BytesIO()
        upright.save(buf, format="JPEG", quality=92, optimize=True)
        w, h = upright.size
        return buf.getvalue(), w, h, deg


def ingest_batch(
    input_path: Path | str,
    *,
    subject: str,
    source_type: str = "手机拍照",
    display_name: str = "",
    captured_range: str = "",
    note: str = "",
    batch_id: str = "",
    ingested_date: str = "",
    data_root: Path | str | None = None,
    auto_orient: bool = False,
    prelabel: bool = False,
    skip_duplicates: bool = True,
) -> dict[str, Any]:
    """将目录或 ZIP 中的试卷整页规范入库到 `data/m1`，自动登记 `catalog.csv` 与 `batches_meta.json`。"""
    norm_sub = data_catalog.normalize_subject(subject)
    if norm_sub not in data_catalog.STANDARD_SUBJECTS:
        raise ValueError(f"不支持的标准单科：{subject}（可选：{'/'.join(data_catalog.STANDARD_SUBJECTS)}）")

    db_root = resolve_training_db_dir(override=data_root).resolve()
    ensure_training_db_layout(db_root, tasks=("m1",))

    bid = str(batch_id or "").strip() or data_catalog.next_batch_id(db_root)
    now = datetime.now()
    date_iso = str(ingested_date or "").strip() or now.strftime("%Y-%m-%d")
    date8 = date_iso.replace("-", "")[:8]
    if len(date8) != 8 or not date8.isdigit():
        raise ValueError(f"入库日期格式无效：{date_iso}（应为 YYYY-MM-DD）")
    ingested_at = f"{date_iso} {now.strftime('%H:%M:%S')}"

    raw_items = _iter_input_images(Path(input_path))
    if not raw_items:
        raise ValueError(f"未在输入路径中发现有效图片：{input_path}")

    existing_rows = list(data_catalog.load_catalog_rows(db_root))
    sha_to_stem: dict[str, str] = {}
    max_seq = 0
    prefix = f"{bid}_{date8}_{norm_sub}_"
    for r in existing_rows:
        fp = (r.get("文件指纹") or "").strip()
        if fp and fp not in sha_to_stem:
            sha_to_stem[fp] = r["图名"]
        if r["图名"].startswith(prefix):
            tail = r["图名"][len(prefix):]
            if tail.isdigit():
                max_seq = max(max_seq, int(tail))

    orient_model = None
    if auto_orient:
        orient_pt = ROOT / "models" / "orient_page.pt"
        if orient_pt.is_file():
            from ultralytics import YOLO  # lazy import
            orient_model = YOLO(str(orient_pt))

    m1_imgs = db_root / "m1" / "images"
    m1_imgs.mkdir(parents=True, exist_ok=True)

    added_stems: list[str] = []
    new_catalog_rows: list[dict[str, str]] = []
    skipped_dups: list[dict[str, str]] = []
    cap_times: list[str] = []
    rotated_count = 0

    for rel_src, raw in raw_items:
        out_bytes, w, h, rot_deg = _orient_image_bytes(raw, orient_model=orient_model)
        if rot_deg:
            rotated_count += 1
        fp = hashlib.sha256(out_bytes).hexdigest()
        dup_target = sha_to_stem.get(fp, "")
        if dup_target and skip_duplicates:
            skipped_dups.append({"source": data_catalog.sanitize_source_text(rel_src), "dup_of": dup_target})
            continue

        max_seq += 1
        stem = f"{prefix}{max_seq:04d}"
        dst = m1_imgs / f"{stem}.jpg"
        tmp = dst.with_suffix(".jpg.tmp")
        tmp.write_bytes(out_bytes)
        os.replace(tmp, dst)

        if fp not in sha_to_stem:
            sha_to_stem[fp] = stem
        cap = _parse_captured_at(rel_src)
        if cap:
            cap_times.append(cap)

        new_catalog_rows.append({
            "图名": stem,
            "批次": bid,
            "学科": norm_sub,
            "采集时间": cap,
            "入库时间": ingested_at,
            "来源方式": str(source_type or "手机拍照").strip(),
            "扫描小节": "",
            "正反面": "",
            "宽": str(w),
            "高": str(h),
            "文件指纹": fp,
            "重复于": dup_target,
            "含M1原图": "是",
            "原始来源": data_catalog.sanitize_source_text(rel_src),
            "原图名": stem,
            "备注": note,
        })
        added_stems.append(stem)

    if not added_stems:
        return {
            "ok": True,
            "batch_id": bid,
            "added": 0,
            "skipped_duplicates": len(skipped_dups),
            "rotated": rotated_count,
            "prelabeled": 0,
        }

    # 更新中文总表与批次登记表
    data_catalog.write_catalog(existing_rows + new_catalog_rows, data_root=db_root)

    eff_cap_range = str(captured_range or "").strip()
    if not eff_cap_range and cap_times:
        cmin, cmax = min(cap_times), max(cap_times)
        eff_cap_range = cmin[:16] if cmin[:10] == cmax[:10] and cmin == cmax else f"{cmin[:16]} ~ {cmax[11:16] if cmin[:10] == cmax[:10] else cmax[:16]}"
    batches_list = list(data_catalog.load_batches_list(db_root))
    if not any(b.get("批次编号") == bid for b in batches_list):
        batches_list.append({
            "批次编号": bid,
            "显示名称": str(display_name or "").strip() or f"{date_iso} {norm_sub}入库批次",
            "入库日期": date_iso,
            "入库时间": ingested_at,
            "采集时间段": eff_cap_range,
            "来源方式": str(source_type or "手机拍照").strip(),
            "用途": "训练主库",
            "说明": str(note or "").strip() or f"通过标准入库脚本入库 {len(added_stems)} 页 {norm_sub}",
        })
        data_catalog.write_batches_meta(batches_list, data_root=db_root)

    prelabeled = 0
    if prelabel:
        from engine import model_registry
        from ultralytics import YOLO

        m1_pt = model_registry.current("m1")
        yolo = YOLO(str(m1_pt))
        cls_map = {0: 0, 1: 1, 2: 4}
        for stem in added_stems:
            img_p = m1_imgs / f"{stem}.jpg"
            preds = yolo.predict(str(img_p), imgsz=1024, conf=0.25, verbose=False)
            boxes = []
            if preds and preds[0].boxes is not None:
                b = preds[0].boxes
                for cls_t, xywhn in zip(b.cls.tolist(), b.xywhn.tolist()):
                    cid = cls_map.get(int(cls_t))
                    if cid is not None:
                        boxes.append([cid, round(xywhn[0], 6), round(xywhn[1], 6), round(xywhn[2], 6), round(xywhn[3], 6)])
            box_log.append_event(
                "m1",
                stem,
                {"e": "pred", "model": m1_pt.name, "source": "yolo", "boxes": boxes},
                data_root=db_root,
            )
            prelabeled += 1

    box_log.rebuild_progress("m1", data_root=db_root)
    return {
        "ok": True,
        "batch_id": bid,
        "subject": norm_sub,
        "added": len(added_stems),
        "first_stem": added_stems[0],
        "last_stem": added_stems[-1],
        "skipped_duplicates": len(skipped_dups),
        "rotated": rotated_count,
        "prelabeled": prelabeled,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="自动改卷 · 标准化新批次试卷入库与总表导出工具")
    ap.add_argument("--input", default="", help="输入图片目录或 .zip 压缩包")
    ap.add_argument("--subject", default="", help="单科学科（物理/化学/数学/语文/英语/政治/历史/地理/生物）")
    ap.add_argument("--source-type", default="手机拍照", help="来源方式（高速扫描仪/手机拍照/历史归档）")
    ap.add_argument("--display-name", default="", help="批次中文显示名称")
    ap.add_argument("--captured-range", default="", help="采集时间段说明")
    ap.add_argument("--note", default="", help="批次备注")
    ap.add_argument("--batch-id", default="", help="显式指定批次编号（留空自动顺延 Bxxx）")
    ap.add_argument("--ingested-date", default="", help="入库日期 YYYY-MM-DD（默认今天）")
    ap.add_argument("--auto-orient", action="store_true", help="启用 orient_page.pt 自动方向校正")
    ap.add_argument("--prelabel", action="store_true", help="入库后运行免费本地 YOLO m1.pt 预标注")
    ap.add_argument("--keep-duplicates", action="store_true", help="保留 SHA-256 重复图并仅标记重复于（默认自动跳过）")
    ap.add_argument("--export-report", default="", help="仅导出全景中文汇总 CSV 到指定路径")
    args = ap.parse_args(argv)

    if args.export_report:
        res = data_catalog.export_full_report_csv(args.export_report)
        print(f"已导出中文全景总表：{res['output']}（共 {res['rows']} 条母页记录）")
        return 0

    if not args.input or not args.subject:
        ap.error("请提供 --input 与 --subject（或使用 --export-report 导出总表）")

    res = ingest_batch(
        args.input,
        subject=args.subject,
        source_type=args.source_type,
        display_name=args.display_name,
        captured_range=args.captured_range,
        note=args.note,
        batch_id=args.batch_id,
        ingested_date=args.ingested_date,
        auto_orient=args.auto_orient,
        prelabel=args.prelabel,
        skip_duplicates=not args.keep_duplicates,
    )
    print(res)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
