# -*- coding: utf-8 -*-
"""自动改卷工作台 · 一键获取更新核心引擎（Git 快进同步 + ZIP 安全增量覆盖双通道）。

设计原则：
1. 自动识别工作目录属于 Git 仓库还是 ZIP 绿色解压包，两套环境都支持检查更新与一键升级；
2. 严格保护用户个人数据与配置（`.env` / `data/` / `batches/` / `models/` / `train/` / `logs/` 等），绝不覆盖或清空；
3. Git 模式下若存在本地未提交改动，默认拦截并列出明细，绝不静默覆盖（仅在用户明确允许时自动 `git stash`）；
4. 若升级涉及正在运行的 `自动改卷工作台.exe`，利用 Windows 同卷改名机制先迁出 `.exe.old` 再落新文件（失败则落 `.exe.new` 由重启接力脚本原子替换）；
5. 自动检测 `requirements.txt` 与 `weights/` 变更，提示用户是否顺手安装增量依赖或同步权重。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

DEFAULT_REPO_SLUG = "KJNSAIUDHWI/my_first_project"
DEFAULT_BRANCH = "main"
EXE_NAME = "自动改卷工作台.exe"
VERSION_META_FILE = ".app_version.json"

# ZIP 增量更新时严格保护的顶层文件/目录（绝不覆盖、绝不删除）
PROTECTED_TOP_NAMES = frozenset({
    ".env",
    "data",
    "batches",
    "models",
    "train",
    "logs",
    ".workbench_state",
    ".venv",
    "venv",
    "python_embed",
    ".git",
    ".remotion",
    "tools",
    "__pycache__",
    VERSION_META_FILE,
})

PROTECTED_DISPLAY = [".env", "data/", "batches/", "models/", "train/"]
_TRANSIENT_IGNORED_FILES = frozenset({
    VERSION_META_FILE,
    EXE_NAME + ".old",
    EXE_NAME + ".new",
})


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _subproc_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _run_git(root: Path, args: list[str], timeout: float = 25.0) -> tuple[int, str, str]:
    git_exe = shutil.which("git")
    if not git_exe:
        return 127, "", "本机未安装 git"
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        proc = subprocess.run(
            [git_exe, "-c", "core.quotepath=false", "-C", str(root), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            creationflags=_subproc_flags(),
        )
        # 注意：只去尾部换行，严禁 lstrip()，否则会破坏 `git status --porcelain` 首行前导空格列
        return proc.returncode, (proc.stdout or "").rstrip("\r\n"), (proc.stderr or "").strip()
    except subprocess.TimeoutExpired:
        return 124, "", f"git {' '.join(args[:2])} 执行超时（>{int(timeout)}s），请检查网络连接"
    except Exception as exc:
        return 1, "", str(exc)


def _translate_net_error(raw: str) -> str:
    low = (raw or "").lower()
    if any(k in low for k in ("could not resolve", "getaddrinfo", "name or service not known")):
        return "无法解析 GitHub 域名，请检查网络连接或 DNS"
    if any(k in low for k in ("timed out", "timeout", "10060")):
        return "连接 GitHub 超时，国内直连偶发波动可稍后重试或检查网络代理"
    if any(k in low for k in ("connection refused", "connection reset", "eof", "ssl", "proxy", "443")):
        return f"连接 GitHub 失败（可能是网络代理或防火墙拦截）：{raw[:180]}"
    if "403" in low and "rate limit" in low:
        return "GitHub API 访问频次暂时受限，请几分钟后再试"
    return raw[:260] or "网络请求失败"


def _cleanup_stale_exe_backups(root: Path) -> None:
    for suffix in (".old",):
        p = root / (EXE_NAME + suffix)
        if p.is_file():
            try:
                p.unlink()
            except OSError:
                pass


def _parse_github_slug(remote_url: str) -> str:
    raw = str(remote_url or "").strip()
    if not raw:
        return ""
    m = re.search(r"github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$", raw, re.IGNORECASE)
    return m.group(1) if m else ""


def detect_repo_slug(root: Path, fallback: str = DEFAULT_REPO_SLUG) -> str:
    if (root / ".git").exists() and shutil.which("git"):
        rc, out, _ = _run_git(root, ["remote", "get-url", "origin"], timeout=5.0)
        if rc == 0 and out:
            slug = _parse_github_slug(out)
            if slug:
                return slug
    env_slug = str(os.environ.get("AUTOGRADE_UPDATE_REPO") or "").strip()
    return env_slug or fallback


def detect_update_mode(root: Path) -> str:
    if (root / ".git").exists() and shutil.which("git"):
        return "git"
    return "zip"


def _is_file_locked_for_write(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        with path.open("r+b"):
            return False
    except PermissionError:
        return True
    except OSError:
        return True


def _prepare_locked_exe_for_update(root: Path) -> dict[str, Any]:
    """若工作台 exe 正在运行导致文件锁占用，在 Windows 上先同卷改名为 .old 以便新文件落盘。"""
    exe_path = root / EXE_NAME
    if not exe_path.is_file():
        return {"locked": False, "renamed": False, "old_path": ""}
    if not _is_file_locked_for_write(exe_path):
        return {"locked": False, "renamed": False, "old_path": ""}

    old_path = root / (EXE_NAME + ".old")
    if old_path.is_file():
        try:
            old_path.unlink()
        except OSError:
            old_path = root / f"{EXE_NAME}.{int(time.time())}.old"
    try:
        exe_path.rename(old_path)
        return {"locked": True, "renamed": True, "old_path": str(old_path)}
    except OSError as exc:
        return {"locked": True, "renamed": False, "old_path": "", "error": str(exc)}


def _restore_renamed_exe(root: Path, prep: dict[str, Any]) -> None:
    if not prep.get("renamed") or not prep.get("old_path"):
        return
    old_p = Path(prep["old_path"])
    exe_p = root / EXE_NAME
    if old_p.is_file() and not exe_p.exists():
        try:
            old_p.rename(exe_p)
        except OSError:
            pass


def _read_version_meta(root: Path) -> dict[str, Any]:
    p = root / VERSION_META_FILE
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_version_meta(root: Path, payload: dict[str, Any]) -> None:
    p = root / VERSION_META_FILE
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _default_json_get(url: str, timeout: float = 15.0) -> Any:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "AutoGradeWorkbench-Updater/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _default_binary_download(url: str, timeout: float = 60.0) -> bytes:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "AutoGradeWorkbench-Updater/1.0"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _parse_git_dirty_files(porcelain: str) -> list[str]:
    files: list[str] = []
    for raw_line in (porcelain or "").splitlines():
        if not raw_line.strip():
            continue
        item = raw_line[3:].strip() if len(raw_line) >= 4 else raw_line.strip()
        if " -> " in item:
            item = item.split(" -> ", 1)[1].strip()
        item = item.strip('"')
        if not item or item in _TRANSIENT_IGNORED_FILES:
            continue
        files.append(item)
    return files


def _summarize_changed_files(changed_files: list[str]) -> dict[str, Any]:
    norm = [f.replace("\\", "/") for f in changed_files if f]
    return {
        "files_count": len(norm),
        "exe_changed": any(f == EXE_NAME or f.endswith("/" + EXE_NAME) for f in norm),
        "requirements_changed": any(f == "requirements.txt" for f in norm),
        "weights_changed": any(f.startswith("weights/") or f == "scripts/download_weights.py" for f in norm),
        "sample_files": norm[:15],
    }


def _file_sha256(path: Path) -> str:
    if not path.is_file():
        return ""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def check_for_updates(
    root: Path,
    *,
    fetch: bool = True,
    branch: str = DEFAULT_BRANCH,
    repo_slug: str = "",
    api_transport=None,
) -> dict[str, Any]:
    """检查当前安装目录与 GitHub 远端最新版本的差异（支持 Git 模式与 ZIP 安装模式）。"""
    root = Path(root).resolve()
    _cleanup_stale_exe_backups(root)
    mode = detect_update_mode(root)
    slug = (repo_slug or detect_repo_slug(root)).strip() or DEFAULT_REPO_SLUG
    exe_locked = _is_file_locked_for_write(root / EXE_NAME)
    checked_at = _now_str()

    if mode == "git":
        rc_b, cur_branch, _ = _run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=5.0)
        rc_h, head_line, err_h = _run_git(root, ["log", "-1", "--pretty=format:%H\x1f%h\x1f%ci\x1f%s"], timeout=5.0)
        if rc_h != 0:
            return {
                "ok": False,
                "mode": "git",
                "repo": slug,
                "branch": branch,
                "error": f"读取本地 Git 版本失败：{err_h or '仓库状态异常'}",
                "checked_at": checked_at,
            }
        parts = head_line.split("\x1f")
        local_sha = parts[0] if len(parts) > 0 else ""
        local_short = parts[1] if len(parts) > 1 else local_sha[:7]
        local_date = parts[2][:19] if len(parts) > 2 else ""
        local_subject = parts[3] if len(parts) > 3 else ""

        rc_s, porcelain, _ = _run_git(root, ["status", "--porcelain"], timeout=8.0)
        dirty_files = _parse_git_dirty_files(porcelain if rc_s == 0 else "")

        if fetch:
            rc_f, _, err_f = _run_git(root, ["fetch", "origin", branch], timeout=25.0)
            if rc_f != 0:
                return {
                    "ok": False,
                    "mode": "git",
                    "repo": slug,
                    "branch": branch,
                    "current_branch": cur_branch if rc_b == 0 else "",
                    "local_sha": local_sha,
                    "local_short": local_short,
                    "local_date": local_date,
                    "local_subject": local_subject,
                    "dirty": bool(dirty_files),
                    "dirty_files": dirty_files,
                    "exe_locked": exe_locked,
                    "protected_paths": PROTECTED_DISPLAY,
                    "error": f"拉取远端版本信息失败：{_translate_net_error(err_f)}",
                    "checked_at": checked_at,
                }

        remote_ref = f"origin/{branch}"
        rc_r, rem_line, err_r = _run_git(root, ["log", "-1", remote_ref, "--pretty=format:%H\x1f%h\x1f%ci\x1f%s"], timeout=5.0)
        if rc_r != 0:
            return {
                "ok": False,
                "mode": "git",
                "repo": slug,
                "branch": branch,
                "local_sha": local_sha,
                "local_short": local_short,
                "error": f"找不到远端分支 {remote_ref}：{err_r}",
                "checked_at": checked_at,
            }
        rparts = rem_line.split("\x1f")
        remote_sha = rparts[0] if len(rparts) > 0 else ""
        remote_short = rparts[1] if len(rparts) > 1 else remote_sha[:7]
        remote_date = rparts[2][:19] if len(rparts) > 2 else ""
        remote_subject = rparts[3] if len(rparts) > 3 else ""

        ahead_count = 0
        behind_count = 0
        rc_c, cnt_out, _ = _run_git(root, ["rev-list", "--left-right", "--count", f"HEAD...{remote_ref}"], timeout=6.0)
        if rc_c == 0 and cnt_out:
            toks = cnt_out.split()
            if len(toks) == 2:
                ahead_count = int(toks[0])
                behind_count = int(toks[1])

        commits: list[dict[str, str]] = []
        changed_files: list[str] = []
        if behind_count > 0:
            rc_l, log_out, _ = _run_git(
                root,
                ["log", f"HEAD..{remote_ref}", "--pretty=format:%H\x1f%h\x1f%ci\x1f%s", "-n", "15"],
                timeout=8.0,
            )
            if rc_l == 0 and log_out:
                for line in log_out.splitlines():
                    cparts = line.split("\x1f")
                    if len(cparts) >= 4:
                        commits.append({
                            "sha": cparts[0],
                            "short": cparts[1],
                            "date": cparts[2][:19],
                            "subject": cparts[3],
                        })
            rc_d, diff_out, _ = _run_git(root, ["diff", "--name-only", f"HEAD..{remote_ref}"], timeout=8.0)
            if rc_d == 0 and diff_out:
                changed_files = [x.strip() for x in diff_out.splitlines() if x.strip()]

        has_update = behind_count > 0
        can_ff = has_update and ahead_count == 0
        if not has_update:
            msg = f"当前已是最新版本（{local_short}）" if ahead_count == 0 else f"当前本地领先远端 {ahead_count} 个提交（{local_short}）"
        elif ahead_count > 0:
            msg = f"发现 {behind_count} 个新提交，但本地也有 {ahead_count} 个未推送提交，需手动合并"
        elif dirty_files:
            msg = f"发现 {behind_count} 个新提交（本地有 {len(dirty_files)} 处未提交修改，可选择自动暂存后更新）"
        else:
            msg = f"发现 {behind_count} 个新提交（{local_short} → {remote_short}），可一键更新"

        return {
            "ok": True,
            "mode": "git",
            "repo": slug,
            "branch": branch,
            "current_branch": cur_branch if rc_b == 0 else "",
            "local_sha": local_sha,
            "local_short": local_short,
            "local_date": local_date,
            "local_subject": local_subject,
            "remote_sha": remote_sha,
            "remote_short": remote_short,
            "remote_date": remote_date,
            "remote_subject": remote_subject,
            "has_update": has_update,
            "behind_count": behind_count,
            "ahead_count": ahead_count,
            "can_fast_forward": can_ff,
            "dirty": bool(dirty_files),
            "dirty_files": dirty_files,
            "commits": commits,
            "changes_summary": _summarize_changed_files(changed_files),
            "exe_locked": exe_locked,
            "protected_paths": PROTECTED_DISPLAY,
            "checked_at": checked_at,
            "message": msg,
        }

    # ==================== ZIP 绿色安装版检查通道 ====================
    meta = _read_version_meta(root)
    local_sha = str(meta.get("sha") or "").strip()
    local_short = local_sha[:7] if local_sha else "未知"
    local_date = str(meta.get("updated_at") or meta.get("commit_date") or "").strip()
    local_subject = str(meta.get("commit_subject") or "").strip()

    api_url = f"https://api.github.com/repos/{slug}/commits?sha={branch}&per_page=10"
    fetcher = api_transport or _default_json_get
    try:
        raw_commits = fetcher(api_url)
    except urllib.error.HTTPError as exc:
        return {
            "ok": False,
            "mode": "zip",
            "repo": slug,
            "branch": branch,
            "local_sha": local_sha,
            "local_short": local_short,
            "error": f"访问 GitHub 获取更新失败（HTTP {exc.code}）：{_translate_net_error(str(exc))}",
            "checked_at": checked_at,
        }
    except Exception as exc:
        return {
            "ok": False,
            "mode": "zip",
            "repo": slug,
            "branch": branch,
            "local_sha": local_sha,
            "local_short": local_short,
            "error": f"访问 GitHub 获取更新失败：{_translate_net_error(str(exc))}",
            "checked_at": checked_at,
        }

    if not isinstance(raw_commits, list) or not raw_commits:
        return {
            "ok": False,
            "mode": "zip",
            "repo": slug,
            "branch": branch,
            "error": "远端未返回有效的提交列表",
            "checked_at": checked_at,
        }

    parsed_commits: list[dict[str, str]] = []
    for item in raw_commits:
        if not isinstance(item, dict):
            continue
        sha = str(item.get("sha") or "").strip()
        cinfo = item.get("commit") or {}
        subj = str(cinfo.get("message") or "").splitlines()[0].strip() if cinfo.get("message") else ""
        cdate = str(((cinfo.get("committer") or {}).get("date") or (cinfo.get("author") or {}).get("date") or ""))[:19].replace("T", " ")
        if sha:
            parsed_commits.append({"sha": sha, "short": sha[:7], "date": cdate, "subject": subj})

    top = parsed_commits[0]
    remote_sha = top["sha"]
    remote_short = top["short"]
    remote_date = top["date"]
    remote_subject = top["subject"]

    if local_sha and local_sha == remote_sha:
        has_update = False
        behind_count = 0
        pending_commits: list[dict[str, str]] = []
        msg = f"当前已是最新版本（{remote_short}）"
    else:
        has_update = True
        pending_commits = []
        for c in parsed_commits:
            if local_sha and c["sha"] == local_sha:
                break
            pending_commits.append(c)
        behind_count = len(pending_commits)
        if local_sha:
            msg = f"发现 {behind_count} 个新提交（{local_short} → {remote_short}），可一键安全增量更新"
        else:
            msg = f"检测到远端最新版本 {remote_short}（当前为绿色压缩包安装，更新时会自动保护 .env / data / batches / models）"

    return {
        "ok": True,
        "mode": "zip",
        "repo": slug,
        "branch": branch,
        "current_branch": branch,
        "local_sha": local_sha,
        "local_short": local_short,
        "local_date": local_date,
        "local_subject": local_subject,
        "remote_sha": remote_sha,
        "remote_short": remote_short,
        "remote_date": remote_date,
        "remote_subject": remote_subject,
        "has_update": has_update,
        "behind_count": behind_count,
        "ahead_count": 0,
        "can_fast_forward": has_update,
        "dirty": False,
        "dirty_files": [],
        "commits": pending_commits,
        "changes_summary": {
            "files_count": 0,
            "exe_changed": False,
            "requirements_changed": False,
            "weights_changed": False,
            "sample_files": [],
        },
        "exe_locked": exe_locked,
        "protected_paths": PROTECTED_DISPLAY,
        "checked_at": checked_at,
        "message": msg,
    }


def apply_update(
    root: Path,
    *,
    allow_dirty_stash: bool = False,
    branch: str = DEFAULT_BRANCH,
    repo_slug: str = "",
    api_transport=None,
    download_transport=None,
) -> dict[str, Any]:
    """执行一键更新（Git 快进拉取或 ZIP 增量覆盖，全程保护个人数据并妥善处理 exe 文件锁）。"""
    root = Path(root).resolve()
    chk = check_for_updates(root, fetch=True, branch=branch, repo_slug=repo_slug, api_transport=api_transport)
    if not chk.get("ok"):
        return chk

    if not chk.get("has_update"):
        return {
            **chk,
            "ok": True,
            "updated": False,
            "need_restart": False,
            "message": chk.get("message") or "当前已是最新版本，无需更新",
        }

    mode = chk["mode"]
    slug = chk["repo"]

    # ==================== Git 模式：快进更新 ====================
    if mode == "git":
        if int(chk.get("ahead_count") or 0) > 0:
            return {
                **chk,
                "ok": False,
                "updated": False,
                "error": f"本地存在 {chk['ahead_count']} 个尚未推送的提交，无法快进更新（git pull --ff-only）。为避免代码冲突已停止，请手动处理。",
            }

        cur_branch = str(chk.get("current_branch") or "").strip()
        if cur_branch and cur_branch != branch:
            return {
                **chk,
                "ok": False,
                "updated": False,
                "error": f"当前所在分支为 `{cur_branch}` 而非 `{branch}`，为安全起见未自动覆盖，请切回 `{branch}` 后再更新。",
            }

        stashed = False
        if chk.get("dirty"):
            if not allow_dirty_stash:
                sample = "、".join((chk.get("dirty_files") or [])[:5])
                return {
                    **chk,
                    "ok": False,
                    "updated": False,
                    "dirty_blocked": True,
                    "error": f"检测到本地有 {len(chk.get('dirty_files') or [])} 处未提交修改（{sample}），为防覆盖丢失已暂停更新。可勾选「自动暂存本地改动后更新」或先手动提交。",
                }
            stash_msg = f"autograde-auto-update-{datetime.now().strftime('%Y%m%d_%H%M%S')}"
            rc_st, _, err_st = _run_git(root, ["stash", "push", "-u", "-m", stash_msg], timeout=20.0)
            if rc_st != 0:
                return {
                    **chk,
                    "ok": False,
                    "updated": False,
                    "error": f"自动暂存本地修改失败：{err_st}",
                }
            stashed = True

        changes = chk.get("changes_summary") or {}
        exe_prep: dict[str, Any] = {"locked": False, "renamed": False, "old_path": ""}
        if changes.get("exe_changed"):
            exe_prep = _prepare_locked_exe_for_update(root)
            if exe_prep.get("locked") and not exe_prep.get("renamed"):
                return {
                    **chk,
                    "ok": False,
                    "updated": False,
                    "exe_locked": True,
                    "error": f"本次更新包含 `{EXE_NAME}`，但该程序正被系统锁定且无法重命名，请先关闭桌面窗口后通过命令行执行 `python -m apps.workbench update apply`。",
                }

        rc_p, pull_out, pull_err = _run_git(root, ["pull", "--ff-only", "origin", branch], timeout=45.0)
        if rc_p != 0:
            _restore_renamed_exe(root, exe_prep)
            return {
                **chk,
                "ok": False,
                "updated": False,
                "stashed": stashed,
                "error": f"执行 git pull --ff-only 失败：{pull_err or pull_out}",
            }

        rc_nh, new_head, _ = _run_git(root, ["rev-parse", "HEAD"], timeout=5.0)
        new_sha = new_head if rc_nh == 0 else chk.get("remote_sha", "")
        new_short = new_sha[:7]
        _write_version_meta(root, {
            "sha": new_sha,
            "short": new_short,
            "branch": branch,
            "repo": slug,
            "mode": "git",
            "commit_subject": chk.get("remote_subject") or "",
            "updated_at": _now_str(),
        })
        tips = [f"已更新到最新版本 {new_short}（共合并 {chk.get('behind_count', 0)} 个提交）"]
        if stashed:
            tips.append("原本地未提交修改已安全暂存到 git stash")
        if changes.get("requirements_changed"):
            tips.append("检测到 requirements.txt 有变化，建议顺手点击「安装新增依赖」")
        if changes.get("weights_changed"):
            tips.append("检测到模型权重清单有更新，重启后可前往环境自检确认")
        return {
            **chk,
            "ok": True,
            "updated": True,
            "old_sha": chk.get("local_sha", ""),
            "new_sha": new_sha,
            "new_short": new_short,
            "stashed": stashed,
            "exe_updated": bool(changes.get("exe_changed")),
            "pending_exe_replace": False,
            "requirements_changed": bool(changes.get("requirements_changed")),
            "weights_changed": bool(changes.get("weights_changed")),
            "need_restart": True,
            "message": "；".join(tips),
        }

    # ==================== ZIP 绿色安装版：安全增量覆盖 ====================
    zip_url = f"https://codeload.github.com/{slug}/zip/refs/heads/{branch}"
    downloader = download_transport or _default_binary_download
    try:
        zip_bytes = downloader(zip_url)
    except Exception as exc:
        return {
            **chk,
            "ok": False,
            "updated": False,
            "error": f"下载 GitHub 代码归档包失败：{_translate_net_error(str(exc))}",
        }

    if not zip_bytes or len(zip_bytes) < 128:
        return {
            **chk,
            "ok": False,
            "updated": False,
            "error": "下载到的归档包为空或已损坏",
        }

    old_req_hash = _file_sha256(root / "requirements.txt")
    old_weights_hash = _file_sha256(root / "scripts" / "download_weights.py")
    updated_count = 0
    skipped_protected = 0
    exe_updated = False
    pending_exe_replace = False
    weights_changed = False

    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            infos = zf.infolist()
            if not infos:
                raise ValueError("归档包内没有任何文件")
            # 识别 GitHub 归档包统一顶层目录前缀（如 my_first_project-main/）
            top_prefixes = {
                info.filename.split("/", 1)[0]
                for info in infos
                if "/" in info.filename and info.filename.split("/", 1)[0]
            }
            strip_prefix = (next(iter(top_prefixes)) + "/") if len(top_prefixes) == 1 else ""

            for info in infos:
                if info.is_dir():
                    continue
                raw_name = info.filename.replace("\\", "/")
                if strip_prefix and raw_name.startswith(strip_prefix):
                    rel_str = raw_name[len(strip_prefix):]
                else:
                    rel_str = raw_name
                rel_str = rel_str.lstrip("/")
                if not rel_str:
                    continue
                rel_parts = Path(rel_str).parts
                if not rel_parts or ".." in rel_parts:
                    continue
                top_name = rel_parts[0]
                if top_name in PROTECTED_TOP_NAMES:
                    skipped_protected += 1
                    continue

                target = (root / rel_str).resolve()
                try:
                    target.relative_to(root)
                except ValueError:
                    continue

                data = zf.read(info.filename)
                if rel_str == EXE_NAME:
                    if target.is_file() and _file_sha256(target) == hashlib.sha256(data).hexdigest():
                        continue
                    prep = _prepare_locked_exe_for_update(root)
                    if prep.get("locked") and not prep.get("renamed"):
                        (root / (EXE_NAME + ".new")).write_bytes(data)
                        pending_exe_replace = True
                        exe_updated = True
                        updated_count += 1
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
                    exe_updated = True
                    updated_count += 1
                    continue

                if target.is_file():
                    try:
                        if target.stat().st_size == len(data) and target.read_bytes() == data:
                            continue
                    except OSError:
                        pass

                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                updated_count += 1
                if top_name == "weights":
                    weights_changed = True
    except Exception as exc:
        return {
            **chk,
            "ok": False,
            "updated": False,
            "error": f"解压覆盖更新包失败：{exc}",
        }

    new_req_hash = _file_sha256(root / "requirements.txt")
    new_weights_hash = _file_sha256(root / "scripts" / "download_weights.py")
    requirements_changed = bool(new_req_hash and new_req_hash != old_req_hash)
    weights_changed = weights_changed or bool(new_weights_hash and new_weights_hash != old_weights_hash)

    new_sha = chk.get("remote_sha") or ""
    new_short = chk.get("remote_short") or new_sha[:7]
    _write_version_meta(root, {
        "sha": new_sha,
        "short": new_short,
        "branch": branch,
        "repo": slug,
        "mode": "zip",
        "commit_subject": chk.get("remote_subject") or "",
        "updated_at": _now_str(),
    })

    tips = [f"已安全增量更新 {updated_count} 个代码文件至 {new_short}（已保护 .env / data / batches / models）"]
    if pending_exe_replace:
        tips.append(f"新版 `{EXE_NAME}` 已暂存，点击重启或下次关闭桌面窗后自动替换")
    if requirements_changed:
        tips.append("检测到 requirements.txt 有变化，建议顺手点击「安装新增依赖」")
    if weights_changed:
        tips.append("检测到模型权重清单有更新，重启后可前往环境自检确认")

    return {
        **chk,
        "ok": True,
        "updated": True,
        "old_sha": chk.get("local_sha", ""),
        "new_sha": new_sha,
        "new_short": new_short,
        "updated_files_count": updated_count,
        "skipped_protected_count": skipped_protected,
        "exe_updated": exe_updated,
        "pending_exe_replace": pending_exe_replace,
        "requirements_changed": requirements_changed,
        "weights_changed": weights_changed,
        "need_restart": True,
        "message": "；".join(tips),
    }


def spawn_restart_helper(root: Path, port: int = 8888, *, relaunch_desktop: bool = False) -> dict[str, Any]:
    """拉起脱离父进程的短命重启接力脚本：等待当前服务退出、完成可选 exe 替换后重新启动工作台。"""
    root = Path(root).resolve()
    py_exe = sys.executable
    serve_script = root / "apps" / "workbench" / "server.py"
    exe_path = root / EXE_NAME
    new_exe = root / (EXE_NAME + ".new")
    old_exe = root / (EXE_NAME + ".old")

    helper_code = f"""
import os, subprocess, sys, time
from pathlib import Path

root = Path({str(root)!r})
port = {int(port)}
exe_p = Path({str(exe_path)!r})
new_p = Path({str(new_exe)!r})
old_p = Path({str(old_exe)!r})
py_exe = {str(py_exe)!r}
serve_py = Path({str(serve_script)!r})
relaunch_desktop = {bool(relaunch_desktop)!r}

time.sleep(1.2)
for _ in range(12):
    if old_p.is_file():
        try:
            old_p.unlink()
        except OSError:
            pass
    if new_p.is_file():
        try:
            if exe_p.is_file():
                try:
                    exe_p.unlink()
                except OSError:
                    exe_p.rename(old_p)
            new_p.rename(exe_p)
            break
        except OSError:
            time.sleep(0.5)
    else:
        break

flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
subprocess.Popen(
    [py_exe, "-B", str(serve_py), "--port", str(port)],
    cwd=str(root),
    creationflags=flags,
    close_fds=True,
)
if relaunch_desktop and exe_p.is_file() and os.name == "nt":
    time.sleep(0.8)
    try:
        os.startfile(str(exe_p))
    except OSError:
        pass
"""
    tmp_script = Path(tempfile.gettempdir()) / f"autograde_restart_{os.getpid()}_{int(time.time())}.py"
    tmp_script.write_text(helper_code, encoding="utf-8")
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    subprocess.Popen(
        [py_exe, "-B", str(tmp_script)],
        cwd=str(root),
        creationflags=flags,
        close_fds=True,
        start_new_session=(os.name != "nt"),
    )
    return {"ok": True, "restarting": True, "port": int(port), "message": "正在重启工作台，几秒后将自动重新连接..."}
