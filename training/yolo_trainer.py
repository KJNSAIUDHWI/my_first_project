# -*- coding: utf-8 -*-
"""YOLO 四级检测统一训练入口（m1 版面分区 / m2 选择题框 / m3 填空实验大题框 / m4 小题号与填空行）。

支持双模训练策略：
  - 默认 finetune（防遗忘微调，从 current.pt 起步；无 current.pt 时自动安全回退 COCO 预训练底座）
  - 可选 coco_retrain（从 COCO 预训练底座全量重训，解锁适度试卷安全几何增强并锁定 flipud=0）
  - 训练结束后自动在 overall / old_val / new_val 拆分验证并写入 summary.json

用法：
  python training/yolo_trainer.py --task m1 --data <snapshot/data.yaml> --name <run_name>
  python training/yolo_trainer.py --task m3 --data <snapshot/data.yaml> --name <run_name> --train-mode coco_retrain
"""
import argparse
import sys
from pathlib import Path

ROOT_DIR = str(Path(__file__).resolve().parents[1])
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import cv2  # noqa: E402
cv2.setNumThreads(0)
import torch  # noqa: E402
from ultralytics import YOLO  # noqa: E402

from engine import model_registry  # noqa: E402
from engine.paths import TRAIN, pretrained  # noqa: E402
from training.grad_guard import GradGuardTrainer  # noqa: E402
from training.records import (  # noqa: E402
    build_dual_val_summary,
    normalize_val_metrics,
    now as now_iso,
    read_json,
    write_json,
    write_run_summary,
)
from training.snapshot_dataset import SnapshotValidator  # noqa: E402
from training.yolo_snapshot import (  # noqa: E402
    DEFAULT_TRAIN_MODE,
    TRAIN_MODES,
    resolve_yolo_strategy,
    validate_training_input,
)

TASK_DEFAULTS = {
    "m1": {"model": "yolo11n.pt", "batch": 8, "fliplr": 0.5, "epochs": 50},
    "m2": {"model": "yolo11s.pt", "batch": 4, "fliplr": 0.0, "epochs": 50},
    "m3": {"model": "yolo11s.pt", "batch": 4, "fliplr": 0.0, "epochs": 50},
    "m4": {"model": "yolo11s.pt", "batch": 8, "fliplr": 0.0, "epochs": 60},
}


def build_arg_parser():
    ap = argparse.ArgumentParser(description="YOLO 四级检测模型防 NaN 双模训练入口")
    ap.add_argument("--task", choices=("m1", "m2", "m3", "m4"), required=True, help="检测阶段：m1/m2/m3/m4")
    ap.add_argument("--data", required=True, help="快照 data.yaml 路径")
    ap.add_argument("--name", required=True, help="train/ 下的本次训练目录名")
    ap.add_argument("--train-mode", choices=TRAIN_MODES, default=DEFAULT_TRAIN_MODE, help="训练策略：finetune（默认防遗忘微调）或 coco_retrain（可选 COCO 底座全量重训）")
    ap.add_argument("--model", default=None, help="起点权重路径（缺省时按策略自动选 current.pt 或 COCO 预训练底座）")
    ap.add_argument("--baseline-model", default=None, help="用于防遗忘双指标对照的当前线上权重路径")
    ap.add_argument("--epochs", type=int, default=None)
    ap.add_argument("--imgsz", type=int, default=1024)
    ap.add_argument("--batch", type=int, default=None)
    ap.add_argument("--device", default="0")
    ap.add_argument("--workers", type=int, default=4, help="数据加载线程数；CPU 可设为 0")
    ap.add_argument("--patience", type=int, default=None)
    ap.add_argument("--freeze", type=int, default=None, help="冻结前 N 层主干；小样本微调默认 10，全量重训默认 0")
    ap.add_argument("--optimizer", default="AdamW")
    ap.add_argument("--lr0", type=float, default=None)
    ap.add_argument("--lrf", type=float, default=0.01)
    ap.add_argument("--momentum", type=float, default=0.937)
    ap.add_argument("--weight-decay", type=float, default=0.0005)
    ap.add_argument("--warmup", type=float, default=None)
    ap.add_argument("--warmup-bias-lr", type=float, default=None)
    ap.add_argument("--erasing", type=float, default=0.0)
    ap.add_argument("--deterministic", action="store_true")
    ap.add_argument("--scale", type=float, default=None)
    ap.add_argument("--translate", type=float, default=None)
    ap.add_argument("--degrees", type=float, default=None, help="温和旋转增强上限（度）；全量重训默认 2.0")
    ap.add_argument("--fliplr", type=float, default=None, help="水平翻转概率；m2/m3/m4 默认 0")
    ap.add_argument("--flipud", type=float, default=0.0, help="垂直翻转概率（试卷场景强制锁定 0.0）")
    ap.add_argument("--amp", action="store_true", help="启用混合精度（数值保护始终开启）")
    ap.add_argument("--no-cudnn", action="store_true")
    ap.add_argument("--no-grad-guard", action="store_true", help="已停用：数值保护不可关闭")
    ap.add_argument("--skip-dual-eval", action="store_true", help="跳过训练后 old_val/new_val 双指标拆分评估")
    return ap


def resolve_trainer_config(args, run_dir, *, current_weight_override=None, pretrained_weight_override=None):
    """结合 snapshot_audit.json 与命令行覆盖项，解析本次训练的最终策略与 Ultralytics 参数。"""
    if abs(float(getattr(args, "flipud", 0.0) or 0.0)) > 1e-9:
        raise ValueError("试卷版面训练禁止开启上下翻转（flipud 必须为 0.0）")

    defaults = TASK_DEFAULTS[args.task]
    audit = read_json(Path(run_dir) / "snapshot_audit.json", {}) or {}
    cohort = audit.get("cohort_counts") or {}
    audit_counts = audit.get("counts") or {}
    pre_path = Path(pretrained_weight_override) if pretrained_weight_override is not None else pretrained(defaults["model"])

    if current_weight_override is not None:
        cur_path = Path(current_weight_override) if current_weight_override else None
    elif args.model:
        cand = Path(args.model)
        if args.train_mode == "finetune" and cand.resolve() != pre_path.resolve():
            cur_path = cand
        else:
            try:
                cur_path = model_registry.current(args.task)
            except (FileNotFoundError, ValueError):
                cur_path = None
    else:
        try:
            cur_path = model_registry.current(args.task)
        except (FileNotFoundError, ValueError):
            cur_path = None

    old_train_count = int(cohort.get("old_train_total") or 0)
    new_train_count = int(cohort.get("new_train") or 0)
    total_reviewed = int(audit_counts.get("train") or 0) + int(audit_counts.get("val") or 0)
    # 兼容未带 cohort_counts 的旧快照
    if old_train_count == 0 and new_train_count == 0 and audit_counts.get("train"):
        new_train_count = int(audit_counts["train"])

    strategy = resolve_yolo_strategy(
        args.task,
        train_mode=getattr(args, "train_mode", DEFAULT_TRAIN_MODE),
        current_weight=cur_path,
        pretrained_weight=pre_path,
        total_reviewed=total_reviewed,
        old_train_count=old_train_count,
        new_train_count=new_train_count,
        epochs=args.epochs,
        lr0=args.lr0,
        freeze=args.freeze,
        patience=args.patience,
        scale=args.scale,
        translate=args.translate,
        degrees=args.degrees,
        fliplr=args.fliplr,
        warmup=args.warmup,
        warmup_bias_lr=args.warmup_bias_lr,
    )

    model_path = args.model or strategy["initial_model"] or str(pre_path)
    if args.model:
        strategy["initial_model"] = str(args.model)
    audit_strategy = audit.get("strategy") if isinstance(audit.get("strategy"), dict) else {}
    if audit_strategy:
        # 保留快照阶段记录的回放采样配置与冷启动回退元数据，避免被子进程重复解析冲掉
        if isinstance(audit_strategy.get("sampling"), dict):
            strategy["sampling"] = dict(audit_strategy["sampling"])
        if audit_strategy.get("cold_start_fallback") and strategy["effective_train_mode"] == "coco_retrain":
            strategy["requested_train_mode"] = audit_strategy.get("requested_train_mode") or "finetune"
            strategy["regime"] = audit_strategy.get("regime") or "cold_start_coco"
            strategy["cold_start_fallback"] = True
            strategy["fallback_reason"] = audit_strategy.get("fallback_reason") or "missing_current_weight"
            strategy["fallback_message"] = audit_strategy.get("fallback_message") or strategy.get("fallback_message", "")
    hp = strategy["hyperparams"]
    batch = int(args.batch or defaults["batch"])
    baseline_model = args.baseline_model
    if not baseline_model and cur_path and cur_path.is_file():
        baseline_model = str(cur_path)

    return {
        "model_path": str(model_path),
        "baseline_model": str(baseline_model) if baseline_model else "",
        "batch": batch,
        "strategy": strategy,
        "hyperparams": hp,
    }


def build_train_kwargs(args, run_dir, resolved, *, train_project=None):
    """构建传入 YOLO.train(...) 的完整参数字典（强制 flipud=0.0 与 GradGuardTrainer）。"""
    hp = resolved["hyperparams"]
    freeze_layers = int(hp.get("freeze") or 0)
    project_dir = str(train_project if train_project is not None else TRAIN)
    return {
        "trainer": GradGuardTrainer,
        "data": str(args.data),
        "epochs": int(hp["epochs"]),
        "imgsz": int(args.imgsz),
        "batch": int(resolved["batch"]),
        "device": args.device,
        "workers": int(args.workers),
        "amp": bool(args.amp),
        "mosaic": 0.0,
        "seed": 42,
        "patience": int(hp["patience"]),
        "freeze": freeze_layers if freeze_layers > 0 else None,
        "optimizer": args.optimizer,
        "lr0": float(hp["lr0"]),
        "lrf": float(args.lrf),
        "momentum": float(args.momentum),
        "weight_decay": float(args.weight_decay),
        "warmup_epochs": float(hp["warmup"]),
        "warmup_bias_lr": float(hp["warmup_bias_lr"]),
        "erasing": float(args.erasing),
        "deterministic": bool(args.deterministic),
        "scale": float(hp["scale"]),
        "translate": float(hp["translate"]),
        "degrees": float(hp["degrees"]),
        "fliplr": float(hp["fliplr"]),
        "flipud": 0.0,
        "project": project_dir,
        "name": args.name,
        "exist_ok": True,
    }


def evaluate_weight_on_yaml(
    weight_path,
    data_yaml,
    *,
    imgsz=1024,
    batch=4,
    device="cpu",
    workers=0,
    rect=True,
):
    """使用 SnapshotValidator 在指定快照 yaml 上评估权重并返回规范化指标字典。"""
    model = YOLO(str(weight_path))
    res = model.val(
        data=str(data_yaml),
        validator=SnapshotValidator,
        imgsz=int(imgsz),
        batch=int(batch),
        device=device,
        workers=int(workers),
        rect=bool(rect),
        plots=False,
        save_json=False,
        verbose=False,
    )
    raw = getattr(res, "results_dict", None)
    if raw is None and isinstance(res, dict):
        raw = res
    return normalize_val_metrics(raw)


def _count_list_lines(path):
    p = Path(path)
    if not p.is_file():
        return 0
    return sum(1 for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip())


def evaluate_dual_validation(
    run_dir,
    candidate_weight,
    *,
    baseline_weight=None,
    imgsz=1024,
    batch=4,
    device="cpu",
    workers=0,
    task=None,
    evaluator=None,
    regression_threshold=-0.01,
):
    """在 overall / old_val / new_val 上评估候选权重与可选基线权重，写入 run/summary.json。"""
    run_path = Path(run_dir).resolve()
    snap = run_path / "dataset_snapshot"
    audit = read_json(run_path / "snapshot_audit.json", {}) or {}
    eff_task = task or audit.get("task") or ""
    rect_flag = eff_task != "m3"

    eval_fn = evaluator or (
        lambda w, y: evaluate_weight_on_yaml(
            w, y, imgsz=imgsz, batch=batch, device=device, workers=workers, rect=rect_flag
        )
    )

    overall_yaml = snap / "data.yaml"
    old_val_yaml = snap / "old_val.yaml"
    new_val_yaml = snap / "new_val.yaml"

    val_count = _count_list_lines(snap / "val_list.txt")
    old_val_count = _count_list_lines(snap / "old_val_list.txt")
    new_val_count = _count_list_lines(snap / "new_val_list.txt")
    has_old = old_val_yaml.is_file() and old_val_count > 0
    has_new = new_val_yaml.is_file() and new_val_count > 0

    def _eval_bundle(weight):
        ov = eval_fn(weight, overall_yaml) if overall_yaml.is_file() else None
        if has_old and has_new:
            old_m = eval_fn(weight, old_val_yaml)
            new_m = eval_fn(weight, new_val_yaml)
        elif has_old and not has_new and old_val_count == val_count:
            old_m = ov
            new_m = None
        elif has_new and not has_old and new_val_count == val_count:
            old_m = None
            new_m = ov
        else:
            old_m = eval_fn(weight, old_val_yaml) if has_old else None
            new_m = eval_fn(weight, new_val_yaml) if has_new else None
        return ov, old_m, new_m

    cand_path = Path(candidate_weight)
    cand_ov, cand_old, cand_new = _eval_bundle(cand_path)

    base_ov = base_old = base_new = None
    baseline_eval_error = ""
    base_str = ""
    if baseline_weight:
        bp = Path(baseline_weight)
        if bp.is_file() and bp.resolve() != cand_path.resolve():
            base_str = str(bp)
            try:
                base_ov, base_old, base_new = _eval_bundle(bp)
            except Exception as exc:
                baseline_eval_error = str(exc)

    dual_val = build_dual_val_summary(
        overall=cand_ov,
        old_val=cand_old,
        new_val=cand_new,
        baseline_overall=base_ov,
        baseline_old_val=base_old,
        baseline_new_val=base_new,
        counts={"val": val_count, "old_val": old_val_count, "new_val": new_val_count},
        regression_threshold=regression_threshold,
    )
    if baseline_eval_error:
        dual_val["baseline_eval_error"] = baseline_eval_error

    write_run_summary(
        run_path,
        {
            "task": eff_task,
            "run": run_path.name,
            "candidate_weight": str(cand_path),
            "baseline_weight": base_str,
            "dual_val": dual_val,
            "evaluated_at": now_iso(),
        },
        merge=True,
    )
    return dual_val


def main():
    ap = build_arg_parser()
    args = ap.parse_args()

    if args.no_grad_guard:
        ap.error("数值保护不可关闭；请移除 --no-grad-guard")
    if abs(float(args.flipud or 0.0)) > 1e-9:
        ap.error("试卷版面训练禁止开启上下翻转；请保持 --flipud 0")
    if args.no_cudnn:
        torch.backends.cudnn.enabled = False
    if args.deterministic:
        torch.backends.cudnn.benchmark = False
        if not args.amp:
            torch.backends.cudnn.allow_tf32 = False
            torch.backends.cuda.matmul.allow_tf32 = False
            torch.set_float32_matmul_precision("highest")

    out = (TRAIN / args.name).resolve()
    validate_training_input(args.task, out, args.data)
    if (out / "results.csv").exists() or (out / "weights").exists():
        raise FileExistsError("运行已有训练产物，拒绝覆盖：" + str(out))
    out.mkdir(parents=True, exist_ok=True)

    resolved = resolve_trainer_config(args, out)
    strategy = resolved["strategy"]
    hp = resolved["hyperparams"]
    model_path = resolved["model_path"]
    train_kwargs = build_train_kwargs(args, out, resolved)

    train_args_record = {
        **vars(args),
        "model": model_path,
        "baseline_model": resolved["baseline_model"],
        "epochs": hp["epochs"],
        "patience": hp["patience"],
        "batch": resolved["batch"],
        "lr0": hp["lr0"],
        "freeze": hp["freeze"],
        "warmup": hp["warmup"],
        "warmup_bias_lr": hp["warmup_bias_lr"],
        "scale": hp["scale"],
        "translate": hp["translate"],
        "degrees": hp["degrees"],
        "fliplr": hp["fliplr"],
        "flipud": 0.0,
        "requested_train_mode": strategy["requested_train_mode"],
        "effective_train_mode": strategy["effective_train_mode"],
        "regime": strategy["regime"],
        "cold_start_fallback": strategy["cold_start_fallback"],
        "fallback_reason": strategy["fallback_reason"],
    }
    write_json(out / "training_args.json", train_args_record)

    audit = read_json(out / "snapshot_audit.json", {}) or {}
    write_run_summary(
        out,
        {
            "task": args.task,
            "run": out.name,
            "strategy": strategy,
            "counts": audit.get("counts") or {},
            "cohort_counts": audit.get("cohort_counts") or {},
            "training_args": {
                "model": model_path,
                "epochs": hp["epochs"],
                "patience": hp["patience"],
                "batch": resolved["batch"],
                "lr0": hp["lr0"],
                "freeze": hp["freeze"],
                "scale": hp["scale"],
                "translate": hp["translate"],
                "degrees": hp["degrees"],
                "fliplr": hp["fliplr"],
                "flipud": 0.0,
            },
        },
        merge=True,
    )

    print(f"[训练策略] {strategy['summary']}", flush=True)
    if strategy["cold_start_fallback"]:
        print(f"[冷启动回退] {strategy['fallback_message']}", flush=True)

    model = YOLO(model_path)
    model.train(**train_kwargs)

    best_pt = out / "weights" / "best.pt"
    if not args.skip_dual_eval and best_pt.is_file():
        try:
            dual_val = evaluate_dual_validation(
                out,
                best_pt,
                baseline_weight=resolved["baseline_model"] or None,
                imgsz=args.imgsz,
                batch=resolved["batch"],
                device=args.device,
                workers=args.workers,
                task=args.task,
            )
            print(f"[防遗忘双验证] {dual_val.get('verdict', '')}", flush=True)
        except Exception as exc:
            write_run_summary(out, {"dual_val_error": str(exc)}, merge=True)
            print(f"[防遗忘双验证] 评估跳过（不影响已生成权重）：{exc}", flush=True)

    print("训练产物:", out)
    print("best:", best_pt)


if __name__ == "__main__":
    main()
