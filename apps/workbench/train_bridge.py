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
from engine import model_registry  # noqa: E402
from engine.paths import DATA, MODELS, TRAIN, pretrained  # noqa: E402
from training import box_log as events, cnn_dataset as cnn_data, row_log, split_plan as fixed_dataset  # noqa: E402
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
    return stem.split(".选择题区")[0].split(".填空题区")[0].split(".单题")[0]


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


def sync_batch_to_training_data(
    root: Path = ROOT,
    batches_root: Path | None = None,
    batch_id: str | None = None,
) -> dict:
    """将当前批次中已确认审阅的页面框（M1/M2/M3）无损同步到 data/<task>/ 供微调训练。"""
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

    for task in YOLO_TASKS:
        (root / "data" / task / "images").mkdir(parents=True, exist_ok=True)
        (root / "data" / task / "log").mkdir(parents=True, exist_ok=True)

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
            data_root=root / "data",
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


def _count_reviewed_yolo(root: Path, task: str) -> dict:
    base = root / "data" / task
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
        if (log_dir / f"{stem_name}.log").is_file():
            st = events.load_state_at(root / "data", task, stem_name)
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
    plan = fixed_dataset.read_plan_at(root / "data", task) or {}
    if plan:
        old_reviewed = sum(1 for s in reviewed_stems if s in plan and plan[s].get("split") in ("train", "val"))
        new_reviewed = max(0, reviewed - old_reviewed)
    else:
        bval = load_baseline_val_names(task, data_root=root / "data", root_dir=root)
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
    eff_data_root = Path(data_root) if data_root is not None else Path(DATA)
    eff_root = Path(root_dir) if root_dir is not None else Path(ROOT)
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

    use_direct_log = data_root is not None

    candidates = []
    skipped_invalid = []
    for img_path in sorted(img_dir.glob("*.jpg")):
        stem = img_path.stem
        st = events.load_state_at(eff_data_root, task, stem) if use_direct_log else events.load_state(task, stem)
        if not st.get("reviewed") or st.get("special"):
            continue
        row_plan = plan.get(stem)
        if row_plan and row_plan.get("split") in ("test", "exclude", "empty_test"):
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

        baseline_pinned = stem in bval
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


def create_choice_workbench_snapshot(run_dir: Path) -> dict:
    """为选择题涂卡 CNN 创建独立快照。"""
    output = run_dir / "dataset_snapshot"
    rows = cnn_data.freeze("choice", output, allow_inferred=False)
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
            "strategy": strategy,
            "effective_device": eff_device,
            "effective_batch": eff_batch,
            "effective_imgsz": 0,
            "recommendation": recommend_training_strategy(task, 0, bool(cur_w and cur_w.is_file())),
        }

    eff_mode = normalize_train_mode(train_mode)
    ds = _count_reviewed_yolo(eff_root, task)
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

    meta = TASK_META[task]
    hw = detect_hardware()
    clean_purpose = _sanitize_purpose(purpose)
    name = run_name or f"{task}_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{clean_purpose}"
    run_dir = (TRAIN / name).resolve()
    if run_dir.parent != TRAIN.resolve():
        raise ValueError("run 必须位于 train/ 下一级目录")
    run_dir.mkdir(parents=True, exist_ok=True)

    cur_weight, pre_weight = _resolve_task_weights(task)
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

    print(f"[工作台训练] 开始准备 {meta['name']} 独立快照：{name}", flush=True)
    if task in YOLO_TASKS:
        audit = create_yolo_workbench_snapshot(
            task,
            run_dir,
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
        audit = create_choice_workbench_snapshot(run_dir)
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


def list_training_runs(root: Path = ROOT, limit: int = 25) -> list[dict]:
    """列出 train/ 下最近的训练记录，附带双验证指标、训练策略元数据、部署状态和可否一键启用。"""
    train_root = root / "train"
    if not train_root.is_dir():
        return []
    cur_map = _read_dict(root / "models" / "current.json")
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
        cur_row = cur_map.get(task) or {}
        is_deployed = bool(cand_sha and cur_row.get("sha256") == cand_sha)
        can_deploy = bool(
            comp.get("success")
            and cand_path
            and (root / cand_path).is_file()
        )
        metrics = _read_latest_metrics(p)
        if hb.get("status") == "running" and not exit_st:
            status = "running"
        elif comp.get("success"):
            status = "success"
        elif comp or exit_st:
            status = "failed"
        else:
            status = "incomplete"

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


def get_training_overview(root: Path = ROOT, batches_root: Path | None = None) -> dict:
    """返回工作台「模型训练」面板所需的全部状态：硬件、各模块样本数、策略推荐、当前权重、可回退状态、历史训练列表。"""
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import core as wb_core

    hw = detect_hardware()
    cur_map = read_json(root / "models" / "current.json", {}) or {}
    prev_map = read_json(root / "models" / "current.prev.json", {}) or {}
    choice_stat = wb_core._count_choice_or_digit(root, "choice", "manifest.csv")

    modules = []
    for task in ALL_TASKS:
        meta = TASK_META[task]
        if task in YOLO_TASKS:
            ds = _count_reviewed_yolo(root, task)
        else:
            ds = {
                "total_images": choice_stat["total"],
                "reviewed": choice_stat["done"],
                "ready": choice_stat["done"] >= 50,
            }
        cur_row = cur_map.get(task) or {}
        cur_path = cur_row.get("path") or ("models/" + model_registry.DEFAULTS[task])
        cur_exists = (root / cur_path).is_file()
        pre_name = TASK_PRETRAINED.get(task, "")
        pre_exists = bool(pre_name and (root / "models" / "pretrained" / pre_name).is_file())
        has_rollback = bool((prev_map.get(task) or {}).get("path") and (root / prev_map[task]["path"]).is_file())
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

    b_root = batches_root or (root / "batches")
    active_batch = wb_core.get_active_batch(b_root)
    return {
        "ok": True,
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
        "runs": list_training_runs(root),
        "active_batch": active_batch,
    }


def main():
    ap = argparse.ArgumentParser(description="工作台模型双模训练桥接 CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run-train", help="生成独立快照并执行受监督防 NaN 双模训练")
    p_run.add_argument("--task", required=True, choices=ALL_TASKS)
    p_run.add_argument("--train-mode", default=DEFAULT_TRAIN_MODE, choices=TRAIN_MODES)
    p_run.add_argument("--purpose", default="工作台微调")
    p_run.add_argument("--run", default=None)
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
        )
        ok = bool(res.get("result", {}).get("success"))
        sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
