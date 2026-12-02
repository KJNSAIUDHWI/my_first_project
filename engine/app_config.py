# -*- coding: utf-8 -*-
"""项目统一明文配置中心（根目录 config.json）：集中管理多 VLM 档案、识别参数、工作台设置、AI 帮手与版本元数据。

设计约定：
1. 项目根目录唯一配置文件为 `config.json`（已列入 `.gitignore` 与更新器永久保护白名单，绝不提交 GitHub、更新绝不覆盖）。
2. 明文保存多份视觉大模型 API Key 档案（`vlm.profiles` + `vlm.active`），方便本机统一管理与任务前一键切换。
3. 首次读取时若 `config.json` 尚不存在，自动从历史 `.env`、`batches/workbench_config.json`、`.app_version.json` 无痛迁入。
4. 支持子进程冻结快照环境变量 `AUTOGRADE_VLM_FROZEN=1`，保证识别/蒸馏/解析任务启动瞬间锁定所用模型，中途绝不串模型。
"""
from __future__ import annotations

import copy
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from engine.diagnostics import is_placeholder_key

ROOT = Path(__file__).resolve().parents[1]
CONFIG_FILENAME = "config.json"
LEGACY_ENV_FILENAME = ".env"
LEGACY_VERSION_FILENAME = ".app_version.json"
SCHEMA_VERSION = 2

DEFAULT_VLM_MODEL = "doubao-seed-2-1-lite-260915"
DEFAULT_VLM_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"

VLM_PRESETS: dict[str, dict[str, str]] = {
    "doubao": {
        "id": "doubao",
        "label": "豆包（火山方舟）",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "model": "doubao-seed-2-1-lite-260915",
        "note": "默认推荐，兼容旧版 ARK_API_KEY。",
    },
    "mimo": {
        "id": "mimo",
        "label": "小米 MiMo（按量付费）",
        "base_url": "https://api.xiaomimimo.com/v1",
        "model": "mimo-v2.6-flash",
        "note": "支持全模态看图，也可改为 mimo-v2.6-pro。",
    },
    "mimo_token": {
        "id": "mimo_token",
        "label": "小米 MiMo（Token Plan 订阅）",
        "base_url": "https://token-plan-cn.xiaomimimo.com/v1",
        "model": "mimo-v2.6-flash",
        "note": "使用 tp- / ttp- 开头的订阅版 Key。",
    },
    "deepseek": {
        "id": "deepseek",
        "label": "DeepSeek 官方",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "note": "提示：需确认所选模型支持图片输入；若官方纯文本模型不支持看图，请选「自定义中转站」配合视觉模型。",
    },
    "qwen": {
        "id": "qwen",
        "label": "通义千问（阿里云百炼）",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-vl-max",
        "note": "百炼 OpenAI 兼容接口，可选 qwen-vl-plus / qwen-vl-max。",
    },
    "zhipu": {
        "id": "zhipu",
        "label": "智谱 GLM",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4v-flash",
        "note": "智谱开放平台视觉接口，可选 glm-4v-flash / glm-4v-plus。",
    },
    "custom": {
        "id": "custom",
        "label": "自定义中转站（OpenAI 兼容）",
        "base_url": "",
        "model": "",
        "note": "填写中转站站点网址（如 https://api.xxx.com）、API Key 与支持看图的模型名称。",
    },
}

# 扁平键名 <-> 分块结构映射（向后兼容 core.load_config / core.save_config 所有调用方）
_FLAT_KEY_MAP: dict[str, tuple[str, str]] = {
    # recognition
    "infer_device": ("recognition", "infer_device"),
    "yolo_batch": ("recognition", "yolo_batch"),
    "cpu_workers": ("recognition", "cpu_workers"),
    "api_concurrency": ("recognition", "api_concurrency"),
    "memory_crops": ("recognition", "memory_crops"),
    "filter_unmatched_m3": ("recognition", "filter_unmatched_m3"),
    # workbench
    "work_mode": ("workbench", "work_mode"),
    "mode_transition": ("workbench", "mode_transition"),
    "training_db_dir": ("workbench", "training_db_dir"),
    "training_db_enabled": ("workbench", "training_db_enabled"),
    "dismissed_env_warnings": ("workbench", "dismissed_env_warnings"),
    "last_benchmark": ("workbench", "last_benchmark"),
    # ai_helper
    "ai_helper_provider": ("ai_helper", "provider"),
    "ai_default_mode": ("ai_helper", "default_mode"),
    "ai_default_screenshot": ("ai_helper", "default_screenshot"),
    "agent_paths": ("ai_helper", "agent_paths"),
    "agent_custom_cmd": ("ai_helper", "custom_cmd"),
    "opencode_path": ("ai_helper", "opencode_path"),
    "zcode_exe": ("ai_helper", "zcode_exe"),
    "zcode_cli": ("ai_helper", "zcode_cli"),
}

_IO_LOCK = threading.RLock()
_PROFILE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$")


def normalize_chat_endpoint(base_url: str) -> str:
    """将用户填写的站点地址规范化为 /chat/completions 完整接口地址。"""
    url = (base_url or "").strip().rstrip("/")
    if not url:
        return ""
    if url.endswith("/chat/completions"):
        return url
    if re.search(r"/v\d+(?:alpha|beta)?$", url) or url.endswith("/compatible-mode/v1"):
        return url + "/chat/completions"
    return url + "/v1/chat/completions"


def mask_api_key(key: str) -> str:
    raw = str(key or "").strip()
    if not raw or is_placeholder_key(raw):
        return ""
    if len(raw) >= 8:
        return f"{raw[:4]}****{raw[-4:]}"
    return "已配置"


def sanitize_profile_id(raw: str, fallback: str = "profile") -> str:
    s = re.sub(r"[^A-Za-z0-9_-]+", "_", str(raw or "").strip()).strip("_-")
    if not s:
        s = fallback
    if not s[0].isalnum():
        s = "p_" + s
    return s[:48]


def default_config() -> dict[str, Any]:
    preset = VLM_PRESETS["doubao"]
    return {
        "schema_version": SCHEMA_VERSION,
        "vlm": {
            "active": "doubao",
            "profiles": {
                "doubao": {
                    "label": preset["label"],
                    "provider": "doubao",
                    "base_url": preset["base_url"],
                    "model": preset["model"],
                    "api_key": "",
                }
            },
        },
        "recognition": {
            "infer_device": "auto",
            "yolo_batch": 0,
            "cpu_workers": 0,
            "api_concurrency": 4,
            "memory_crops": None,
            "filter_unmatched_m3": False,
        },
        "workbench": {
            "work_mode": "grading",
            "mode_transition": "wave_flip",
            "training_db_dir": "",
            "training_db_enabled": True,
            "dismissed_env_warnings": {},
            "last_benchmark": None,
        },
        "ai_helper": {
            "provider": "auto",
            "default_mode": "yolo",
            "default_screenshot": False,
            "agent_paths": {},
            "custom_cmd": "",
            "opencode_path": "",
            "zcode_exe": "",
            "zcode_cli": "",
        },
        "version": {
            "sha": "",
            "short": "",
            "code_sha256": "",
            "branch": "main",
            "repo": "KJNSAIUDHWI/my_first_project",
            "mode": "",
            "commit_date": "",
            "commit_subject": "",
            "source": "",
            "updated_at": "",
        },
    }


def resolve_config_root(root: Path | str | None = None, batches_root: Path | str | None = None) -> Path:
    """推导配置文件所在根目录：优先显式 root；若传入隔离的 batches_root 则落在其父目录以防污染真实配置。"""
    if root is not None:
        return Path(root).resolve()
    if batches_root is not None:
        br = Path(batches_root).resolve()
        default_br = (ROOT / "batches").resolve()
        if br != default_br:
            return br.parent
    return ROOT.resolve()


def config_path(root: Path | str | None = None, batches_root: Path | str | None = None) -> Path:
    return resolve_config_root(root, batches_root) / CONFIG_FILENAME


def _read_dotenv_file(env_file: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not env_file.is_file():
        return out
    try:
        for line in env_file.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        return out
    return out


def _read_json_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _atomic_write_json(path: Path, data: dict[str, Any], retries: int = 80, delay: float = 0.04) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f"{path.suffix}.writing.{os.getpid()}.{threading.get_ident()}")
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    tmp.write_text(payload, encoding="utf-8")
    last_exc: Exception | None = None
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
    if last_exc is not None:
        raise last_exc


def _normalize_profile_entry(pid: str, raw: dict[str, Any] | None) -> dict[str, str]:
    raw = raw if isinstance(raw, dict) else {}
    prov = str(raw.get("provider") or "").strip()
    if not prov:
        prov = pid if pid in VLM_PRESETS else "custom"
    if prov not in VLM_PRESETS:
        prov = "custom"
    preset = VLM_PRESETS[prov]
    base_url = str(raw.get("base_url") or "").strip() or preset["base_url"]
    model = str(raw.get("model") or "").strip() or preset["model"]
    label = str(raw.get("label") or "").strip() or preset["label"]
    api_key = str(raw.get("api_key") or "").strip()
    return {
        "label": label,
        "provider": prov,
        "base_url": base_url,
        "model": model,
        "api_key": api_key,
    }


def _normalize_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    base = default_config()
    if not isinstance(raw, dict):
        return base

    # vlm
    raw_vlm = raw.get("vlm") if isinstance(raw.get("vlm"), dict) else {}
    raw_profiles = raw_vlm.get("profiles") if isinstance(raw_vlm.get("profiles"), dict) else {}
    profiles: dict[str, dict[str, str]] = {}
    for k, v in raw_profiles.items():
        pid = sanitize_profile_id(str(k), fallback="profile")
        if pid in profiles:
            continue
        profiles[pid] = _normalize_profile_entry(pid, v)
    if not profiles:
        # 兼容单档案旧式 vlm dict（provider/base_url/model/api_key）
        if any(raw_vlm.get(f) for f in ("provider", "base_url", "model", "api_key")):
            prov = str(raw_vlm.get("provider") or "doubao").strip() or "doubao"
            pid = sanitize_profile_id(prov, fallback="doubao")
            profiles[pid] = _normalize_profile_entry(pid, raw_vlm)
        else:
            profiles = copy.deepcopy(base["vlm"]["profiles"])

    active = str(raw_vlm.get("active") or "").strip()
    if active not in profiles:
        active = next(iter(profiles.keys()))
    base["vlm"] = {"active": active, "profiles": profiles}

    # recognition / workbench / ai_helper / version
    for sec in ("recognition", "workbench", "ai_helper", "version"):
        if isinstance(raw.get(sec), dict):
            base[sec].update(raw[sec])

    # 兼容额外遗留顶层自定义键（如有）
    if isinstance(raw.get("extra_env"), dict) and raw["extra_env"]:
        base["extra_env"] = {str(k): str(v) for k, v in raw["extra_env"].items() if str(k).strip()}

    # 类型收敛
    rec = base["recognition"]
    rec["infer_device"] = str(rec.get("infer_device") or "auto").strip() or "auto"
    try:
        rec["yolo_batch"] = max(0, min(16, int(rec.get("yolo_batch", 0) or 0)))
    except (TypeError, ValueError):
        rec["yolo_batch"] = 0
    try:
        rec["cpu_workers"] = max(0, min(16, int(rec.get("cpu_workers", 0) or 0)))
    except (TypeError, ValueError):
        rec["cpu_workers"] = 0
    try:
        rec["api_concurrency"] = max(1, min(12, int(rec.get("api_concurrency", 4) or 4)))
    except (TypeError, ValueError):
        rec["api_concurrency"] = 4
    if rec.get("memory_crops") is not None:
        rec["memory_crops"] = bool(rec["memory_crops"])
    rec["filter_unmatched_m3"] = bool(rec.get("filter_unmatched_m3", False))

    wb = base["workbench"]
    wm = str(wb.get("work_mode") or "grading").strip().lower()
    wb["work_mode"] = wm if wm in ("grading", "iteration") else "grading"
    mt = str(wb.get("mode_transition") or "wave_flip").strip().lower()
    wb["mode_transition"] = mt if mt in ("wave_flip", "fade_flip") else "wave_flip"
    wb["training_db_dir"] = str(wb.get("training_db_dir") or "").strip()
    wb["training_db_enabled"] = bool(wb.get("training_db_enabled", True))
    if not isinstance(wb.get("dismissed_env_warnings"), dict):
        wb["dismissed_env_warnings"] = {}

    ai = base["ai_helper"]
    ai["provider"] = str(ai.get("provider") or "auto").strip().lower() or "auto"
    dm = str(ai.get("default_mode") or "yolo").strip().lower()
    ai["default_mode"] = dm if dm in ("yolo", "guarded", "plan") else "yolo"
    ai["default_screenshot"] = bool(ai.get("default_screenshot", False))
    if not isinstance(ai.get("agent_paths"), dict):
        ai["agent_paths"] = {}
    ai["custom_cmd"] = str(ai.get("custom_cmd") or "").strip()
    ai["opencode_path"] = str(ai.get("opencode_path") or "").strip()
    ai["zcode_exe"] = str(ai.get("zcode_exe") or "").strip()
    ai["zcode_cli"] = str(ai.get("zcode_cli") or "").strip()

    base["schema_version"] = SCHEMA_VERSION
    return base


def _apply_flat_patch_to_config(cfg: dict[str, Any], patch: dict[str, Any]) -> None:
    if not isinstance(patch, dict):
        return
    for key, val in patch.items():
        if key in _FLAT_KEY_MAP:
            sec, field = _FLAT_KEY_MAP[key]
            cfg.setdefault(sec, {})[field] = val
        elif key not in ("vlm", "recognition", "workbench", "ai_helper", "version", "schema_version", "extra_env"):
            # 保留未列名的兼容自定义工作台键
            cfg.setdefault("workbench", {})[key] = val


def _migrate_legacy_into_dict(base_root: Path, batches_root: Path | None = None) -> tuple[dict[str, Any], bool]:
    """从旧 .env / batches/workbench_config.json / .app_version.json 一次性合并迁移到统一结构。"""
    cfg = default_config()
    migrated = False

    # 1) 旧 .env -> vlm.profiles + extra_env
    dotenv = _read_dotenv_file(base_root / LEGACY_ENV_FILENAME)
    if dotenv:
        migrated = True
        prov = (dotenv.get("VLM_PROVIDER") or "doubao").strip()
        if prov not in VLM_PRESETS:
            prov = "custom"
        preset = VLM_PRESETS[prov]
        raw_key = (dotenv.get("VLM_API_KEY") or dotenv.get("ARK_API_KEY") or "").strip()
        base_url = (dotenv.get("VLM_BASE_URL") or preset["base_url"]).strip()
        model = (dotenv.get("VLM_MODEL") or preset["model"] or DEFAULT_VLM_MODEL).strip()
        pid = sanitize_profile_id(prov, fallback="doubao")
        cfg["vlm"]["profiles"][pid] = {
            "label": preset["label"],
            "provider": prov,
            "base_url": base_url,
            "model": model,
            "api_key": raw_key,
        }
        cfg["vlm"]["active"] = pid
        known_vlm_keys = {"VLM_PROVIDER", "VLM_BASE_URL", "VLM_MODEL", "VLM_API_KEY", "ARK_API_KEY"}
        extras = {k: v for k, v in dotenv.items() if k not in known_vlm_keys and v}
        if extras:
            cfg["extra_env"] = extras

    # 2) 旧 batches/workbench_config.json -> recognition / workbench / ai_helper
    b_dir = Path(batches_root).resolve() if batches_root is not None else (base_root / "batches")
    legacy_wb = _read_json_file(b_dir / "workbench_config.json")
    if legacy_wb:
        migrated = True
        _apply_flat_patch_to_config(cfg, legacy_wb)

    # 3) 旧 .app_version.json -> version
    legacy_ver = _read_json_file(base_root / LEGACY_VERSION_FILENAME)
    if legacy_ver:
        migrated = True
        cfg["version"].update(legacy_ver)

    return _normalize_config(cfg), migrated


def load_app_config(
    root: Path | str | None = None,
    *,
    batches_root: Path | str | None = None,
    auto_migrate: bool = True,
) -> dict[str, Any]:
    """读取统一 `config.json`；若缺失且存在旧配置文件则一次性静默迁入并落盘。"""
    base_root = resolve_config_root(root, batches_root)
    cfg_file = base_root / CONFIG_FILENAME
    with _IO_LOCK:
        existing = _read_json_file(cfg_file)
        if existing is not None:
            return _normalize_config(existing)
        if not auto_migrate:
            return default_config()
        migrated_cfg, had_legacy = _migrate_legacy_into_dict(base_root, Path(batches_root) if batches_root else None)
        if had_legacy:
            try:
                _atomic_write_json(cfg_file, migrated_cfg)
            except OSError:
                pass
        return migrated_cfg


def save_app_config(
    data: dict[str, Any],
    root: Path | str | None = None,
    *,
    batches_root: Path | str | None = None,
) -> dict[str, Any]:
    """原子落盘统一 `config.json` 并返回规范化后的最新配置。"""
    base_root = resolve_config_root(root, batches_root)
    cfg_file = base_root / CONFIG_FILENAME
    norm = _normalize_config(data)
    with _IO_LOCK:
        _atomic_write_json(cfg_file, norm)
    return norm


def get_flat_workbench_config(
    root: Path | str | None = None,
    *,
    batches_root: Path | str | None = None,
) -> dict[str, Any]:
    """返回扁平工作台配置字典（兼容 core.load_config 调用方）。"""
    cfg = load_app_config(root, batches_root=batches_root)
    flat: dict[str, Any] = {}
    for flat_k, (sec, field) in _FLAT_KEY_MAP.items():
        val = cfg.get(sec, {}).get(field)
        if flat_k == "memory_crops" and val is None:
            continue
        flat[flat_k] = copy.deepcopy(val)
    # 合并 workbench 下其余自定义透传键
    known_wb = {field for sec, field in _FLAT_KEY_MAP.values() if sec == "workbench"}
    for k, v in (cfg.get("workbench") or {}).items():
        if k not in known_wb:
            flat[k] = copy.deepcopy(v)
    return flat


def patch_flat_workbench_config(
    patch: dict[str, Any],
    root: Path | str | None = None,
    *,
    batches_root: Path | str | None = None,
) -> dict[str, Any]:
    """按扁平键值增量更新 config.json（兼容 core.save_config 调用方）。"""
    base_root = resolve_config_root(root, batches_root)
    with _IO_LOCK:
        cfg = load_app_config(base_root, batches_root=batches_root)
        _apply_flat_patch_to_config(cfg, patch)
        save_app_config(cfg, base_root, batches_root=batches_root)
    return get_flat_workbench_config(base_root, batches_root=batches_root)


def get_version_meta(root: Path | str | None = None) -> dict[str, Any]:
    """读取 config.json 中的 version 元数据块（若尚未有 config.json 会自动迁入旧 .app_version.json）。"""
    base_root = resolve_config_root(root)
    cfg = load_app_config(base_root)
    ver = dict(cfg.get("version") or {})
    # 若全空字段且磁盘还没有 config.json，保持与旧 _read_version_meta 一致的空语义
    if not any(ver.get(k) for k in ("sha", "code_sha256", "source", "updated_at")):
        return {}
    return ver


def save_version_meta(payload: dict[str, Any], root: Path | str | None = None) -> dict[str, Any]:
    """原子更新 config.json 中的 version 节点。"""
    base_root = resolve_config_root(root)
    with _IO_LOCK:
        cfg = load_app_config(base_root)
        ver = dict(cfg.get("version") or {})
        ver.update(payload or {})
        cfg["version"] = ver
        saved = save_app_config(cfg, base_root)
    return dict(saved.get("version") or {})


def get_frozen_vlm_config() -> dict[str, Any] | None:
    """若当前子进程由任务启动器注入了冻结快照，则返回该不可变 VLM 配置，防止中途串模型。"""
    if str(os.environ.get("AUTOGRADE_VLM_FROZEN") or "").strip() not in ("1", "true", "yes"):
        return None
    provider = str(os.environ.get("AUTOGRADE_VLM_FROZEN_PROVIDER") or "doubao").strip() or "doubao"
    if provider not in VLM_PRESETS:
        provider = "custom"
    preset = VLM_PRESETS[provider]
    base_url = str(os.environ.get("AUTOGRADE_VLM_FROZEN_BASE_URL") or preset["base_url"]).strip()
    model = str(os.environ.get("AUTOGRADE_VLM_FROZEN_MODEL") or preset["model"] or DEFAULT_VLM_MODEL).strip()
    raw_key = str(os.environ.get("AUTOGRADE_VLM_FROZEN_API_KEY") or "").strip()
    placeholder = is_placeholder_key(raw_key)
    api_key = "" if placeholder else raw_key
    endpoint = normalize_chat_endpoint(base_url) or normalize_chat_endpoint(DEFAULT_VLM_BASE_URL)
    pid = str(os.environ.get("AUTOGRADE_VLM_FROZEN_PROFILE_ID") or provider).strip() or provider
    plabel = str(os.environ.get("AUTOGRADE_VLM_FROZEN_PROFILE_LABEL") or preset["label"]).strip() or preset["label"]
    provider_short = preset["label"].split("（")[0].strip() or provider
    return {
        "profile_id": pid,
        "profile_label": plabel,
        "provider": provider,
        "provider_label": preset["label"],
        "provider_short": provider_short,
        "base_url": base_url,
        "endpoint": endpoint,
        "model": model,
        "api_key": api_key,
        "placeholder_detected": placeholder,
        "frozen": True,
    }


def freeze_vlm_env(vlm_cfg: dict[str, Any], base_env: dict[str, str] | None = None) -> dict[str, str]:
    """将启动瞬间选定的 VLM 配置冻结写入子进程环境变量字典。"""
    env = dict(os.environ if base_env is None else base_env)
    env["AUTOGRADE_VLM_FROZEN"] = "1"
    env["AUTOGRADE_VLM_FROZEN_PROFILE_ID"] = str(vlm_cfg.get("profile_id") or vlm_cfg.get("provider") or "doubao")
    env["AUTOGRADE_VLM_FROZEN_PROFILE_LABEL"] = str(vlm_cfg.get("profile_label") or vlm_cfg.get("provider_label") or "")
    env["AUTOGRADE_VLM_FROZEN_PROVIDER"] = str(vlm_cfg.get("provider") or "doubao")
    env["AUTOGRADE_VLM_FROZEN_BASE_URL"] = str(vlm_cfg.get("base_url") or "")
    env["AUTOGRADE_VLM_FROZEN_MODEL"] = str(vlm_cfg.get("model") or "")
    env["AUTOGRADE_VLM_FROZEN_API_KEY"] = str(vlm_cfg.get("api_key") or "")
    return env


def resolve_vlm_profile(
    root: Path | str | None = None,
    profile_id: str | None = None,
    *,
    respect_env: bool = True,
) -> dict[str, Any]:
    """解析生效的 VLM 配置（冻结快照 > 显式 profile_id / AUTOGRADE_VLM_PROFILE > 环境变量覆盖 > config.json 激活档案 > 旧 .env）。"""
    if respect_env and not profile_id:
        frozen = get_frozen_vlm_config()
        if frozen is not None:
            return frozen

    base_root = resolve_config_root(root)
    cfg = load_app_config(base_root)
    vlm_sec = cfg.get("vlm") or {}
    profiles: dict[str, dict[str, str]] = vlm_sec.get("profiles") or {}

    req_pid = str(profile_id or (os.environ.get("AUTOGRADE_VLM_PROFILE") if respect_env else "") or "").strip()
    active_pid = str(vlm_sec.get("active") or "").strip()
    if req_pid and req_pid in profiles:
        chosen_pid = req_pid
    elif req_pid and req_pid not in profiles:
        raise ValueError(f"未找到指定的大模型配置档案：{req_pid}")
    elif active_pid in profiles:
        chosen_pid = active_pid
    else:
        chosen_pid = next(iter(profiles.keys()), "doubao")

    prof = dict(profiles.get(chosen_pid) or _normalize_profile_entry(chosen_pid, {}))
    dotenv_fallback = _read_dotenv_file(base_root / LEGACY_ENV_FILENAME) if not prof.get("api_key") else {}

    def env_override(name: str) -> str:
        if not respect_env or profile_id:
            return ""
        return str(os.environ.get(name) or "").strip()

    provider = env_override("VLM_PROVIDER") or str(prof.get("provider") or "doubao").strip()
    if provider not in VLM_PRESETS:
        provider = "custom"
    preset = VLM_PRESETS[provider]

    env_base = env_override("VLM_BASE_URL")
    env_model = env_override("VLM_MODEL")
    env_key = env_override("VLM_API_KEY") or env_override("ARK_API_KEY")

    base_url = env_base or str(prof.get("base_url") or "").strip() or preset["base_url"]
    model = env_model or str(prof.get("model") or "").strip() or preset["model"] or DEFAULT_VLM_MODEL
    raw_key = (
        env_key
        or str(prof.get("api_key") or "").strip()
        or str(dotenv_fallback.get("VLM_API_KEY") or dotenv_fallback.get("ARK_API_KEY") or "").strip()
    )
    placeholder_detected = is_placeholder_key(raw_key)
    api_key = "" if placeholder_detected else raw_key
    endpoint = normalize_chat_endpoint(base_url) or normalize_chat_endpoint(DEFAULT_VLM_BASE_URL)
    provider_short = preset["label"].split("（")[0].strip() or provider
    profile_label = str(prof.get("label") or "").strip() or preset["label"]

    return {
        "profile_id": chosen_pid,
        "profile_label": profile_label,
        "provider": provider,
        "provider_label": preset["label"],
        "provider_short": provider_short,
        "base_url": base_url,
        "endpoint": endpoint,
        "model": model,
        "api_key": api_key,
        "placeholder_detected": placeholder_detected,
        "frozen": False,
    }


def list_vlm_profiles_safe(root: Path | str | None = None) -> dict[str, Any]:
    """返回脱敏后的全部 VLM 档案列表与当前激活档案信息（供前端 / CLI / API 使用）。"""
    base_root = resolve_config_root(root)
    cfg = load_app_config(base_root)
    vlm_sec = cfg.get("vlm") or {}
    active_pid = str(vlm_sec.get("active") or "")
    profiles_map: dict[str, dict[str, str]] = vlm_sec.get("profiles") or {}

    items: list[dict[str, Any]] = []
    for pid, raw in profiles_map.items():
        prof = _normalize_profile_entry(pid, raw)
        raw_key = str(prof.get("api_key") or "").strip()
        placeholder = is_placeholder_key(raw_key)
        eff_key = "" if placeholder else raw_key
        preset = VLM_PRESETS.get(prof["provider"]) or VLM_PRESETS["custom"]
        items.append({
            "id": pid,
            "label": prof["label"],
            "provider": prof["provider"],
            "provider_label": preset["label"],
            "base_url": prof["base_url"],
            "endpoint": normalize_chat_endpoint(prof["base_url"]),
            "model": prof["model"],
            "has_key": bool(eff_key),
            "placeholder_detected": placeholder,
            "api_key_masked": mask_api_key(eff_key),
            "is_active": pid == active_pid,
        })

    active_cfg = resolve_vlm_profile(base_root)
    active_key = active_cfg.get("api_key") or ""
    return {
        "active": active_cfg["profile_id"],
        "profile_id": active_cfg["profile_id"],
        "profile_label": active_cfg["profile_label"],
        "provider": active_cfg["provider"],
        "provider_label": active_cfg["provider_label"],
        "base_url": active_cfg["base_url"],
        "endpoint": active_cfg["endpoint"],
        "model": active_cfg["model"],
        "has_key": bool(active_key),
        "placeholder_detected": bool(active_cfg.get("placeholder_detected")),
        "api_key_masked": mask_api_key(active_key),
        "profiles": items,
        "presets": list(VLM_PRESETS.values()),
        "config_file": str((base_root / CONFIG_FILENAME).resolve()),
    }


def upsert_vlm_profile(
    *,
    profile_id: str = "",
    label: str = "",
    provider: str = "doubao",
    base_url: str = "",
    model: str = "",
    api_key: str = "",
    clear_api_key: bool = False,
    activate: bool = True,
    root: Path | str | None = None,
) -> dict[str, Any]:
    """新增或更新一个 VLM 配置档案，并可选设为当前生效模型（api_key 留空保留原值）。"""
    base_root = resolve_config_root(root)
    prov = str(provider or "doubao").strip()
    if prov not in VLM_PRESETS:
        prov = "custom"
    preset = VLM_PRESETS[prov]
    eff_base = str(base_url or "").strip() or preset["base_url"]
    eff_model = str(model or "").strip() or preset["model"]
    if not eff_base:
        return {"ok": False, "error": "请填写站点地址（Base URL）"}
    if not eff_model:
        return {"ok": False, "error": "请填写模型名称"}

    raw_new_key = str(api_key or "").strip()
    if raw_new_key and is_placeholder_key(raw_new_key):
        return {"ok": False, "error": "填写的 API Key 仍是模板占位文字，请替换为真实密钥"}

    with _IO_LOCK:
        cfg = load_app_config(base_root)
        vlm_sec = cfg.setdefault("vlm", {"active": "doubao", "profiles": {}})
        profiles: dict[str, dict[str, str]] = vlm_sec.setdefault("profiles", {})

        raw_pid = str(profile_id or "").strip()
        if raw_pid:
            if not _PROFILE_ID_RE.fullmatch(raw_pid):
                return {"ok": False, "error": "档案 ID 仅支持英文字母、数字、下划线和短横线（1~48 字符）"}
            pid = raw_pid
        else:
            # 兼容旧单档案保存：若未传 profile_id，按 provider 匹配或自动生成唯一 ID
            base_slug = sanitize_profile_id(prov, fallback="profile")
            if base_slug in profiles and not label:
                pid = base_slug
            elif base_slug not in profiles:
                pid = base_slug
            else:
                idx = 2
                while f"{base_slug}_{idx}" in profiles:
                    idx += 1
                pid = f"{base_slug}_{idx}"

        existing = dict(profiles.get(pid) or {})
        eff_label = str(label or "").strip() or str(existing.get("label") or "").strip() or preset["label"]
        if clear_api_key:
            eff_key = ""
        elif raw_new_key:
            eff_key = raw_new_key
        else:
            eff_key = str(existing.get("api_key") or "").strip()

        profiles[pid] = {
            "label": eff_label,
            "provider": prov,
            "base_url": eff_base,
            "model": eff_model,
            "api_key": eff_key,
        }
        if activate or not vlm_sec.get("active") or vlm_sec["active"] not in profiles:
            vlm_sec["active"] = pid
        save_app_config(cfg, base_root)

    safe = list_vlm_profiles_safe(base_root)
    action_txt = "已保存并切换至" if activate else "已保存档案"
    return {
        "ok": True,
        "profile_id": pid,
        "message": f"{action_txt}「{eff_label}」（模型：{eff_model}）",
        "config": safe,
    }


def select_vlm_profile(profile_id: str, root: Path | str | None = None) -> dict[str, Any]:
    """切换当前激活的 VLM 档案（不做运行态锁检查，由上层 Hub/路由执行 409 拦截）。"""
    base_root = resolve_config_root(root)
    pid = str(profile_id or "").strip()
    if not pid:
        return {"ok": False, "error": "请指定要切换的模型档案 ID"}
    with _IO_LOCK:
        cfg = load_app_config(base_root)
        profiles = (cfg.get("vlm") or {}).get("profiles") or {}
        if pid not in profiles:
            return {"ok": False, "error": f"找不到模型档案：{pid}"}
        cfg["vlm"]["active"] = pid
        save_app_config(cfg, base_root)
        chosen = profiles[pid]
    safe = list_vlm_profiles_safe(base_root)
    return {
        "ok": True,
        "profile_id": pid,
        "message": f"已切换视觉模型为「{chosen.get('label') or pid}」（{chosen.get('model') or ''}）",
        "config": safe,
    }


def delete_vlm_profile(profile_id: str, root: Path | str | None = None) -> dict[str, Any]:
    """删除一个 VLM 档案（至少保留 1 份档案）。"""
    base_root = resolve_config_root(root)
    pid = str(profile_id or "").strip()
    if not pid:
        return {"ok": False, "error": "请指定要删除的模型档案 ID"}
    with _IO_LOCK:
        cfg = load_app_config(base_root)
        profiles = (cfg.get("vlm") or {}).get("profiles") or {}
        if pid not in profiles:
            return {"ok": False, "error": f"找不到模型档案：{pid}"}
        if len(profiles) <= 1:
            return {"ok": False, "error": "至少需保留 1 个大模型档案，无法删除最后一个"}
        removed = profiles.pop(pid)
        if cfg["vlm"].get("active") == pid:
            cfg["vlm"]["active"] = next(iter(profiles.keys()))
        save_app_config(cfg, base_root)
    safe = list_vlm_profiles_safe(base_root)
    return {
        "ok": True,
        "deleted_id": pid,
        "message": f"已删除模型档案「{removed.get('label') or pid}」",
        "config": safe,
    }


def save_env_compat_updates(updates: dict[str, str], root: Path | str | None = None) -> dict[str, Any]:
    """兼容旧的 KEY=VALUE 导入/修复接口：自动映射到 config.json 对应档案或 extra_env。"""
    clean: dict[str, str] = {}
    for raw_k, raw_v in (updates or {}).items():
        k = str(raw_k or "").strip()
        v = str(raw_v or "").strip()
        if not re.fullmatch(r"[A-Z0-9_]{2,64}", k):
            return {"ok": False, "error": f"配置项名称不合法：{k}"}
        if not v:
            return {"ok": False, "error": f"配置项 {k} 内容不能为空"}
        clean[k] = v
    if not clean:
        return {"ok": True, "message": "无需更新配置"}

    base_root = resolve_config_root(root)
    with _IO_LOCK:
        cfg = load_app_config(base_root)
        vlm_sec = cfg.setdefault("vlm", {"active": "doubao", "profiles": {}})
        profiles = vlm_sec.setdefault("profiles", {})
        active_pid = str(vlm_sec.get("active") or next(iter(profiles.keys()), "doubao"))

        vlm_keys = {"VLM_PROVIDER", "VLM_BASE_URL", "VLM_MODEL", "VLM_API_KEY", "ARK_API_KEY"}
        if any(k in clean for k in vlm_keys):
            target_prov = clean.get("VLM_PROVIDER")
            if target_prov:
                prov = target_prov if target_prov in VLM_PRESETS else "custom"
                pid = sanitize_profile_id(prov, fallback="doubao")
                prof = dict(profiles.get(pid) or _normalize_profile_entry(pid, {"provider": prov}))
                prof["provider"] = prov
                active_pid = pid
            else:
                pid = active_pid
                prof = dict(profiles.get(pid) or _normalize_profile_entry(pid, {}))
            if "VLM_BASE_URL" in clean:
                prof["base_url"] = clean["VLM_BASE_URL"]
            if "VLM_MODEL" in clean:
                prof["model"] = clean["VLM_MODEL"]
            if "VLM_API_KEY" in clean:
                prof["api_key"] = clean["VLM_API_KEY"]
            elif "ARK_API_KEY" in clean:
                prof["api_key"] = clean["ARK_API_KEY"]
            profiles[pid] = _normalize_profile_entry(pid, prof)
            vlm_sec["active"] = pid

        extras = dict(cfg.get("extra_env") or {})
        for k, v in clean.items():
            if k not in vlm_keys:
                extras[k] = v
        if extras:
            cfg["extra_env"] = extras
        save_app_config(cfg, base_root)

    return {"ok": True, "message": f"已保存 {', '.join(clean.keys())} 到 config.json"}


def export_config_bundle(
    root: Path | str | None = None,
    *,
    batches_root: Path | str | None = None,
    include_secrets: bool = False,
) -> dict[str, Any]:
    """导出完整配置包（支持默认脱敏与显式带明文密钥迁移）。"""
    base_root = resolve_config_root(root, batches_root)
    cfg = load_app_config(base_root, batches_root=batches_root)
    flat_wb = get_flat_workbench_config(base_root, batches_root=batches_root)
    active_vlm = resolve_vlm_profile(base_root, respect_env=False)

    profiles_out: dict[str, dict[str, Any]] = {}
    for pid, raw in (cfg.get("vlm") or {}).get("profiles", {}).items():
        prof = _normalize_profile_entry(pid, raw)
        item: dict[str, Any] = {
            "label": prof["label"],
            "provider": prof["provider"],
            "base_url": prof["base_url"],
            "model": prof["model"],
        }
        if include_secrets:
            if prof["api_key"]:
                item["api_key"] = prof["api_key"]
        else:
            item["api_key_masked"] = mask_api_key(prof["api_key"])
            item["has_key"] = bool(prof["api_key"] and not is_placeholder_key(prof["api_key"]))
        profiles_out[pid] = item

    vlm_export: dict[str, Any] = {
        "active": active_vlm["profile_id"],
        "provider": active_vlm["provider"],
        "base_url": active_vlm["base_url"],
        "model": active_vlm["model"],
        "profiles": profiles_out,
    }
    if include_secrets:
        if active_vlm.get("api_key"):
            vlm_export["api_key"] = active_vlm["api_key"]
    else:
        vlm_export["api_key_masked"] = mask_api_key(active_vlm.get("api_key") or "")

    return {
        "schema_version": SCHEMA_VERSION,
        "include_secrets": bool(include_secrets),
        "workbench": flat_wb,
        "recognition": copy.deepcopy(cfg.get("recognition") or {}),
        "ai_helper": copy.deepcopy(cfg.get("ai_helper") or {}),
        "vlm": vlm_export,
    }


def import_config_bundle(
    payload: dict[str, Any],
    root: Path | str | None = None,
    *,
    batches_root: Path | str | None = None,
) -> dict[str, Any]:
    """导入完整配置包（兼容新版多档案 config.json 与旧版单档案导出包 / env 字典）。"""
    base_root = resolve_config_root(root, batches_root)
    applied: list[str] = []

    with _IO_LOCK:
        cfg = load_app_config(base_root, batches_root=batches_root)

        # 1) 分块结构（新版 config.json 直导）
        if isinstance(payload.get("recognition"), dict):
            cfg["recognition"].update(payload["recognition"])
            applied.append("识别参数")
        if isinstance(payload.get("ai_helper"), dict):
            cfg["ai_helper"].update(payload["ai_helper"])
            applied.append("AI 帮手配置")

        # 2) 兼容扁平 workbench 字典
        wb_part = payload.get("workbench") if isinstance(payload.get("workbench"), dict) else {}
        if wb_part:
            allowed_wb = set(_FLAT_KEY_MAP.keys())
            clean_wb = {k: wb_part[k] for k in wb_part if k in allowed_wb}
            if clean_wb:
                _apply_flat_patch_to_config(cfg, clean_wb)
                applied.append(f"工作台配置({len(clean_wb)}项)")

        # 3) VLM 多档案或单档案
        vlm_part = payload.get("vlm") if isinstance(payload.get("vlm"), dict) else {}
        if vlm_part:
            if isinstance(vlm_part.get("profiles"), dict) and vlm_part["profiles"]:
                profiles = cfg.setdefault("vlm", {"active": "doubao", "profiles": {}}).setdefault("profiles", {})
                imported_n = 0
                for raw_pid, raw_prof in vlm_part["profiles"].items():
                    if not isinstance(raw_prof, dict):
                        continue
                    pid = sanitize_profile_id(str(raw_pid), fallback="profile")
                    prev = dict(profiles.get(pid) or {})
                    merged = _normalize_profile_entry(pid, {**prev, **raw_prof})
                    # 若导入包未带明文 api_key（脱敏包），保留本地已有 key
                    if not str(raw_prof.get("api_key") or "").strip() and prev.get("api_key"):
                        merged["api_key"] = str(prev["api_key"])
                    profiles[pid] = merged
                    imported_n += 1
                req_active = str(vlm_part.get("active") or "").strip()
                if req_active and req_active in profiles:
                    cfg["vlm"]["active"] = req_active
                if imported_n:
                    applied.append(f"大模型档案({imported_n}个)")
            elif any(str(vlm_part.get(k) or "").strip() for k in ("provider", "base_url", "api_key", "model")):
                save_app_config(cfg, base_root, batches_root=batches_root)
                vr = upsert_vlm_profile(
                    profile_id=str(vlm_part.get("profile_id") or "").strip(),
                    label=str(vlm_part.get("label") or "").strip(),
                    provider=str(vlm_part.get("provider") or "doubao"),
                    base_url=str(vlm_part.get("base_url") or ""),
                    api_key=str(vlm_part.get("api_key") or ""),
                    model=str(vlm_part.get("model") or ""),
                    activate=True,
                    root=base_root,
                )
                if not vr.get("ok"):
                    return {"ok": False, "error": vr.get("error") or "导入 VLM 配置失败"}
                cfg = load_app_config(base_root, batches_root=batches_root)
                applied.append("大模型 API 配置与密钥")

        save_app_config(cfg, base_root, batches_root=batches_root)

        # 4) 兼容 .env 键值字典导入
        env_part = payload.get("env") if isinstance(payload.get("env"), dict) else {}
        if env_part:
            clean_env = {str(k): str(v) for k, v in env_part.items() if str(v or "").strip()}
            if clean_env:
                er = save_env_compat_updates(clean_env, root=base_root)
                if not er.get("ok"):
                    return er
                applied.append(f"环境变量映射({len(clean_env)}项)")

    return {
        "ok": True,
        "applied": applied,
        "message": "配置导入完成：" + ("、".join(applied) if applied else "无变更"),
        "vlm": list_vlm_profiles_safe(base_root),
        "config": get_flat_workbench_config(base_root, batches_root=batches_root),
    }
