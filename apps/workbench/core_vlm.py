# -*- coding: utf-8 -*-
"""工作台工作模式、训练库状态、推理参数与 VLM 视觉模型配置。"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

from apps.workbench.core_base import (
    DEFAULT_BATCHES_ROOT,
    IMAGE_EXTS,
    ROOT,
    load_config,
    save_env_keys,
)

def get_work_mode(batches_root: Path = DEFAULT_BATCHES_ROOT) -> str:
    cfg = load_config(batches_root)
    mode = str(cfg.get("work_mode") or "grading").strip().lower()
    return mode if mode in ("grading", "iteration") else "grading"


def resolve_training_db_dir(root: Path = ROOT, batches_root: Path = DEFAULT_BATCHES_ROOT) -> Path:
    cfg = load_config(batches_root)
    raw = str(cfg.get("training_db_dir") or "").strip()
    if raw:
        p = Path(raw)
        if not p.is_absolute():
            p = (root / p).resolve()
        return p
    return (root / "data").resolve()


def get_training_db_status(root: Path = ROOT, batches_root: Path = DEFAULT_BATCHES_ROOT) -> dict:
    """返回本地训练数据库位置、各子库样本数量与当前回流开关状态。"""
    cfg = load_config(batches_root)
    mode = get_work_mode(batches_root)
    db_dir = resolve_training_db_dir(root, batches_root)
    default_dir = (root / "data").resolve()
    enabled = bool(cfg.get("training_db_enabled", True))

    counts: dict[str, int] = {"m1": 0, "m2": 0, "m3": 0, "m4": 0, "choice": 0}
    for task in ("m1", "m2", "m3", "m4"):
        img_dir = db_dir / task / "images"
        if img_dir.is_dir():
            try:
                cnt = 0
                with os.scandir(img_dir) as it:
                    for entry in it:
                        if entry.is_file(follow_symlinks=False):
                            dot = entry.name.rfind(".")
                            if dot != -1 and entry.name[dot:].lower() in IMAGE_EXTS:
                                cnt += 1
                counts[task] = cnt
            except OSError:
                counts[task] = 0
    choice_csv = db_dir / "choice" / "labels.csv"
    if choice_csv.is_file():
        try:
            with choice_csv.open("r", encoding="utf-8", errors="ignore") as fh:
                counts["choice"] = max(0, sum(1 for _ in fh) - 1)
        except OSError:
            counts["choice"] = 0

    return {
        "work_mode": mode,
        "training_db_dir": str(db_dir),
        "default_dir": str(default_dir),
        "is_default": db_dir == default_dir,
        "exists": db_dir.is_dir(),
        "enabled": enabled,
        "allow_sync_data": bool(mode == "iteration" and enabled),
        "counts": counts,
        "total_samples": sum(counts.values()),
    }


def get_infer_settings(batches_root: Path = DEFAULT_BATCHES_ROOT) -> dict:
    """读取推理设备、并发、内存暂存 Crop 与工作模式配置（默认 auto 优先 GPU）。"""
    cfg = load_config(batches_root)
    device = str(cfg.get("infer_device") or "auto").strip() or "auto"
    mode = get_work_mode(batches_root)
    try:
        yolo_batch = max(0, min(16, int(cfg.get("yolo_batch", 0) or 0)))
    except (TypeError, ValueError):
        yolo_batch = 0
    try:
        cpu_workers = max(0, min(16, int(cfg.get("cpu_workers", 0) or 0)))
    except (TypeError, ValueError):
        cpu_workers = 0
    try:
        api_concurrency = max(1, min(12, int(cfg.get("api_concurrency", 4) or 4)))
    except (TypeError, ValueError):
        api_concurrency = 4
    if "memory_crops" in cfg:
        mem_crops = bool(cfg.get("memory_crops"))
    else:
        mem_crops = mode == "grading"
    filter_unmatched_m3 = bool(cfg.get("filter_unmatched_m3", False))
    return {
        "infer_device": device,
        "yolo_batch": yolo_batch,
        "cpu_workers": cpu_workers,
        "api_concurrency": api_concurrency,
        "work_mode": mode,
        "memory_crops": mem_crops,
        "filter_unmatched_m3": filter_unmatched_m3,
        "last_benchmark": cfg.get("last_benchmark") or None,
    }


def _load_vlm_module(root: Path = ROOT):
    root_s = str(root)
    if root_s not in sys.path:
        sys.path.insert(0, root_s)
    from engine import vlm_client as rec_api  # noqa: E402
    return rec_api


def get_vlm_settings(root: Path = ROOT) -> dict:
    """获取当前大模型视觉 API 配置（对前端脱敏返回 Key）及所有运营商预设。"""
    rec_api = _load_vlm_module(root)
    cfg = rec_api.load_vlm_config(root)
    key = cfg.get("api_key") or ""
    masked = f"{key[:4]}****{key[-4:]}" if len(key) >= 8 else ("已配置" if key else "")
    return {
        "provider": cfg["provider"],
        "provider_label": cfg["provider_label"],
        "base_url": cfg["base_url"],
        "endpoint": cfg["endpoint"],
        "model": cfg["model"],
        "has_key": bool(key),
        "placeholder_detected": bool(cfg.get("placeholder_detected")),
        "api_key_masked": masked,
        "presets": list(rec_api.VLM_PRESETS.values()),
    }


def save_vlm_settings(
    provider: str = "doubao",
    base_url: str = "",
    api_key: str = "",
    model: str = "",
    root: Path = ROOT,
) -> dict:
    """保存多运营商/自定义中转站视觉 API 配置到项目 .env（留空 api_key 则保留原 Key）。"""
    rec_api = _load_vlm_module(root)
    prov = (provider or "doubao").strip()
    if prov not in rec_api.VLM_PRESETS:
        prov = "custom"
    preset = rec_api.VLM_PRESETS[prov]
    eff_base = (base_url or "").strip() or preset["base_url"]
    eff_model = (model or "").strip() or preset["model"]
    if not eff_base:
        return {"ok": False, "error": "请填写站点地址（Base URL）"}
    if not eff_model:
        return {"ok": False, "error": "请填写模型名称"}

    updates = {
        "VLM_PROVIDER": prov,
        "VLM_BASE_URL": eff_base,
        "VLM_MODEL": eff_model,
    }
    new_key = (api_key or "").strip()
    if new_key:
        updates["VLM_API_KEY"] = new_key
        if prov == "doubao":
            updates["ARK_API_KEY"] = new_key
    save_env_keys(updates, root=root)

    return {"ok": True, "message": f"已保存 {preset['label']} 配置（模型：{eff_model}）", "config": get_vlm_settings(root)}


def test_vlm_settings(
    provider: str = "doubao",
    base_url: str = "",
    api_key: str = "",
    model: str = "",
    root: Path = ROOT,
) -> dict:
    """测试当前或表单填写的视觉 API 连通性（未传 api_key 时自动使用已保存 Key）。"""
    rec_api = _load_vlm_module(root)
    eff_key = (api_key or "").strip()
    if not eff_key:
        eff_key = rec_api.load_vlm_config(root).get("api_key", "")
    return rec_api.test_vlm_connection(
        provider=provider,
        base_url=base_url,
        api_key=eff_key,
        model=model,
        root=root,
    )
