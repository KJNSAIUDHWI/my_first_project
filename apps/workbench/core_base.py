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


DEFAULT_BATCHES_ROOT = ROOT / "batches"


CONFIG_PATH = DEFAULT_BATCHES_ROOT / "workbench_config.json"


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
    cfg_path = batches_root / "workbench_config.json"
    cfg = read_json(cfg_path, {}) or {}
    return cfg


def save_config(patch: dict, batches_root: Path = DEFAULT_BATCHES_ROOT) -> dict:
    cfg_path = batches_root / "workbench_config.json"
    cfg = load_config(batches_root)
    cfg.update(patch)
    write_json(cfg_path, cfg)
    return cfg


def _read_env_key(root: Path, key: str) -> str:
    val = os.environ.get(key, "").strip()
    if val:
        return val
    env_file = root / ".env"
    if not env_file.is_file():
        return ""
    for line in env_file.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        if k.strip() == key:
            return v.strip().strip('"').strip("'")
    return ""


def save_env_keys(updates: dict[str, str], root: Path = ROOT) -> dict:
    """原子批量写入或更新项目根目录 .env 中的键值（兼容 UTF-8 BOM 并保留其余配置行）。"""
    clean: dict[str, str] = {}
    for raw_k, raw_v in (updates or {}).items():
        k = (raw_k or "").strip()
        v = (raw_v or "").strip()
        if not re.fullmatch(r"[A-Z0-9_]{2,64}", k):
            return {"ok": False, "error": f"配置项名称不合法：{k}"}
        if not v:
            return {"ok": False, "error": f"配置项 {k} 内容不能为空"}
        clean[k] = v
    if not clean:
        return {"ok": True, "message": "无需更新 .env"}
    env_file = root / ".env"
    lines = env_file.read_text(encoding="utf-8-sig", errors="ignore").splitlines() if env_file.is_file() else []
    replaced: set[str] = set()
    out = []
    for line in lines:
        s = line.strip()
        if s and not s.startswith("#") and "=" in s:
            lk = s.split("=", 1)[0].strip()
            if lk in clean:
                out.append(f"{lk}={clean[lk]}")
                replaced.add(lk)
                continue
        out.append(line)
    for k, v in clean.items():
        if k not in replaced:
            out.append(f"{k}={v}")
    tmp = env_file.with_suffix(f".writing.{os.getpid()}.{threading.get_ident()}")
    tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
    last_exc = None
    for attempt in range(40):
        try:
            os.replace(tmp, env_file)
            last_exc = None
            break
        except PermissionError as exc:
            last_exc = exc
            time.sleep(0.04)
    if last_exc is not None:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise last_exc
    for k, v in clean.items():
        os.environ[k] = v
    return {"ok": True, "message": f"已保存 {', '.join(clean.keys())} 到 .env"}


def save_env_key(key: str, value: str, root: Path = ROOT) -> dict:
    """安全写入或更新项目根目录 .env 中的单个键值（保留其余配置行）。"""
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
