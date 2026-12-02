# -*- coding: utf-8 -*-
"""统一路径。所有脚本只从这里取路径，不要自己拼。"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Iterable

ROOT = Path(__file__).resolve().parents[1]   # 自动改卷/
DATA = ROOT / "data"
DATA_DIR = DATA  # 兼容旧别名
RAW = DATA / "raw"
OLD_LABELS = DATA / "旧标注"
MODELS = ROOT / "models"
TRAIN = ROOT / "train"

TRAINING_DB_TASKS = ("m1", "m2", "m3", "m4", "choice")
_TASK_SUBDIRS: dict[str, tuple[str, ...]] = {
    "m1": ("images", "log"),
    "m2": ("images", "log"),
    "m3": ("images", "log"),
    "m4": ("images", "log"),
    "choice": ("images", "log", "increments"),
}
_LAYOUT_LOCK = threading.RLock()


def _read_workbench_config_readonly(
    root_dir: Path | str | None = None,
    *,
    batches_root: Path | str | None = None,
) -> tuple[Path, dict]:
    """只读加载 config.json（或旧版 batches/workbench_config.json）中的 workbench 段，绝不落盘或建目录。"""
    from . import app_config as _app_cfg

    base_root = _app_cfg.resolve_config_root(root_dir, batches_root)
    cfg_file = base_root / _app_cfg.CONFIG_FILENAME
    existing = _app_cfg._read_json_file(cfg_file)
    if existing is not None:
        cfg = _app_cfg._normalize_config(existing)
    else:
        b_dir = Path(batches_root).resolve() if batches_root is not None else (base_root / "batches")
        legacy_wb = _app_cfg._read_json_file(b_dir / "workbench_config.json")
        cfg = _app_cfg.default_config()
        if legacy_wb:
            _app_cfg._apply_flat_patch_to_config(cfg, legacy_wb)
            cfg = _app_cfg._normalize_config(cfg)
    return base_root, dict(cfg.get("workbench") or {})


def resolve_training_db_dir(
    override: Path | str | None = None,
    root_dir: Path | str | None = None,
    *,
    batches_root: Path | str | None = None,
) -> Path:
    """动态解析训练数据库根目录（显式 override > config.json[workbench][training_db_dir] > <root>/data）。

    纯只读解析：绝不自动创建目录或配置文件。
    """
    from . import app_config as _app_cfg

    base_root = _app_cfg.resolve_config_root(root_dir, batches_root)
    if override is not None:
        raw_ov = str(override).strip()
        if raw_ov:
            p = Path(raw_ov).expanduser()
            if not p.is_absolute():
                p = base_root / p
            return p.resolve()

    if root_dir is None and batches_root is None and Path(DATA).resolve() != (ROOT / "data").resolve():
        return Path(DATA).resolve()

    _, wb = _read_workbench_config_readonly(root_dir=base_root, batches_root=batches_root)
    raw = str(wb.get("training_db_dir") or "").strip()
    if raw:
        p = Path(raw).expanduser()
        if not p.is_absolute():
            p = base_root / p
        return p.resolve()
    return (base_root / "data").resolve()


def get_training_db_config(
    root_dir: Path | str | None = None,
    *,
    batches_root: Path | str | None = None,
) -> dict:
    """只读返回训练数据库解析结果、是否自定义路径、回流开关与当前工作模式（零磁盘写入）。"""
    base_root, wb = _read_workbench_config_readonly(root_dir=root_dir, batches_root=batches_root)
    default_dir = (base_root / "data").resolve()
    raw = str(wb.get("training_db_dir") or "").strip()
    if raw:
        p = Path(raw).expanduser()
        if not p.is_absolute():
            p = base_root / p
        resolved = p.resolve()
    else:
        resolved = default_dir
    return {
        "root_dir": base_root,
        "training_db_dir": resolved,
        "default_dir": default_dir,
        "is_custom_dir": resolved != default_dir,
        "training_db_enabled": bool(wb.get("training_db_enabled", True)),
        "work_mode": str(wb.get("work_mode") or "grading"),
    }


def ensure_training_db_layout(
    data_root: Path | str | None = None,
    tasks: str | Iterable[str] | None = None,
    *,
    root_dir: Path | str | None = None,
    batches_root: Path | str | None = None,
) -> Path:
    """原子、幂等地初始化训练数据库子目录（m1..m4/{images,log}、choice/{images,log,increments}）。

    仅在迭代模式写操作（同步回流、切图、预标注、启动训练、迭代模式显式保存）时调用；
    改卷模式及只读状态/存储查询严禁调用。
    """
    base = resolve_training_db_dir(override=data_root, root_dir=root_dir, batches_root=batches_root)
    if tasks is None:
        raw_tasks: Iterable[str] = TRAINING_DB_TASKS
    elif isinstance(tasks, str):
        raw_tasks = (tasks,)
    else:
        raw_tasks = tasks

    cleaned: list[str] = []
    for t in raw_tasks:
        tn = str(t or "").strip().lower()
        if tn not in _TASK_SUBDIRS:
            raise ValueError(f"不支持的训练库任务目录：{t}")
        if tn not in cleaned:
            cleaned.append(tn)

    with _LAYOUT_LOCK:
        base.mkdir(parents=True, exist_ok=True)
        for tn in cleaned:
            for sub in _TASK_SUBDIRS[tn]:
                (base / tn / sub).mkdir(parents=True, exist_ok=True)
    return base


def m_dir(m, data_root=None, root_dir=None):
    return resolve_training_db_dir(override=data_root, root_dir=root_dir) / m


def m_images(m, data_root=None, root_dir=None):
    return m_dir(m, data_root=data_root, root_dir=root_dir) / "images"


def m_labels(m, data_root=None, root_dir=None):
    return m_dir(m, data_root=data_root, root_dir=root_dir) / "labels"


def m_dataset(m, data_root=None, root_dir=None):
    return m_dir(m, data_root=data_root, root_dir=root_dir) / "dataset"


def m_manifest(m, data_root=None, root_dir=None):
    return m_dir(m, data_root=data_root, root_dir=root_dir) / "manifest.csv"


def m_progress(m, data_root=None, root_dir=None):
    return m_dir(m, data_root=data_root, root_dir=root_dir) / "progress.csv"


def m_eval(m, data_root=None, root_dir=None):
    return m_dataset(m, data_root=data_root, root_dir=root_dir) / "data.yaml"


def model_weight(m, name=None):
    """m1/m2/m3/orient/cnn 的当前权重；name 指定历史版本"""
    if name:
        return MODELS / m / name
    from .model_registry import current
    return current('choice' if m == 'cnn' else m)


def pretrained(name="yolo11n.pt"):
    return MODELS / "pretrained" / name
