# -*- coding: utf-8 -*-
"""工作台外部 Agent (zcode/opencode) 探测、流水线租约与诊断提示词。"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from apps.workbench.core_base import (
    DEFAULT_BATCHES_ROOT,
    ROOT,
    load_config,
    now_str,
    read_json,
)

def find_opencode(cfg: dict | None = None) -> str | None:
    cfg = cfg or {}
    custom = (cfg.get("opencode_path") or "").strip()
    if custom and Path(custom).is_file():
        return custom
    for name in ("opencode", "opencode.exe", "opencode.cmd"):
        found = shutil.which(name)
        if found:
            return found
    home = Path.home()
    candidates = [
        home / ".opencode" / "bin" / "opencode.exe",
        home / "AppData" / "Local" / "Programs" / "opencode" / "opencode.exe",
        home / "AppData" / "Roaming" / "npm" / "opencode.cmd",
        home / ".local" / "bin" / "opencode.exe",
        Path("C:/Program Files/opencode/opencode.exe"),
    ]
    for p in candidates:
        if p.is_file():
            return str(p)
    return None


def _discover_zcode_registry_dirs() -> list[Path]:
    """从 Windows 卸载注册表读取 ZCode 自定义安装目录（如 D:\\Dev\\Zcode）。"""
    if os.name != "nt":
        return []
    found: list[Path] = []
    seen: set[str] = set()
    try:
        import winreg
    except Exception:
        return []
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
                            if "zcode" not in str(disp or "").lower():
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
                                key_norm = str(cand).lower()
                                if cand.is_dir() and key_norm not in seen:
                                    seen.add(key_norm)
                                    found.append(cand)
                    except OSError:
                        continue
        except OSError:
            continue
    return found


def find_zcode(cfg: dict | None = None, *, probe_version: bool = False) -> dict:
    """探测本机 ZCode CLI（支持桌面端 Electron node-bundle、注册表自定义路径与独立 CLI）。"""
    cfg = cfg or {}
    custom_exe = str(cfg.get("zcode_exe") or "").strip()
    custom_cli = str(cfg.get("zcode_cli") or "").strip()
    result = {
        "available": False,
        "mode": "",
        "exe": "",
        "cli": "",
        "builtin_provider_config": "",
        "version": "",
    }

    def _detect_builtin_cfg(cli_path: str) -> str:
        try:
            p = Path(cli_path).resolve()
            # 典型结构：<ZCode>/resources/glm/zcode.cjs -> <ZCode>/resources/config/provider/zcode-builtin.json
            for cand in (
                p.parent / "provider" / "zcode-builtin.json",
                p.parent.parent / "config" / "provider" / "zcode-builtin.json",
            ):
                if cand.is_file():
                    return str(cand)
        except Exception:
            pass
        return ""

    # 1. 配置显式覆盖
    if custom_exe and custom_cli and Path(custom_exe).is_file() and Path(custom_cli).is_file():
        result.update({
            "available": True,
            "mode": "electron_bundle",
            "exe": custom_exe,
            "cli": custom_cli,
            "builtin_provider_config": _detect_builtin_cfg(custom_cli),
        })
    elif custom_cli and Path(custom_cli).is_file() and custom_cli.lower().endswith((".exe", ".cmd", ".bat")):
        result.update({"available": True, "mode": "cli", "exe": custom_cli, "cli": custom_cli})

    # 2. 常见桌面端 Electron bundle 安装路径 + Windows 卸载注册表自定义目录（ZCode.exe + resources/glm/zcode.cjs）
    if not result["available"]:
        local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        prog_files = [
            *_discover_zcode_registry_dirs(),
            Path(os.environ.get("ProgramFiles") or "C:/Program Files") / "ZCode",
            Path(os.environ.get("ProgramFiles(x86)") or "C:/Program Files (x86)") / "ZCode",
            local_app / "Programs" / "ZCode",
            Path("C:/Program Files/ZCode"),
        ]
        for base in prog_files:
            exe_p = base / "ZCode.exe"
            cli_p = base / "resources" / "glm" / "zcode.cjs"
            if exe_p.is_file() and cli_p.is_file():
                result.update({
                    "available": True,
                    "mode": "electron_bundle",
                    "exe": str(exe_p),
                    "cli": str(cli_p),
                    "builtin_provider_config": _detect_builtin_cfg(str(cli_p)),
                })
                break

    # 3. 独立 PATH 或 ~/.zcode/bin 包装脚本
    if not result["available"]:
        for name in ("zcode", "zcode.cmd", "zcode.exe", "zcodecli", "zcodecli.cmd", "zcodecli.exe"):
            found = shutil.which(name)
            if found:
                result.update({"available": True, "mode": "cli", "exe": found, "cli": found})
                break
    if not result["available"]:
        for cand_cmd in (
            Path.home() / ".zcode" / "bin" / "zcode.cmd",
            Path.home() / ".zcode" / "bin" / "zcodecli.cmd",
        ):
            if cand_cmd.is_file():
                result.update({"available": True, "mode": "cli", "exe": str(cand_cmd), "cli": str(cand_cmd)})
                break

    if result["available"] and probe_version:
        try:
            cmd = [result["exe"], result["cli"], "--version"] if result["mode"] == "electron_bundle" else [result["exe"], "--version"]
            env = dict(os.environ, ELECTRON_RUN_AS_NODE="1") if result["mode"] == "electron_bundle" else dict(os.environ)
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, env=env)
            if proc.returncode == 0:
                lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
                if lines:
                    result["version"] = lines[-1][:40]
        except Exception:
            pass
    return result


def build_zcode_command(
    prompt: str,
    root: Path = ROOT,
    *,
    mode: str = "plan",
    session_id: str = "",
    attach: list[str] | None = None,
    cfg: dict | None = None,
) -> dict:
    """构造安全的 ZCode headless 调用契约（严禁默认 yolo，强制 --mode plan 或 guarded）。"""
    safe_mode = mode if mode in ("plan", "guarded") else "plan"
    zc = find_zcode(cfg)
    if not zc.get("available"):
        return {
            "ok": False,
            "provider": "clipboard",
            "mode": safe_mode,
            "error": "未检测到本机 ZCode CLI（可安装 ZCode 桌面端或在配置中指定 zcode_exe/zcode_cli）",
            "zcode": zc,
        }
    cwd = str(Path(root).resolve())
    if zc["mode"] == "electron_bundle":
        cmd = [zc["exe"], zc["cli"]]
        env_patch = {"ELECTRON_RUN_AS_NODE": "1"}
        builtin_cfg = str(zc.get("builtin_provider_config") or "").strip()
        if builtin_cfg and Path(builtin_cfg).is_file():
            if not os.environ.get("ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"):
                env_patch["ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"] = builtin_cfg
            if not os.environ.get("ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"):
                base_dir = Path(os.environ.get("ZCODE_DATA_BASE_DIR") or Path.home())
                env_patch["ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"] = str(base_dir / ".zcode" / "v2" / "provider_config.json")
    else:
        cmd = [zc["exe"]]
        env_patch = {}
    cmd.extend([
        "-p", prompt,
        "--cwd", cwd,
        "--json",
        "--no-color",
        "--locale", "zh-CN",
        "--mode", safe_mode,
    ])
    if session_id:
        cmd.extend(["--resume", str(session_id).strip()])
    for ap in (attach or []):
        p = Path(ap)
        if p.is_file():
            cmd.extend(["--attach", str(p.resolve())])
    return {
        "ok": True,
        "provider": "zcode",
        "mode": safe_mode,
        "cwd": cwd,
        "cmd": cmd,
        "env_patch": env_patch,
        "zcode": zc,
    }


def _pid_alive(pid: int) -> bool:
    """检查本地进程 PID 是否仍存活（Windows/POSIX 兼容）。"""
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            h = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not h:
                return False
            try:
                code = ctypes.c_ulong()
                ok = ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
                return bool(ok and code.value == STILL_ACTIVE)
            finally:
                ctypes.windll.kernel32.CloseHandle(h)
        except Exception:
            return True
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def read_pipeline_lease(batches_root: Path = DEFAULT_BATCHES_ROOT) -> dict | None:
    """读取当前任务租约文件，并自动标记是否过期/进程已退出。"""
    lock_path = Path(batches_root) / ".pipeline.lock"
    data = read_json(lock_path)
    if not isinstance(data, dict):
        return None
    pid = int(data.get("pid") or 0)
    ts = float(data.get("ts") or 0.0)
    ttl = float(data.get("ttl_seconds") or 1800.0)
    expired = (time.time() - ts) > ttl if ts > 0 else True
    alive = _pid_alive(pid) if pid else False
    data["stale"] = bool(expired or not alive)
    return data


def acquire_pipeline_lease(
    kind: str,
    batch_id: str = "",
    *,
    owner: str = "workbench",
    batches_root: Path = DEFAULT_BATCHES_ROOT,
    ttl_seconds: int = 1800,
) -> dict:
    """获取跨进程共享任务租约（防 GUI/CLI/AI 同时跑同一批次触发重复扣费与结果覆盖）。"""
    batches_root = Path(batches_root)
    batches_root.mkdir(parents=True, exist_ok=True)
    lock_path = batches_root / ".pipeline.lock"
    token = f"{os.getpid()}_{threading.get_ident()}_{int(time.time() * 1000)}"
    payload = {
        "token": token,
        "pid": os.getpid(),
        "owner": owner,
        "kind": kind,
        "batch_id": batch_id,
        "acquired_at": now_str(),
        "ts": time.time(),
        "ttl_seconds": int(ttl_seconds),
    }
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    for _ in range(3):
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, raw)
            finally:
                os.close(fd)
            return {"ok": True, "lease": payload}
        except FileExistsError:
            cur = read_pipeline_lease(batches_root)
            if cur is None or cur.get("stale"):
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            return {
                "ok": False,
                "error": f"已有任务运行中（{cur.get('owner')}/{cur.get('kind')}，批次 {cur.get('batch_id') or '-'}，PID {cur.get('pid')}），请等待完成后再试",
                "lease": cur,
            }
        except OSError as exc:
            return {"ok": False, "error": f"无法创建任务租约锁：{exc}"}
    return {"ok": False, "error": "已有任务运行中，获取任务租约失败"}


def release_pipeline_lease(token: str | None = None, batches_root: Path = DEFAULT_BATCHES_ROOT) -> bool:
    """释放本进程持有的任务租约（若传入 token 则严格校验匹配后再删）。"""
    lock_path = Path(batches_root) / ".pipeline.lock"
    if not lock_path.is_file():
        return True
    cur = read_json(lock_path)
    if token and isinstance(cur, dict) and cur.get("token") and cur.get("token") != token:
        return False
    try:
        lock_path.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def build_agent_prompt(report: dict, root: Path = ROOT, extra_note: str = "") -> str:
    """生成给本地 Agent (ZCode / opencode) 的结构化脱敏诊断提示词。"""
    root_s = str(root)
    if root_s not in sys.path:
        sys.path.insert(0, root_s)
    from engine.run_log import mask_secret
    problems = [x for x in report.get("items", []) if x.get("severity") != "ok"]
    lines = [
        "请帮我诊断并修复「自动改卷」项目的本地运行环境问题。",
        "",
        f"- 项目路径：`{root}`",
        f"- 操作系统：{sys.platform}",
        f"- 当前 Python：`{sys.executable}`",
        f"- 检查时间：{report.get('checked_at', now_str())}",
        "",
        "### 检测到的问题",
    ]
    if not problems:
        lines.append("- 环境自检全部通过，用户希望咨询或排查其他使用问题。")
    else:
        for p in problems:
            tag = "错误" if p["severity"] == "error" else "提醒"
            lines.append(f"- [{tag}] {p['name']}：{mask_secret(str(p['detail']))}")
    if extra_note.strip():
        lines.extend(["", "### 用户补充说明", mask_secret(extra_note.strip())])
    lines.extend([
        "",
        "### 期望操作",
        "1. 优先说明问题原因（用通俗中文），再给出最小化修复步骤（只读诊断模式不要直接修改无关文件）。",
        "2. 若需安装 Python 依赖，优先测试并使用国内镜像源（清华/阿里云）。",
        "3. 修复完成后可运行 `python -m apps.workbench check --json` 验证全部变绿。",
    ])
    return mask_secret("\n".join(lines))


def copy_to_clipboard(text: str) -> bool:
    """Windows 下写入系统剪贴板（UTF-16LE via PowerShell Set-Clipboard，避免中文乱码）。"""
    try:
        if os.name == "nt":
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", "$input | Set-Clipboard"],
                input=text,
                text=True,
                encoding="utf-8",
                capture_output=True,
                timeout=5,
            )
            return proc.returncode == 0
    except Exception:
        pass
    return False


def launch_opencode(root: Path, prompt: str, batches_root: Path = DEFAULT_BATCHES_ROOT) -> dict:
    """复制提示词到剪贴板，并在项目目录打开 opencode 终端（不劫持键盘，安全可靠）。"""
    copied = copy_to_clipboard(prompt)
    cfg = load_config(batches_root)
    oc = find_opencode(cfg)
    launched = False
    launch_msg = ""
    if oc and os.name == "nt":
        try:
            # 用新终端窗口在项目根目录打开 opencode
            subprocess.Popen(
                ["cmd.exe", "/c", "start", "OpenCode AI 助手", "/D", str(root), oc],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            launched = True
            launch_msg = f"已打开 {oc}，诊断提示词已复制到剪贴板，直接 Ctrl+V 粘贴发送即可。"
        except Exception as exc:
            launch_msg = f"自动拉起 opencode 失败（{exc}），但诊断提示词已复制到剪贴板，请手动打开 opencode 后粘贴。"
    elif not oc:
        launch_msg = "未自动检测到 opencode 路径（可在设置中指定），但诊断提示词已复制到剪贴板，打开你的 AI 助手后直接 Ctrl+V 粘贴即可。"
    return {
        "ok": True,
        "copied": copied,
        "launched": launched,
        "opencode_path": oc or "",
        "message": launch_msg,
        "prompt": prompt,
    }
