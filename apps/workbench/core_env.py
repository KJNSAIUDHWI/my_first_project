# -*- coding: utf-8 -*-
"""工作台运行环境自检、镜像测速安装、权重解压与主机硬件信息采集。"""
from __future__ import annotations

import importlib.metadata
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from apps.workbench.core_agents import find_opencode, find_zcode
from apps.workbench.core_base import (
    DEFAULT_BATCHES_ROOT,
    LEGACY_WEIGHT_FALLBACKS,
    PADDLE_FILES,
    PIP_MIRRORS,
    REQUIRED_PACKAGES,
    ROOT,
    WEIGHT_SPECS,
    _load_diag_module,
    load_config,
    now_str,
    read_json,
)
from apps.workbench.core_batches import get_active_batch
from apps.workbench.core_vlm import get_infer_settings, get_vlm_settings

def find_7z() -> str | None:
    found = shutil.which("7z") or shutil.which("7z.exe")
    if found:
        return found
    for p in (
        Path("C:/Program Files/7-Zip/7z.exe"),
        Path("C:/Program Files (x86)/7-Zip/7z.exe"),
    ):
        if p.is_file():
            return str(p)
    return None


def _resolve_weight_path(root: Path, task: str, fallback_rel: str) -> Path:
    cur = read_json(root / "models" / "current.json", {}) or {}
    row = cur.get(task)
    if isinstance(row, dict) and row.get("path"):
        p = (root / row["path"]).resolve()
        if p.is_file():
            return p
    primary = (root / fallback_rel).resolve()
    if primary.is_file():
        return primary
    for legacy_rel in LEGACY_WEIGHT_FALLBACKS.get(task, ()):
        cand = (root / legacy_rel).resolve()
        if cand.is_file():
            return cand
    return primary


def _pkg_version(dist_name: str) -> str:
    try:
        return importlib.metadata.version(dist_name)
    except Exception:
        return ""


_IMPORT_PROBE_CACHE: dict[str, tuple[float, dict]] = {}


def verify_runtime_imports(force: bool = False, timeout: float = 45.0) -> dict:
    """在独立子进程中执行真实 import 校验（抓出 DLL/依赖树缺失与版本冲突），带 120 秒缓存。"""
    key = sys.executable
    now_ts = time.time()
    cached = _IMPORT_PROBE_CACHE.get(key)
    if cached and not force and (now_ts - cached[0]) < 120.0:
        return dict(cached[1])
    code = (
        "import json, os, sys\n"
        "os.environ.setdefault('PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK', 'True')\n"
        "mods = ['torch', 'ultralytics', 'cv2', 'PIL', 'numpy', 'scipy', 'yaml', 'onnxruntime', 'paddleocr', 'requests']\n"
        "out = {'ok': True, 'modules': {}, 'gpu': {'cuda': False, 'gpu_name': '', 'vram_gb': 0.0}}\n"
        "for m in mods:\n"
        "    try:\n"
        "        mod = __import__(m)\n"
        "        ver = getattr(mod, '__version__', '')\n"
        "        out['modules'][m] = {'ok': True, 'version': str(ver)}\n"
        "    except Exception as exc:\n"
        "        out['ok'] = False\n"
        "        out['modules'][m] = {'ok': False, 'error': type(exc).__name__ + ': ' + str(exc)[:220]}\n"
        "if out['modules'].get('torch', {}).get('ok'):\n"
        "    try:\n"
        "        import torch\n"
        "        if torch.cuda.is_available() and torch.cuda.device_count() > 0:\n"
        "            p = torch.cuda.get_device_properties(0)\n"
        "            out['gpu'] = {'cuda': True, 'gpu_name': torch.cuda.get_device_name(0), 'vram_gb': round(p.total_memory / (1024**3), 1)}\n"
        "    except Exception:\n"
        "        pass\n"
        "print('__PROBE_JSON__' + json.dumps(out, ensure_ascii=False), flush=True)\n"
    )
    env = dict(
        os.environ,
        PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8",
        PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK="True",
    )
    creation = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            creationflags=creation,
        )
        prefix = "__PROBE_JSON__"
        matched = [ln.strip()[len(prefix):] for ln in (proc.stdout or "").splitlines() if ln.strip().startswith(prefix)]
        if proc.returncode == 0 and matched:
            data = json.loads(matched[-1])
            data["probed"] = True
            _IMPORT_PROBE_CACHE[key] = (now_ts, data)
            return dict(data)
        return {"ok": False, "probed": False, "modules": {}, "error": (proc.stderr or proc.stdout)[-400:]}
    except Exception as exc:
        return {"ok": False, "probed": False, "modules": {}, "error": str(exc)}


def _parse_ver_tuple(v: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", v or "")
    return tuple(int(x) for x in nums[:3])



def _call_pkg_version(dist_name: str) -> str:
    for mod_name in ("apps.workbench.core", "core"):
        core_mod = sys.modules.get(mod_name)
        if core_mod is not None:
            fn = getattr(core_mod, "_pkg_version", None)
            if fn is not None and fn is not _pkg_version:
                return fn(dist_name)
    return _pkg_version(dist_name)


def check_environment(root: Path = ROOT, batches_root: Path = DEFAULT_BATCHES_ROOT, deep: bool = False) -> dict:
    """运行环境、依赖版本冲突、硬件 GPU、模型权重与视觉 API 自检。

    deep=True 时会在子进程执行真实 import 校验；默认使用 find_spec + metadata 并在缓存命中时合并真实导入结果。
    """
    t0 = time.perf_counter()
    cfg = load_config(batches_root)
    infer_cfg = get_infer_settings(batches_root)
    items = []

    # 1. Python 解释器
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    py_ok = sys.version_info >= (3, 10)
    items.append({
        "id": "python",
        "category": "runtime",
        "module": "Python 运行环境",
        "name": "Python 解释器",
        "ok": py_ok,
        "severity": "ok" if py_ok else "error",
        "detail": f"Python {py_ver} ({sys.executable})",
        "fix": None if py_ok else "请安装 Python 3.10~3.13，并优先在项目根目录建立 .venv 虚拟环境。",
    })

    # 2. 核心依赖库（结合真实导入缓存/深度探测 + 发行版版本冲突检查）
    probe = None
    if deep:
        probe = verify_runtime_imports(force=True)
    else:
        cached = _IMPORT_PROBE_CACHE.get(sys.executable)
        if cached and (time.time() - cached[0]) < 120.0:
            probe = cached[1]
    probed_mods = (probe or {}).get("modules") or {}

    missing_pkgs = []
    for pkg in REQUIRED_PACKAGES:
        imp_name = pkg["import"]
        spec = importlib.util.find_spec(imp_name)
        ok = spec is not None
        ver = _call_pkg_version(pkg.get("dist") or imp_name)
        err_msg = ""
        if imp_name in probed_mods:
            pm = probed_mods[imp_name]
            if not pm.get("ok"):
                ok = False
                err_msg = pm.get("error") or "导入失败"
            elif pm.get("version"):
                ver = pm["version"]
        if not ok:
            missing_pkgs.append(pkg["pip"])
        fix_tip = None
        if not ok:
            fix_tip = f"点击上方「自动测速并安装缺失依赖」，或在终端运行：pip install \"{pkg['pip']}\""
        detail = f"{pkg['pip']} 已就绪" + (f" (v{ver})" if ver else "") if ok else (
            f"导入失败：{err_msg}" if err_msg else f"缺少必需依赖 {pkg['pip']}"
        )
        items.append({
            "id": f"pkg_{imp_name}",
            "category": "packages",
            "module": pkg["label"],
            "name": f"依赖库：{pkg['label']}",
            "ok": ok,
            "severity": "ok" if ok else "error",
            "detail": detail,
            "fix": fix_tip,
            "pip": pkg["pip"],
        })

    # 2b. 版本兼容性检查（numpy < 2.4 与双 OpenCV 冲突；非阻塞，允许用户按指纹忽略）
    np_ver = _call_pkg_version("numpy")
    if np_ver and _parse_ver_tuple(np_ver) >= (2, 4, 0):
        items.append({
            "id": "compat_numpy",
            "category": "packages",
            "module": "NumPy 版本兼容",
            "name": "依赖兼容：NumPy 版本检查",
            "ok": False,
            "severity": "warn",
            "dismissible": True,
            "detail": f"当前 numpy=={np_ver}，PaddleOCR (paddlex) 要求 numpy<2.4，可能引发兼容性问题。",
            "fix": "建议运行：pip install \"numpy>=2.0.0,<2.4\"",
        })
    cv_std = _call_pkg_version("opencv-python")
    cv_contrib = _call_pkg_version("opencv-contrib-python")
    if cv_std and cv_contrib:
        items.append({
            "id": "compat_opencv",
            "category": "packages",
            "module": "OpenCV 发行版冲突",
            "name": "依赖兼容：OpenCV 重复安装",
            "ok": False,
            "severity": "warn",
            "dismissible": True,
            "detail": f"同时安装了 opencv-python ({cv_std}) 与 opencv-contrib-python ({cv_contrib})，两者同名 cv2 可能互相覆盖。",
            "fix": "建议运行：pip uninstall -y opencv-python opencv-contrib-python && pip install opencv-contrib-python==4.10.0.84",
        })

    # 3. 计算设备（GPU / CPU）探测
    diag_mod = _load_diag_module(root)
    hw = None
    if probe and isinstance(probe.get("gpu"), dict):
        g = probe["gpu"]
        hw = {
            "cuda": bool(g.get("cuda")),
            "gpu_name": g.get("gpu_name") or "",
            "vram_gb": float(g.get("vram_gb") or 0.0),
            "cpu_count": os.cpu_count() or 4,
            "recommended_device": "cuda:0" if g.get("cuda") else "cpu",
            "recommended_label": f"GPU: {g.get('gpu_name')} ({g.get('vram_gb')} GB)" if g.get("cuda") else f"CPU ({os.cpu_count() or 4} 线程)",
        }
    else:
        hw = diag_mod.probe_compute_hardware()
    eff_dev, eff_label = diag_mod.resolve_infer_device(infer_cfg["infer_device"])
    items.append({
        "id": "compute_device",
        "category": "hardware",
        "module": "计算设备与推理加速",
        "name": "计算设备（GPU 优先）",
        "ok": True,
        "severity": "ok",
        "detail": f"当前生效：{eff_label}（策略：{infer_cfg['infer_device']}）",
        "fix": None if hw["cuda"] else "当前未检测到 CUDA 显卡，将使用 CPU 模式运行；如有 NVIDIA 显卡可安装 CUDA 版 PyTorch 开启加速。",
    })

    # 4. 开源 OCR 模型权重 (PaddleOCR ONNX)
    paddle_missing = [rel for rel in PADDLE_FILES if not (root / rel).is_file()]
    items.append({
        "id": "paddle_ocr",
        "category": "weights",
        "module": "PaddleOCR 题号权重",
        "name": "PaddleOCR 印刷题号权重",
        "ok": len(paddle_missing) == 0,
        "severity": "ok" if not paddle_missing else "error",
        "detail": "PP-OCRv6 ONNX 权重齐全" if not paddle_missing else "缺少: " + ", ".join(paddle_missing),
        "fix": None if not paddle_missing else "请运行：python scripts/download_weights.py --only-paddle，或在工作台重新解压权重自动补齐。",
    })

    # 5. 部署模型权重 (orient / M1 / M2 / M3 / choice)
    missing_weights = []
    for task, label, fallback_rel in WEIGHT_SPECS:
        wp = _resolve_weight_path(root, task, fallback_rel)
        ok = wp.is_file()
        if not ok:
            missing_weights.append(label)
        size_mb = round(wp.stat().st_size / (1024 * 1024), 1) if ok else 0
        items.append({
            "id": f"weight_{task}",
            "category": "weights",
            "module": label,
            "name": label,
            "ok": ok,
            "severity": "ok" if ok else "error",
            "detail": f"就绪 ({size_mb} MB)" if ok else f"未找到 {wp.name}",
            "fix": None if ok else "请将权重压缩包（.7z / .zip）放到项目根目录后点击上方「解压模型权重」，或运行 python scripts/download_weights.py 下载权重包。",
            "path": str(wp),
        })

    # 6. 大模型视觉 API 配置（豆包 / 小米 MiMo / DeepSeek / 通义 / 智谱 / 自定义中转站）
    vlm_cfg = get_vlm_settings(root)
    has_key = bool(vlm_cfg.get("has_key"))
    placeholder_key = bool(vlm_cfg.get("placeholder_detected"))
    masked = vlm_cfg.get("api_key_masked") or ""
    if has_key:
        prof_lbl = vlm_cfg.get("profile_label") or vlm_cfg.get("provider_label") or vlm_cfg.get("provider")
        api_detail = f"当前档案「{prof_lbl}」· {vlm_cfg.get('model')} ({masked})"
        api_fix = None
    elif placeholder_key:
        api_detail = "检测到 config.json 中仍是模板占位文字（your_...），未配置真实 API Key"
        api_fix = "请点击右上角「API」填入真实的视觉模型密钥并测试连通性。"
    else:
        api_detail = "尚未配置有效 API Key（未配置前无法启动自动识别）"
        api_fix = "请点击右上角「API」选择运营商（豆包/MiMo/DeepSeek/通义等）并填入 API Key。"
    items.append({
        "id": "vlm_api_key",
        "category": "config",
        "module": "视觉大模型 API",
        "name": f"大模型视觉 API ({vlm_cfg.get('profile_label') or vlm_cfg.get('provider_label') or vlm_cfg.get('provider')})",
        "ok": has_key,
        "severity": "ok" if has_key else "warn",
        "detail": api_detail,
        "fix": api_fix,
    })

    # 7. 根目录权重压缩包与 7z / opencode / ZCode 探测（辅助信息）
    archive_info = describe_weight_archive(root)
    archive_001 = Path(archive_info["path"]) if archive_info.get("found") else None
    seven_zip = find_7z()
    opencode_path = find_opencode(cfg)
    zcode_info = find_zcode(cfg)

    # 按配置指纹过滤用户已明确忽略的非阻塞兼容提醒（若版本号/明细变更则自动重新提醒）
    dismissed_map = cfg.get("dismissed_env_warnings") or {}
    if not isinstance(dismissed_map, dict):
        dismissed_map = {}
    for it in items:
        if it.get("severity") == "warn" and it.get("dismissible"):
            fp = str(it.get("detail") or "")
            is_dis = bool(fp and dismissed_map.get(it["id"]) == fp)
            it["dismissed"] = is_dis
        else:
            it["dismissed"] = False

    errors = [x for x in items if x["severity"] == "error"]
    warnings = [x for x in items if x["severity"] == "warn" and not x.get("dismissed")]
    dismissed_warns = [x for x in items if x.get("dismissed")]

    return {
        "checked_at": now_str(),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        "deep_verified": bool(probe and probe.get("probed")),
        "ok": len(errors) == 0,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "dismissed_warning_count": len(dismissed_warns),
        "dismissed_warning_ids": [x["id"] for x in dismissed_warns],
        "has_valid_api_key": has_key,
        "placeholder_api_key": placeholder_key,
        "hardware": hw,
        "infer_settings": infer_cfg,
        "effective_device": eff_dev,
        "effective_device_label": eff_label,
        "missing_packages": missing_pkgs,
        "missing_weights": missing_weights + (["PaddleOCR 权重"] if paddle_missing else []),
        "has_encrypted_weights": archive_001 is not None,
        "encrypted_archive": str(archive_001) if archive_001 else "",
        "weight_archive": archive_info,
        "weight_archive_name": archive_info.get("name", ""),
        "weight_archive_rel": archive_info.get("rel_path", ""),
        "weight_archive_size_mb": archive_info.get("size_mb", 0.0),
        "weight_archive_encrypted": bool(archive_info.get("encrypted", True)),
        "weight_archive_format": archive_info.get("format", ""),
        "seven_zip": seven_zip or "",
        "opencode_path": opencode_path or "",
        "zcode": zcode_info,
        "items": items,
    }


def benchmark_mirrors(timeout: float = 3.0) -> list[dict]:
    """并发测速 PyPI 官方源与国内镜像源。"""
    def probe(m: dict) -> dict:
        t0 = time.perf_counter()
        try:
            req = urllib.request.Request(m["url"], method="HEAD", headers={"User-Agent": "AutoGradeWorkbench/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                code = resp.status
            ms = round((time.perf_counter() - t0) * 1000, 1)
            return {**m, "ok": 200 <= code < 400, "latency_ms": ms, "error": ""}
        except Exception as exc:
            return {**m, "ok": False, "latency_ms": 99999.0, "error": str(exc)}

    with ThreadPoolExecutor(max_workers=len(PIP_MIRRORS)) as pool:
        results = list(pool.map(probe, PIP_MIRRORS))
    results.sort(key=lambda r: (not r["ok"], r["latency_ms"]))
    return results


def install_packages(packages: list[str], progress_cb=None) -> dict:
    """测速选源后安装缺失的 Python 包。"""
    if not packages:
        return {"ok": True, "message": "没有缺失的依赖包", "mirrors": [], "installed": []}
    mirrors = benchmark_mirrors()
    chosen = mirrors[0] if mirrors and mirrors[0]["ok"] else PIP_MIRRORS[1]
    if progress_cb:
        progress_cb(f"测速完成，选择最快源：{chosen['name']} ({chosen.get('latency_ms', '?')} ms)")

    cmd = [
        sys.executable, "-m", "pip", "install",
        "-i", chosen["url"],
        "--trusted-host", chosen["host"],
        *packages,
    ]
    if progress_cb:
        progress_cb("执行安装：" + " ".join(packages))
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    return {
        "ok": proc.returncode == 0,
        "mirror": chosen,
        "mirrors": mirrors,
        "installed": packages if proc.returncode == 0 else [],
        "returncode": proc.returncode,
        "stdout": proc.stdout[-4000:],
        "stderr": proc.stderr[-4000:],
    }


def _load_weights_module(root: Path = ROOT):
    """按需加载 scripts/download_weights.py（临时测试目录缺失时自动回退仓库本体脚本）。"""
    for cand in (Path(root) / "scripts" / "download_weights.py", ROOT / "scripts" / "download_weights.py"):
        if cand.is_file():
            spec = importlib.util.spec_from_file_location("_dl_weights_shared", str(cand))
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return mod
    raise RuntimeError("未找到 scripts/download_weights.py，请检查仓库完整性")


def find_weight_archive(root: Path = ROOT) -> Path | None:
    """查找权重压缩包：优先项目根目录（支持 .7z / .zip / .7z.001），向后兼容旧 weights/ 目录。"""
    try:
        mod = _load_weights_module(root)
        return mod.find_weight_archive(Path(root))
    except Exception:
        return None


def describe_weight_archive(root: Path = ROOT) -> dict:
    """返回当前探测到的权重压缩包元信息（文件名、相对路径、大小、格式与是否加密）。"""
    try:
        mod = _load_weights_module(root)
        return mod.describe_weight_archive(Path(root))
    except Exception:
        return {
            "found": False,
            "path": "",
            "rel_path": "",
            "name": "",
            "format": "",
            "size_bytes": 0,
            "size_mb": 0.0,
            "encrypted": True,
            "in_legacy_dir": False,
            "parts": [],
        }


def delete_weight_archive(root: Path = ROOT, *, require_weights_ready: bool = True) -> dict:
    """可选安全清理根目录权重压缩包（默认仅在 5 个核心自训模型均就绪后才允许删除）。"""
    try:
        mod = _load_weights_module(root)
        return mod.delete_weight_archive(Path(root), require_weights_ready=require_weights_ready)
    except Exception as exc:
        return {"ok": False, "deleted": False, "error": f"清理权重压缩包失败：{exc}"}


def unpack_weights(password: str = "", root: Path = ROOT, *, delete_archive: bool = False) -> dict:
    """校验并安全解压根目录（或兼容旧 weights/）的 .7z / .zip 权重包到 models/，支持成功后可选删除，并按需拉取官方 PP-OCRv6。"""
    root = Path(root)
    try:
        mod = _load_weights_module(root)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

    archive = mod.find_weight_archive(root)
    if not archive:
        return {
            "ok": False,
            "error": "项目根目录未找到权重压缩包（.7z / .zip），请将权重包直接放到项目根目录，或运行 python scripts/download_weights.py 下载",
        }

    try:
        res = mod.extract_archive(
            archive,
            password=password or "",
            root=root,
            verify_archive_sha256=True,
            delete_archive=bool(delete_archive),
        )
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

    # 若缺少官方 PP-OCRv6 权重，尝试自动从百度飞桨官方源补齐
    paddle_missing = [rel for rel in PADDLE_FILES if not (root / rel).is_file()]
    clean_note = (
        f"，并已删除原压缩包（释放 {res.get('freed_mb', 0.0)} MB）"
        if res.get("deleted_archive")
        else "（原压缩包已保留，可随时可选清理）"
    )
    if paddle_missing:
        try:
            mod.ensure_paddle_ocr(root)
        except Exception as exc:
            return {
                "ok": True,
                "archive_name": res.get("archive_name", ""),
                "format": res.get("format", ""),
                "deleted_archive": bool(res.get("deleted_archive")),
                "deleted_files": list(res.get("deleted_files") or []),
                "freed_mb": float(res.get("freed_mb") or 0.0),
                "archive_kept": res.get("archive_kept", ""),
                "message": (
                    f"自训推理权重已解压校验就绪{clean_note}；官方 PP-OCRv6 自动下载失败（{exc}），"
                    "请稍后运行 python scripts/download_weights.py --only-paddle"
                ),
            }
    return {
        "ok": True,
        "archive_name": res.get("archive_name", ""),
        "format": res.get("format", ""),
        "deleted_archive": bool(res.get("deleted_archive")),
        "deleted_files": list(res.get("deleted_files") or []),
        "freed_mb": float(res.get("freed_mb") or 0.0),
        "archive_kept": res.get("archive_kept", ""),
        "message": f"模型权重已全部就绪{clean_note}",
    }


def collect_machine_info(root: Path = ROOT, batches_root: Path = DEFAULT_BATCHES_ROOT, *, probe_zcode_version: bool = False) -> dict:
    """采集本机硬件/Python/依赖/ZCode/项目与服务信息（脱敏返回，供 AI 帮手与 doctor 读取）。"""
    import platform
    diag_mod = _load_diag_module(root)
    hw = diag_mod.probe_compute_hardware()
    cfg = load_config(batches_root)
    zc = find_zcode(cfg, probe_version=probe_zcode_version)
    vlm = get_vlm_settings(root)
    active = get_active_batch(batches_root)
    pkg_versions = {}
    for p in REQUIRED_PACKAGES:
        try:
            pkg_versions[p["dist"]] = importlib.metadata.version(p["dist"])
        except Exception:
            pkg_versions[p["dist"]] = ""
    return {
        "host": socket.gethostname(),
        "os": f"{platform.system()} {platform.release()} ({platform.version()})",
        "arch": platform.machine(),
        "python": {
            "version": platform.python_version(),
            "executable": sys.executable,
        },
        "hardware": hw,
        "packages": pkg_versions,
        "tools": {
            "seven_zip": find_7z() or "",
            "zcode": zc,
            "opencode": find_opencode(cfg) or "",
        },
        "project_root": str(Path(root).resolve()),
        "batches_root": str(Path(batches_root).resolve()),
        "active_batch": {
            "batch_id": active.get("batch_id"),
            "subject": active.get("subject"),
            "total_images": active.get("total_images"),
            "recognize_dir": active.get("recognize_dir"),
        } if active else None,
        "vlm": {
            "provider": vlm.get("provider"),
            "provider_label": vlm.get("provider_label"),
            "model": vlm.get("model"),
            "has_key": vlm.get("has_key"),
            "api_key_masked": vlm.get("api_key_masked"),
        },
        "ports": {"workbench": 8888, "review": 8904, "annotate": 8900, "choice": 8905, "monitor": 8901},
    }
