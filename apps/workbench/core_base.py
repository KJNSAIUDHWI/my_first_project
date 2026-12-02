# -*- coding: utf-8 -*-
"""工作台核心基础常量、JSON/配置读写、.env 密钥与事件上报。"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine import app_config as _app_config  # noqa: E402

DEFAULT_BATCHES_ROOT = ROOT / "batches"


CONFIG_PATH = ROOT / _app_config.CONFIG_FILENAME


IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}


DEFAULT_SUBJECTS = ["物理", "数学", "化学", "生物", "地理", "英语", "语文", "政治", "历史", "其他"]


REQUIRED_PACKAGES = [
    {"import": "torch", "pip": "torch", "dist": "torch", "label": "PyTorch 深度学习框架"},
    {"import": "ultralytics", "pip": "ultralytics==8.4.96", "dist": "ultralytics", "label": "YOLO 检测框架"},
    {"import": "cv2", "pip": "opencv-contrib-python==4.10.0.84", "dist": "opencv-contrib-python", "label": "OpenCV 图像处理"},
    {"import": "PIL", "pip": "Pillow", "dist": "Pillow", "label": "Pillow 图像库"},
    {"import": "numpy", "pip": "numpy>=2.0.0,<2.4", "dist": "numpy", "label": "NumPy 数值计算"},
    {"import": "scipy", "pip": "scipy", "dist": "scipy", "label": "SciPy 匈牙利匹配算法"},
    {"import": "yaml", "pip": "PyYAML", "dist": "PyYAML", "label": "PyYAML 配置文件解析"},
    {"import": "onnxruntime", "pip": "onnxruntime", "dist": "onnxruntime", "label": "ONNX Runtime (PaddleOCR 后端)"},
    {"import": "paddleocr", "pip": "paddleocr>=3.7.0,<3.8.0", "dist": "paddleocr", "label": "PaddleOCR 印刷题号识别"},
    {"import": "requests", "pip": "requests", "dist": "requests", "label": "Requests 网络请求"},
]


PIP_MIRRORS = [
    {"name": "官方 PyPI", "url": "https://pypi.org/simple/", "host": "pypi.org"},
    {"name": "清华镜像", "url": "https://pypi.tuna.tsinghua.edu.cn/simple/", "host": "pypi.tuna.tsinghua.edu.cn"},
    {"name": "阿里云镜像", "url": "https://mirrors.aliyun.com/pypi/simple/", "host": "mirrors.aliyun.com"},
]


WEIGHT_SPECS = [
    ("orient", "方向分类模型 (orient)", "models/orient/orient_page.pt"),
    ("m1", "M1 版面分区模型", "models/m1/m1.pt"),
    ("m2", "M2 选择题检测模型", "models/m2/m2.pt"),
    ("m3", "M3 大题检测模型", "models/m3/m3.pt"),
    ("choice", "选择题涂卡识别模型", "models/cnn/choice.pt"),
]


LEGACY_WEIGHT_FALLBACKS = {}


PADDLE_FILES = [
    "models/pretrained/PP-OCRv6_medium_rec_onnx/inference.onnx",
    "models/pretrained/PP-OCRv6_medium_rec_onnx/inference.yml",
]


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def read_json(path: Path, default=None):
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path: Path, data, retries: int = 80, delay: float = 0.04) -> None:
    """原子写 JSON（PID+线程唯一临时文件 + Windows PermissionError 重试）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f"{path.suffix}.writing.{os.getpid()}.{threading.get_ident()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    last_exc = None
    for attempt in range(max(1, int(retries))):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as exc:
            last_exc = exc
            if attempt + 1 < retries:
                time.sleep(delay)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
    try:
        tmp.unlink(missing_ok=True)
    except OSError:
        pass
    raise last_exc  # type: ignore[misc]


def load_config(batches_root: Path = DEFAULT_BATCHES_ROOT) -> dict:
    return _app_config.get_flat_workbench_config(batches_root=batches_root)


def save_config(patch: dict, batches_root: Path = DEFAULT_BATCHES_ROOT) -> dict:
    return _app_config.patch_flat_workbench_config(patch, batches_root=batches_root)


def _read_env_key(root: Path, key: str) -> str:
    val = os.environ.get(key, "").strip()
    if val:
        return val
    cfg = _app_config.load_app_config(root)
    active = _app_config.resolve_vlm_profile(root, respect_env=False)
    if key == "VLM_PROVIDER":
        return str(active.get("provider") or "")
    if key == "VLM_BASE_URL":
        return str(active.get("base_url") or "")
    if key == "VLM_MODEL":
        return str(active.get("model") or "")
    if key == "VLM_API_KEY":
        return str(active.get("api_key") or "")
    if key == "ARK_API_KEY":
        if active.get("provider") == "doubao" and active.get("api_key"):
            return str(active["api_key"])
        doubao_prof = ((cfg.get("vlm") or {}).get("profiles") or {}).get("doubao") or {}
        if doubao_prof.get("api_key"):
            return str(doubao_prof["api_key"])
    extras = cfg.get("extra_env") or {}
    if key in extras and str(extras[key] or "").strip():
        return str(extras[key]).strip()
    dotenv = _app_config._read_dotenv_file(Path(root) / ".env")
    return str(dotenv.get(key) or "").strip()


def save_env_keys(updates: dict[str, str], root: Path = ROOT) -> dict:
    """兼容旧版键值批量更新接口：统一原子写入根目录 config.json。"""
    return _app_config.save_env_compat_updates(updates, root=root)


def save_env_key(key: str, value: str, root: Path = ROOT) -> dict:
    """安全写入或更新单个配置键值到根目录 config.json。"""
    return save_env_keys({key: value}, root=root)


def _load_diag_module(root: Path = ROOT):
    root_s = str(root)
    if root_s not in sys.path:
        sys.path.insert(0, root_s)
    from engine import diagnostics as diag_mod  # noqa: E402
    return diag_mod


def batch_root_dir(batch: dict) -> Path:
    """稳健获取批次根目录（兼容 batch_dir / recognize_dir / images_dir）。"""
    if isinstance(batch, dict):
        if batch.get("batch_dir"):
            return Path(batch["batch_dir"]).resolve()
        if batch.get("recognize_dir"):
            return Path(batch["recognize_dir"]).resolve().parent
        if batch.get("images_dir"):
            return Path(batch["images_dir"]).resolve().parent
    return DEFAULT_BATCHES_ROOT.resolve()


def detect_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
        finally:
            s.close()
    except OSError:
        pass
    return "127.0.0.1"


def emit_event(step: str, status: str, message: str, detail: dict | None = None, hub_url: str = "http://127.0.0.1:8888") -> bool:
    """CLI 执行动作时向本地工作台推送事件，触发网页实时高亮动效。"""
    payload = json.dumps({
        "source": "cli",
        "step": step,
        "status": status,
        "message": message,
        "detail": detail or {},
        "ts": now_str(),
    }, ensure_ascii=False).encode("utf-8")
    try:
        req = urllib.request.Request(
            f"{hub_url.rstrip('/')}/api/event",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=1.2):
            return True
    except Exception:
        return False
