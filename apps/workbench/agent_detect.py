# -*- coding: utf-8 -*-
"""多 Agent CLI 元数据、密钥脱敏与本机跨环境探测。"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine import run_log as _run_log  # noqa: E402

PROVIDER_ORDER = ("zcode", "opencode", "workbuddy", "doubao", "antigravity", "custom")


PROVIDER_META: dict[str, dict[str, Any]] = {
    "zcode": {
        "id": "zcode",
        "label": "ZCode CLI（智谱）",
        "short": "ZCode",
        "region": "cn",
        "supports_attach": True,
        "supports_resume": True,
        "supports_json": True,
        "default_mode": "yolo",
    },
    "opencode": {
        "id": "opencode",
        "label": "OpenCode CLI",
        "short": "OpenCode",
        "region": "cn",
        "supports_attach": True,
        "supports_resume": True,
        "supports_json": True,
        "default_mode": "yolo",
    },
    "workbuddy": {
        "id": "workbuddy",
        "label": "WorkBuddy / CodeBuddy CLI（腾讯）",
        "short": "CodeBuddy",
        "region": "cn",
        "supports_attach": False,
        "supports_resume": True,
        "supports_json": False,
        "default_mode": "yolo",
    },
    "doubao": {
        "id": "doubao",
        "label": "豆包 / Trae CLI（字节）",
        "short": "豆包/Trae",
        "region": "cn",
        "supports_attach": False,
        "supports_resume": False,
        "supports_json": False,
        "default_mode": "yolo",
    },
    "antigravity": {
        "id": "antigravity",
        "label": "Antigravity CLI (agy)",
        "short": "Antigravity",
        "region": "global",
        "supports_attach": False,
        "supports_resume": False,
        "supports_json": False,
        "default_mode": "yolo",
    },
    "custom": {
        "id": "custom",
        "label": "自定义 CLI 模板",
        "short": "自定义",
        "region": "custom",
        "supports_attach": False,
        "supports_resume": False,
        "supports_json": False,
        "default_mode": "yolo",
    },
}


_INLINE_SECRET_PATTERNS = [
    re.compile(r"\b(?:sk|ark|ak|pk|api|key|token)-[A-Za-z0-9._-]{10,}\b", re.IGNORECASE),
    re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE),
    re.compile(r"(?:api[_-]?key|密钥|密码|password|token)\s*[:：=是为]\s*['\"]?([^\s'\",;，；]{6,})['\"]?", re.IGNORECASE),
]


def _now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def extract_inline_secrets(text: str) -> list[str]:
    """提取文本中可能是密钥/密码的字面量，供后续日志和 UI 回显精准脱敏。"""
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for pat in _INLINE_SECRET_PATTERNS:
        for m in pat.finditer(text):
            val = m.group(1) if m.lastindex else m.group(0)
            val = (val or "").strip()
            if len(val) >= 6 and val not in seen:
                seen.add(val)
                found.append(val)
    return found


def scrub_text(text: str, extra_secrets: list[str] | None = None) -> str:
    """结合 run_log.mask_secret 与本次对话临时密钥清单执行严格脱敏。"""
    s = _run_log.mask_secret(str(text or ""))
    for sec in (extra_secrets or []):
        if sec and len(sec) >= 6 and sec in s:
            masked = sec[:3] + "***" + sec[-2:] if len(sec) >= 10 else "***"
            s = s.replace(sec, masked)
    return s


def _scan_windows_uninstall_registry(keywords: tuple[str, ...]) -> list[Path]:
    """读取 Windows 卸载注册表中匹配的自定义安装目录（毫秒级，零子进程）。"""
    if os.name != "nt":
        return []
    try:
        import winreg
    except Exception:
        return []
    kws = tuple(k.lower() for k in keywords)
    found: list[Path] = []
    seen: set[str] = set()
    roots = [
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]
    for hive, subkey in roots:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                n_sub, _, _ = winreg.QueryInfoKey(key)
                for idx in range(n_sub):
                    try:
                        name = winreg.EnumKey(key, idx)
                        with winreg.OpenKey(key, name) as sk:
                            try:
                                disp, _ = winreg.QueryValueEx(sk, "DisplayName")
                            except OSError:
                                disp = ""
                            low = str(disp or "").lower()
                            if not any(k in low for k in kws):
                                continue
                            for val_name in ("InstallLocation", "DisplayIcon", "UninstallString"):
                                try:
                                    raw, _ = winreg.QueryValueEx(sk, val_name)
                                except OSError:
                                    continue
                                s = str(raw or "").strip()
                                if not s:
                                    continue
                                if s.startswith('"') and '"' in s[1:]:
                                    s = s[1 : s.index('"', 1)]
                                else:
                                    s = s.split(",")[0].strip()
                                    if val_name == "UninstallString" and " /" in s:
                                        s = s.split(" /", 1)[0].strip()
                                p = Path(s)
                                cand = p if p.is_dir() else p.parent
                                norm = str(cand).lower()
                                if cand.is_dir() and norm not in seen:
                                    seen.add(norm)
                                    found.append(cand)
                    except OSError:
                        continue
        except OSError:
            continue
    return found


def _common_extra_bin_dirs(deep: bool = False) -> list[Path]:
    """返回轻量级常见 CLI 工具目录；仅 deep=True 时额外扫描常见开发目录（绝不扫全盘）。"""
    home = Path.home()
    dirs: list[Path] = []
    if os.name == "nt":
        appdata = Path(os.environ.get("APPDATA") or (home / "AppData" / "Roaming"))
        local_app = Path(os.environ.get("LOCALAPPDATA") or (home / "AppData" / "Local"))
        dirs.extend([
            appdata / "npm",
            local_app / "Programs",
            home / ".local" / "bin",
            home / ".zcode" / "bin",
            home / ".opencode" / "bin",
            home / ".codebuddy" / "bin",
        ])
        if deep:
            dirs.extend([
                home / ".cargo" / "bin",
                home / "scoop" / "shims",
                Path("D:/Dev"),
                Path("C:/Dev"),
                Path("D:/Tools"),
                Path("D:/Program Files"),
                Path("E:/Dev"),
                local_app / "Volta" / "bin",
                local_app / "pnpm",
            ])
    else:
        dirs.extend([
            home / ".local" / "bin",
            Path("/usr/local/bin"),
            Path("/opt/homebrew/bin"),
            home / ".npm-global" / "bin",
        ])
        if deep:
            dirs.extend([
                home / ".cargo" / "bin",
                home / ".volta" / "bin",
                Path("/Applications"),
            ])
    return [d for d in dirs if d.is_dir()]


def _which_any(names: tuple[str, ...]) -> str:
    for nm in names:
        found = shutil.which(nm)
        if found:
            return found
    return ""


def _find_in_dirs(dirs: list[Path], exe_names: tuple[str, ...], *, deep: bool = False) -> str:
    for d in dirs:
        for nm in exe_names:
            cand = d / nm
            if cand.is_file():
                return str(cand)
        if deep:
            # 最多下探 1 层子目录（如 D:\Dev\Tool\tool.exe 或 D:\Dev\Tool\bin\tool.exe）
            try:
                for sub in d.iterdir():
                    if not sub.is_dir():
                        continue
                    for nm in exe_names:
                        c1 = sub / nm
                        if c1.is_file():
                            return str(c1)
                        c2 = sub / "bin" / nm
                        if c2.is_file():
                            return str(c2)
            except OSError:
                continue
    return ""


def _detect_zcode_builtin_cfg(cli_path: str) -> str:
    try:
        p = Path(cli_path).resolve()
        for cand in (
            p.parent / "provider" / "zcode-builtin.json",
            p.parent.parent / "config" / "provider" / "zcode-builtin.json",
        ):
            if cand.is_file():
                return str(cand)
    except Exception:
        pass
    return ""


def detect_zcode(cfg: dict | None = None, *, deep: bool = False, probe_version: bool = False) -> dict[str, Any]:
    cfg = cfg or {}
    agent_paths = cfg.get("agent_paths") if isinstance(cfg.get("agent_paths"), dict) else {}
    custom_manual = str(agent_paths.get("zcode") or "").strip()
    custom_exe = str(cfg.get("zcode_exe") or "").strip()
    custom_cli = str(cfg.get("zcode_cli") or "").strip()

    res: dict[str, Any] = {
        **PROVIDER_META["zcode"],
        "available": False,
        "mode": "",
        "exe": "",
        "cli": "",
        "builtin_provider_config": "",
        "source": "",
        "version": "",
    }

    # 1. 手动配置覆盖（支持填单个目录、单个 cli 可执行文件、或 exe+cli 双路径）
    if custom_manual:
        p = Path(custom_manual)
        if p.is_dir() and (p / "ZCode.exe").is_file() and (p / "resources" / "glm" / "zcode.cjs").is_file():
            cli_s = str(p / "resources" / "glm" / "zcode.cjs")
            res.update({
                "available": True, "mode": "electron_bundle", "exe": str(p / "ZCode.exe"),
                "cli": cli_s, "builtin_provider_config": _detect_zcode_builtin_cfg(cli_s), "source": "manual",
            })
        elif p.is_file():
            if p.name.lower() == "zcode.cjs" and (p.parent.parent.parent / "ZCode.exe").is_file():
                res.update({
                    "available": True, "mode": "electron_bundle",
                    "exe": str(p.parent.parent.parent / "ZCode.exe"), "cli": str(p),
                    "builtin_provider_config": _detect_zcode_builtin_cfg(str(p)), "source": "manual",
                })
            elif p.name.lower() == "zcode.exe" and (p.parent / "resources" / "glm" / "zcode.cjs").is_file():
                cli_s = str(p.parent / "resources" / "glm" / "zcode.cjs")
                res.update({
                    "available": True, "mode": "electron_bundle", "exe": str(p),
                    "cli": cli_s, "builtin_provider_config": _detect_zcode_builtin_cfg(cli_s), "source": "manual",
                })
            else:
                res.update({"available": True, "mode": "cli", "exe": str(p), "cli": str(p), "source": "manual"})

    if not res["available"] and custom_exe and custom_cli and Path(custom_exe).is_file() and Path(custom_cli).is_file():
        res.update({
            "available": True, "mode": "electron_bundle", "exe": custom_exe, "cli": custom_cli,
            "builtin_provider_config": _detect_zcode_builtin_cfg(custom_cli), "source": "manual",
        })
    elif not res["available"] and custom_cli and Path(custom_cli).is_file():
        res.update({"available": True, "mode": "cli", "exe": custom_cli, "cli": custom_cli, "source": "manual"})

    # 2. 注册表 + 默认桌面安装路径（Electron bundle）
    if not res["available"]:
        local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        candidates = [
            *_scan_windows_uninstall_registry(("zcode",)),
            Path(os.environ.get("ProgramFiles") or "C:/Program Files") / "ZCode",
            Path(os.environ.get("ProgramFiles(x86)") or "C:/Program Files (x86)") / "ZCode",
            local_app / "Programs" / "ZCode",
            Path("C:/Program Files/ZCode"),
        ]
        if deep:
            candidates.extend([Path("D:/Dev/Zcode"), Path("D:/Dev/ZCode"), Path("D:/ZCode"), Path("D:/Program Files/ZCode")])
        for base in candidates:
            exe_p = base / "ZCode.exe"
            cli_p = base / "resources" / "glm" / "zcode.cjs"
            if exe_p.is_file() and cli_p.is_file():
                res.update({
                    "available": True, "mode": "electron_bundle", "exe": str(exe_p), "cli": str(cli_p),
                    "builtin_provider_config": _detect_zcode_builtin_cfg(str(cli_p)), "source": "auto",
                })
                break

    # 3. PATH / 常见 CLI 目录
    if not res["available"]:
        names = ("zcode", "zcode.cmd", "zcode.exe", "zcodecli", "zcodecli.cmd", "zcodecli.exe")
        found = _which_any(names) or _find_in_dirs(_common_extra_bin_dirs(deep=deep), names, deep=deep)
        if found:
            res.update({"available": True, "mode": "cli", "exe": found, "cli": found, "source": "auto"})

    if res["available"] and probe_version:
        res["version"] = _probe_version(res)
    return res


def _detect_simple_cli(
    provider_id: str,
    names: tuple[str, ...],
    *,
    cfg: dict | None = None,
    reg_keywords: tuple[str, ...] = (),
    extra_candidates: list[Path] | None = None,
    legacy_cfg_key: str = "",
    deep: bool = False,
    probe_version: bool = False,
) -> dict[str, Any]:
    cfg = cfg or {}
    agent_paths = cfg.get("agent_paths") if isinstance(cfg.get("agent_paths"), dict) else {}
    manual = str(agent_paths.get(provider_id) or (cfg.get(legacy_cfg_key) if legacy_cfg_key else "") or "").strip()

    res: dict[str, Any] = {
        **PROVIDER_META[provider_id],
        "available": False,
        "mode": "cli",
        "exe": "",
        "cli": "",
        "source": "",
        "version": "",
    }
    if manual and Path(manual).is_file():
        res.update({"available": True, "exe": manual, "cli": manual, "source": "manual"})
    elif manual and Path(manual).is_dir():
        f = _find_in_dirs([Path(manual)], names, deep=False)
        if f:
            res.update({"available": True, "exe": f, "cli": f, "source": "manual"})

    if not res["available"]:
        found = _which_any(names)
        if found:
            res.update({"available": True, "exe": found, "cli": found, "source": "path"})

    if not res["available"]:
        dirs = list(_common_extra_bin_dirs(deep=deep))
        if reg_keywords:
            for rdir in _scan_windows_uninstall_registry(reg_keywords):
                dirs.extend([rdir, rdir / "bin", rdir / "resources" / "bin"])
        for c in (extra_candidates or []):
            if c.is_file():
                res.update({"available": True, "exe": str(c), "cli": str(c), "source": "default"})
                break
            if c.is_dir():
                dirs.append(c)
        if not res["available"]:
            found = _find_in_dirs(dirs, names, deep=deep)
            if found:
                res.update({"available": True, "exe": found, "cli": found, "source": "auto"})

    if res["available"] and probe_version:
        res["version"] = _probe_version(res)
    return res


def detect_opencode(cfg: dict | None = None, *, deep: bool = False, probe_version: bool = False) -> dict[str, Any]:
    home = Path.home()
    return _detect_simple_cli(
        "opencode",
        ("opencode", "opencode.exe", "opencode.cmd"),
        cfg=cfg,
        reg_keywords=("opencode",),
        extra_candidates=[
            home / ".opencode" / "bin" / "opencode.exe",
            home / "AppData" / "Local" / "Programs" / "opencode" / "opencode.exe",
            Path("C:/Program Files/opencode/opencode.exe"),
        ],
        legacy_cfg_key="opencode_path",
        deep=deep,
        probe_version=probe_version,
    )


def detect_workbuddy(cfg: dict | None = None, *, deep: bool = False, probe_version: bool = False) -> dict[str, Any]:
    home = Path.home()
    return _detect_simple_cli(
        "workbuddy",
        ("codebuddy", "codebuddy.cmd", "codebuddy.exe", "workbuddy", "workbuddy.cmd", "workbuddy.exe"),
        cfg=cfg,
        reg_keywords=("workbuddy", "codebuddy"),
        extra_candidates=[
            home / ".codebuddy" / "bin" / "codebuddy.exe",
            home / "AppData" / "Local" / "Programs" / "WorkBuddy",
            home / "AppData" / "Local" / "Programs" / "CodeBuddy",
        ],
        deep=deep,
        probe_version=probe_version,
    )


def detect_doubao(cfg: dict | None = None, *, deep: bool = False, probe_version: bool = False) -> dict[str, Any]:
    home = Path.home()
    return _detect_simple_cli(
        "doubao",
        ("trae-cli", "trae-cli.exe", "trae-cli.cmd", "trae-agent", "trae-agent.exe", "doubao-cli", "doubao-cli.exe"),
        cfg=cfg,
        reg_keywords=("trae", "doubao"),
        extra_candidates=[
            home / ".trae" / "bin",
            home / "AppData" / "Local" / "Programs" / "Trae",
        ],
        deep=deep,
        probe_version=probe_version,
    )


def detect_antigravity(cfg: dict | None = None, *, deep: bool = False, probe_version: bool = False) -> dict[str, Any]:
    home = Path.home()
    return _detect_simple_cli(
        "antigravity",
        ("agy", "agy.exe", "agy.cmd"),
        cfg=cfg,
        reg_keywords=("antigravity",),
        extra_candidates=[
            home / ".gemini" / "antigravity-cli" / "bin" / "agy.exe",
            home / "AppData" / "Local" / "Programs" / "antigravity" / "bin",
        ],
        deep=deep,
        probe_version=probe_version,
    )


def detect_custom(cfg: dict | None = None) -> dict[str, Any]:
    cfg = cfg or {}
    tpl = str(cfg.get("agent_custom_cmd") or "").strip()
    return {
        **PROVIDER_META["custom"],
        "available": bool(tpl),
        "mode": "template",
        "exe": tpl,
        "cli": tpl,
        "source": "manual" if tpl else "",
        "version": "",
    }


def _probe_version(agent: dict[str, Any]) -> str:
    if not agent.get("available") or agent.get("id") == "custom":
        return ""
    try:
        if agent.get("mode") == "electron_bundle":
            cmd = [agent["exe"], agent["cli"], "--version"]
            env = dict(os.environ, ELECTRON_RUN_AS_NODE="1")
        else:
            cmd = [agent["exe"], "--version"]
            env = dict(os.environ)
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8, env=env,
        )
        out = (proc.stdout or proc.stderr or "").strip()
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        return lines[-1][:48] if lines else ""
    except Exception:
        return ""


def detect_all_agents(
    cfg: dict | None = None,
    *,
    deep: bool = False,
    probe_version: bool = False,
) -> dict[str, Any]:
    """探测全部内置 Agent（默认快探 <50ms 不扫全盘；deep=True 时做受限扩展扫描）。"""
    t0 = time.monotonic()
    agents = {
        "zcode": detect_zcode(cfg, deep=deep, probe_version=probe_version),
        "opencode": detect_opencode(cfg, deep=deep, probe_version=probe_version),
        "workbuddy": detect_workbuddy(cfg, deep=deep, probe_version=probe_version),
        "doubao": detect_doubao(cfg, deep=deep, probe_version=probe_version),
        "antigravity": detect_antigravity(cfg, deep=deep, probe_version=probe_version),
        "custom": detect_custom(cfg),
    }
    ordered = [agents[k] for k in PROVIDER_ORDER]
    available_ids = [a["id"] for a in ordered if a["available"]]
    pref = str((cfg or {}).get("ai_helper_provider") or "auto").strip().lower()
    recommended = pref if (pref in agents and agents[pref]["available"]) else (available_ids[0] if available_ids else "clipboard")
    return {
        "ok": True,
        "deep": bool(deep),
        "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
        "preferred": pref,
        "recommended": recommended,
        "available": available_ids,
        "agents": agents,
        "list": ordered,
    }


def test_agent_provider(provider_id: str, cfg: dict | None = None) -> dict[str, Any]:
    """实测指定 Agent 可执行文件能否响应 --version / --help。"""
    t0 = time.monotonic()
    info = detect_all_agents(cfg, deep=False, probe_version=False)["agents"].get(provider_id)
    if not info:
        return {"ok": False, "provider": provider_id, "error": f"不支持的 Agent 类型：{provider_id}"}
    if not info.get("available"):
        return {"ok": False, "provider": provider_id, "error": f"未检测到 {info['label']}，请确认已安装或在上方填入可执行路径"}
    if provider_id == "custom":
        return {"ok": True, "provider": "custom", "version": "自定义模板已配置", "latency_ms": round((time.monotonic() - t0) * 1000, 1)}
    ver = _probe_version(info)
    if ver:
        return {"ok": True, "provider": provider_id, "version": ver, "exe": info["exe"], "cli": info["cli"], "latency_ms": round((time.monotonic() - t0) * 1000, 1)}
    # 部分 CLI 不支持 --version，退回 --help 探测
    try:
        cmd = [info["exe"], info["cli"], "--help"] if info.get("mode") == "electron_bundle" else [info["exe"], "--help"]
        env = dict(os.environ, ELECTRON_RUN_AS_NODE="1") if info.get("mode") == "electron_bundle" else dict(os.environ)
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8, env=env)
        if proc.returncode == 0:
            return {"ok": True, "provider": provider_id, "version": "CLI 响应正常", "exe": info["exe"], "cli": info["cli"], "latency_ms": round((time.monotonic() - t0) * 1000, 1)}
        return {"ok": False, "provider": provider_id, "error": f"CLI 退出码 {proc.returncode}：{(proc.stderr or proc.stdout or '')[:200]}"}
    except Exception as exc:
        return {"ok": False, "provider": provider_id, "error": str(exc)}
