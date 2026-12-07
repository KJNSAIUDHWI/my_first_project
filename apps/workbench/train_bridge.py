# -*- coding: utf-8 -*-
"""工作台模型训练桥接模块（标框同步 → 独立快照 → 数值保护微调训练 → 安全部署与回退）。

既支持 CLI 直接调用（供工作台后台子进程运行），也供 apps/workbench/server.py 导入查询状态与执行同步/部署。
特点：
1. 兼容作者已有 `data/<task>/splits.csv` 固定分区，也兼容新克隆仓库从零建库（按父页确定性划分 train/val，不跨页泄露）；
2. 生成的快照严格满足 `training/yolo_snapshot.validate_training_input()` 与 `training/cnn_dataset.load_frozen()` 校验；
3. 训练全部经由 `training/supervisor.supervise()` + `GradGuardTrainer` 数值保护执行，绝不自动覆盖线上权重；
4. 部署前自动保存 `models/current.prev.json` 备份，支持一键回退上一版权重。
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import shutil
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402
from engine import data_catalog, model_registry  # noqa: E402
from engine.paths import (  # noqa: E402
    DATA,
    MODELS,
    TRAIN,
    ensure_training_db_layout,
    get_training_db_config,
    pretrained,
    resolve_training_db_dir,
)
from training import box_log as events, cnn_dataset as cnn_data, row_log, split_plan as fixed_dataset  # noqa: E402

_DEFAULT_DATA_DIR = Path(DATA).resolve()
from training.records import (  # noqa: E402
    now as now_iso,
    read_csv,
    read_json,
    read_run_summary,
    sha,
    write_csv,
    write_json,
    write_run_summary,
)
from training.supervisor import supervise  # noqa: E402
from training.yolo_snapshot import (  # noqa: E402
    DEFAULT_TRAIN_MODE,
    MAPS,
    NAMES,
    TASK_PRETRAINED,
    TRAIN_MODES,
    load_baseline_val_names,
    normalize_train_mode,
    plan_replay_and_dual_val,
    recommend_training_strategy,
    resolve_yolo_strategy,
    validate_training_input,
    write_dual_val_files,
)

YOLO_TASKS = ("m1", "m2", "m3", "m4")
CNN_TASKS = ("choice",)
ALL_TASKS = ("m1", "m2", "m3", "m4", "choice")

TASK_META = {
    "m1": {
        "name": "M1 版面分区",
        "desc": "识别整页中的姓名学号区、选择题区、填空/实验大题区",
        "kind": "yolo",
        "default_prelabel": "yolo",
        "default_epochs": 50,
        "default_imgsz": 1024,
        "default_batch_gpu": 8,
        "default_batch_cpu": 2,
        "default_lr": 0.0001,
    },
    "m2": {
        "name": "M2 选择题框",
        "desc": "在选择题区裁图中检测题号框与选项行框（禁用水平翻转）",
        "kind": "yolo",
        "default_prelabel": "yolo",
        "default_epochs": 50,
        "default_imgsz": 1024,
        "default_batch_gpu": 4,
        "default_batch_cpu": 2,
        "default_lr": 0.0001,
    },
    "m3": {
        "name": "M3 填空/实验大题框",
        "desc": "在填空/实验区裁图中检测完整大题框与大题号框（推荐用 VLM API 先生成伪标注再审核，禁用水平翻转）",
        "kind": "yolo",
        "default_prelabel": "vlm_api",
        "default_epochs": 50,
        "default_imgsz": 1024,
        "default_batch_gpu": 4,
        "default_batch_cpu": 2,
        "default_lr": 0.0001,
    },
    "m4": {
        "name": "M4 小题号与填空行",
        "desc": "在 M3 单题裁图中精细检测小题号 (7) 与填空行 (9)，支持 VLM API 蒸馏伪标注后审核微调（禁用水平翻转）",
        "kind": "yolo",
        "default_prelabel": "vlm_api",
        "default_epochs": 60,
        "default_imgsz": 1024,
        "default_batch_gpu": 4,
        "default_batch_cpu": 2,
        "default_lr": 0.0001,
    },
    "choice": {
        "name": "选择题涂卡 CNN",
        "desc": "识别整行选项涂黑组合（A~F 多选），需至少 50 条已审样本",
        "kind": "cnn",
        "default_prelabel": "yolo",
        "default_epochs": 40,
        "default_imgsz": 0,
        "default_batch_gpu": 32,
        "default_batch_cpu": 32,
        "default_lr": 0.0005,
    },
}

# 定档防 NaN 训练配方
YOLO_RECIPES = {
    "m1": ["--optimizer", "AdamW", "--lrf", "0.01", "--warmup", "3",
           "--warmup-bias-lr", "0.0001", "--scale", "0", "--translate", "0"],
    "m2": ["--optimizer", "AdamW", "--lrf", "0.01", "--warmup", "3",
           "--warmup-bias-lr", "0.0001", "--scale", "0", "--translate", "0", "--fliplr", "0"],
    "m3": ["--optimizer", "AdamW", "--lrf", "0.01", "--warmup", "3",
           "--warmup-bias-lr", "0.0001", "--scale", "0", "--translate", "0", "--fliplr", "0"],
    "m4": ["--optimizer", "AdamW", "--lrf", "0.01", "--warmup", "3",
           "--warmup-bias-lr", "0.0001", "--scale", "0", "--translate", "0", "--fliplr", "0"],
}

_HW_CACHE: dict | None = None


def detect_hardware() -> dict:
    """探测本机 CUDA GPU 信息（进程内缓存，避免反复 import torch 拖慢接口）。"""
    global _HW_CACHE
    if _HW_CACHE is not None:
        return dict(_HW_CACHE)
    info = {"cuda": False, "gpu_name": "", "default_device": "cpu"}
    try:
        import torch
        if torch.cuda.is_available():
            info["cuda"] = True
            info["gpu_name"] = torch.cuda.get_device_name(0)
            info["default_device"] = "0"
    except Exception:
        pass
    _HW_CACHE = info
    return dict(info)


def _parent_group(stem: str) -> str:
    return data_catalog.parent_page_stem(stem)


def _deterministic_split(group: str, val_ratio: float = 0.15) -> str:
    h = int(hashlib.sha256(group.encode("utf-8")).hexdigest()[:8], 16) / 0xFFFFFFFF
    return "val" if h < val_ratio else "train"


def _sanitize_purpose(purpose: str) -> str:
    import re
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", (purpose or "").strip()).strip("_")
    return cleaned[:24] or "工作台微调"


def _normalize_box(box: list[float], w: float, h: float) -> tuple[float, float, float, float] | None:
    x1, y1, x2, y2 = [float(v) for v in box]
    x1, x2 = max(0.0, min(w, min(x1, x2))), max(0.0, min(w, max(x1, x2)))
    y1, y2 = max(0.0, min(h, min(y1, y2))), max(0.0, min(h, max(y1, y2)))
    bw = (x2 - x1) / w
    bh = (y2 - y1) / h
    if bw <= 1e-4 or bh <= 1e-4:
        return None
    cx = (x1 + x2) / 2.0 / w
    cy = (y1 + y2) / 2.0 / h
    return round(cx, 6), round(cy, 6), round(bw, 6), round(bh, 6)


def _effective_data_root(
    root: Path | None = None,
    *,
    data_root: Path | str | None = None,
    batches_root: Path | None = None,
) -> Path:
    """统一解析训练库目录：显式 data_root > 兼容测试 patch 的 DATA > config.json[workbench][training_db_dir] > <root>/data。"""
    eff_root = Path(root) if root is not None else Path(ROOT)
    if data_root is not None and str(data_root).strip():
        return resolve_training_db_dir(override=data_root, root_dir=eff_root, batches_root=batches_root)
    if Path(DATA).resolve() != _DEFAULT_DATA_DIR:
        return Path(DATA).resolve()
    return resolve_training_db_dir(root_dir=eff_root, batches_root=batches_root)


def sync_batch_to_training_data(
    root: Path = ROOT,
    batches_root: Path | None = None,
    batch_id: str | None = None,
    *,
    data_root: Path | str | None = None,
) -> dict:
    """将当前批次中已确认审阅的页面框（M1/M2/M3）无损同步到训练数据库供微调训练。"""
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import core as wb_core

    b_root = batches_root or (root / "batches")
    active = wb_core.set_active_batch(batch_id, b_root) if batch_id else wb_core.get_active_batch(b_root)
    if not active:
        raise ValueError("当前没有已导入的批次")
    rec_dir = Path(active["recognize_dir"])
    results_path = rec_dir / "results.json"
    if not results_path.is_file():
        raise ValueError("当前批次尚未完成自动识别（缺少 results.json）")

    results = read_json(results_path, {}) or {}
    fb = read_json(rec_dir / "feedback.json", {}) or {}
    fb_items = fb.get("items") or {}
    pages = results.get("pages") or []

    eff_data = _effective_data_root(root, data_root=data_root, batches_root=b_root)
    ensure_training_db_layout(eff_data, tasks=YOLO_TASKS)

    from training.crop_sync import sync_page_to_training_data  # noqa: E402

    counts = {
        "pages_confirmed": 0, "m1_synced": 0, "m2_synced": 0,
        "m3_synced": 0, "m4_cropped": 0, "m4_synced": 0, "skipped_unconfirmed": 0,
    }
    for page in pages:
        pid = page.get("id")
        page_fb = fb_items.get(pid) or {}
        if not page_fb.get("label"):
            counts["skipped_unconfirmed"] += 1
            continue
        stem = str(page.get("name") or "").strip()
        img_rel = page.get("image") or ""
        src_img = rec_dir / img_rel
        if not stem or not src_img.is_file():
            continue

        counts["pages_confirmed"] += 1
        reviewer = str(page_fb.get("reviewer") or "工作台同步").strip()[:32]
        boxes = page_fb.get("boxes") if isinstance(page_fb.get("boxes"), list) else (page.get("boxes") or [])
        sync_res = sync_page_to_training_data(
            src_img,
            stem,
            boxes,
            reviewer=reviewer,
            data_root=eff_data,
            root_dir=root,
            only_verified=True,
            sync_empty_zones=True,
            overwrite_crops=False,
        )
        if sync_res.get("synced"):
            counts["m1_synced"] += 1
            counts["m2_synced"] += int(sync_res.get("m2_crops") or 0)
            counts["m3_synced"] += int(sync_res.get("m3_crops") or 0)
            counts["m4_cropped"] += int(sync_res.get("m4_cropped") or 0)
            counts["m4_synced"] += int(sync_res.get("m4_synced") or 0)

    return {
        "ok": True,
        "batch_id": active["batch_id"],
        "training_db_dir": str(eff_data),
        **counts,
        "message": (
            f"已从批次 {active['batch_id']} 同步 {counts['pages_confirmed']} 页已确认审阅结果"
            f"（M1: {counts['m1_synced']} 张，M2: {counts['m2_synced']} 张，M3: {counts['m3_synced']} 张，"
            f"M4切图: {counts['m4_cropped']} / 回流: {counts['m4_synced']} 张）"
        ),
    }


def _resolve_task_weights(task: str, root: Path | None = None) -> tuple[Path | None, Path | None]:
    """安全解析模块当前线上权重与 COCO 预训练底座权重（缺失不抛错）。"""
    eff_root = Path(root) if root is not None else ROOT
    cur_path: Path | None = None
    if root is None or eff_root.resolve() == ROOT.resolve():
        try:
            cur_path = model_registry.current(task)
        except (FileNotFoundError, ValueError):
            cur_path = None
        pre_path = pretrained(TASK_PRETRAINED[task]) if task in TASK_PRETRAINED else None
        return cur_path, pre_path

    cur_map = read_json(eff_root / "models" / "current.json", {}) or {}
    row = cur_map.get(task) or {}
    rel = row.get("path") or ("models/" + model_registry.DEFAULTS[task])
    cand_cur = eff_root / rel
    if cand_cur.is_file():
        cur_path = cand_cur.resolve()
    pre_path = (eff_root / "models" / "pretrained" / TASK_PRETRAINED[task]) if task in TASK_PRETRAINED else None
    return cur_path, pre_path


def _latest_prior_snapshot_names(train_root: Path, task: str, exclude_run_name: str | None = None) -> set[str]:
    """当无 splits.csv 时，回溯同模块最近一次成功 run 的快照名单以区分历史与新增样本。"""
    if not train_root.is_dir():
        return set()
    candidates = []
    for p in train_root.iterdir():
        if not p.is_dir() or p.name.startswith(".") or (exclude_run_name and p.name == exclude_run_name):
            continue
        comp = _read_dict(p / "completion_check.json")
        if not comp.get("success"):
            continue
        audit = _read_dict(p / "snapshot_audit.json")
        if audit.get("task") != task:
            continue
        sel = p / "dataset_snapshot" / "selection.csv"
        if sel.is_file():
            candidates.append((p.stat().st_mtime, sel))
    if not candidates:
        return set()
    candidates.sort(key=lambda x: x[0], reverse=True)
    try:
        rows = read_csv(candidates[0][1])
        return {str(r.get("new_name") or "").strip() for r in rows if str(r.get("new_name") or "").strip()}
    except Exception:
        return set()


def _count_reviewed_yolo(
    root: Path,
    task: str,
    *,
    data_root: Path | None = None,
    batches_root: Path | None = None,
) -> dict:
    eff_data = _effective_data_root(root, data_root=data_root, batches_root=batches_root)
    base = eff_data / task
    img_dir = base / "images"
    empty = {
        "total_images": 0, "reviewed": 0, "pending": 0,
        "api_pending": 0, "yolo_pending": 0, "unboxed": 0,
        "special": 0, "ready": False,
        "old_reviewed": 0, "new_reviewed": 0,
    }
    if not img_dir.is_dir():
        return empty
    imgs = {p.stem for p in img_dir.glob("*.jpg")}
    if not imgs:
        return empty
    reviewed_stems: set[str] = set()
    api_pending = 0
    yolo_pending = 0
    unboxed = 0
    special = 0
    prog = base / "progress.csv"
    seen_in_prog = set()
    log_dir = base / "log"
    def _tally_state(stem_name: str):
        nonlocal api_pending, yolo_pending, unboxed, special
        if (log_dir / f"{stem_name}.log").is_file() or (log_dir / f"{stem_name}.jsonl").is_file():
            st = events.load_state_at(eff_data, task, stem_name)
            if st.get("special"):
                special += 1
            elif st.get("reviewed"):
                reviewed_stems.add(stem_name)
            elif st.get("boxes"):
                if st.get("pred_source") == "vlm_api":
                    api_pending += 1
                else:
                    yolo_pending += 1
            else:
                unboxed += 1
        else:
            unboxed += 1

    if prog.is_file():
        with prog.open("r", encoding="utf-8-sig", newline="") as fh:
            for r in csv.DictReader(fh):
                nm = (r.get("new_name") or r.get("stem") or "").strip()
                if nm not in imgs:
                    continue
                seen_in_prog.add(nm)
                st_str = (r.get("status") or "").strip()
                psrc = (r.get("pred_source") or "").strip()
                if st_str.startswith("已审"):
                    reviewed_stems.add(nm)
                elif st_str == "特殊":
                    special += 1
                elif st_str == "已标":
                    if psrc == "vlm_api":
                        api_pending += 1
                    else:
                        yolo_pending += 1
                else:
                    unboxed += 1
        for missing_stem in (imgs - seen_in_prog):
            _tally_state(missing_stem)
    else:
        if log_dir.is_dir():
            for stem in imgs:
                _tally_state(stem)
        else:
            unboxed = len(imgs)

    reviewed = len(reviewed_stems)
    plan = fixed_dataset.read_plan_at(eff_data, task) or {}
    if plan:
        old_reviewed = sum(1 for s in reviewed_stems if s in plan and plan[s].get("split") in ("train", "val"))
        new_reviewed = max(0, reviewed - old_reviewed)
    else:
        bval = load_baseline_val_names(task, data_root=eff_data, root_dir=root)
        old_reviewed = sum(1 for s in reviewed_stems if s in bval) if bval else 0
        new_reviewed = max(0, reviewed - old_reviewed)

    pending = max(0, len(imgs) - reviewed - special)
    return {
        "total_images": len(imgs),
        "reviewed": reviewed,
        "pending": pending,
        "api_pending": api_pending,
        "yolo_pending": yolo_pending,
        "unboxed": unboxed,
        "special": special,
        "ready": reviewed >= 2,
        "old_reviewed": old_reviewed,
        "new_reviewed": new_reviewed,
    }


def _count_choice_logs_fast(log_dir: Path) -> int:
    """快速统计 choice 单个 log 目录已审数量（<=1500 精确读取，>1500 抽样估算，纯只读）。"""
    if not log_dir.is_dir():
        return 0
    try:
        entries = [e for e in os.scandir(log_dir) if e.is_file(follow_symlinks=False) and e.name.endswith(".log")]
    except OSError:
        return 0
    if not entries:
        return 0

    def _is_reviewed_tail(path_str: str) -> bool:
        try:
            with open(path_str, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                sz = fh.tell()
                fh.seek(max(0, sz - 512))
                tail = fh.read().decode("utf-8", errors="ignore")
            return ("审核" in tail) or ("确认" in tail)
        except OSError:
            return False

    if len(entries) <= 1500:
        return sum(1 for e in entries if _is_reviewed_tail(e.path))
    step = max(1, len(entries) // 80)
    sample = entries[::step][:80]
    hit = sum(1 for e in sample if _is_reviewed_tail(e.path))
    return round(len(entries) * (hit / len(sample))) if sample else 0


def _count_choice_reviewed(data_root: Path) -> dict:
    """只读统计指定训练库 data_root/choice 的样本总数与已审数（含合法 increments，绝不创建目录）。"""
    base = Path(data_root) / "choice"
    empty = {"total_images": 0, "reviewed": 0, "pending": 0, "ready": False, "available": False}
    if not base.is_dir():
        return empty

    total = 0
    reviewed = 0
    bases_to_scan: list[Path] = [base]
    inc_root = base / "increments"
    if inc_root.is_dir():
        try:
            for sub in sorted(inc_root.iterdir()):
                if not sub.is_dir():
                    continue
                meta = _read_dict(sub / "batch.json")
                if meta.get("task") == "choice" and meta.get("complete") and meta.get("enabled") is not False:
                    bases_to_scan.append(sub)
        except OSError:
            pass

    found_manifest = False
    for b in bases_to_scan:
        manifest_p = b / "manifest.csv"
        if manifest_p.is_file():
            found_manifest = True
            try:
                with manifest_p.open("r", encoding="utf-8-sig", newline="") as fh:
                    t_cnt = max(0, sum(1 for _ in fh) - 1)
            except OSError:
                t_cnt = 0
            r_cnt = _count_choice_logs_fast(b / "log")
            total += t_cnt
            reviewed += min(r_cnt, t_cnt) if t_cnt > 0 else r_cnt

    if not found_manifest:
        labels_p = base / "labels.csv"
        if labels_p.is_file():
            try:
                with labels_p.open("r", encoding="utf-8-sig", newline="") as fh:
                    total = max(0, sum(1 for _ in fh) - 1)
            except OSError:
                total = 0
            reviewed = min(_count_choice_logs_fast(base / "log"), total)
        else:
            img_dir = base / "images"
            if img_dir.is_dir():
                try:
                    total = sum(
                        1 for e in os.scandir(img_dir)
                        if e.is_file(follow_symlinks=False) and e.name.lower().endswith((".png", ".jpg", ".jpeg"))
                    )
                except OSError:
                    total = 0
                reviewed = min(_count_choice_logs_fast(base / "log"), total)

    return {
        "total_images": total,
        "reviewed": min(reviewed, total) if total > 0 else reviewed,
        "pending": max(0, total - reviewed),
        "ready": reviewed >= 50,
        "available": total > 0,
    }


def create_yolo_workbench_snapshot(
    task: str,
    run_dir: Path,
    val_ratio: float = 0.15,
    *,
    data_root: Path | None = None,
    root_dir: Path | None = None,
    train_root: Path | None = None,
    train_mode: str = DEFAULT_TRAIN_MODE,
    current_weight: Path | str | None = None,
    pretrained_weight: Path | str | None = None,
    new_names: set[str] | list[str] | None = None,
    baseline_val_names: set[str] | list[str] | None = None,
    replay_enabled: bool | None = None,
    replay_ratio: float | None = None,
    replay_min_old: int | None = None,
    replay_max_old: int | None = None,
    new_sample_repeat: int | None = None,
    replay_seed: int = 42,
    epochs: int | None = None,
    lr0: float | None = None,
    freeze: int | None = None,
    patience: int | None = None,
    scale: float | None = None,
    translate: float | None = None,
    degrees: float | None = None,
    fliplr: float | None = None,
) -> dict:
    """为 YOLO (m1/m2/m3/m4) 生成满足 validate_training_input() 的独立快照，支持回放混合、过采样与双验证拆分。"""
    if task not in YOLO_TASKS:
        raise ValueError(f"不支持的 YOLO 任务：{task}")
    eff_mode = normalize_train_mode(train_mode)
    eff_root = Path(root_dir) if root_dir is not None else Path(ROOT)
    eff_data_root = _effective_data_root(eff_root, data_root=data_root)
    img_dir = eff_data_root / task / "images"
    if not img_dir.is_dir():
        raise ValueError(f"未找到训练图片目录：{img_dir}，请先完成标注或同步已审页面")

    fixed_dataset._PLAN_CACHE.pop(task, None)
    plan = fixed_dataset.read_plan_at(eff_data_root, task) or {}
    bval = (
        {str(n).strip() for n in baseline_val_names if str(n).strip()}
        if baseline_val_names is not None
        else load_baseline_val_names(task, data_root=eff_data_root, root_dir=eff_root)
    )
    explicit_new = (
        {str(n).strip() for n in new_names if str(n).strip()}
        if new_names is not None
        else None
    )
    prior_names: set[str] = set()
    if explicit_new is None and not plan:
        prior_names = _latest_prior_snapshot_names(Path(run_dir).resolve().parent, task, exclude_run_name=Path(run_dir).name)

    candidates = []
    skipped_invalid = []
    for img_path in sorted(img_dir.glob("*.jpg")):
        stem = img_path.stem
        st = events.load_state_at(eff_data_root, task, stem)
        if not st.get("reviewed") or st.get("special"):
            continue
        row_plan = plan.get(stem)
        if row_plan and row_plan.get("split") in ("test", "exclude", "empty_test"):
            continue
        baseline_pinned = stem in bval
        if not baseline_pinned and data_catalog.is_duplicate(stem, data_root=eff_data_root):
            continue
        try:
            with Image.open(img_path) as im:
                _ = im.size
            labels = []
            for idx, box in enumerate(st.get("boxes") or []):
                if len(box) != 5 or not all(math.isfinite(float(v)) for v in box):
                    raise ValueError(f"非有限框 #{idx}")
                c, x, y, w, h = map(float, box)
                if int(c) not in MAPS[task] or w <= 0 or h <= 0:
                    continue
                x1, y1, x2, y2 = x - w / 2, y - h / 2, x + w / 2, y + h / 2
                bounds = [max(0.0, x1), max(0.0, y1), min(1.0, x2), min(1.0, y2)]
                if bounds[2] <= bounds[0] or bounds[3] <= bounds[1]:
                    continue
                a, b2, c2, d2 = bounds
                labels.append([MAPS[task][int(c)], (a + c2) / 2, (b2 + d2) / 2, c2 - a, d2 - b2])
        except Exception as exc:
            skipped_invalid.append({"name": stem, "error": str(exc)})
            continue

        if row_plan and row_plan.get("split") in ("train", "val"):
            split = row_plan["split"]
            group = row_plan.get("group") or _parent_group(stem)
            stage = row_plan.get("stage", 0)
            subj = row_plan.get("subject_original") or ""
        else:
            group = _parent_group(stem)
            split = "val" if baseline_pinned else ""
            stage = 0
            subj = ""
        cat_subj = data_catalog.subject_of(stem, data_root=eff_data_root, fallback_subject=subj)
        if cat_subj and cat_subj != "未知学科":
            subj = cat_subj

        if explicit_new is not None:
            cohort = "new" if (stem in explicit_new and not baseline_pinned) else "old"
        elif plan:
            cohort = "old" if (stem in plan or baseline_pinned) else "new"
        elif prior_names:
            cohort = "old" if (stem in prior_names or baseline_pinned) else "new"
        elif bval:
            cohort = "old" if baseline_pinned else "new"
        else:
            cohort = "new"

        candidates.append({
            "new_name": stem,
            "image": img_path.resolve(),
            "split": split,
            "stage": stage,
            "group": group,
            "subject_original": subj,
            "cohort": cohort,
            "baseline_pinned": baseline_pinned,
            "labels": labels,
        })

    if current_weight is None and pretrained_weight is None:
        cur_w, pre_w = _resolve_task_weights(task, root=eff_root)
    else:
        cur_w = Path(current_weight) if current_weight else None
        pre_w = Path(pretrained_weight) if pretrained_weight else (eff_root / "models" / "pretrained" / TASK_PRETRAINED[task])

    planned = plan_replay_and_dual_val(
        candidates,
        task,
        val_ratio=val_ratio,
        train_mode=eff_mode,
        current_weight=cur_w,
        pretrained_weight=pre_w,
        epochs=epochs,
        lr0=lr0,
        freeze=freeze,
        patience=patience,
        scale=scale,
        translate=translate,
        degrees=degrees,
        fliplr=fliplr,
        replay_enabled=replay_enabled,
        replay_ratio=replay_ratio,
        replay_min_old=replay_min_old,
        replay_max_old=replay_max_old,
        new_sample_repeat=new_sample_repeat,
        replay_seed=replay_seed,
    )

    selected = planned["selected"]
    counts = planned["counts"]

    output = Path(run_dir) / "dataset_snapshot"
    output.mkdir(parents=True, exist_ok=False)
    try:
        for sp in ("train", "val"):
            (output / "labels" / sp).mkdir(parents=True)
        for c in selected:
            sp = c["split"]
            text = "".join("%d %.8f %.8f %.8f %.8f\n" % tuple(b) for b in c["labels"])
            (output / "labels" / sp / f"{c['new_name']}.txt").write_text(text, encoding="utf-8")
        (output / "train_list.txt").write_text("\n".join(planned["train_entries"]) + "\n", encoding="utf-8")
        (output / "val_list.txt").write_text("\n".join(planned["val_entries"]) + "\n", encoding="utf-8")
        fields = ["new_name", "split", "stage", "group", "subject_original", "cohort", "val_bucket", "repeat"]
        write_csv(output / "selection.csv", [{k: c[k] for k in fields} for c in selected], fields)
        yaml_text = "path: %s\ntrain: %s\nval: %s\nnames: %s\n" % (
            eff_root.resolve().as_posix(),
            (output / "train_list.txt").resolve().as_posix(),
            (output / "val_list.txt").resolve().as_posix(),
            str(NAMES[task]),
        )
        (output / "data.yaml").write_text(yaml_text, encoding="utf-8")
        dual_val_info = write_dual_val_files(
            output,
            task,
            eff_root,
            planned["old_val_entries"],
            planned["new_val_entries"],
        )
        audit = {
            "task": task,
            "source": "workbench",
            "counts": dict(counts),
            "effective_train_entries": len(planned["train_entries"]),
            "cohort_counts": planned["cohort_counts"],
            "dual_val": dual_val_info,
            "strategy": planned["strategy"],
            "skipped_invalid": skipped_invalid,
            "created_at": now_iso(),
        }
        write_json(Path(run_dir) / "snapshot_audit.json", audit)
        validate_training_input(task, run_dir, output / "data.yaml", train_root=train_root)
        return audit
    except Exception:
        shutil.rmtree(output, ignore_errors=True)
        raise


def _collect_choice_rows_at(data_root: Path) -> list[dict]:
    """从自定义训练库 data_root/choice 收集已审核涂卡样本（兼容自定义路径位于仓库外场景）。"""
    eff_data = Path(data_root).resolve()
    plans = [fixed_dataset.read_plan_at(eff_data, name) or {} for name in ("m2", "m1")]

    def _parent_id(stem: str) -> tuple[str, str]:
        parent = _parent_group(stem)
        for plan in plans:
            if stem in plan or parent in plan:
                row = plan.get(stem, plan.get(parent))
                return row["split"], row.get("group") or parent
        return _deterministic_split(parent), parent

    bases: list[tuple[Path, bool]] = [(eff_data / "choice", False)]
    inc_root = eff_data / "choice" / "increments"
    if inc_root.is_dir():
        for sub in sorted(inc_root.iterdir()):
            if not sub.is_dir():
                continue
            meta = read_json(sub / "batch.json", {}) or {}
            if meta.get("task") != "choice" or not meta.get("complete"):
                continue
            if meta.get("enabled") is False:
                continue
            bases.append((sub, True))

    out: list[dict] = []
    for base, incremental in bases:
        manifest_p = base / "manifest.csv"
        if not manifest_p.is_file():
            continue
        manifest: dict[str, list[dict]] = {}
        for r in read_csv(manifest_p):
            manifest.setdefault(r["stem"], []).append(r)
        for stem, rows in manifest.items():
            for r in rows:
                file_name = "%s_%03d.png" % (stem, int(r["row"]))
                st = row_log.choice_state(row_log.read(base, file_name[:-4]))
                if not st["reviewed"]:
                    continue
                weight = 1.0
                if st["special"]:
                    action = st["decision"]
                    kind = cnn_data.special_kind(st["note"])
                    if not action or action in ("排除", "暂缓"):
                        continue
                    if action != "纳入" or kind in ("illegible", "unknown"):
                        continue
                    weight = float(st["weight"] or 0)
                    if not math.isfinite(weight) or weight <= 0 or st["status"] != "已确认":
                        continue
                answer = st["answer"]
                if any(c not in "ABCDEF" for c in answer):
                    continue
                p = (base / "images" / file_name).resolve()
                if not p.is_file():
                    continue
                split, group = _parent_id(stem)
                if incremental and split != "train":
                    continue
                if split not in ("train", "val"):
                    continue
                out.append({
                    "source": str(p),
                    "file": file_name,
                    "stem": stem,
                    "answer": answer,
                    "weight": weight,
                    "split": split,
                    "group": group,
                })
    if not any(r["split"] == "train" for r in out) or not any(r["split"] == "val" for r in out):
        raise ValueError("涂卡训练和验证集均需非空")
    return out


def create_choice_workbench_snapshot(
    run_dir: Path,
    *,
    data_root: Path | None = None,
    root_dir: Path | None = None,
) -> dict:
    """为选择题涂卡 CNN 创建独立快照（支持默认库与自定义 training_db_dir）。"""
    output = run_dir / "dataset_snapshot"
    eff_root = Path(root_dir) if root_dir is not None else Path(ROOT)
    eff_data = _effective_data_root(eff_root, data_root=data_root)
    if eff_data == Path(cnn_data.DATA).resolve() and eff_root.resolve() == Path(cnn_data.ROOT).resolve():
        rows = cnn_data.freeze("choice", output, allow_inferred=False)
    else:
        if output.exists():
            raise FileExistsError(str(output))
        rows = _collect_choice_rows_at(eff_data)
        for r in rows:
            with Image.open(r["source"]) as image:
                image.verify()
        output.mkdir(parents=True)
        write_json(output / "selection.json", {
            "task": "choice",
            "subject": None,
            "allow_inferred": False,
            "inferred_excluded": [],
            "items": rows,
        })
    counts = Counter(r["split"] for r in rows)
    if len(rows) < 50:
        raise ValueError(f"涂卡已审样本不足（当前 {len(rows)} 条，至少需要 50 条）")
    audit = {
        "task": "choice",
        "source": "workbench",
        "counts": dict(counts),
        "created_at": now_iso(),
    }
    write_json(run_dir / "snapshot_audit.json", audit)
    return audit


def build_yolo_train_command(
    task: str,
    run_name: str,
    data_yaml: Path,
    strategy: dict,
    *,
    batch: int,
    imgsz: int,
    device: str,
    is_cuda: bool,
    baseline_model: Path | str | None = None,
    skip_dual_eval: bool = False,
) -> list[str]:
    """根据已解析的双模策略构建 training/yolo_trainer.py 命令。"""
    hp = strategy["hyperparams"]
    cmd = [
        sys.executable, "-B", "training/yolo_trainer.py",
        "--task", task,
        "--name", run_name,
        "--data", str(data_yaml),
        "--train-mode", strategy.get("requested_train_mode") or strategy["effective_train_mode"],
        "--model", str(strategy["initial_model"]),
        "--optimizer", str(hp.get("optimizer") or "AdamW"),
        "--epochs", str(int(hp["epochs"])),
        "--patience", str(int(hp["patience"])),
        "--freeze", str(int(hp["freeze"])),
        "--lr0", str(float(hp["lr0"])),
        "--lrf", str(float(hp.get("lrf", 0.01))),
        "--warmup", str(float(hp["warmup"])),
        "--warmup-bias-lr", str(float(hp["warmup_bias_lr"])),
        "--scale", str(float(hp["scale"])),
        "--translate", str(float(hp["translate"])),
        "--degrees", str(float(hp["degrees"])),
        "--fliplr", str(float(hp["fliplr"])),
        "--flipud", "0",
        "--batch", str(int(batch)),
        "--imgsz", str(int(imgsz)),
        "--device", str(device),
    ]
    if baseline_model:
        cmd += ["--baseline-model", str(baseline_model)]
    if is_cuda:
        cmd.append("--amp")
    if task in ("m2", "m3", "m4") and not is_cuda:
        cmd += ["--workers", "0"]
    if skip_dual_eval:
        cmd.append("--skip-dual-eval")
    return cmd


def plan_training_preview(
    task: str,
    *,
    root: Path | None = None,
    batches_root: Path | None = None,
    data_root: Path | None = None,
    train_mode: str = DEFAULT_TRAIN_MODE,
    epochs: int | None = None,
    lr: float | None = None,
    freeze: int | None = None,
    patience: int | None = None,
    scale: float | None = None,
    translate: float | None = None,
    degrees: float | None = None,
    fliplr: float | None = None,
    replay_enabled: bool | None = None,
    replay_ratio: float | None = None,
    replay_max_old: int | None = None,
    new_sample_repeat: int | None = None,
    device: str | None = None,
    batch: int | None = None,
    imgsz: int | None = None,
) -> dict:
    """只读预估本次训练将采用的模式、防遗忘超参、回放采样与冷启动回退信息（供 UI/CLI/启动前展示）。"""
    if task not in ALL_TASKS:
        raise ValueError(f"不支持的训练模块：{task}")
    eff_root = Path(root) if root is not None else ROOT
    eff_data = _effective_data_root(eff_root, data_root=data_root, batches_root=batches_root)
    meta = TASK_META[task]
    hw = detect_hardware()
    eff_device = str(device or hw["default_device"]).strip()
    is_cuda = eff_device.lower() != "cpu" and hw["cuda"]
    if not is_cuda:
        eff_device = "cpu"
    eff_batch = int(batch or (meta["default_batch_gpu"] if is_cuda else meta["default_batch_cpu"]))

    if task in CNN_TASKS:
        mode = str(train_mode or DEFAULT_TRAIN_MODE).strip().lower()
        if mode == "coco_retrain":
            raise ValueError("涂卡 CNN 不支持 COCO 全量重训模式，请使用 finetune 微调模式")
        if mode != "finetune":
            raise ValueError(f"不支持的训练模式：{train_mode}")
        cur_w, _ = _resolve_task_weights(task, root=eff_root)
        choice_ds = _count_choice_reviewed(eff_data)
        eff_epochs = int(epochs or meta["default_epochs"])
        eff_lr = float(lr or meta["default_lr"])
        strategy = {
            "task": task,
            "requested_train_mode": "finetune",
            "effective_train_mode": "finetune",
            "regime": "cnn_finetune",
            "cold_start_fallback": False,
            "fallback_reason": "",
            "fallback_message": "",
            "initial_model": str(cur_w) if cur_w else "",
            "has_current_weight": bool(cur_w and cur_w.is_file()),
            "has_pretrained_weight": False,
            "hyperparams": {"epochs": eff_epochs, "lr0": eff_lr, "freeze": 0, "patience": 15},
            "sampling": {"replay_enabled": False, "new_sample_repeat": 1},
            "summary": f"涂卡 CNN 微调（lr={eff_lr:g} · {eff_epochs} 轮）",
        }
        return {
            "ok": True,
            "task": task,
            "dataset": choice_ds,
            "strategy": strategy,
            "effective_device": eff_device,
            "effective_batch": eff_batch,
            "effective_imgsz": 0,
            "recommendation": recommend_training_strategy(task, choice_ds["reviewed"], bool(cur_w and cur_w.is_file())),
        }

    eff_mode = normalize_train_mode(train_mode)
    ds = _count_reviewed_yolo(eff_root, task, data_root=eff_data)
    cur_w, pre_w = _resolve_task_weights(task, root=eff_root)
    est_old_train = int(round(ds["old_reviewed"] * 0.85))
    est_new_train = max(0, int(round(ds["new_reviewed"] * 0.85)))
    strategy = resolve_yolo_strategy(
        task,
        train_mode=eff_mode,
        current_weight=cur_w,
        pretrained_weight=pre_w,
        total_reviewed=ds["reviewed"],
        old_train_count=est_old_train,
        new_train_count=est_new_train,
        epochs=epochs,
        lr0=lr,
        freeze=freeze,
        patience=patience,
        scale=scale,
        translate=translate,
        degrees=degrees,
        fliplr=fliplr,
        replay_enabled=replay_enabled,
        replay_ratio=replay_ratio,
        replay_max_old=replay_max_old,
        new_sample_repeat=new_sample_repeat,
    )
    eff_imgsz = int(imgsz or meta["default_imgsz"])
    if eff_imgsz <= 0 or eff_imgsz % 32 != 0:
        eff_imgsz = 1024
    rec = recommend_training_strategy(
        task,
        ds["reviewed"],
        bool(cur_w and cur_w.is_file()),
        old_count=ds["old_reviewed"],
        new_count=ds["new_reviewed"],
        pretrained_exists=bool(pre_w and pre_w.is_file()),
    )
    return {
        "ok": True,
        "task": task,
        "dataset": ds,
        "strategy": strategy,
        "effective_device": eff_device,
        "effective_batch": eff_batch,
        "effective_imgsz": eff_imgsz,
        "recommendation": rec,
    }


def run_supervised_training(
    task: str,
    purpose: str = "工作台微调",
    epochs: int | None = None,
    imgsz: int | None = None,
    batch: int | None = None,
    device: str | None = None,
    lr: float | None = None,
    run_name: str | None = None,
    *,
    train_mode: str = DEFAULT_TRAIN_MODE,
    freeze: int | None = None,
    patience: int | None = None,
    scale: float | None = None,
    translate: float | None = None,
    degrees: float | None = None,
    fliplr: float | None = None,
    replay_enabled: bool | None = None,
    replay_ratio: float | None = None,
    replay_max_old: int | None = None,
    new_sample_repeat: int | None = None,
    new_names: list[str] | set[str] | None = None,
    skip_dual_eval: bool = False,
    data_root: Path | str | None = None,
    root: Path | None = None,
    batches_root: Path | None = None,
) -> dict:
    """一键执行：创建独立快照 → 双模策略解析（含回放/防遗忘/冷启动回退）→ 受监督防 NaN 训练 → 双验证集评估与留档。"""
    if task not in ALL_TASKS:
        raise ValueError(f"不支持的训练模块：{task}")
    if task in YOLO_TASKS:
        eff_requested_mode = normalize_train_mode(train_mode)
    else:
        eff_requested_mode = str(train_mode or DEFAULT_TRAIN_MODE).strip().lower()
        if eff_requested_mode == "coco_retrain":
            raise ValueError("涂卡 CNN 不支持 COCO 全量重训模式，请使用 finetune 微调模式")
        if eff_requested_mode != "finetune":
            raise ValueError(f"不支持的训练模式：{train_mode}")

    eff_root = Path(root) if root is not None else Path(ROOT)
    eff_train_root = Path(TRAIN) if (root is None or eff_root.resolve() == Path(ROOT).resolve()) else (eff_root / "train")
    eff_data_root = _effective_data_root(eff_root, data_root=data_root, batches_root=batches_root)

    meta = TASK_META[task]
    hw = detect_hardware()
    clean_purpose = _sanitize_purpose(purpose)
    name = run_name or f"{task}_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{clean_purpose}"
    run_dir = (eff_train_root / name).resolve()
    if run_dir.parent != eff_train_root.resolve():
        raise ValueError("run 必须位于 train/ 下一级目录")

    cur_weight, pre_weight = _resolve_task_weights(task, root=eff_root if root is not None else None)
    if task in YOLO_TASKS:
        if eff_requested_mode == "coco_retrain":
            if not pre_weight or not pre_weight.is_file():
                raise FileNotFoundError(f"未找到 {task.upper()} COCO 预训练底座权重：{pre_weight}，请先在「运行环境」解压模型权重")
        else:
            if cur_weight is None and (not pre_weight or not pre_weight.is_file()):
                raise FileNotFoundError(f"未找到 {task.upper()} 的当前权重及 COCO 预训练底座（{pre_weight}），请先在「运行环境」解压模型权重")
    else:
        if cur_weight is None:
            raise FileNotFoundError("未找到涂卡 CNN 当前权重，请先在「运行环境」解压模型权重后再微调")

    ensure_training_db_layout(eff_data_root, tasks=(task,))
    run_dir.mkdir(parents=True, exist_ok=True)

    print(f"[工作台训练] 开始准备 {meta['name']} 独立快照：{name}", flush=True)
    if task in YOLO_TASKS:
        audit = create_yolo_workbench_snapshot(
            task,
            run_dir,
            data_root=eff_data_root,
            root_dir=eff_root,
            train_root=eff_train_root,
            train_mode=eff_requested_mode,
            current_weight=cur_weight,
            pretrained_weight=pre_weight,
            new_names=new_names,
            replay_enabled=replay_enabled,
            replay_ratio=replay_ratio,
            replay_max_old=replay_max_old,
            new_sample_repeat=new_sample_repeat,
            epochs=epochs,
            lr0=lr,
            freeze=freeze,
            patience=patience,
            scale=scale,
            translate=translate,
            degrees=degrees,
            fliplr=fliplr,
        )
        strategy = audit["strategy"]
    else:
        audit = create_choice_workbench_snapshot(run_dir, data_root=eff_data_root, root_dir=eff_root)
        strategy = {
            "task": "choice",
            "requested_train_mode": "finetune",
            "effective_train_mode": "finetune",
            "regime": "cnn_finetune",
            "cold_start_fallback": False,
            "fallback_reason": "",
            "fallback_message": "",
            "initial_model": str(cur_weight),
            "hyperparams": {
                "epochs": int(epochs or meta["default_epochs"]),
                "lr0": float(lr or meta["default_lr"]),
            },
            "summary": f"涂卡 CNN 微调（lr={float(lr or meta['default_lr']):g} · {int(epochs or meta['default_epochs'])} 轮）",
        }
    print(f"[工作台训练] 快照就绪：train={audit['counts'].get('train', 0)}, val={audit['counts'].get('val', 0)}", flush=True)

    eff_device = (device or hw["default_device"]).strip()
    is_cuda = eff_device.lower() != "cpu" and hw["cuda"]
    if not is_cuda:
        eff_device = "cpu"
    eff_batch = int(batch or (meta["default_batch_gpu"] if is_cuda else meta["default_batch_cpu"]))

    snap = run_dir / "dataset_snapshot"
    if task in YOLO_TASKS:
        hp = strategy["hyperparams"]
        initial = Path(strategy["initial_model"])
        eff_epochs = int(hp["epochs"])
        eff_imgsz = int(imgsz or meta["default_imgsz"])
        if eff_imgsz <= 0 or eff_imgsz % 32 != 0:
            eff_imgsz = 1024
        cmd = build_yolo_train_command(
            task,
            run_dir.name,
            snap / "data.yaml",
            strategy,
            batch=eff_batch,
            imgsz=eff_imgsz,
            device=eff_device,
            is_cuda=is_cuda,
            baseline_model=cur_weight,
            skip_dual_eval=skip_dual_eval,
        )
        if strategy.get("cold_start_fallback"):
            print(f"[工作台训练] {strategy.get('fallback_message')}", flush=True)
        print(f"[工作台训练] 策略：{strategy['summary']}", flush=True)
    else:
        initial = cur_weight
        eff_epochs = int(epochs or meta["default_epochs"])
        eff_lr = float(lr or meta["default_lr"])
        cmd = [
            sys.executable, "-B", "training/choice_cnn_trainer.py",
            "--name", run_dir.name,
            "--data", str(snap),
            "--initial", str(initial),
            "--epochs", str(eff_epochs),
            "--batch", str(eff_batch),
            "--lr", str(eff_lr),
        ]

    write_run_summary(
        run_dir,
        {
            "task": task,
            "run": name,
            "purpose": clean_purpose,
            "strategy": strategy,
            "counts": audit.get("counts") or {},
            "cohort_counts": audit.get("cohort_counts") or {},
        },
        merge=True,
    )

    print(f"[工作台训练] 起点权重：{initial.name} | 设备：{eff_device} | 轮数：{eff_epochs} | Batch：{eff_batch}", flush=True)
    print(f"[工作台训练] 启动监督训练（含 NaN/梯度保护与权重自动留档）...", flush=True)
    result = supervise(task, run_dir, cmd, initial, clean_purpose, deploy=False)
    print(f"[工作台训练] 结束：success={result.get('success')}, error={result.get('error', '')}", flush=True)
    return {
        "run": name,
        "task": task,
        "audit": audit,
        "strategy": strategy,
        "result": result,
        "summary": read_run_summary(run_dir),
    }


def _read_latest_metrics(run_dir: Path) -> dict:
    csv_path = run_dir / "results.csv"
    if not csv_path.is_file():
        return {}
    try:
        with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.DictReader(fh))
        if not rows:
            return {}
        last = {k.strip(): v.strip() for k, v in rows[-1].items() if k}
        out = {"completed_epochs": len(rows)}
        for key, alias in (
            ("metrics/mAP50(B)", "mAP50"),
            ("metrics/mAP50-95(B)", "mAP50_95"),
            ("metrics/exact", "exact"),
            ("metrics/char_accuracy", "char_acc"),
            ("train/box_loss", "box_loss"),
            ("train/loss", "loss"),
        ):
            if key in last:
                try:
                    val = float(last[key])
                    if math.isfinite(val):
                        out[alias] = round(val, 4)
                except ValueError:
                    pass
        return out
    except Exception:
        return {}


def _read_dict(path: Path) -> dict:
    try:
        val = read_json(path, {})
        return val if isinstance(val, dict) else {}
    except Exception:
        return {}


def list_training_runs(
    root: Path = ROOT,
    limit: int = 25,
    *,
    active_run_ids: set[str] | list[str] | tuple[str, ...] | None = None,
) -> list[dict]:
    """列出 train/ 下最近的训练记录，附带双验证指标、训练策略元数据、部署状态、受保护状态和可否一键启用。"""
    train_root = Path(root) / "train"
    if not train_root.is_dir():
        return []
    active_set = {str(x).strip() for x in (active_run_ids or ()) if str(x).strip()}
    cur_map = _read_dict(Path(root) / "models" / "current.json")
    prev_map = _read_dict(Path(root) / "models" / "current.prev.json")
    runs = []
    for p in sorted(train_root.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
        if not p.is_dir() or p.name.startswith("."):
            continue
        launch = _read_dict(p / "launch.json")
        audit = _read_dict(p / "snapshot_audit.json")
        comp = _read_dict(p / "completion_check.json")
        exit_st = _read_dict(p / "exit_status.json")
        hb = _read_dict(p / "heartbeat.json")
        summary = _read_dict(p / "summary.json")
        targs = _read_dict(p / "training_args.json")
        task = launch.get("task") or audit.get("task") or summary.get("task") or (p.name.split("_")[0] if "_" in p.name else "")
        if task not in ALL_TASKS:
            continue
        raw_cand = comp.get("candidate")
        candidate = raw_cand if isinstance(raw_cand, dict) else _read_dict(p / "candidate.json")
        cand_path = candidate.get("path") or ""
        cand_sha = candidate.get("sha256") or ""
        cur_row = cur_map.get(task) if isinstance(cur_map.get(task), dict) else {}
        prev_row = prev_map.get(task) if isinstance(prev_map.get(task), dict) else {}
        cur_run_name = Path(str(cur_row.get("run") or "")).name if cur_row.get("run") else ""
        prev_run_name = Path(str(prev_row.get("run") or "")).name if prev_row.get("run") else ""
        is_deployed = bool(
            (cand_sha and cur_row.get("sha256") == cand_sha)
            or (cur_run_name and cur_run_name == p.name)
        )
        is_rollback = bool(
            (cand_sha and prev_row.get("sha256") == cand_sha)
            or (prev_run_name and prev_run_name == p.name)
        )
        can_deploy = bool(
            comp.get("success")
            and cand_path
            and (Path(root) / cand_path).is_file()
        )
        metrics = _read_latest_metrics(p)
        if p.name in active_set or (hb.get("status") == "running" and not exit_st):
            status = "running"
        elif comp.get("success"):
            status = "success"
        elif comp or exit_st:
            status = "failed"
        else:
            status = "incomplete"
        is_protected = bool(status == "running" or is_deployed or is_rollback)

        strategy = summary.get("strategy") if isinstance(summary.get("strategy"), dict) else (
            audit.get("strategy") if isinstance(audit.get("strategy"), dict) else {}
        )
        dual_val = summary.get("dual_val") if isinstance(summary.get("dual_val"), dict) else None
        eff_mode = (
            strategy.get("effective_train_mode")
            or targs.get("effective_train_mode")
            or targs.get("train_mode")
            or DEFAULT_TRAIN_MODE
        )
        req_mode = (
            strategy.get("requested_train_mode")
            or targs.get("requested_train_mode")
            or targs.get("train_mode")
            or eff_mode
        )

        runs.append({
            "run": p.name,
            "task": task,
            "task_name": TASK_META[task]["name"],
            "purpose": launch.get("purpose") or summary.get("purpose") or "",
            "started": launch.get("started") or audit.get("created_at") or "",
            "seconds": exit_st.get("seconds"),
            "status": status,
            "error": comp.get("error") or "",
            "counts": audit.get("counts") or summary.get("counts") or {},
            "cohort_counts": audit.get("cohort_counts") or summary.get("cohort_counts") or {},
            "train_mode": eff_mode,
            "requested_train_mode": req_mode,
            "regime": strategy.get("regime") or targs.get("regime") or "",
            "cold_start_fallback": bool(strategy.get("cold_start_fallback", targs.get("cold_start_fallback", False))),
            "fallback_reason": strategy.get("fallback_reason") or targs.get("fallback_reason") or "",
            "strategy": strategy or None,
            "metrics": metrics,
            "dual_val": dual_val,
            "candidate_path": cand_path,
            "can_deploy": can_deploy,
            "is_deployed": is_deployed,
            "is_rollback": is_rollback,
            "is_protected": is_protected,
            "can_delete": not is_protected,
        })
        if len(runs) >= limit:
            break
    return runs


def deploy_run(task: str, run_name: str, root: Path = ROOT) -> dict:
    """安全部署指定训练 run 的候补权重，并在 models/current.prev.json 自动保留回退点。"""
    if task not in ALL_TASKS:
        raise ValueError(f"不支持的模块：{task}")
    run_dir = (root / "train" / run_name).resolve()
    if run_dir.parent != (root / "train").resolve() or not run_dir.is_dir():
        raise ValueError(f"找不到训练记录：{run_name}")
    comp = read_json(run_dir / "completion_check.json", {}) or {}
    if not comp.get("success"):
        raise ValueError("该次训练未通过完整性检查，禁止部署")
    cand = comp.get("candidate") or {}
    if cand.get("task") != task or not cand.get("path"):
        raise ValueError("候补权重记录与目标模块不匹配")
    source = model_registry.model_record_path(cand["path"])
    if not source.is_file():
        raise FileNotFoundError(f"候补权重文件不存在：{source}")

    # 部署前保存上一版回退快照
    prev_path = root / "models" / "current.prev.json"
    prev_map = read_json(prev_path, {}) or {}
    cur_map = read_json(root / "models" / "current.json", {}) or {}
    old_row = cur_map.get(task)
    if old_row and old_row.get("path") and (root / old_row["path"]).is_file():
        prev_map[task] = old_row
    else:
        default_rel = "models/" + model_registry.DEFAULTS[task]
        default_file = root / default_rel
        if default_file.is_file():
            backup_file = default_file.with_name(f"{default_file.stem}_prev_backup.pt")
            if not backup_file.is_file():
                shutil.copy2(default_file, backup_file)
            prev_map[task] = {
                "task": task,
                "path": str(backup_file.relative_to(root)),
                "sha256": sha(backup_file),
                "finite": True,
                "run": "初始部署备份",
                "updated": now_iso(),
            }
    write_json(prev_path, prev_map)

    launch = read_json(run_dir / "launch.json", {}) or {}
    purpose = _sanitize_purpose(launch.get("purpose") or "工作台部署")
    published = model_registry.publish(task, source, run_dir, purpose=purpose)
    return {"ok": True, "task": task, "run": run_name, "deployed": published, "message": f"已将 {TASK_META[task]['name']} 切换为 {run_name}"}


def rollback_model(task: str, root: Path = ROOT) -> dict:
    """将指定模块回退到上一次部署前备份的权重。"""
    if task not in ALL_TASKS:
        raise ValueError(f"不支持的模块：{task}")
    prev_path = root / "models" / "current.prev.json"
    prev_map = read_json(prev_path, {}) or {}
    prev_row = prev_map.get(task)
    if not prev_row or not prev_row.get("path"):
        raise ValueError(f"{TASK_META[task]['name']} 没有可回退的历史权重记录")
    src = model_registry.model_record_path(prev_row["path"])
    if not src.is_file():
        raise FileNotFoundError(f"回退权重文件不存在：{src}")
    evidence = model_registry.inspect_weight(src, task)

    alias = (root / "models" / ("cnn/%s.pt" % task)) if task in CNN_TASKS else (root / "models" / model_registry.DEFAULTS[task])
    pending = alias.with_suffix(".pt.pending")
    shutil.copy2(src, pending)
    pending.replace(alias)

    cur_map = read_json(root / "models" / "current.json", {}) or {}
    restored = {
        **prev_row,
        **evidence,
        "alias": str(alias.relative_to(root)),
        "restored_at": now_iso(),
    }
    cur_map[task] = restored
    write_json(root / "models" / "current.json", cur_map)
    return {"ok": True, "task": task, "restored": restored, "message": f"已将 {TASK_META[task]['name']} 回退到上一版权重（{src.name}）"}


def get_training_overview(
    root: Path = ROOT,
    batches_root: Path | None = None,
    *,
    active_run_ids: set[str] | list[str] | tuple[str, ...] | None = None,
) -> dict:
    """返回工作台「模型训练」面板所需的全部状态：硬件、各模块样本数、策略推荐、当前权重、可回退状态、历史训练列表。"""
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import core as wb_core

    eff_root = Path(root).resolve()
    b_root = batches_root or (eff_root / "batches")
    db_cfg = get_training_db_config(root_dir=eff_root, batches_root=b_root)
    eff_data = _effective_data_root(eff_root, batches_root=b_root)

    hw = detect_hardware()
    cur_map = read_json(eff_root / "models" / "current.json", {}) or {}
    prev_map = read_json(eff_root / "models" / "current.prev.json", {}) or {}
    choice_ds = _count_choice_reviewed(eff_data)

    modules = []
    for task in ALL_TASKS:
        meta = TASK_META[task]
        if task in YOLO_TASKS:
            ds = _count_reviewed_yolo(eff_root, task, data_root=eff_data)
        else:
            ds = dict(choice_ds)
        cur_row = cur_map.get(task) or {}
        cur_path = cur_row.get("path") or ("models/" + model_registry.DEFAULTS[task])
        cur_exists = (eff_root / cur_path).is_file()
        pre_name = TASK_PRETRAINED.get(task, "")
        pre_exists = bool(pre_name and (eff_root / "models" / "pretrained" / pre_name).is_file())
        has_rollback = bool((prev_map.get(task) or {}).get("path") and (eff_root / prev_map[task]["path"]).is_file())
        if cur_exists:
            cur_weight_label = Path(cur_path).name
        elif pre_exists:
            cur_weight_label = f"未部署（自动用 {pre_name} 底座首训）"
        elif task == "m4":
            cur_weight_label = "未部署（需 yolo11s.pt 底座首训）"
        else:
            cur_weight_label = "未就绪"

        rec = recommend_training_strategy(
            task,
            ds.get("reviewed", 0),
            cur_exists,
            old_count=ds.get("old_reviewed") if task in YOLO_TASKS else None,
            new_count=ds.get("new_reviewed") if task in YOLO_TASKS else None,
            pretrained_exists=pre_exists,
        )
        modules.append({
            "task": task,
            **meta,
            "dataset": ds,
            "current_weight": cur_weight_label,
            "current_exists": cur_exists,
            "pretrained_weight": pre_name,
            "pretrained_exists": pre_exists,
            "can_train_from_base": bool(cur_exists or pre_exists),
            "has_rollback": has_rollback,
            "strategy_recommendation": rec,
        })

    active_batch = wb_core.get_active_batch(b_root)
    return {
        "ok": True,
        "training_db_dir": str(eff_data),
        "is_custom_dir": eff_data != (eff_root / "data").resolve(),
        "training_db_enabled": bool(db_cfg["training_db_enabled"]),
        "hardware": hw,
        "train_modes": [
            {
                "id": "finetune",
                "label": "防遗忘微调（默认）",
                "is_default": True,
                "desc": "从 current.pt 起步；无历史大库时自动降 LR + 冻结主干，有历史大库时自动启用老数据回放 + 新样本加权。",
            },
            {
                "id": "coco_retrain",
                "label": "从 COCO 底座全量重训（高级）",
                "is_default": False,
                "desc": "显式可选；从 yolo11n/s.pt 预训练底座全量重训，解锁适度试卷安全几何增强（锁定 flipud=0），适合全量库或首次从零训练。",
            },
        ],
        "modules": modules,
        "runs": list_training_runs(eff_root, active_run_ids=active_run_ids),
        "active_batch": active_batch,
    }


# ---------------------------------------------------------------------------
# 训练空间统计与一键安全清理（GET /api/train/storage & POST /api/train/storage/clean）
# ---------------------------------------------------------------------------

_PROTECTED_WEIGHT_FILENAMES = frozenset({
    "current.pt",
    "choice_mark_cnn.pt",
    "choice.pt",
    "m1.pt",
    "m2.pt",
    "m3.pt",
    "m4.pt",
    "orient_page.pt",
    "prev.pt",
})
_PROTECTED_MODEL_SUBDIRS = ("pretrained", "对比")
_CANDIDATE_MODEL_SUBDIRS = ("m1", "m2", "m3", "m4", "cnn", "orient")
_RUN_MARKER_FILES = (
    "launch.json",
    "completion_check.json",
    "exit_status.json",
    "heartbeat.json",
    "snapshot_audit.json",
    "summary.json",
    "results.csv",
    "train.log",
    "training_args.json",
    "args.yaml",
    "candidate.json",
    "last.pt",
    "best.pt",
)


def _dir_size_and_files(path: Path) -> tuple[int, int]:
    """非递归迭代扫描目录体积与文件数（纯只读，不存在返回 (0, 0)，绝不创建目录）。"""
    if not path.is_dir():
        return 0, 0
    total_bytes = 0
    file_count = 0
    stack = [str(path)]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            file_count += 1
                            total_bytes += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total_bytes, file_count


def _rel_posix(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.resolve().as_posix()


def _is_under_any(path: Path, roots: set[Path]) -> bool:
    rp = path.resolve()
    for base in roots:
        try:
            if rp == base or rp.is_relative_to(base):
                return True
        except ValueError:
            pass
    return False


def _is_protected_weight_name(path: Path) -> bool:
    name_low = path.name.lower()
    if name_low in _PROTECTED_WEIGHT_FILENAMES:
        return True
    if not name_low.endswith(".pt"):
        return False
    stem_low = path.stem.lower()
    if "rollback" in stem_low:
        return True
    if (
        stem_low == "prev"
        or stem_low.startswith("prev_")
        or stem_low.startswith("prev.")
        or stem_low.endswith("_prev")
        or stem_low.endswith(".prev")
        or stem_low.endswith("_prev_backup")
        or stem_low.endswith("_backup")
    ):
        return True
    return False


def _resolve_model_pointer(raw_val: str, root: Path, models_root: Path) -> Path | None:
    s = str(raw_val or "").strip()
    if not s:
        return None
    p = Path(s)
    if p.is_absolute():
        return p.resolve()
    cand_root = (root / p).resolve()
    if cand_root.exists():
        return cand_root
    cand_models = (models_root / p).resolve()
    if cand_models.exists():
        return cand_models
    return cand_root


def _extract_pointer_records(
    obj: object,
    root: Path,
    models_root: Path,
    out_paths: set[Path],
    out_runs: set[str],
    out_shas: set[str],
) -> None:
    """递归提取 current.json / current.prev.json / rollback*.json 中的所有权重路径、run 名与 sha256。"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if isinstance(v, str):
                sv = v.strip()
                if not sv:
                    continue
                if kl in ("path", "alias", "prev", "previous", "prev_path", "rollback", "rollback_path", "backup", "backup_path", "weight", "weights"):
                    if sv.lower().endswith((".pt", ".onnx", ".pth")):
                        resolved = _resolve_model_pointer(sv, root, models_root)
                        if resolved is not None:
                            out_paths.add(resolved)
                elif kl in ("run", "prev_run", "rollback_run", "run_id"):
                    rname = Path(sv).name
                    if rname and rname not in (".", ".."):
                        out_runs.add(rname)
                elif kl == "sha256" and len(sv) >= 16:
                    out_shas.add(sv.lower())
            elif isinstance(v, (dict, list)):
                _extract_pointer_records(v, root, models_root, out_paths, out_runs, out_shas)
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, str) and item.strip().lower().endswith((".pt", ".onnx", ".pth")):
                resolved = _resolve_model_pointer(item, root, models_root)
                if resolved is not None:
                    out_paths.add(resolved)
            elif isinstance(item, (dict, list)):
                _extract_pointer_records(item, root, models_root, out_paths, out_runs, out_shas)


def _collect_weight_protection(
    root: Path,
    active_run_ids: set[str],
) -> tuple[set[Path], set[str], set[Path], set[str]]:
    """收集硬性安全锁保护集合：(protected_paths, protected_run_names, protected_subtrees, protected_shas)。"""
    eff_root = Path(root).resolve()
    models_root = (eff_root / "models").resolve()
    protected_subtrees: set[Path] = {(models_root / sub).resolve() for sub in _PROTECTED_MODEL_SUBDIRS}
    protected_paths: set[Path] = set()
    protected_run_names: set[str] = set(active_run_ids)
    protected_shas: set[str] = set()

    # 1) 默认线上别名
    for rel in model_registry.DEFAULTS.values():
        protected_paths.add((models_root / rel).resolve())

    # 2) current.json / current.prev.json / rollback*.json 中所有指针
    pointer_files: list[Path] = [
        models_root / "current.json",
        models_root / "current.prev.json",
    ]
    if models_root.is_dir():
        try:
            for p in models_root.iterdir():
                if p.is_file() and p.suffix.lower() == ".json" and "rollback" in p.name.lower():
                    pointer_files.append(p)
        except OSError:
            pass
    for pf in pointer_files:
        data = _read_dict(pf)
        if data:
            _extract_pointer_records(data, eff_root, models_root, protected_paths, protected_run_names, protected_shas)

    # 3) models/ 下受保护目录（pretrained/、对比/）与受保护文件名（current.pt、choice_mark_cnn.pt、prev.pt、rollback* 等）
    if models_root.is_dir():
        stack = [models_root]
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        ep = Path(entry.path)
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(ep)
                        elif entry.is_file(follow_symlinks=False):
                            rp = ep.resolve()
                            if _is_under_any(rp, protected_subtrees):
                                if rp.suffix.lower() in (".pt", ".onnx", ".pth"):
                                    protected_paths.add(rp)
                            elif _is_protected_weight_name(rp):
                                protected_paths.add(rp)
            except OSError:
                pass

    return protected_paths, protected_run_names, protected_subtrees, protected_shas


def _is_run_directory(p: Path) -> bool:
    if any((p / marker).exists() for marker in _RUN_MARKER_FILES):
        return True
    if (p / "weights").is_dir() or (p / "dataset_snapshot").is_dir():
        return True
    prefix = p.name.split("_")[0].lower() if "_" in p.name else ""
    return prefix in ("m1", "m2", "m3", "m4", "choice", "digit", "orient")


def _classify_run_dir(
    p: Path,
    eff_root: Path,
    active_run_ids: set[str],
    protected_run_names: set[str],
    protected_shas: set[str],
) -> dict:
    launch = _read_dict(p / "launch.json")
    audit = _read_dict(p / "snapshot_audit.json")
    comp = _read_dict(p / "completion_check.json")
    exit_st = _read_dict(p / "exit_status.json")
    hb = _read_dict(p / "heartbeat.json")
    summary = _read_dict(p / "summary.json")
    manual_stop = (p / "manual_stop.json").is_file() or bool(exit_st.get("manual_stop"))

    raw_task = launch.get("task") or audit.get("task") or summary.get("task") or (p.name.split("_")[0] if "_" in p.name else "unknown")
    task = str(raw_task or "unknown").strip().lower() or "unknown"

    raw_cand = comp.get("candidate")
    candidate = raw_cand if isinstance(raw_cand, dict) else _read_dict(p / "candidate.json")
    cand_path_raw = str(candidate.get("path") or "").strip()
    cand_sha = str(candidate.get("sha256") or "").strip().lower()
    cand_resolved = (eff_root / cand_path_raw).resolve() if cand_path_raw else None

    is_running = bool(p.name in active_run_ids or (hb.get("status") == "running" and not exit_st))
    is_protected = bool(
        is_running
        or p.name in protected_run_names
        or (cand_sha and cand_sha in protected_shas)
    )
    if is_running:
        status = "running"
    elif comp.get("success"):
        status = "success"
    elif manual_stop:
        status = "aborted"
    elif comp or exit_st:
        status = "failed"
    else:
        status = "incomplete"

    return {
        "run_id": p.name,
        "path": p,
        "task": task,
        "status": status,
        "is_running": is_running,
        "is_protected": is_protected,
        "candidate_path": cand_resolved,
        "candidate_sha": cand_sha,
    }


def _scan_storage_snapshot(
    root: Path,
    batches_root: Path | None = None,
    *,
    active_run_ids: set[str] | list[str] | tuple[str, ...] | None = None,
) -> tuple[dict, dict]:
    """内部核心扫描：返回 (公开 JSON storage 字典, 内部安全锁元信息)，纯只读绝不建目录。"""
    eff_root = Path(root).resolve()
    b_root = batches_root or (eff_root / "batches")
    db_cfg = get_training_db_config(root_dir=eff_root, batches_root=b_root)
    data_root = _effective_data_root(eff_root, batches_root=b_root)
    default_data_dir = (eff_root / "data").resolve()
    train_root = (eff_root / "train").resolve()
    models_root = (eff_root / "models").resolve()

    active_set = {str(x).strip() for x in (active_run_ids or ()) if str(x).strip()}
    protected_paths, protected_run_names, protected_subtrees, protected_shas = _collect_weight_protection(eff_root, active_set)

    # 1) data/ 统计（按任务 m1..m4, choice）
    data_bytes, data_file_count = _dir_size_and_files(data_root)
    tasks_breakdown: dict[str, dict] = {}
    total_reviewed = 0
    for task in ALL_TASKS:
        t_bytes, _ = _dir_size_and_files(data_root / task)
        if task in YOLO_TASKS:
            ds = _count_reviewed_yolo(eff_root, task, data_root=data_root)
        else:
            ds = _count_choice_reviewed(data_root)
        rev = int(ds.get("reviewed") or 0)
        tot = int(ds.get("total_images") or 0)
        total_reviewed += rev
        tasks_breakdown[task] = {
            "bytes": t_bytes,
            "reviewed": rev,
            "total": tot,
        }

    # 2) train/ 统计（run_count、failed_runs、stale_last_pt、存活候选引用）
    train_bytes, _ = _dir_size_and_files(train_root)
    run_count = 0
    failed_runs_items: list[dict] = []
    stale_last_pt_items: list[dict] = []
    referenced_candidate_paths: set[Path] = set()
    running_run_names: set[str] = set(active_set)
    effective_protected_runs: set[str] = set(protected_run_names)

    if train_root.is_dir():
        try:
            subdirs = sorted((p for p in train_root.iterdir() if p.is_dir() and not p.name.startswith(".")), key=lambda x: x.name)
        except OSError:
            subdirs = []
        for p in subdirs:
            if not _is_run_directory(p):
                continue
            run_count += 1
            info = _classify_run_dir(p, eff_root, active_set, protected_run_names, protected_shas)
            if info["is_running"]:
                running_run_names.add(p.name)
            if info["is_protected"]:
                effective_protected_runs.add(p.name)
                if info["candidate_path"] is not None:
                    protected_paths.add(info["candidate_path"])

            if info["status"] in ("failed", "aborted", "incomplete") and not info["is_protected"]:
                r_bytes, _ = _dir_size_and_files(p)
                failed_runs_items.append({
                    "run_id": p.name,
                    "task": info["task"],
                    "status": info["status"],
                    "bytes": r_bytes,
                })
            elif info["status"] == "success":
                if info["candidate_path"] is not None and info["candidate_path"].is_file():
                    referenced_candidate_paths.add(info["candidate_path"])
                if not info["is_running"]:
                    for lp in (p / "weights" / "last.pt", p / "last.pt"):
                        if lp.is_file() and not lp.is_symlink():
                            lrp = lp.resolve()
                            if lrp not in protected_paths:
                                try:
                                    lsz = lp.stat().st_size
                                except OSError:
                                    lsz = 0
                                stale_last_pt_items.append({
                                    "run_id": p.name,
                                    "path": _rel_posix(lrp, eff_root),
                                    "bytes": lsz,
                                })

    # 3) models/ 统计（protected_weights、candidate_count、duplicate_candidates）
    models_bytes, _ = _dir_size_and_files(models_root)
    existing_protected: list[Path] = sorted(p for p in protected_paths if p.is_file())
    protected_weights_rel = [_rel_posix(p, eff_root) for p in existing_protected]

    candidate_files: list[tuple[str, Path, int, float]] = []
    if models_root.is_dir():
        for sub_name in _CANDIDATE_MODEL_SUBDIRS:
            sub_dir = models_root / sub_name
            if not sub_dir.is_dir():
                continue
            try:
                for entry in sorted(os.scandir(sub_dir), key=lambda e: e.name):
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    ep = Path(entry.path).resolve()
                    if ep.suffix.lower() != ".pt":
                        continue
                    if ep in protected_paths or _is_under_any(ep, protected_subtrees) or _is_protected_weight_name(ep):
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                        fsize, fmtime = st.st_size, st.st_mtime
                    except OSError:
                        fsize, fmtime = 0, 0.0
                    task_label = "choice" if (sub_name == "cnn" and ep.name.lower().startswith("choice")) else sub_name
                    candidate_files.append((task_label, ep, fsize, fmtime))
            except OSError:
                pass

    # 仅在文件大小碰撞时才计算 SHA-256（避免无意义大文件全量读盘）
    protected_by_size: dict[int, list[Path]] = {}
    for pp in existing_protected:
        if pp.suffix.lower() != ".pt":
            continue
        try:
            protected_by_size.setdefault(pp.stat().st_size, []).append(pp)
        except OSError:
            pass

    cand_by_size: dict[int, list[tuple[str, Path, int, float]]] = {}
    for item in candidate_files:
        cand_by_size.setdefault(item[2], []).append(item)

    sha_cache: dict[Path, str] = {}

    def _file_sha(fp: Path) -> str:
        if fp not in sha_cache:
            try:
                sha_cache[fp] = sha(fp)
            except OSError:
                sha_cache[fp] = ""
        return sha_cache[fp]

    dup_seen_paths: set[Path] = set()
    duplicate_candidates_items: list[dict] = []

    # 3a) 与受保护权重内容完全一致的冗余候补副本
    for task_label, cp, csize, _ in candidate_files:
        prot_same_size = protected_by_size.get(csize)
        if not prot_same_size:
            continue
        c_sha = _file_sha(cp)
        if not c_sha:
            continue
        if any(_file_sha(pp) == c_sha for pp in prot_same_size):
            dup_seen_paths.add(cp)
            duplicate_candidates_items.append({
                "task": task_label,
                "path": _rel_posix(cp, eff_root),
                "bytes": csize,
            })

    # 3b) 同内容多份候补权重（保留最新一份，其余较旧副本归为可清理重复候补）
    for csize, group in cand_by_size.items():
        if len(group) < 2:
            continue
        by_sha: dict[str, list[tuple[str, Path, int, float]]] = {}
        for item in group:
            if item[1] in dup_seen_paths:
                continue
            h = _file_sha(item[1])
            if h:
                by_sha.setdefault(h, []).append(item)
        for h, dup_group in by_sha.items():
            if len(dup_group) < 2:
                continue
            dup_group.sort(key=lambda x: (x[3], x[1].name), reverse=True)
            for task_label, cp, sz, _ in dup_group[1:]:
                if cp not in dup_seen_paths:
                    dup_seen_paths.add(cp)
                    duplicate_candidates_items.append({
                        "task": task_label,
                        "path": _rel_posix(cp, eff_root),
                        "bytes": sz,
                    })

    # 3c) 未被任何当前/回退指针或存活成功 run 引用的孤立候补权重
    for task_label, cp, csize, _ in candidate_files:
        if cp in dup_seen_paths:
            continue
        if cp not in referenced_candidate_paths:
            dup_seen_paths.add(cp)
            duplicate_candidates_items.append({
                "task": task_label,
                "path": _rel_posix(cp, eff_root),
                "bytes": csize,
            })

    duplicate_candidates_items.sort(key=lambda x: x["path"])

    failed_bytes = sum(int(x["bytes"]) for x in failed_runs_items)
    stale_bytes = sum(int(x["bytes"]) for x in stale_last_pt_items)
    dup_cand_bytes = sum(int(x["bytes"]) for x in duplicate_candidates_items)
    train_reclaimable = failed_bytes + stale_bytes
    total_reclaimable = train_reclaimable + dup_cand_bytes

    payload = {
        "ok": True,
        "training_db_dir": str(data_root),
        "is_custom_dir": data_root != default_data_dir,
        "training_db_enabled": bool(db_cfg["training_db_enabled"]),
        "total_bytes": data_bytes + train_bytes + models_bytes,
        "total_reviewed": total_reviewed,
        "breakdown": {
            "data": {
                "path": str(data_root),
                "bytes": data_bytes,
                "file_count": data_file_count,
                "tasks": tasks_breakdown,
            },
            "train": {
                "path": str(train_root),
                "bytes": train_bytes,
                "run_count": run_count,
                "failed_run_count": len(failed_runs_items),
                "stale_last_pt_count": len(stale_last_pt_items),
                "reclaimable_bytes": train_reclaimable,
            },
            "models": {
                "path": str(models_root),
                "bytes": models_bytes,
                "candidate_count": len(candidate_files),
                "protected_count": len(protected_weights_rel),
                "reclaimable_bytes": dup_cand_bytes,
            },
        },
        "cleanable": {
            "failed_runs": {
                "count": len(failed_runs_items),
                "bytes": failed_bytes,
                "items": failed_runs_items,
            },
            "stale_last_pt": {
                "count": len(stale_last_pt_items),
                "bytes": stale_bytes,
                "items": stale_last_pt_items,
            },
            "duplicate_candidates": {
                "count": len(duplicate_candidates_items),
                "bytes": dup_cand_bytes,
                "items": duplicate_candidates_items,
            },
            "total_reclaimable_bytes": total_reclaimable,
        },
        "protected_weights": protected_weights_rel,
    }
    meta = {
        "root": eff_root,
        "train_root": train_root,
        "models_root": models_root,
        "running_run_names": running_run_names,
        "protected_run_names": effective_protected_runs,
        "protected_paths": protected_paths,
        "protected_subtrees": protected_subtrees,
        "protected_shas": protected_shas,
    }
    return payload, meta


def get_training_storage(
    root: Path = ROOT,
    batches_root: Path | None = None,
    *,
    active_run_ids: set[str] | list[str] | tuple[str, ...] | None = None,
) -> dict:
    """精确统计训练库 data/、train/、models/ 空间占用与可安全清理项（纯只读，零建目录）。"""
    payload, _ = _scan_storage_snapshot(root, batches_root, active_run_ids=active_run_ids)
    return payload


def _is_safe_run_id(raw_id: object, train_root: Path) -> tuple[bool, Path | None, str]:
    if not isinstance(raw_id, str):
        return False, None, "非法 run_id（类型错误）"
    rid = raw_id.strip()
    if not rid or rid in (".", "..") or "/" in rid or "\\" in rid or ":" in rid or Path(rid).name != rid:
        return False, None, "非法路径（禁止路径穿越或包含路径分隔符）"
    try:
        cand = (train_root / rid).resolve()
    except OSError:
        return False, None, "非法路径（无法解析）"
    if cand.parent != train_root.resolve():
        return False, None, "非法路径（目标超出 train/ 目录边界）"
    return True, cand, ""


def clean_training_storage(
    root: Path = ROOT,
    batches_root: Path | None = None,
    *,
    clean_failed_runs: bool = False,
    clean_stale_last_pt: bool = False,
    clean_duplicate_candidates: bool = False,
    run_ids: list[str] | tuple[str, ...] | None = None,
    active_run_ids: set[str] | list[str] | tuple[str, ...] | None = None,
) -> dict:
    """按请求安全清理失败 run、冗余 last.pt、重复/未引用候补权重或指定废弃 run_ids。

    硬性安全锁：严禁删除运行中训练目录、线上 current.pt/choice_mark_cnn.pt、回退备份权重、
    models/pretrained/*、models/对比/*，并拦截一切路径穿越。
    """
    if run_ids is not None and not isinstance(run_ids, (list, tuple, set)):
        raise ValueError("run_ids 必须是字符串数组")

    snapshot, meta = _scan_storage_snapshot(root, batches_root, active_run_ids=active_run_ids)
    eff_root: Path = meta["root"]
    train_root: Path = meta["train_root"]
    models_root: Path = meta["models_root"]
    running_runs: set[str] = set(meta["running_run_names"])
    protected_runs: set[str] = set(meta["protected_run_names"])
    protected_paths: set[Path] = set(meta["protected_paths"])
    protected_subtrees: set[Path] = set(meta["protected_subtrees"])
    protected_shas: set[str] = set(meta["protected_shas"])

    deleted: list[dict] = []
    skipped: list[dict] = []
    deleted_run_ids: set[str] = set()

    # 1) 清理失败/中止/未完成 run
    if clean_failed_runs:
        for item in snapshot["cleanable"]["failed_runs"]["items"]:
            rid = item["run_id"]
            ok_id, rdir, reason = _is_safe_run_id(rid, train_root)
            if not ok_id or rdir is None:
                skipped.append({"label": str(rid), "reason": reason})
                continue
            if rid in running_runs:
                skipped.append({"label": rid, "reason": "训练任务运行中，禁止删除"})
                continue
            if rid in protected_runs:
                skipped.append({"label": rid, "reason": "该训练记录受线上权重或回退备份保护，禁止删除"})
                continue
            if not rdir.is_dir():
                continue
            r_bytes, _ = _dir_size_and_files(rdir)
            try:
                shutil.rmtree(rdir)
                deleted_run_ids.add(rid)
                deleted.append({"kind": "failed_run", "label": rid, "bytes": r_bytes})
            except OSError as exc:
                skipped.append({"label": rid, "reason": f"删除失败：{exc}"})

    # 2) 按显式 run_ids 清理废弃 run（严格路径穿越 + 运行中 + 线上/回退保护）
    for raw_rid in (run_ids or ()):
        ok_id, rdir, reason = _is_safe_run_id(raw_rid, train_root)
        label = str(raw_rid)
        if not ok_id or rdir is None:
            skipped.append({"label": label, "reason": reason})
            continue
        rid = raw_rid.strip()
        if rid in deleted_run_ids:
            continue
        if not rdir.is_dir():
            skipped.append({"label": rid, "reason": "训练目录不存在"})
            continue
        info = _classify_run_dir(rdir, eff_root, running_runs, protected_runs, protected_shas)
        if info["is_running"] or rid in running_runs:
            skipped.append({"label": rid, "reason": "该训练任务正在运行中，禁止删除"})
            continue
        if info["is_protected"] or rid in protected_runs:
            skipped.append({"label": rid, "reason": "该训练记录关联当前线上权重或回退备份点，禁止删除"})
            continue
        r_bytes, _ = _dir_size_and_files(rdir)
        try:
            shutil.rmtree(rdir)
            deleted_run_ids.add(rid)
            deleted.append({"kind": "run", "label": rid, "bytes": r_bytes})
        except OSError as exc:
            skipped.append({"label": rid, "reason": f"删除失败：{exc}"})

    # 3) 清理已完成 run 内的冗余中间权重 last.pt
    if clean_stale_last_pt:
        for item in snapshot["cleanable"]["stale_last_pt"]["items"]:
            rid = item["run_id"]
            rel_p = item["path"]
            if rid in deleted_run_ids:
                continue
            if rid in running_runs:
                skipped.append({"label": rel_p, "reason": "训练任务运行中，禁止删除 last.pt"})
                continue
            target = (eff_root / rel_p).resolve()
            if (
                not target.is_relative_to(train_root)
                or target.name.lower() != "last.pt"
                or target in protected_paths
                or not target.is_file()
            ):
                skipped.append({"label": rel_p, "reason": "目标不满足安全清理条件，已跳过"})
                continue
            try:
                fbytes = target.stat().st_size
                target.unlink()
                deleted.append({"kind": "stale_last_pt", "label": rel_p, "bytes": fbytes})
            except OSError as exc:
                skipped.append({"label": rel_p, "reason": f"删除失败：{exc}"})

    # 4) 清理 models/ 下重复或未引用的候补权重（二次强校验硬性安全锁）
    if clean_duplicate_candidates:
        # 若上面刚删了部分 run，重新扫描获取最新未引用候补集合（仍保持全部安全锁）
        if deleted_run_ids:
            cand_snap, cand_meta = _scan_storage_snapshot(root, batches_root, active_run_ids=active_run_ids)
            dup_items = cand_snap["cleanable"]["duplicate_candidates"]["items"]
            protected_paths = set(cand_meta["protected_paths"])
            protected_subtrees = set(cand_meta["protected_subtrees"])
        else:
            dup_items = snapshot["cleanable"]["duplicate_candidates"]["items"]

        for item in dup_items:
            rel_p = item["path"]
            target = (eff_root / rel_p).resolve()
            if (
                not target.is_relative_to(models_root)
                or target.suffix.lower() != ".pt"
                or _is_under_any(target, protected_subtrees)
                or target in protected_paths
                or _is_protected_weight_name(target)
            ):
                skipped.append({"label": rel_p, "reason": "命中受保护权重安全锁，禁止删除"})
                continue
            if not target.is_file():
                continue
            try:
                fbytes = target.stat().st_size
                target.unlink()
                deleted.append({"kind": "duplicate_candidate", "label": rel_p, "bytes": fbytes})
            except OSError as exc:
                skipped.append({"label": rel_p, "reason": f"删除失败：{exc}"})

    freed_bytes = sum(int(d["bytes"]) for d in deleted)
    refreshed = get_training_storage(root, batches_root, active_run_ids=active_run_ids)
    return {
        "ok": True,
        "freed_bytes": freed_bytes,
        "deleted_count": len(deleted),
        "deleted": deleted,
        "skipped": skipped,
        "storage": refreshed,
    }


def main():
    ap = argparse.ArgumentParser(description="工作台模型双模训练桥接 CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run-train", help="生成独立快照并执行受监督防 NaN 双模训练")
    p_run.add_argument("--task", required=True, choices=ALL_TASKS)
    p_run.add_argument("--train-mode", default=DEFAULT_TRAIN_MODE, choices=TRAIN_MODES)
    p_run.add_argument("--purpose", default="工作台微调")
    p_run.add_argument("--run", default=None)
    p_run.add_argument("--data-root", default=None, help="显式指定训练数据库根目录（默认读取 config.json training_db_dir）")
    p_run.add_argument("--epochs", type=int, default=None)
    p_run.add_argument("--imgsz", type=int, default=None)
    p_run.add_argument("--batch", type=int, default=None)
    p_run.add_argument("--device", default=None)
    p_run.add_argument("--lr", type=float, default=None)
    p_run.add_argument("--freeze", type=int, default=None)
    p_run.add_argument("--patience", type=int, default=None)
    p_run.add_argument("--scale", type=float, default=None)
    p_run.add_argument("--translate", type=float, default=None)
    p_run.add_argument("--degrees", type=float, default=None)
    p_run.add_argument("--fliplr", type=float, default=None)
    p_run.add_argument("--replay-ratio", type=float, default=None)
    p_run.add_argument("--replay-max-old", type=int, default=None)
    p_run.add_argument("--no-replay", action="store_true")
    p_run.add_argument("--new-sample-repeat", type=int, default=None)
    p_run.add_argument("--skip-dual-eval", action="store_true")

    args = ap.parse_args()
    if args.cmd == "run-train":
        res = run_supervised_training(
            task=args.task,
            purpose=args.purpose,
            epochs=args.epochs,
            imgsz=args.imgsz,
            batch=args.batch,
            device=args.device,
            lr=args.lr,
            run_name=args.run,
            train_mode=args.train_mode,
            freeze=args.freeze,
            patience=args.patience,
            scale=args.scale,
            translate=args.translate,
            degrees=args.degrees,
            fliplr=args.fliplr,
            replay_enabled=(False if args.no_replay else None),
            replay_ratio=args.replay_ratio,
            replay_max_old=args.replay_max_old,
            new_sample_repeat=args.new_sample_repeat,
            skip_dual_eval=bool(args.skip_dual_eval),
            data_root=args.data_root,
        )
        ok = bool(res.get("result", {}).get("success"))
        sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
