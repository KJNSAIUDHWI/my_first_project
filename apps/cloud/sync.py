# -*- coding: utf-8 -*-
"""本机 ⇄ 云端增量推拉同步工具（支持零知识 ChaCha20-Poly1305 静态加密与全量 YOLO 仓库流式同步）：
- 命名冲突守卫：拦截裸 IMG_0001 等与训练库撞名的页名，保证全生命周期 stem 唯一。
- 8904 批次推送：支持端侧加密（同分辨率 .webp.enc + 缩略图 .enc，VPS 硬盘零明文）与明文兼容模式。
- YOLO 全量数据仓库推送（m1~m4 + 可选 choice）：
  - 保留 100% 原分辨率无损原图（加密为 .jpg.enc / .png.enc），连同 log/*.log、splits.csv、manifest.csv、rotation.json、validation_baseline.* 一并增量流式同步；
  - m1 额外同步 1600px 轻量 previews/<stem>.webp.enc，兼顾 8900 网页秒开与 pull --full 原图无损训 YOLO；
  - choice 自动跳过 increments/ 增强缓存目录，仅同步原图与日志。
- 双模式拉取：
  - 默认 pull：秒级拉回云端 .log / feedback.json / results.json 并无损合回本机；
  - pull --full：一键流式拉取全量原图 + 元数据并在本地自动解密还原为无损原图（可断点续传、跨机器/云显卡通用）。
"""
from __future__ import annotations

import concurrent.futures
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from PIL import Image

from apps.cloud import crypto as cloud_crypto
from engine.paths import ROOT, resolve_training_db_dir
from training import box_log

GENERIC_STEM_RE = re.compile(r"^(?:img|dsc|pxl|mmexport|wx_camera|wechat|screenshot|photo|scan|page|p)?[_\-\s]*\d{1,6}$", re.IGNORECASE)
ALL_YOLO_TASKS = ("m1", "m2", "m3", "m4")
ALL_SYNC_TASKS = ("m1", "m2", "m3", "m4", "choice")
_IMG_EXTS = (".jpg", ".jpeg", ".png", ".webp")
_META_FILES = (
    "splits.csv",
    "manifest.csv",
    "progress.csv",
    "rotation.json",
    "validation_baseline.json",
    "validation_baseline.csv",
)
_ROOT_CATALOG_FILES = (
    "catalog.csv",
    "batches_meta.json",
)


def check_naming_collisions(batch_results_path: Path, *, data_root: Path | None = None) -> dict[str, Any]:
    """检查批次内各页 stem 是否存在批内重复、裸数字通用名或与本地 data/m1 训练库重名。"""
    res = json.loads(Path(batch_results_path).read_text(encoding="utf-8"))
    pages = res.get("pages") or []
    seen: dict[str, int] = {}
    dup_in_batch: list[str] = []
    generic_names: list[str] = []
    for p in pages:
        stem = str(p.get("name") or "").strip()
        if not stem:
            continue
        seen[stem] = seen.get(stem, 0) + 1
        if seen[stem] == 2:
            dup_in_batch.append(stem)
        if GENERIC_STEM_RE.match(stem):
            generic_names.append(stem)

    existing_m1: set[str] = set()
    db_root = Path(data_root) if data_root is not None else resolve_training_db_dir()
    m1_imgs = db_root / "m1" / "images"
    if m1_imgs.is_dir():
        existing_m1 = {p.stem for p in m1_imgs.iterdir() if p.is_file()}
    colliding_m1 = sorted(s for s in seen if s in existing_m1)

    return {
        "ok": not dup_in_batch,
        "pages": len(pages),
        "duplicates_in_batch": sorted(dup_in_batch),
        "generic_stems": sorted(set(generic_names)),
        "colliding_with_m1": colliding_m1,
    }


def _encode_dataset_webp_bytes(src_img: Path, *, max_side: int = 1600, quality: int = 78) -> bytes:
    """将图片编码为轻量 WebP 字节（超过 max_side 时等比缩放，供 8900 网页秒开预览）。"""
    buf = io.BytesIO()
    with Image.open(src_img) as im:
        rgb = im.convert("RGB")
        if max_side > 0 and max(rgb.size) > max_side:
            rgb.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        rgb.save(buf, format="WEBP", quality=quality, method=2)
    return buf.getvalue()


def _save_dataset_webp(src_img: Path, dst_webp: Path, *, max_side: int = 1600, quality: int = 78) -> tuple[int, int]:
    """生成 8900 归一化坐标专用 WebP（超过 max_side 时等比缩放，不改纵横比）。"""
    dst_webp.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src_img) as im:
        rgb = im.convert("RGB")
        if max_side > 0 and max(rgb.size) > max_side:
            rgb.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        w, h = rgb.size
        rgb.save(dst_webp, format="WEBP", quality=quality, method=2)
    return w, h


def prepare_batch_staging(
    local_batch_dir: Path,
    staging_dir: Path,
    *,
    batch_id: str | None = None,
    work_mode: str = "grading",
    webp_quality: int = 76,
    jpeg_quality: int = 84,
    data_key: bytes | None = None,
) -> dict[str, Any]:
    """将本地批次整理为云端打包目录；提供 data_key 时仅产出加密 .enc 图像（VPS 硬盘零明文）。"""
    src_batch = Path(local_batch_dir).resolve()
    rec_src = src_batch / "recognized" if (src_batch / "recognized" / "results.json").is_file() else src_batch
    if not (rec_src / "results.json").is_file() or not (rec_src / "manifest.json").is_file():
        raise FileNotFoundError(f"批次缺少 recognized/results.json 或 manifest.json：{src_batch}")

    bid = str(batch_id or src_batch.name).strip()
    out_batch = Path(staging_dir) / "batches" / bid
    out_rec = out_batch / "recognized"
    out_rec.mkdir(parents=True, exist_ok=True)

    (out_batch / "cloud_batch_meta.json").write_text(
        json.dumps(
            {
                "batch_id": bid,
                "work_mode": work_mode if work_mode in ("grading", "iteration") else "grading",
                "encrypted": bool(data_key is not None),
                "pushed_at": datetime.now().isoformat(timespec="seconds"),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    for extra in ("exam_schema.json", "schema.json"):
        if (src_batch / extra).is_file():
            shutil.copy2(src_batch / extra, out_batch / extra)
        if (rec_src / extra).is_file():
            shutil.copy2(rec_src / extra, out_rec / extra)

    for fname in ("manifest.json", "results.json", "feedback.json", "benchmark_live.json"):
        p = rec_src / fname
        if p.is_file():
            shutil.copy2(p, out_rec / fname)

    if (rec_src / "pages").is_dir():
        shutil.copytree(rec_src / "pages", out_rec / "pages", dirs_exist_ok=True)

    if (rec_src / "vendor").is_dir():
        shutil.copytree(rec_src / "vendor", out_rec / "vendor", dirs_exist_ok=True)

    imgs_src = rec_src / "images"
    imgs_dst = out_rec / "images"
    imgs_dst.mkdir(parents=True, exist_ok=True)
    orig_bytes = 0
    staged_bytes = 0
    img_count = 0
    if imgs_src.is_dir():
        for p in sorted(imgs_src.iterdir()):
            if not p.is_file():
                continue
            ext = p.suffix.lower()
            orig_bytes += p.stat().st_size
            if p.name.endswith("_thumb.jpg"):
                if data_key is not None:
                    enc = cloud_crypto.encrypt_bytes(p.read_bytes(), data_key)
                    dst = imgs_dst / (p.name + cloud_crypto.ENC_SUFFIX)
                    dst.write_bytes(enc)
                    staged_bytes += len(enc)
                else:
                    dst = imgs_dst / p.name
                    shutil.copy2(p, dst)
                    staged_bytes += dst.stat().st_size
            elif ext in (".jpg", ".jpeg", ".png"):
                img_count += 1
                with Image.open(p) as im:
                    rgb = im.convert("RGB")
                    if data_key is not None:
                        # 零知识加密模式：仅上传同像素分辨率加密 WebP，绝不向 VPS 写入任何明文图像
                        buf = io.BytesIO()
                        rgb.save(buf, format="WEBP", quality=webp_quality, method=2)
                        enc = cloud_crypto.encrypt_bytes(buf.getvalue(), data_key)
                        dst_enc = imgs_dst / (p.with_suffix(".webp").name + cloud_crypto.ENC_SUFFIX)
                        dst_enc.write_bytes(enc)
                        staged_bytes += len(enc)
                    else:
                        dst_jpg = imgs_dst / p.name
                        if ext == ".png":
                            rgb.save(dst_jpg, format="PNG", optimize=True)
                        else:
                            rgb.save(dst_jpg, format="JPEG", quality=jpeg_quality, optimize=True, progressive=True)
                        dst_webp = imgs_dst / p.with_suffix(".webp").name
                        rgb.save(dst_webp, format="WEBP", quality=webp_quality, method=2)
                        staged_bytes += dst_jpg.stat().st_size + dst_webp.stat().st_size

    return {
        "batch_id": bid,
        "images": img_count,
        "encrypted": bool(data_key is not None),
        "orig_mb": round(orig_bytes / 1e6, 2),
        "staged_mb": round(staged_bytes / 1e6, 2),
    }


def prepare_dataset_staging(
    local_data_root: Path,
    task: str,
    staging_dir: Path,
    *,
    existing_remote_stems: set[str] | None = None,
    existing_remote_previews: set[str] | None = None,
    max_side: int = 1600,
    webp_quality: int = 78,
    limit: int = 0,
    keep_originals: bool = True,
    data_key: bytes | None = None,
) -> dict[str, Any]:
    """将本地 data/<task> 整理为云端增量打包目录：
    - keep_originals=True（默认）：保留 100% 无损原图用于全量 YOLO 仓库与 pull --full；
      若 task == 'm1'，额外产出 previews/<stem>.webp(.enc) 供 8900 网页秒开。
    - data_key 不为空时所有图像以 ChaCha20-Poly1305 加密为 .enc。
    - 完整同步 log/*.log 与 splits.csv / manifest.csv / rotation.json / validation_baseline.*。
    """
    src_task = Path(local_data_root).resolve() / task
    src_imgs = src_task / "images"
    src_logs = src_task / "log"
    if not src_imgs.is_dir():
        raise FileNotFoundError(f"训练库目录不存在：{src_imgs}")

    out_task = Path(staging_dir) / "data" / task
    out_imgs = out_task / "images"
    out_logs = out_task / "log"
    out_imgs.mkdir(parents=True, exist_ok=True)
    out_logs.mkdir(parents=True, exist_ok=True)
    out_prev = out_task / "previews"
    needs_preview = keep_originals and task == "m1"
    if needs_preview:
        out_prev.mkdir(parents=True, exist_ok=True)

    remote_stems = set(existing_remote_stems or set())
    remote_previews = set(existing_remote_previews or set())
    eff_max_side = max_side if task == "m1" else 0

    all_imgs = sorted(p for p in src_imgs.iterdir() if p.is_file() and p.suffix.lower() in _IMG_EXTS)
    if limit and limit > 0:
        all_imgs = all_imgs[: int(limit)]

    uploaded_imgs = 0
    uploaded_previews = 0
    skipped_imgs = 0
    uploaded_logs = 0
    orig_bytes = 0
    staged_bytes = 0

    selected_stems: set[str] = set()
    for p in all_imgs:
        stem = p.stem
        selected_stems.add(stem)
        if stem not in remote_stems:
            raw_bytes = p.read_bytes()
            orig_bytes += len(raw_bytes)
            if keep_originals:
                if data_key is not None:
                    enc = cloud_crypto.encrypt_bytes(raw_bytes, data_key)
                    dst = out_imgs / (p.name + cloud_crypto.ENC_SUFFIX)
                    dst.write_bytes(enc)
                    staged_bytes += len(enc)
                else:
                    dst = out_imgs / p.name
                    shutil.copy2(p, dst)
                    staged_bytes += dst.stat().st_size
            else:
                webp_bytes = _encode_dataset_webp_bytes(p, max_side=eff_max_side, quality=webp_quality)
                if data_key is not None:
                    enc = cloud_crypto.encrypt_bytes(webp_bytes, data_key)
                    dst = out_imgs / f"{stem}.webp{cloud_crypto.ENC_SUFFIX}"
                    dst.write_bytes(enc)
                    staged_bytes += len(enc)
                else:
                    dst = out_imgs / f"{stem}.webp"
                    dst.write_bytes(webp_bytes)
                    staged_bytes += len(webp_bytes)
            uploaded_imgs += 1
        else:
            skipped_imgs += 1

        if needs_preview and stem not in remote_previews:
            webp_bytes = _encode_dataset_webp_bytes(p, max_side=max_side, quality=webp_quality)
            if data_key is not None:
                enc = cloud_crypto.encrypt_bytes(webp_bytes, data_key)
                dst_p = out_prev / f"{stem}.webp{cloud_crypto.ENC_SUFFIX}"
                dst_p.write_bytes(enc)
                staged_bytes += len(enc)
            else:
                dst_p = out_prev / f"{stem}.webp"
                dst_p.write_bytes(webp_bytes)
                staged_bytes += len(webp_bytes)
            uploaded_previews += 1

    if src_logs.is_dir():
        for stem in sorted(selected_stems):
            lp = src_logs / f"{stem}.log"
            if lp.is_file():
                dst_lp = out_logs / lp.name
                shutil.copy2(lp, dst_lp)
                staged_bytes += dst_lp.stat().st_size
                uploaded_logs += 1

    for mf in _META_FILES:
        mp = src_task / mf
        if mp.is_file():
            dst_m = out_task / mf
            shutil.copy2(mp, dst_m)
            staged_bytes += dst_m.stat().st_size

    src_data_root = Path(local_data_root).resolve()
    out_data_root = Path(staging_dir) / "data"
    for cf in _ROOT_CATALOG_FILES:
        cp = src_data_root / cf
        if cp.is_file():
            dst_c = out_data_root / cf
            shutil.copy2(cp, dst_c)
            staged_bytes += dst_c.stat().st_size

    return {
        "task": task,
        "selected": len(selected_stems),
        "uploaded_images": uploaded_imgs,
        "uploaded_previews": uploaded_previews,
        "skipped_existing_images": skipped_imgs,
        "uploaded_logs": uploaded_logs,
        "keep_originals": bool(keep_originals),
        "encrypted": bool(data_key is not None),
        "orig_mb": round(orig_bytes / 1e6, 2),
        "staged_mb": round(staged_bytes / 1e6, 2),
    }


# ---------------- 无损合并原语（Pull 回本机） ----------------
def _canonical_event_key(line: str) -> str:
    s = line.strip()
    if not s:
        return ""
    try:
        obj = json.loads(s)
        return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except Exception:
        return s


def merge_log_file(local_log: Path, remote_log: Path) -> dict[str, Any]:
    """追加式无损合并单张训练图的 .log：保留本机全部历史，按事件规范指纹去重后追加远端新增行。"""
    local_lines = (
        [ln.strip() for ln in local_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if local_log.is_file()
        else []
    )
    remote_lines = (
        [ln.strip() for ln in remote_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if remote_log.is_file()
        else []
    )
    seen = {_canonical_event_key(ln) for ln in local_lines}
    added: list[str] = []
    for ln in remote_lines:
        key = _canonical_event_key(ln)
        if key and key not in seen:
            seen.add(key)
            added.append(ln)

    if not added:
        return {"changed": False, "added_events": 0}

    local_log.parent.mkdir(parents=True, exist_ok=True)
    merged = local_lines + added
    tmp = local_log.with_suffix(".log.tmp")
    tmp.write_text("\n".join(merged) + "\n", encoding="utf-8")
    os.replace(tmp, local_log)
    return {"changed": True, "added_events": len(added)}


def merge_dataset_logs(local_data_root: Path, remote_task_dir: Path, task: str) -> dict[str, Any]:
    """将拉回的远端 data/<task>/log/*.log 与 rotation.json 无损合回本机并重建 progress.csv。"""
    local_root = Path(local_data_root).resolve()
    local_log_dir = local_root / task / "log"
    remote_log_dir = Path(remote_task_dir) / "log"
    files_updated = 0
    events_added = 0
    if remote_log_dir.is_dir():
        for rp in sorted(remote_log_dir.glob("*.log")):
            res = merge_log_file(local_log_dir / rp.name, rp)
            if res["changed"]:
                files_updated += 1
                events_added += res["added_events"]

    r_rot_p = Path(remote_task_dir) / "rotation.json"
    if r_rot_p.is_file():
        l_rot_p = local_root / task / "rotation.json"
        try:
            l_rot = json.loads(l_rot_p.read_text(encoding="utf-8")) if l_rot_p.is_file() else {}
            r_rot = json.loads(r_rot_p.read_text(encoding="utf-8"))
            if isinstance(l_rot, dict) and isinstance(r_rot, dict):
                l_rot.update(r_rot)
                tmp = l_rot_p.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(l_rot, ensure_ascii=False, indent=1), encoding="utf-8")
                os.replace(tmp, l_rot_p)
        except Exception:
            pass

    if files_updated > 0 and task in ALL_YOLO_TASKS:
        box_log.rebuild_progress(task, data_root=local_root)
    return {"task": task, "files_updated": files_updated, "events_added": events_added}


def merge_feedback_json(local_fb_path: Path, remote_fb_path: Path) -> dict[str, Any]:
    """按条目 updated_at 时间戳无损合并 8904 feedback.json，合并前自动保存 .bak 备份。"""
    if not remote_fb_path.is_file():
        return {"changed": False, "updated_items": 0}
    remote = json.loads(remote_fb_path.read_text(encoding="utf-8"))
    if not local_fb_path.is_file():
        local_fb_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(remote_fb_path, local_fb_path)
        return {"changed": True, "updated_items": len((remote.get("items") or {}))}

    local = json.loads(local_fb_path.read_text(encoding="utf-8"))
    l_items = dict(local.get("items") or {})
    r_items = dict(remote.get("items") or {})
    updated = 0
    for k, rv in r_items.items():
        if not isinstance(rv, dict):
            continue
        lv = l_items.get(k)
        if not isinstance(lv, dict):
            l_items[k] = rv
            updated += 1
            continue
        l_ts = str(lv.get("updated_at") or "")
        r_ts = str(rv.get("updated_at") or "")
        if r_ts >= l_ts and rv != lv:
            l_items[k] = rv
            updated += 1

    if not updated:
        return {"changed": False, "updated_items": 0}

    bak = local_fb_path.with_suffix(".json.bak")
    shutil.copy2(local_fb_path, bak)
    local["items"] = l_items
    local["revision"] = max(int(local.get("revision") or 0), int(remote.get("revision") or 0)) + 1
    local["updated_at"] = datetime.now().isoformat(timespec="seconds")
    tmp = local_fb_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(local, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, local_fb_path)
    return {"changed": True, "updated_items": updated, "backup": str(bak)}


def merge_results_json(local_res_path: Path, remote_res_path: Path) -> dict[str, Any]:
    """合并云端 8904 对单页 boxes / items 的修改回本机 results.json，严格保留本机 source 路径。"""
    if not remote_res_path.is_file() or not local_res_path.is_file():
        return {"changed": False, "updated_pages": 0}
    local = json.loads(local_res_path.read_text(encoding="utf-8"))
    remote = json.loads(remote_res_path.read_text(encoding="utf-8"))
    r_pages = {p.get("id"): p for p in (remote.get("pages") or []) if isinstance(p, dict) and p.get("id")}
    updated_pages = 0
    for lp in (local.get("pages") or []):
        pid = lp.get("id")
        rp = r_pages.get(pid)
        if not rp:
            continue
        changed_this = False
        if rp.get("boxes") != lp.get("boxes"):
            lp["boxes"] = rp.get("boxes")
            changed_this = True
        if rp.get("items") != lp.get("items"):
            lp["items"] = rp.get("items")
            changed_this = True
        if changed_this:
            updated_pages += 1

    if not updated_pages:
        return {"changed": False, "updated_pages": 0}

    bak = local_res_path.with_suffix(".json.bak")
    shutil.copy2(local_res_path, bak)
    tmp = local_res_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(local, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, local_res_path)
    return {"changed": True, "updated_pages": updated_pages, "backup": str(bak)}


# ---------------- SSH 流式传输与零知识密钥管理 ----------------
def _run_ssh(ssh_target: str, remote_cmd: str, *, stdin_bytes: bytes | None = None, check: bool = True) -> subprocess.CompletedProcess:
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", ssh_target, remote_cmd]
    return subprocess.run(cmd, input=stdin_bytes, capture_output=True, check=check)


def _stream_dir_to_remote(local_dir: Path, ssh_target: str, remote_dir: str) -> int:
    """将临时小目录流式打包经 SSH 解压到远端目录（免疫中文文件名乱码）。"""
    total_bytes = 0
    files = sorted(p for p in local_dir.rglob("*") if p.is_file())
    if not files:
        return 0
    remote_cmd = f"mkdir -p '{remote_dir}' && tar -xf - -C '{remote_dir}'"
    proc = subprocess.Popen(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", ssh_target, remote_cmd],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None
    try:
        with tarfile.open(fileobj=proc.stdin, mode="w|") as tf:
            for p in files:
                tf.add(p, arcname=p.relative_to(local_dir).as_posix())
                total_bytes += p.stat().st_size
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
    _, err = proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"SSH 流式推送失败：{err.decode('utf-8', errors='replace').strip()}")
    return total_bytes


def _stream_payload_chunk(
    items: list[tuple[str, bytes]],
    ssh_target: str,
    remote_dir: str,
) -> int:
    """将一批 (相对路径, 字节内容) 通过真流式 tar 管道写入远端目录（内存仅占单批体积）。"""
    if not items:
        return 0
    sent = 0
    remote_cmd = f"mkdir -p '{remote_dir}' && tar -xf - -C '{remote_dir}'"
    proc = subprocess.Popen(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", ssh_target, remote_cmd],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None
    try:
        with tarfile.open(fileobj=proc.stdin, mode="w|") as tf:
            for rel_posix, data in items:
                ti = tarfile.TarInfo(name=rel_posix)
                ti.size = len(data)
                ti.mtime = int(datetime.now().timestamp())
                tf.addfile(ti, io.BytesIO(data))
                sent += len(data)
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
    _, err = proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"SSH 分块流式推送失败：{err.decode('utf-8', errors='replace').strip()}")
    return sent


def _fetch_remote_subpath_to_local(ssh_target: str, remote_root: str, rel_subpath: str, local_dst: Path) -> bool:
    """从远端流式打包下载指定相对路径（仅拉 JSON / .log / 元数据）。"""
    remote_cmd = f"if [ -e '{remote_root}/{rel_subpath}' ]; then tar -cf - -C '{remote_root}' '{rel_subpath}'; fi"
    res = _run_ssh(ssh_target, remote_cmd, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"SSH 拉取失败：{res.stderr.decode('utf-8', errors='replace').strip()}")
    if not res.stdout:
        return False
    local_dst.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(res.stdout), mode="r:*") as tf:
        for member in tf.getmembers():
            mpath = Path(member.name)
            if mpath.is_absolute() or ".." in mpath.parts:
                continue
            tf.extract(member, path=local_dst)
    return True


def _probe_remote_files(ssh_target: str, remote_dir: str) -> list[str]:
    """列出远端目录下的直接文件名（空或不存在返回空列表）。"""
    cmd = f"if [ -d '{remote_dir}' ]; then ls -1A '{remote_dir}'; fi"
    res = _run_ssh(ssh_target, cmd, check=False)
    if res.returncode != 0:
        return []
    return [ln.strip() for ln in res.stdout.decode("utf-8", errors="replace").splitlines() if ln.strip()]


def fetch_remote_crypto_meta(ssh_target: str, remote_root: str) -> dict[str, Any]:
    """读取远端 cloud_config.json 中的公开 KDF 参数与加密信封（不含任何明文密钥）。"""
    py = (
        f"import json, pathlib; p=pathlib.Path('{remote_root}')/'cloud_config.json'; "
        f"d=json.loads(p.read_text('utf-8')) if p.is_file() else {{}}; "
        f"out={{k: d.get(k) for k in ('crypto_enabled','kdf_salt','kdf_iters','admin_envelope','collab_envelope')}}; "
        f"print(json.dumps(out, ensure_ascii=False))"
    )
    res = _run_ssh(ssh_target, f"/opt/autograde-venv/bin/python -c {json.dumps(py)}", check=False)
    if res.returncode != 0:
        raise RuntimeError(f"读取远端加密配置失败：{res.stderr.decode('utf-8', errors='replace').strip()}")
    return json.loads(res.stdout.decode("utf-8", errors="replace").strip() or "{}")


def unlock_remote_data_key(ssh_target: str, remote_root: str, passcode: str | None) -> bytes | None:
    """若远端已启用零知识加密，用本地口令现场拆开信封返回 32 字节 data_key；未启用则返回 None。"""
    meta = fetch_remote_crypto_meta(ssh_target, remote_root)
    if not meta.get("crypto_enabled"):
        return None
    pw = str(passcode or "").strip()
    if not pw:
        raise ValueError("远端已启用零知识加密，请通过 --passcode 或环境变量 AUTOGRADE_CLOUD_PASSCODE 提供口令以本地解封密钥")
    kdf_salt = str(meta.get("kdf_salt") or "")
    kdf_iters = int(meta.get("kdf_iters") or cloud_crypto.DEFAULT_KDF_ITERS)
    _, unlock_key = cloud_crypto.derive_passcode_keys(pw, kdf_salt, kdf_iters)
    for field in ("admin_envelope", "collab_envelope"):
        env = str(meta.get(field) or "").strip()
        if not env:
            continue
        try:
            return cloud_crypto.open_key_envelope(env, unlock_key)
        except Exception:
            continue
    raise ValueError("提供的口令无法解开云端密钥信封，请确认管理员或协作者口令正确")


def enable_crypto_remote(
    ssh_target: str,
    remote_root: str,
    *,
    admin_code: str,
    collab_code: str,
    app_dir: str = "/opt/autograde-app",
    venv_python: str = "/opt/autograde-venv/bin/python",
    kdf_iters: int = cloud_crypto.DEFAULT_KDF_ITERS,
) -> dict[str, Any]:
    """在本地生成随机 data_key 与双角色零知识信封，仅把哈希令牌与信封写入远端（VPS 永不接触明文口令与 data_key）。"""
    if not str(admin_code or "").strip() or not str(collab_code or "").strip():
        raise ValueError("启用零知识加密必须同时提供管理员口令与协作者口令")
    bundle = cloud_crypto.build_zero_knowledge_bundle(
        admin_code=admin_code.strip(),
        collab_code=collab_code.strip(),
        kdf_iters=kdf_iters,
    )
    py = (
        f"import json, sys; from pathlib import Path; "
        f"sys.path.insert(0, {app_dir!r}); "
        f"from apps.cloud.auth import CloudAuthStore; "
        f"b=json.load(sys.stdin); "
        f"res=CloudAuthStore(Path({remote_root!r})).configure_zero_knowledge(**b); "
        f"print(json.dumps(res, ensure_ascii=False))"
    )
    res = _run_ssh(
        ssh_target,
        f"{venv_python} -c {json.dumps(py)}",
        stdin_bytes=json.dumps(bundle, ensure_ascii=False).encode("utf-8"),
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"启用远端零知识加密失败：{res.stderr.decode('utf-8', errors='replace').strip()}")
    return json.loads(res.stdout.decode("utf-8", errors="replace").strip() or "{}")


def push_batch_remote(
    ssh_target: str,
    remote_root: str,
    local_batch_dir: Path,
    *,
    batch_id: str | None = None,
    work_mode: str = "grading",
    publish: bool = False,
    allow_collisions: bool = False,
    data_key: bytes | None = None,
) -> dict[str, Any]:
    src = Path(local_batch_dir).resolve()
    rec_res = (src / "recognized" / "results.json") if (src / "recognized" / "results.json").is_file() else (src / "results.json")
    guard = check_naming_collisions(rec_res)
    if not guard["ok"] and not allow_collisions:
        raise ValueError(f"批内存在重复页名：{guard['duplicates_in_batch']}，请先规范命名或加 --force-names")

    with tempfile.TemporaryDirectory(prefix="ag_push_batch_") as td:
        stage = Path(td)
        info = prepare_batch_staging(src, stage, batch_id=batch_id, work_mode=work_mode, data_key=data_key)
        # 若切换为加密模式，先清除远端同批次可能残留的旧明文图，确保硬盘零明文
        if data_key is not None:
            bid_clean = info["batch_id"]
            rm_cmd = f"rm -rf '{remote_root}/batches/{bid_clean}/recognized/images'"
            _run_ssh(ssh_target, rm_cmd, check=False)
        sent_bytes = _stream_dir_to_remote(stage, ssh_target, remote_root)
        info["transferred_mb"] = round(sent_bytes / 1e6, 2)
        info["naming_check"] = guard

    if publish:
        bid = info["batch_id"]
        py_pub = (
            f"import json, pathlib; p=pathlib.Path('{remote_root}')/'cloud_state.json'; "
            f"d=json.loads(p.read_text('utf-8')) if p.is_file() else {{}}; "
            f"arr=sorted(set(d.get('published_batches') or []) | {{{bid!r}}}); "
            f"d['published_batches']=arr; p.write_text(json.dumps(d, ensure_ascii=False, indent=2), 'utf-8')"
        )
        _run_ssh(ssh_target, f"/opt/autograde-venv/bin/python -c {json.dumps(py_pub)}")
        info["published"] = True
    return info


def push_task_remote(
    ssh_target: str,
    remote_root: str,
    task: str,
    *,
    local_data_root: Path | None = None,
    publish: bool = False,
    limit: int = 0,
    keep_originals: bool = True,
    data_key: bytes | None = None,
    chunk_bytes: int = 16_000_000,
    chunk_files: int = 800,
    workers: int = 4,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """流式分块增量推送 YOLO 训练库（支持多路并发 SSH 流、3.8GB 全量原图 + m1 轻量预览 + 全套元数据 + 断点续传）。"""
    if task not in ALL_SYNC_TASKS:
        raise ValueError(f"不支持的任务名：{task}")
    db_root = Path(local_data_root) if local_data_root is not None else resolve_training_db_dir()
    src_task = db_root / task
    src_imgs = src_task / "images"
    src_logs = src_task / "log"
    if not src_imgs.is_dir():
        raise FileNotFoundError(f"训练库目录不存在：{src_imgs}")

    want_enc = data_key is not None
    # 探测远端已有图片（区分密文与明文，避免密文推送被旧明文误跳过）
    remote_img_files = _probe_remote_files(ssh_target, f"{remote_root}/data/{task}/images")
    existing_stems = {
        cloud_crypto.logical_image_stem(f)
        for f in remote_img_files
        if (f.lower().endswith(cloud_crypto.ENC_SUFFIX) if want_enc else not f.lower().endswith(cloud_crypto.ENC_SUFFIX))
    }
    needs_preview = keep_originals and task == "m1"
    existing_previews: set[str] = set()
    if needs_preview:
        remote_prev_files = _probe_remote_files(ssh_target, f"{remote_root}/data/{task}/previews")
        existing_previews = {
            cloud_crypto.logical_image_stem(f)
            for f in remote_prev_files
            if (f.lower().endswith(cloud_crypto.ENC_SUFFIX) if want_enc else not f.lower().endswith(cloud_crypto.ENC_SUFFIX))
        }

    all_imgs = sorted(p for p in src_imgs.iterdir() if p.is_file() and p.suffix.lower() in _IMG_EXTS)
    if limit and limit > 0:
        all_imgs = all_imgs[: int(limit)]

    buf: list[tuple[str, bytes]] = []
    buf_size = 0
    total_sent = 0
    chunks_sent = 0
    uploaded_imgs = 0
    uploaded_previews = 0
    skipped_imgs = 0
    uploaded_logs = 0
    orig_bytes = 0
    max_workers = max(1, min(6, int(workers or 1)))
    pending_futs: list[tuple[concurrent.futures.Future, int, str]] = []
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) if max_workers > 1 else None

    def _drain_one(block_all: bool = False) -> None:
        nonlocal total_sent, chunks_sent
        while pending_futs and (block_all or len(pending_futs) >= max_workers):
            fut, img_mark, tag = pending_futs.pop(0)
            total_sent += int(fut.result())
            chunks_sent += 1
            if progress_cb:
                progress_cb(f"[{task}] 已并发同步分块 #{chunks_sent}（累计 {total_sent / 1e6:.1f} MB，图 {img_mark}/{len(all_imgs)}）{tag}")

    def _flush(tag: str = "") -> None:
        nonlocal buf, buf_size, total_sent, chunks_sent
        if not buf:
            return
        chunk_payload = buf
        buf = []
        buf_size = 0
        if pool is not None:
            _drain_one(block_all=False)
            fut = pool.submit(_stream_payload_chunk, chunk_payload, ssh_target, remote_root)
            pending_futs.append((fut, uploaded_imgs + skipped_imgs, tag))
        else:
            total_sent += _stream_payload_chunk(chunk_payload, ssh_target, remote_root)
            chunks_sent += 1
            if progress_cb:
                progress_cb(f"[{task}] 已流式同步分块 #{chunks_sent}（累计 {total_sent / 1e6:.1f} MB，图 {uploaded_imgs + skipped_imgs}/{len(all_imgs)}）{tag}")

    def _enqueue(rel_posix: str, payload: bytes) -> None:
        nonlocal buf_size
        buf.append((rel_posix, payload))
        buf_size += len(payload)
        if buf_size >= chunk_bytes or len(buf) >= chunk_files:
            _flush()

    selected_stems: set[str] = set()
    try:
        for p in all_imgs:
            stem = p.stem
            selected_stems.add(stem)
            if stem not in existing_stems:
                raw = p.read_bytes()
                orig_bytes += len(raw)
                if keep_originals:
                    out_bytes = cloud_crypto.encrypt_bytes(raw, data_key) if data_key is not None else raw
                    out_name = p.name + (cloud_crypto.ENC_SUFFIX if data_key is not None else "")
                else:
                    webp = _encode_dataset_webp_bytes(p, max_side=1600 if task == "m1" else 0, quality=78)
                    out_bytes = cloud_crypto.encrypt_bytes(webp, data_key) if data_key is not None else webp
                    out_name = f"{stem}.webp" + (cloud_crypto.ENC_SUFFIX if data_key is not None else "")
                _enqueue(f"data/{task}/images/{out_name}", out_bytes)
                uploaded_imgs += 1
            else:
                skipped_imgs += 1

            if needs_preview and stem not in existing_previews:
                webp = _encode_dataset_webp_bytes(p, max_side=1600, quality=78)
                p_bytes = cloud_crypto.encrypt_bytes(webp, data_key) if data_key is not None else webp
                p_name = f"{stem}.webp" + (cloud_crypto.ENC_SUFFIX if data_key is not None else "")
                _enqueue(f"data/{task}/previews/{p_name}", p_bytes)
                uploaded_previews += 1

        # 同步标注日志与 YOLO 全套元数据（splits.csv / manifest.csv / validation_baseline.* 等）
        if src_logs.is_dir():
            for stem in sorted(selected_stems):
                lp = src_logs / f"{stem}.log"
                if lp.is_file():
                    _enqueue(f"data/{task}/log/{lp.name}", lp.read_bytes())
                    uploaded_logs += 1

        for mf in _META_FILES:
            mp = src_task / mf
            if mp.is_file():
                _enqueue(f"data/{task}/{mf}", mp.read_bytes())

        for cf in _ROOT_CATALOG_FILES:
            cp = db_root / cf
            if cp.is_file():
                _enqueue(f"data/{cf}", cp.read_bytes())

        _flush("（完成）")
        if pool is not None:
            _drain_one(block_all=True)
    finally:
        if pool is not None:
            pool.shutdown(wait=True)

    # 若以加密模式推送，顺手清理远端可能残留的同名旧明文图片
    if want_enc and uploaded_imgs > 0:
        clean_cmd = (
            f"find '{remote_root}/data/{task}/images' -maxdepth 1 -type f "
            f"\\( -iname '*.jpg' -o -iname '*.jpeg' -o -iname '*.png' -o -iname '*.webp' \\) -delete"
        )
        _run_ssh(ssh_target, clean_cmd, check=False)

    if task in ALL_YOLO_TASKS:
        rebuild_cmd = (
            f"cd /opt/autograde-app && /opt/autograde-venv/bin/python -c "
            f"\"from pathlib import Path; from training import box_log; "
            f"box_log.rebuild_progress('{task}', data_root=Path('{remote_root}')/'data')\""
        )
        _run_ssh(ssh_target, rebuild_cmd, check=False)

    info: dict[str, Any] = {
        "task": task,
        "selected": len(selected_stems),
        "uploaded_images": uploaded_imgs,
        "uploaded_previews": uploaded_previews,
        "skipped_existing_images": skipped_imgs,
        "uploaded_logs": uploaded_logs,
        "keep_originals": bool(keep_originals),
        "encrypted": want_enc,
        "chunks_sent": chunks_sent,
        "orig_mb": round(orig_bytes / 1e6, 2),
        "transferred_mb": round(total_sent / 1e6, 2),
    }
    if publish and task in ALL_YOLO_TASKS:
        py_pub = (
            f"import json, pathlib; p=pathlib.Path('{remote_root}')/'cloud_state.json'; "
            f"d=json.loads(p.read_text('utf-8')) if p.is_file() else {{}}; "
            f"arr=sorted(set(d.get('published_tasks') or []) | {{{task!r}}}); "
            f"d['published_tasks']=arr; p.write_text(json.dumps(d, ensure_ascii=False, indent=2), 'utf-8')"
        )
        _run_ssh(ssh_target, f"/opt/autograde-venv/bin/python -c {json.dumps(py_pub)}")
        info["published"] = True
    return info


def pull_batch_remote(ssh_target: str, remote_root: str, batch_id: str, local_batch_dir: Path) -> dict[str, Any]:
    local_rec = Path(local_batch_dir).resolve()
    if (local_rec / "recognized").is_dir():
        local_rec = local_rec / "recognized"
    with tempfile.TemporaryDirectory(prefix="ag_pull_batch_") as td:
        tmp = Path(td)
        got_fb = _fetch_remote_subpath_to_local(ssh_target, remote_root, f"batches/{batch_id}/recognized/feedback.json", tmp)
        got_res = _fetch_remote_subpath_to_local(ssh_target, remote_root, f"batches/{batch_id}/recognized/results.json", tmp)
        fb_m = merge_feedback_json(local_rec / "feedback.json", tmp / "batches" / batch_id / "recognized" / "feedback.json") if got_fb else {"changed": False, "updated_items": 0}
        res_m = merge_results_json(local_rec / "results.json", tmp / "batches" / batch_id / "recognized" / "results.json") if got_res else {"changed": False, "updated_pages": 0}
        return {"batch_id": batch_id, "feedback": fb_m, "results": res_m}


def pull_task_remote(
    ssh_target: str,
    remote_root: str,
    task: str,
    *,
    local_data_root: Path | None = None,
    full: bool = False,
    data_key: bytes | None = None,
    chunk_files: int = 160,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """拉取云端训练库：
    - full=False（默认）：秒级拉回 .log 与 rotation.json 并无损合回本机；
    - full=True（一键拉取 YOLO 数据集）：增量流式下载全部原图（自动本地解密 .enc 还原为原始 .jpg/.png）+ 全部元数据与日志。
    """
    if task not in ALL_SYNC_TASKS:
        raise ValueError(f"不支持的任务名：{task}")
    db_root = Path(local_data_root) if local_data_root is not None else resolve_training_db_dir()
    local_task = db_root / task
    local_imgs = local_task / "images"

    downloaded_imgs = 0
    skipped_local_imgs = 0
    downloaded_bytes = 0
    meta_synced = 0

    if full:
        local_imgs.mkdir(parents=True, exist_ok=True)
        local_existing = {p.stem for p in local_imgs.iterdir() if p.is_file() and p.suffix.lower() in _IMG_EXTS}
        remote_files = _probe_remote_files(ssh_target, f"{remote_root}/data/{task}/images")
        missing_remote: list[str] = []
        for fname in sorted(remote_files):
            if cloud_crypto.logical_image_ext(fname) not in _IMG_EXTS:
                continue
            stem = cloud_crypto.logical_image_stem(fname)
            if stem in local_existing:
                skipped_local_imgs += 1
                continue
            missing_remote.append(f"data/{task}/images/{fname}")

        for idx in range(0, len(missing_remote), max(1, int(chunk_files))):
            batch_rels = missing_remote[idx : idx + max(1, int(chunk_files))]
            rel_payload = ("\n".join(batch_rels) + "\n").encode("utf-8")
            remote_cmd = f"tar -cf - -C '{remote_root}' -T -"
            proc = subprocess.Popen(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", ssh_target, remote_cmd],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            assert proc.stdin is not None and proc.stdout is not None
            try:
                proc.stdin.write(rel_payload)
                proc.stdin.close()
                with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
                    for member in tf:
                        if not member.isfile():
                            continue
                        fobj = tf.extractfile(member)
                        if fobj is None:
                            continue
                        raw = fobj.read()
                        downloaded_bytes += len(raw)
                        bname = Path(member.name).name
                        if bname.lower().endswith(cloud_crypto.ENC_SUFFIX):
                            if data_key is None:
                                raise ValueError("远端图像为 .enc 加密格式，请提供 --passcode 解密还原")
                            plain = cloud_crypto.decrypt_bytes(raw, data_key)
                            out_name = cloud_crypto.strip_enc_suffix(bname)
                        else:
                            plain = raw
                            out_name = bname
                        dst = local_imgs / out_name
                        tmp = dst.with_suffix(dst.suffix + ".tmp")
                        tmp.write_bytes(plain)
                        os.replace(tmp, dst)
                        downloaded_imgs += 1
            finally:
                _, err = proc.communicate()
                if proc.returncode != 0:
                    raise RuntimeError(f"流式下载远端图片失败：{err.decode('utf-8', errors='replace').strip()}")
            if progress_cb:
                progress_cb(f"[{task}] 已拉取解密 {downloaded_imgs}/{len(missing_remote)} 张原图（{downloaded_bytes / 1e6:.1f} MB）")

        # 同步 YOLO 划分与基线元数据（不覆盖已存在的本机非空文件除非本地缺失）
        with tempfile.TemporaryDirectory(prefix=f"ag_pull_meta_{task}_") as td_m:
            tmp_m = Path(td_m)
            for mf in ("splits.csv", "manifest.csv", "validation_baseline.json", "validation_baseline.csv"):
                if _fetch_remote_subpath_to_local(ssh_target, remote_root, f"data/{task}/{mf}", tmp_m):
                    src_m = tmp_m / "data" / task / mf
                    dst_m = local_task / mf
                    if src_m.is_file() and not dst_m.is_file():
                        dst_m.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src_m, dst_m)
                        meta_synced += 1
            for cf in _ROOT_CATALOG_FILES:
                if _fetch_remote_subpath_to_local(ssh_target, remote_root, f"data/{cf}", tmp_m):
                    src_c = tmp_m / "data" / cf
                    dst_c = db_root / cf
                    if src_c.is_file() and not dst_c.is_file():
                        dst_c.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src_c, dst_c)
                        meta_synced += 1

    with tempfile.TemporaryDirectory(prefix=f"ag_pull_{task}_") as td:
        tmp = Path(td)
        got_log = _fetch_remote_subpath_to_local(ssh_target, remote_root, f"data/{task}/log", tmp)
        _fetch_remote_subpath_to_local(ssh_target, remote_root, f"data/{task}/rotation.json", tmp)
        log_res = merge_dataset_logs(db_root, tmp / "data" / task, task) if got_log else {"task": task, "files_updated": 0, "events_added": 0}

    if full:
        log_res.update({
            "full": True,
            "downloaded_images": downloaded_imgs,
            "skipped_existing_images": skipped_local_imgs,
            "downloaded_mb": round(downloaded_bytes / 1e6, 2),
            "meta_files_restored": meta_synced,
        })
    return log_res


def push_vlm_profile_remote(ssh_target: str, remote_root: str, *, profile_id: str | None = None, root_dir: Path = ROOT) -> dict[str, Any]:
    """从本机 config.json 读取选中 VLM 档案，直接经 SSH stdin 加密写入远端 cloud_vlm.json (0600)，本机不落临时明文文件。"""
    from engine.vlm_client import load_vlm_config

    cfg = load_vlm_config(root=root_dir, profile_id=profile_id)
    if not cfg.get("api_key") or not cfg.get("base_url") or not cfg.get("model"):
        raise ValueError("本机 config.json 中未找到有效的 VLM API 配置")
    payload = {
        "provider": str(cfg.get("provider") or "aliyun"),
        "base_url": str(cfg.get("base_url") or "").strip(),
        "api_key": str(cfg.get("api_key") or "").strip(),
        "model": str(cfg.get("model") or "").strip(),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    remote_cmd = f"mkdir -p '{remote_root}' && umask 077 && cat > '{remote_root}/cloud_vlm.json' && chmod 600 '{remote_root}/cloud_vlm.json'"
    res = _run_ssh(ssh_target, remote_cmd, stdin_bytes=raw, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"同步 VLM 配置失败：{res.stderr.decode('utf-8', errors='replace').strip()}")
    return {"ok": True, "provider": payload["provider"], "model": payload["model"], "base_url": payload["base_url"]}


def deploy_code_remote(
    ssh_target: str,
    *,
    app_dir: str = "/opt/autograde-app",
    remote_root: str = "/opt/autograde-data",
    venv_python: str = "/opt/autograde-venv/bin/python",
    port: int = 15498,
    root_dir: Path = ROOT,
) -> dict[str, Any]:
    """仅打包纯代码目录（严禁包含 config.json/batches/data/models/train）部署至云端并配置 systemd 自启。"""
    src_root = Path(root_dir).resolve()
    include_items = [
        "apps/__init__.py",
        "apps/cloud",
        "apps/review",
        "apps/annotator",
        "apps/shared",
        "engine",
        "training",
        "docs/项目展示页",
        "config.example.json",
    ]
    buf = io.BytesIO()
    file_count = 0
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel in include_items:
            p = src_root / rel
            if not p.exists():
                continue
            if p.is_file():
                tf.add(p, arcname=rel)
                file_count += 1
            else:
                for sub in sorted(p.rglob("*")):
                    if not sub.is_file():
                        continue
                    parts = set(sub.relative_to(src_root).parts)
                    if "__pycache__" in parts or sub.suffix.lower() in (".pyc", ".pyo", ".exe", ".dll", ".pt", ".onnx"):
                        continue
                    tf.add(sub, arcname=sub.relative_to(src_root).as_posix())
                    file_count += 1

        # 同步公开脱敏原理演示素材（仅打包 journey_data.js 实际引用的脱敏图；非张量大图转 WebP 供移动端秒开）
        demo_data_js = src_root / "docs" / "项目展示页" / "journey_data.js"
        demo_assets_dir = src_root / "docs" / "宣传视频" / "public" / "assets"
        if demo_data_js.is_file() and demo_assets_dir.is_dir():
            refs = sorted(set(re.findall(r"assets/([A-Za-z0-9_.\-]+\.png)", demo_data_js.read_text(encoding="utf-8"))))
            for name in refs:
                ap = demo_assets_dir / name
                if not ap.is_file():
                    continue
                is_tensor = name.lower().endswith("_tensor.png")
                if is_tensor:
                    tf.add(ap, arcname=f"docs/宣传视频/public/assets/{name}")
                    file_count += 1
                else:
                    try:
                        with Image.open(ap) as im:
                            wbuf = io.BytesIO()
                            im.save(wbuf, format="WEBP", quality=84, method=4)
                            wbytes = wbuf.getvalue()
                        ti = tarfile.TarInfo(name=f"docs/宣传视频/public/assets/{ap.stem}.webp")
                        ti.size = len(wbytes)
                        ti.mtime = int(ap.stat().st_mtime)
                        tf.addfile(ti, io.BytesIO(wbytes))
                        file_count += 1
                    except Exception:
                        tf.add(ap, arcname=f"docs/宣传视频/public/assets/{name}")
                        file_count += 1
    payload = buf.getvalue()
    unpack_cmd = f"mkdir -p '{app_dir}' '{remote_root}' && tar -xzf - -C '{app_dir}'"
    res = _run_ssh(ssh_target, unpack_cmd, stdin_bytes=payload, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"上传代码失败：{res.stderr.decode('utf-8', errors='replace').strip()}")

    init_res = _run_ssh(
        ssh_target,
        f"cd '{app_dir}' && '{venv_python}' -m apps.cloud init --root '{remote_root}'",
        check=False,
    )
    if init_res.returncode != 0:
        raise RuntimeError(f"初始化云端配置失败：{init_res.stderr.decode('utf-8', errors='replace').strip()}")
    init_info = json.loads(init_res.stdout.decode("utf-8", errors="replace").strip() or "{}")

    unit_text = (
        "[Unit]\n"
        "Description=AutoGrade Cloud Collaboration Portal\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"WorkingDirectory={app_dir}\n"
        f"ExecStart={venv_python} -m apps.cloud serve --host 0.0.0.0 --port {int(port)} --root {remote_root}\n"
        "Restart=always\n"
        "RestartSec=3\n"
        "Environment=PYTHONUNBUFFERED=1\n\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )
    svc_cmd = (
        "cat > /etc/systemd/system/autograde-cloud.service && "
        "systemctl daemon-reload && systemctl enable autograde-cloud >/dev/null 2>&1 && "
        "systemctl restart autograde-cloud && sleep 1 && systemctl is-active autograde-cloud"
    )
    svc_res = _run_ssh(ssh_target, svc_cmd, stdin_bytes=unit_text.encode("utf-8"), check=False)
    if svc_res.returncode != 0:
        raise RuntimeError(f"启动 systemd 服务失败：{svc_res.stderr.decode('utf-8', errors='replace').strip()}")

    return {
        "ok": True,
        "files_deployed": file_count,
        "bundle_kb": round(len(payload) / 1024.0, 1),
        "service_status": svc_res.stdout.decode("utf-8", errors="replace").strip(),
        "port": int(port),
        "init": init_info,
    }
