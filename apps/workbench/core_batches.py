# -*- coding: utf-8 -*-
"""工作台批次导入/上传/切换与多人审校任务进度、贡献榜汇总。"""
from __future__ import annotations

import csv
import hashlib
import os
import re
import shutil
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

from apps.workbench.core_base import (
    DEFAULT_BATCHES_ROOT,
    IMAGE_EXTS,
    ROOT,
    now_str,
    read_json,
    write_json,
)

def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _sanitize_token(text: str, fallback: str = "未分类") -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\s]+', "_", (text or "").strip())
    return cleaned[:24] or fallback


def _clean_path_str(raw: str | Path) -> str:
    s = str(raw or "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        s = s[1:-1].strip()
    return s


def list_batch_image_paths(batch: dict | None) -> list[Path]:
    """统一列出某批次的全部待识别原图路径（兼容零拷贝引用 source_manifest 与复制入库 images_dir）。"""
    if not isinstance(batch, dict):
        return []
    manifest_p = batch.get("source_manifest")
    if manifest_p:
        mp = Path(str(manifest_p))
        if mp.is_file():
            data = read_json(mp, {})
            items = data.get("files") if isinstance(data, dict) else (data if isinstance(data, list) else [])
            out = [Path(x) for x in (items or []) if Path(x).is_file()]
            if out:
                return out
    img_dir_s = batch.get("images_dir")
    if img_dir_s:
        img_dir = Path(str(img_dir_s))
        if img_dir.is_dir():
            return sorted(p for p in img_dir.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS)
    return []


def stage_uploaded_file(
    filename: str,
    raw_bytes: bytes,
    *,
    batches_root: Path = DEFAULT_BATCHES_ROOT,
    session_id: str = "",
    rel_path: str = "",
) -> dict:
    """将浏览器拖拽/粘贴的文件轻暂存到 batches/_staging/<session_id>/，供系统默认打开与分科预览。"""
    if not raw_bytes:
        raise ValueError("文件内容为空")
    sid = re.sub(r"[^a-zA-Z0-9_-]+", "_", (session_id or "").strip())[:40] or datetime.now().strftime("s_%Y%m%d_%H%M%S")
    stage_dir = (batches_root / "_staging" / sid).resolve()
    stage_dir.mkdir(parents=True, exist_ok=True)
    raw_rel = (rel_path or filename or "upload.png").replace("\\", "/").strip("/")
    parts = [re.sub(r'[\\/:*?"<>|]+', "_", p) for p in raw_rel.split("/") if p and p not in (".", "..")]
    if not parts:
        parts = [f"upload_{int(time.time() * 1000)}.png"]
    dest = (stage_dir / Path(*parts)).resolve()
    if not dest.is_relative_to(stage_dir):
        dest = (stage_dir / parts[-1]).resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    # 若同名文件已存在且内容不同则自动防重名
    if dest.exists():
        stem, suf = dest.stem, dest.suffix
        k = 1
        while dest.exists():
            dest = dest.with_name(f"{stem}_{k}{suf}")
            k += 1
    dest.write_bytes(raw_bytes)
    return {
        "ok": True,
        "session_id": sid,
        "path": str(dest),
        "name": dest.name,
        "rel_path": "/".join(parts),
        "size_bytes": len(raw_bytes),
    }


def inspect_ingest_path(
    source_path: str | Path,
    batches_root: Path = DEFAULT_BATCHES_ROOT,
) -> dict:
    """快速探测用户粘贴或选中的路径：支持文件夹（批量试卷）或单张图片文件（单张测试）。"""
    cleaned = _clean_path_str(source_path)
    if not cleaned:
        return {"ok": False, "error": "路径为空"}
    src = Path(cleaned).expanduser()
    try:
        src = src.resolve()
    except OSError:
        return {"ok": False, "error": f"无效路径：{cleaned}"}
    if src.is_file():
        if src.suffix.lower() not in IMAGE_EXTS:
            return {"ok": False, "error": f"不是支持的试卷图片格式（支持 jpg/png/bmp/webp）：{src.name}"}
        fsize = src.stat().st_size
        return {
            "ok": True,
            "kind": "file",
            "path": str(src),
            "name": src.name,
            "image_count": 1,
            "sample_names": [src.name],
            "size_bytes": fsize,
            "files": [
                {
                    "path": str(src),
                    "name": src.name,
                    "rel_path": src.name,
                    "size_bytes": fsize,
                }
            ],
        }
    if not src.is_dir():
        return {"ok": False, "error": f"找不到该文件夹或图片文件：{src}"}
    b_root_resolved = batches_root.resolve()
    if src == b_root_resolved or b_root_resolved.is_relative_to(src):
        return {"ok": False, "error": "不能选择包含 batches/ 目录的根目录，请直接选择存放试卷照片的子文件夹"}
    imgs = sorted(
        p for p in src.rglob("*")
        if p.is_file() and p.suffix.lower() in IMAGE_EXTS
    )
    if not imgs:
        return {"ok": False, "error": f"文件夹中没有找到图片文件（支持 jpg/png/bmp/webp）：{src.name}"}
    file_entries = []
    for p in imgs:
        try:
            sz = p.stat().st_size
        except OSError:
            sz = 0
        file_entries.append({
            "path": str(p),
            "name": p.name,
            "rel_path": str(p.relative_to(src)).replace("\\", "/"),
            "size_bytes": sz,
        })
    return {
        "ok": True,
        "kind": "folder",
        "path": str(src),
        "name": src.name,
        "image_count": len(imgs),
        "sample_names": [p.name for p in imgs[:4]],
        "files": file_entries,
    }


def _auto_batch_id(label: str, batches_root: Path) -> str:
    base_tok = _sanitize_token(label, "试卷")
    hm = datetime.now().strftime("%m%d_%H%M")
    cand = f"{base_tok}_{hm}"
    if (batches_root / cand).exists():
        cand = f"{base_tok}_{datetime.now().strftime('%m%d_%H%M%S')}"
    return cand


def _resolve_file_subject(
    fpath: Path | None,
    rel_name: str,
    file_subjects: dict[str, str] | None,
    default_subj: str,
) -> str:
    if not isinstance(file_subjects, dict) or not file_subjects:
        return default_subj
    candidates = []
    if fpath is not None:
        s_abs = str(fpath)
        candidates.extend([s_abs, s_abs.replace("\\", "/"), fpath.name])
    if rel_name:
        candidates.extend([rel_name, rel_name.replace("\\", "/"), Path(rel_name).name])
    for key in candidates:
        val = file_subjects.get(key)
        if val and str(val).strip():
            return _sanitize_token(str(val).strip(), default_subj)
    return default_subj


def ingest_batch(
    source_dir: str | Path = "",
    subject: str = "通用",
    batches_root: Path = DEFAULT_BATCHES_ROOT,
    batch_name: str | None = None,
    progress_cb=None,
    selected_files: list[str] | None = None,
    file_subjects: dict[str, str] | None = None,
    copy_images: bool = True,
) -> dict:
    """导入新一批试卷图片：支持整目录/单图/显式清单、逐图学科映射、以及改卷模式零拷贝引用（copy_images=False）。"""
    b_root_resolved = batches_root.resolve()
    explicit_list = [Path(_clean_path_str(x)).expanduser().resolve() for x in (selected_files or []) if _clean_path_str(x)]
    src: Path | None = None
    is_single_file = False

    if explicit_list:
        src_files = [p for p in explicit_list if p.is_file() and p.suffix.lower() in IMAGE_EXTS]
        if not src_files:
            raise ValueError("待导入的试卷文件清单为空或格式不受支持（支持 jpg/png/bmp/webp）")
        cleaned = _clean_path_str(source_dir)
        if cleaned:
            cand_src = Path(cleaned).expanduser().resolve()
            if cand_src.exists():
                src = cand_src
        if src is None:
            src = src_files[0] if len(src_files) == 1 else src_files[0].parent
        is_single_file = len(src_files) == 1
        src_base = src.parent if src.is_file() else src
    else:
        cleaned = _clean_path_str(source_dir)
        src = Path(cleaned).expanduser().resolve()
        is_single_file = src.is_file()
        if not is_single_file and not src.is_dir():
            raise FileNotFoundError(f"找不到源文件夹或图片文件：{src}")
        if is_single_file and src.suffix.lower() not in IMAGE_EXTS:
            raise ValueError(f"不支持的图片格式（支持 jpg/png/bmp/webp）：{src.name}")
        if not is_single_file and (src == b_root_resolved or b_root_resolved.is_relative_to(src)):
            raise ValueError("不能选择包含 batches/ 目录的项目根目录作为源文件夹，请直接选择存放试卷照片的子文件夹。")
        if is_single_file:
            src_files = [src]
            src_base = src.parent
        else:
            src_files = sorted(
                p for p in src.rglob("*")
                if p.is_file() and p.suffix.lower() in IMAGE_EXTS
            )
            src_base = src
        if not src_files:
            raise ValueError(f"文件夹中没有找到图片文件（支持 jpg/png/bmp/webp）：{src}")

    raw_subj = (subject or "").strip()
    subj = _sanitize_token(raw_subj, "通用")
    day = datetime.now().strftime("%Y%m%d")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    if batch_name:
        batch_id = _sanitize_token(batch_name, f"{stamp}_{subj}")
    elif not raw_subj or subj in ("通用", "试卷"):
        stem_lbl = f"单张_{src.stem}" if is_single_file else src.name
        batch_id = _auto_batch_id(stem_lbl, batches_root)
    else:
        batch_id = f"{stamp}_{subj}"

    batch_dir = batches_root / batch_id
    batch_dir.mkdir(parents=True, exist_ok=True)
    images_dir = batch_dir / "images"
    if copy_images:
        images_dir.mkdir(parents=True, exist_ok=True)

    # 读取已有批次（如果是追加到同一批次）的去重集合
    manifest_path = batch_dir / "manifest.csv"
    seen_hashes: set[str] = set()
    existing_rows: list[dict] = []
    if manifest_path.is_file():
        with manifest_path.open("r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                existing_rows.append(row)
                if row.get("sha256"):
                    seen_hashes.add(row["sha256"])

    seq = len(existing_rows)
    imported = 0
    skipped_dup = 0
    skipped_bad = 0
    new_rows = []
    ref_paths: list[str] = []
    subj_counter: Counter = Counter()
    imported_at = now_str()

    # 延迟导入 Pillow，仅在需要转格式（png/bmp/webp -> jpg）时使用
    pil_image = None
    for idx, fpath in enumerate(src_files, 1):
        try:
            digest = _file_sha256(fpath)
        except OSError:
            skipped_bad += 1
            continue
        if digest in seen_hashes:
            skipped_dup += 1
            continue
        try:
            rel_orig = str(fpath.relative_to(src_base)).replace("\\", "/")
        except ValueError:
            rel_orig = fpath.name
        file_subj = _resolve_file_subject(fpath, rel_orig, file_subjects, subj)
        seq += 1

        if copy_images:
            new_name = f"{day}_{file_subj}_{seq:04d}.jpg"
            dest = images_dir / new_name
            try:
                if fpath.suffix.lower() in (".jpg", ".jpeg"):
                    shutil.copy2(fpath, dest)
                else:
                    if pil_image is None:
                        from PIL import Image
                        pil_image = Image
                    with pil_image.open(fpath) as im:
                        im.convert("RGB").save(dest, format="JPEG", quality=95, subsampling=0)
            except Exception:
                seq -= 1
                skipped_bad += 1
                if dest.exists():
                    try:
                        dest.unlink()
                    except OSError:
                        pass
                continue
        else:
            # 改卷模式零拷贝：直接引用原路径，不往项目里复制双份原图
            new_name = fpath.name
            ref_paths.append(str(fpath))

        seen_hashes.add(digest)
        subj_counter[file_subj] += 1
        row = {
            "new_name": new_name,
            "batch": batch_id,
            "subject": file_subj,
            "source": str(fpath if not copy_images else src),
            "orig_name": rel_orig,
            "sha256": digest,
            "imported_at": imported_at,
        }
        new_rows.append(row)
        imported += 1
        if progress_cb and (idx % 10 == 0 or idx == len(src_files)):
            act_lbl = "建立零拷贝索引" if not copy_images else "整理入库"
            progress_cb(f"{act_lbl} {idx}/{len(src_files)}（新增 {imported}，跳过重复 {skipped_dup}）")

    if imported == 0 and not existing_rows and skipped_bad > 0:
        raise ValueError(f"选中的 {skipped_bad} 张图片均已损坏或无法读取，请检查图片文件是否完整。")

    all_rows = existing_rows + new_rows
    fields = ["new_name", "batch", "subject", "source", "orig_name", "sha256", "imported_at"]
    with manifest_path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(all_rows)

    source_manifest_path = ""
    if not copy_images:
        sm_file = batch_dir / "source_files.json"
        prev_refs = []
        if sm_file.is_file():
            prev_obj = read_json(sm_file, {})
            if isinstance(prev_obj, dict) and isinstance(prev_obj.get("files"), list):
                prev_refs = [str(x) for x in prev_obj["files"]]
        merged_refs = list(dict.fromkeys(prev_refs + ref_paths))
        write_json(sm_file, {"files": merged_refs, "updated_at": imported_at})
        source_manifest_path = str(sm_file)

    subj_summary = "/".join(k for k, _ in subj_counter.most_common(3)) if subj_counter else subj
    meta = {
        "batch_id": batch_id,
        "batch_dir": str(batch_dir),
        "subject": subj_summary,
        "subject_counts": dict(subj_counter),
        "storage_mode": "copy" if copy_images else "reference",
        "source": str(src),
        "created_at": imported_at,
        "total_images": len(all_rows),
        "last_imported": imported,
        "last_skipped_dup": skipped_dup,
        "images_dir": str(images_dir if copy_images else src_base),
        "source_manifest": source_manifest_path,
        "recognize_dir": str(batch_dir / "recognized"),
    }
    write_json(batch_dir / "batch.json", meta)
    set_active_batch(batch_id, batches_root=batches_root)
    return meta


def ingest_uploaded_images(
    files: list[tuple[str, bytes]],
    subject: str = "通用",
    batches_root: Path = DEFAULT_BATCHES_ROOT,
    batch_name: str | None = None,
    progress_cb=None,
) -> dict:
    """支持拖拽单张/多张试卷照片或 Ctrl+V 剪贴板贴图直接入库（SHA256 去重 + JPEG 标准化）。"""
    if not files:
        raise ValueError("未收到任何试卷图片文件")
    from io import BytesIO
    from PIL import Image

    raw_subj = (subject or "").strip()
    subj = _sanitize_token(raw_subj, "通用")
    day = datetime.now().strftime("%Y%m%d")
    if batch_name:
        batch_id = _sanitize_token(batch_name, _auto_batch_id("试卷", batches_root))
    elif len(files) == 1:
        stem = Path(files[0][0] or "剪贴板试卷").stem
        batch_id = _auto_batch_id(f"单张_{stem}", batches_root)
    else:
        batch_id = _auto_batch_id(f"试卷_{len(files)}张", batches_root)

    batch_dir = batches_root / batch_id
    images_dir = batch_dir / "images"
    images_dir.mkdir(parents=True, exist_ok=True)

    manifest_path = batch_dir / "manifest.csv"
    seen_hashes: set[str] = set()
    existing_rows: list[dict] = []
    if manifest_path.is_file():
        with manifest_path.open("r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                existing_rows.append(row)
                if row.get("sha256"):
                    seen_hashes.add(row["sha256"])

    seq = len(existing_rows)
    imported = 0
    skipped_dup = 0
    skipped_bad = 0
    new_rows = []
    imported_at = now_str()

    for idx, (orig_name, raw_bytes) in enumerate(files, 1):
        if not raw_bytes:
            skipped_bad += 1
            continue
        digest = hashlib.sha256(raw_bytes).hexdigest()
        if digest in seen_hashes:
            skipped_dup += 1
            continue
        safe_orig = Path(orig_name or f"upload_{idx}.png").name
        ext = Path(safe_orig).suffix.lower()
        seq += 1
        new_name = f"{day}_{subj}_{seq:04d}.jpg"
        dest = images_dir / new_name
        try:
            with Image.open(BytesIO(raw_bytes)) as im:
                if ext in (".jpg", ".jpeg") and im.format == "JPEG" and im.mode in ("RGB", "L"):
                    dest.write_bytes(raw_bytes)
                else:
                    im.convert("RGB").save(dest, format="JPEG", quality=95, subsampling=0)
        except Exception:
            seq -= 1
            skipped_bad += 1
            if dest.exists():
                try:
                    dest.unlink()
                except OSError:
                    pass
            continue
        seen_hashes.add(digest)
        new_rows.append({
            "new_name": new_name,
            "batch": batch_id,
            "subject": subj,
            "source": "upload",
            "orig_name": safe_orig,
            "sha256": digest,
            "imported_at": imported_at,
        })
        imported += 1
        if progress_cb and (idx % 5 == 0 or idx == len(files)):
            progress_cb(f"整理上传图片 {idx}/{len(files)}（新增 {imported}，跳过重复 {skipped_dup}）")

    if imported == 0 and not existing_rows:
        raise ValueError("上传的文件均不是有效图片或无法读取，请检查图片格式。")

    all_rows = existing_rows + new_rows
    fields = ["new_name", "batch", "subject", "source", "orig_name", "sha256", "imported_at"]
    with manifest_path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(all_rows)

    meta = {
        "batch_id": batch_id,
        "subject": subj,
        "source": "upload",
        "created_at": imported_at,
        "total_images": len(all_rows),
        "last_imported": imported,
        "last_skipped_dup": skipped_dup,
        "images_dir": str(images_dir),
        "recognize_dir": str(batch_dir / "recognized"),
    }
    write_json(batch_dir / "batch.json", meta)
    set_active_batch(batch_id, batches_root=batches_root)
    return meta


def list_batches(batches_root: Path = DEFAULT_BATCHES_ROOT) -> list[dict]:
    if not batches_root.is_dir():
        return []
    out = []
    for p in sorted(batches_root.iterdir(), reverse=True):
        meta = read_json(p / "batch.json")
        if isinstance(meta, dict):
            rec_dir = Path(meta.get("recognize_dir") or (p / "recognized"))
            meta["has_recognition"] = (rec_dir / "results.json").is_file()
            out.append(meta)
    return out


def _safe_batch_dir(batch_id: str, batches_root: Path) -> Path | None:
    bid = str(batch_id or "").strip()
    if not bid or "/" in bid or "\\" in bid or bid in (".", ".."):
        return None
    root_res = batches_root.resolve()
    cand = (root_res / bid).resolve()
    if cand.parent != root_res:
        return None
    return cand


def set_active_batch(batch_id: str, batches_root: Path = DEFAULT_BATCHES_ROOT) -> dict | None:
    bdir = _safe_batch_dir(batch_id, batches_root)
    if bdir is None:
        return None
    meta = read_json(bdir / "batch.json")
    if not meta:
        return None
    write_json(batches_root / "active.json", {"batch_id": bdir.name, "updated_at": now_str()})
    return meta


def get_active_batch(batches_root: Path = DEFAULT_BATCHES_ROOT) -> dict | None:
    active = read_json(batches_root / "active.json")
    if isinstance(active, dict) and active.get("batch_id"):
        bdir = _safe_batch_dir(active["batch_id"], batches_root)
        meta = read_json(bdir / "batch.json") if bdir else None
        if meta:
            rec_dir = Path(meta.get("recognize_dir") or (bdir / "recognized"))
            meta["has_recognition"] = (rec_dir / "results.json").is_file()
            return meta
    batches = list_batches(batches_root)
    return batches[0] if batches else None


def _count_recognition_progress(rec_dir: Path) -> tuple[dict, Counter]:
    """统计某次识别结果目录的审阅进度（按整页确认计数）与人员贡献。"""
    contributors = Counter()
    results = read_json(rec_dir / "results.json")
    if not isinstance(results, dict):
        return {"available": False, "total": 0, "done": 0, "remaining": 0, "pages": 0, "done_pages": 0, "total_items": 0}, contributors
    pages = results.get("pages") or []
    fb = read_json(rec_dir / "feedback.json", {}) or {}
    fb_items = fb.get("items") or {}

    total_items = 0
    unmatched_items = 0
    done_pages = 0
    for p in pages:
        p_items = p.get("items") or []
        for it in p_items:
            if it.get("kind") == "unmatched":
                unmatched_items += 1
            else:
                total_items += 1
        page_rec = fb_items.get(p["id"])
        if page_rec and page_rec.get("label"):
            done_pages += 1
            who = (page_rec.get("reviewer") or "未署名").strip()
            contributors[who] += 1
        elif p_items and all(bool((fb_items.get(it["id"]) or {}).get("label")) for it in p_items):
            # 兼容旧版逐题打卡记录
            done_pages += 1
            first_rec = fb_items.get(p_items[0]["id"]) or {}
            who = (first_rec.get("reviewer") or "未署名").strip()
            contributors[who] += 1
    total_pages = len(pages)
    return {
        "available": True,
        "dir": str(rec_dir),
        "total": total_pages,
        "done": done_pages,
        "remaining": max(0, total_pages - done_pages),
        "pages": total_pages,
        "done_pages": done_pages,
        "total_items": total_items,
        "unmatched_items": unmatched_items,
    }, contributors


def _count_annotate_progress(root: Path, m_name: str) -> tuple[dict, Counter]:
    """快速统计 data/<m_name> 的标框进度与审核人贡献。"""
    contributors = Counter()
    base = root / "data" / m_name
    img_dir = base / "images"
    if not img_dir.is_dir():
        return {"available": False, "total": 0, "done": 0, "remaining": 0}, contributors
    total = sum(1 for f in os.listdir(img_dir) if f.lower().endswith(".jpg"))
    done = 0
    prog = base / "progress.csv"
    if prog.is_file():
        with prog.open("r", encoding="utf-8-sig", newline="") as fh:
            for r in csv.DictReader(fh):
                st_str = (r.get("status") or "").strip()
                if st_str.startswith("已审") or st_str == "特殊":
                    done += 1
                    who = (r.get("reviewer") or "").strip()
                    if who:
                        contributors[who] += 1
    return {
        "available": total > 0,
        "total": total,
        "done": done,
        "remaining": max(0, total - done),
    }, contributors


_DIR_STAT_CACHE: dict[str, tuple[float, float, dict]] = {}


def _count_choice_or_digit(root: Path, folder: str, csv_name: str) -> dict:
    """极速统计 choice/digit 审核进度（内存+mtime 缓存；万级日志用 scandir 毫秒估算，绝不阻塞 HTTP）。"""
    base = root / "data" / folder
    csv_path = base / csv_name
    if not csv_path.is_file():
        return {"available": False, "total": 0, "done": 0, "remaining": 0}
    log_dir = base / "log"
    try:
        dir_mtime = log_dir.stat().st_mtime if log_dir.is_dir() else 0.0
    except OSError:
        dir_mtime = 0.0
    cache_key = str(base)
    now_ts = time.time()
    cached = _DIR_STAT_CACHE.get(cache_key)
    if cached and cached[0] == dir_mtime and (now_ts - cached[1]) < 300.0:
        return dict(cached[2])

    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        total = max(0, sum(1 for _ in fh) - 1)

    done = 0
    if log_dir.is_dir():
        log_entries = [e for e in os.scandir(log_dir) if e.name.endswith(".log")]
        # 小目录直接精确读取；超 1500 个小文件时不再同步 open() 万次（避免 Windows Defender 下卡死 190+ 秒）
        if len(log_entries) <= 1500:
            for entry in log_entries:
                try:
                    with open(entry.path, "rb") as fh:
                        fh.seek(0, os.SEEK_END)
                        size = fh.tell()
                        fh.seek(max(0, size - 512))
                        tail = fh.read().decode("utf-8", errors="ignore")
                    if "审核" in tail or "确认" in tail:
                        done += 1
                except OSError:
                    pass
        else:
            # 抽样 80 个文件估算已审比例，结合文件总数毫秒返回，避免阻塞工作台首屏
            step = max(1, len(log_entries) // 80)
            sample = log_entries[::step][:80]
            hit = 0
            for entry in sample:
                try:
                    with open(entry.path, "rb") as fh:
                        fh.seek(0, os.SEEK_END)
                        size = fh.tell()
                        fh.seek(max(0, size - 512))
                        tail = fh.read().decode("utf-8", errors="ignore")
                    if "审核" in tail or "确认" in tail:
                        hit += 1
                except OSError:
                    pass
            done = round(len(log_entries) * (hit / len(sample))) if sample else 0
    res = {
        "available": total > 0,
        "total": total,
        "done": min(done, total),
        "remaining": max(0, total - done),
    }
    _DIR_STAT_CACHE[cache_key] = (dir_mtime, now_ts, res)
    return dict(res)


def collect_tasks_and_leaderboard(
    root: Path = ROOT,
    batches_root: Path = DEFAULT_BATCHES_ROOT,
    services: dict | None = None,
    presence: dict | None = None,
) -> dict:
    """汇总当前批次、4 类审核任务进度与人员贡献榜。"""
    services = services or {}
    presence = presence or {}
    active = get_active_batch(batches_root)
    leaderboard = Counter()

    # 1. 识别验收（优先看当前活跃批次的 recognized/）
    rec_dir = Path(active["recognize_dir"]) if active else (root / "batches" / "_none_")
    rec_stat, rec_contrib = _count_recognition_progress(rec_dir)
    leaderboard.update(rec_contrib)

    # 2. 标框审核（M1 / M2 / M3 / M4 汇总）
    m_stats = {}
    m_total = m_done = 0
    for m in ("m1", "m2", "m3", "m4"):
        st, contrib = _count_annotate_progress(root, m)
        m_stats[m] = st
        m_total += st["total"]
        m_done += st["done"]
        leaderboard.update(contrib)

    # 3. 涂卡审核（移除未展示的 digit 万级扫盘开销）
    choice_stat = _count_choice_or_digit(root, "choice", "manifest.csv")

    tasks = [
        {
            "id": "review",
            "tier": "primary",
            "name": "人工复审",
            "desc": "核对答案、点击改字，按 E 调框，按 D 翻页",
            "guide": "",
            "port": 8904,
            "available": rec_stat["available"],
            "total": rec_stat["total"],
            "done": rec_stat["done"],
            "remaining": rec_stat["remaining"],
            "unit": "页",
            "extra": (
                f"共 {rec_stat.get('total_items', 0)} 题"
                + (f"（另 {rec_stat.get('unmatched_items', 0)} 未配对框）" if rec_stat.get("unmatched_items") else "")
            ) if rec_stat["available"] else "待完成识别",
            "running": bool(services.get("review", {}).get("running")),
        },
        {
            "id": "choice",
            "tier": "secondary",
            "name": "选择题涂卡审核（可选）",
            "desc": "按选项分组核查涂卡，一般无需重训涂卡 CNN",
            "guide": "",
            "port": 8905,
            "available": choice_stat["available"],
            "total": choice_stat["total"],
            "done": choice_stat["done"],
            "remaining": choice_stat["remaining"],
            "unit": "条",
            "extra": "可选 · 涂卡训练用" if choice_stat["available"] else "暂无数据",
            "running": bool(services.get("choice", {}).get("running")),
        },
        {
            "id": "annotate",
            "tier": "secondary",
            "name": "批量标框工具",
            "desc": "批量调整 M1/M2/M3/M4 题框",
            "guide": "",
            "port": 8900,
            "available": m_total > 0,
            "total": m_total,
            "done": m_done,
            "remaining": max(0, m_total - m_done),
            "unit": "张",
            "extra": (
                f"M1 {m_stats['m1']['done']}/{m_stats['m1']['total']} · M2 {m_stats['m2']['done']}/{m_stats['m2']['total']}"
                f" · M3 {m_stats['m3']['done']}/{m_stats['m3']['total']} · M4 {m_stats['m4']['done']}/{m_stats['m4']['total']}"
            ),
            "running": bool(services.get("annotate", {}).get("running")),
        },
    ]

    # 合并在线人员与历史贡献（按称呼+角色去重，避免同一人在本机开多标签页重复出现多个芯片）
    now_ts = time.time()
    seen_online: dict[tuple[str, str], dict] = {}
    for cid, info in list(presence.items()):
        seen_at = float(info.get("seen", 0) or 0)
        if now_ts - seen_at <= 65:
            uname = str(info.get("name") or "成员").strip() or "成员"
            urole = str(info.get("role") or "collaborator")
            key = (uname, urole)
            prev = seen_online.get(key)
            if not prev or seen_at > prev["_seen"]:
                seen_online[key] = {
                    "name": uname,
                    "role": urole,
                    "task": info.get("task") or "总览",
                    "_seen": seen_at,
                }
    online_users = [
        {"name": v["name"], "role": v["role"], "task": v["task"]}
        for v in seen_online.values()
    ]

    people = [
        {"name": name, "count": count}
        for name, count in leaderboard.most_common(20)
    ]

    return {
        "active_batch": active,
        "batches": list_batches(batches_root)[:15],
        "tasks": tasks,
        "online_users": online_users,
        "leaderboard": people,
    }
