# -*- coding: utf-8 -*-
"""自动改卷工作台 · 一键获取更新核心引擎（Git 快进同步 + ZIP 安全增量覆盖双通道）。

设计原则：
1. 自动识别工作目录属于 Git 仓库还是 ZIP 绿色解压包，两套环境都支持检查更新与一键升级；
2. 严格保护用户个人数据与配置（`.env` / `data/` / `batches/` / `models/` / `train/` / `logs/` 等），绝不覆盖或清空；
3. Git 模式下若存在本地未提交改动，默认拦截并列出明细，绝不静默覆盖（仅在用户明确允许时自动 `git stash`）；
4. 若升级涉及正在运行的 `自动改卷工作台.exe`，利用 Windows 同卷改名机制先迁出 `.exe.old` 再落新文件（失败则落 `.exe.new` 由重启接力脚本原子替换）；
5. 自动检测 `requirements.txt` 与 `scripts/weights_manifest.json` 变更，提示用户是否顺手安装增量依赖或同步权重。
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
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

DEFAULT_REPO_SLUG = "KJNSAIUDHWI/my_first_project"
DEFAULT_BRANCH = "main"
EXE_NAME = "自动改卷工作台.exe"
VERSION_META_FILE = "config.json"
LEGACY_VERSION_META_FILE = ".app_version.json"
ARCHIVE_META_REL = Path("apps") / "workbench" / "_archive_meta.txt"
_HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_TEXT_HASH_EXTS = frozenset({
    ".py", ".js", ".cjs", ".mjs", ".css", ".html", ".htm", ".json", ".txt",
    ".md", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".cs", ".bat", ".ps1",
    ".sh", ".svg", ".csv",
})

# ZIP 增量更新时严格保护的顶层文件/目录（绝不覆盖、绝不删除）
PROTECTED_TOP_NAMES = frozenset({
    "config.json",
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
    LEGACY_VERSION_META_FILE,
})

PROTECTED_DISPLAY = ["config.json", "data/", "batches/", "models/", "train/"]
_TRANSIENT_IGNORED_FILES = frozenset({
    VERSION_META_FILE,
    LEGACY_VERSION_META_FILE,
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


def _resolve_git_dir(root: Path) -> Path | None:
    dot_git = root / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        try:
            txt = dot_git.read_text(encoding="utf-8", errors="replace").strip()
            if txt.lower().startswith("gitdir:"):
                raw_dir = txt.split(":", 1)[1].strip()
                p = Path(raw_dir)
                return p if p.is_absolute() else (root / p).resolve()
        except OSError:
            return None
    return None


def _read_git_origin_url_fast(root: Path) -> str:
    git_dir = _resolve_git_dir(root)
    if git_dir is None:
        return ""
    cfg_path = git_dir / "config"
    if not cfg_path.is_file():
        common_file = git_dir / "commondir"
        if common_file.is_file():
            try:
                common_dir = (git_dir / common_file.read_text(encoding="utf-8").strip()).resolve()
                cfg_path = common_dir / "config"
            except OSError:
                return ""
    if not cfg_path.is_file():
        return ""
    try:
        in_origin = False
        for raw_line in cfg_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or line.startswith(";"):
                continue
            if line.startswith("[") and line.endswith("]"):
                in_origin = line.lower() == '[remote "origin"]'
                continue
            if in_origin and "=" in line:
                k, v = line.split("=", 1)
                if k.strip().lower() == "url":
                    return v.strip()
    except OSError:
        return ""
    return ""


def _read_git_head_fast(root: Path) -> tuple[str, str]:
    """纯 Python 读取 .git/HEAD 与目标引用，零子进程耗时 <1ms，返回 (branch, sha)。"""
    git_dir = _resolve_git_dir(root)
    if git_dir is None:
        return "", ""
    head_file = git_dir / "HEAD"
    if not head_file.is_file():
        return "", ""
    try:
        head_txt = head_file.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return "", ""
    if _HEX40_RE.fullmatch(head_txt):
        return "HEAD", head_txt.lower()
    if not head_txt.startswith("ref:"):
        return "", ""
    ref_name = head_txt.split(":", 1)[1].strip()
    branch = ref_name[len("refs/heads/"):] if ref_name.startswith("refs/heads/") else ref_name

    search_dirs = [git_dir]
    common_file = git_dir / "commondir"
    if common_file.is_file():
        try:
            search_dirs.append((git_dir / common_file.read_text(encoding="utf-8").strip()).resolve())
        except OSError:
            pass

    for d in search_dirs:
        ref_path = d / ref_name
        if ref_path.is_file():
            try:
                sha = ref_path.read_text(encoding="utf-8", errors="replace").strip()
                if _HEX40_RE.fullmatch(sha):
                    return branch, sha.lower()
            except OSError:
                pass
        packed = d / "packed-refs"
        if packed.is_file():
            try:
                for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
                    s = line.strip()
                    if not s or s.startswith("#") or s.startswith("^"):
                        continue
                    parts = s.split(" ", 1)
                    if len(parts) == 2 and parts[1].strip() == ref_name and _HEX40_RE.fullmatch(parts[0]):
                        return branch, parts[0].lower()
            except OSError:
                pass
    return branch, ""


def _has_git_custom_proxy(root: Path) -> bool:
    candidates = []
    git_dir = _resolve_git_dir(root)
    if git_dir is not None:
        candidates.append(git_dir / "config")
    candidates.append(Path.home() / ".gitconfig")
    for p in candidates:
        if not p.is_file():
            continue
        try:
            txt = p.read_text(encoding="utf-8", errors="replace").lower()
            if re.search(r"^\s*proxy\s*=\s*\S+", txt, re.MULTILINE):
                return True
        except OSError:
            continue
    return False


def detect_repo_slug(root: Path, fallback: str = DEFAULT_REPO_SLUG) -> str:
    if (root / ".git").exists():
        fast_url = _read_git_origin_url_fast(root)
        if fast_url:
            slug = _parse_github_slug(fast_url)
            if slug:
                return slug
        if shutil.which("git"):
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
    from engine import app_config as _app_config

    return _app_config.get_version_meta(root)


def _write_version_meta(root: Path, payload: dict[str, Any]) -> None:
    from engine import app_config as _app_config

    _app_config.save_version_meta(payload, root)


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
        "weights_changed": any(
            f.startswith("weights/") or f in ("scripts/download_weights.py", "scripts/weights_manifest.json")
            for f in norm
        ),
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


def _read_archive_meta(root: Path) -> dict[str, Any]:
    """读取 GitHub Download ZIP（export-subst）自动写入的版本元数据，零维护。"""
    p = root / ARCHIVE_META_REL
    if not p.is_file():
        return {}
    try:
        st = p.stat()
        txt = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    kv: dict[str, str] = {}
    for line in txt.splitlines():
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        kv[k.strip().lower()] = v.strip()
    sha = kv.get("sha", "")
    if not _HEX40_RE.fullmatch(sha):
        return {}
    cdate = kv.get("date", "")
    if cdate.startswith("$Format:"):
        cdate = ""
    csubj = kv.get("subject", "")
    if csubj.startswith("$Format:"):
        csubj = ""
    return {
        "sha": sha.lower(),
        "short": sha[:7].lower(),
        "commit_date": cdate[:19],
        "commit_subject": csubj,
        "mtime": float(st.st_mtime),
    }


def compute_local_code_sha256(root: Path) -> str:
    """计算本地核心代码文件的确定性 SHA-256（跳过个人数据与文档截图，文本统一 LF）。"""
    root = Path(root).resolve()
    excluded_top = PROTECTED_TOP_NAMES | frozenset({"docs"})
    skip_suffixes = (".pyc", ".pyo", ".old", ".new", ".tmp", ".log", ".lock")
    entries: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root)
        # 顶层目录与 __pycache__ 提前剪枝
        if rel_dir == Path("."):
            dirnames[:] = sorted(d for d in dirnames if d not in excluded_top)
        else:
            dirnames[:] = sorted(d for d in dirnames if d != "__pycache__" and not d.startswith("."))
        for fname in sorted(filenames):
            if fname in _TRANSIENT_IGNORED_FILES or fname.endswith(skip_suffixes):
                continue
            if rel_dir == Path(".") and fname in excluded_top:
                continue
            fp = Path(dirpath) / fname
            rel_posix = (rel_dir / fname).as_posix() if rel_dir != Path(".") else fname
            entries.append((rel_posix, fp))
    entries.sort(key=lambda item: item[0])
    h = hashlib.sha256()
    for rel_posix, fp in entries:
        try:
            raw = fp.read_bytes()
        except OSError:
            continue
        if fp.suffix.lower() in _TEXT_HASH_EXTS:
            raw = raw.replace(b"\r\n", b"\n")
        h.update(rel_posix.encode("utf-8"))
        h.update(b"\0")
        h.update(raw)
        h.update(b"\0")
    return h.hexdigest()


def ensure_local_version_meta(
    root: Path,
    *,
    branch: str = DEFAULT_BRANCH,
    repo_slug: str = "",
) -> dict[str, Any]:
    """应用启动时静默初始化本地版本哈希（.app_version.json）：已有且一致则直接跳过，首次缺失时静默写入。"""
    root = Path(root).resolve()
    meta_path = root / VERSION_META_FILE
    existing = _read_version_meta(root)
    meta_mtime = 0.0
    if meta_path.is_file():
        try:
            meta_mtime = float(meta_path.stat().st_mtime)
        except OSError:
            meta_mtime = 0.0

    mode = detect_update_mode(root)
    slug = (repo_slug or detect_repo_slug(root)).strip() or DEFAULT_REPO_SLUG

    if mode == "git":
        cur_branch, head_sha = _read_git_head_fast(root)
        if not head_sha:
            rc_h, out_h, _ = _run_git(root, ["rev-parse", "HEAD"], timeout=5.0)
            if rc_h == 0 and _HEX40_RE.fullmatch(out_h.strip()):
                head_sha = out_h.strip().lower()
        if not head_sha:
            return existing
        if existing.get("sha") == head_sha and existing.get("mode") == "git":
            return existing
        payload = {
            **existing,
            "sha": head_sha,
            "short": head_sha[:7],
            "branch": cur_branch or branch,
            "repo": slug,
            "mode": "git",
            "source": "git_head",
            "updated_at": _now_str(),
        }
        try:
            _write_version_meta(root, payload)
        except OSError:
            pass
        return payload

    # ZIP 绿色安装版：优先读取 GitHub Download ZIP 自动写入的 _archive_meta.txt
    arch = _read_archive_meta(root)
    if arch.get("sha"):
        same_sha = str(existing.get("sha") or "").lower() == arch["sha"]
        if same_sha and existing.get("mode") == "zip":
            return existing
        # 首次启动（无 .app_version.json / 无 sha）或手动覆盖解压了更新的 ZIP
        if (not existing.get("sha")) or (arch.get("mtime", 0.0) > meta_mtime):
            payload = {
                "sha": arch["sha"],
                "short": arch["short"],
                "branch": branch,
                "repo": slug,
                "mode": "zip",
                "commit_date": arch.get("commit_date") or "",
                "commit_subject": arch.get("commit_subject") or "",
                "source": "archive_meta",
                "updated_at": _now_str(),
            }
            try:
                _write_version_meta(root, payload)
            except OSError:
                pass
            return payload
        return existing

    # 旧版手动解压包（既无 .git 也无 _archive_meta.txt）：仅首次静默计算本地代码 SHA-256 指纹
    if existing.get("sha") or existing.get("code_sha256"):
        return existing
    code_hash = compute_local_code_sha256(root)
    payload = {
        "sha": "",
        "short": "",
        "code_sha256": code_hash,
        "branch": branch,
        "repo": slug,
        "mode": "zip",
        "source": "local_sha256",
        "updated_at": _now_str(),
    }
    try:
        _write_version_meta(root, payload)
    except OSError:
        pass
    return payload


def _resolve_local_zip_meta(
    root: Path,
    *,
    branch: str = DEFAULT_BRANCH,
    repo_slug: str = "",
) -> dict[str, Any]:
    """读取 ZIP 目录本地版本元数据；若存在 GitHub 自动写入的 _archive_meta.txt 且较新，自动同步落盘。"""
    meta_path = root / VERSION_META_FILE
    existing = _read_version_meta(root)
    meta_mtime = 0.0
    if meta_path.is_file():
        try:
            meta_mtime = float(meta_path.stat().st_mtime)
        except OSError:
            meta_mtime = 0.0
    arch = _read_archive_meta(root)
    if arch.get("sha") and ((not existing.get("sha")) or (arch.get("mtime", 0.0) > meta_mtime)):
        payload = {
            "sha": arch["sha"],
            "short": arch["short"],
            "branch": branch,
            "repo": repo_slug or DEFAULT_REPO_SLUG,
            "mode": "zip",
            "commit_date": arch.get("commit_date") or "",
            "commit_subject": arch.get("commit_subject") or "",
            "source": "archive_meta",
            "updated_at": _now_str(),
        }
        try:
            _write_version_meta(root, payload)
        except OSError:
            pass
        return payload
    return existing


def _parse_git_info_refs_sha(raw: bytes | str, branch: str = DEFAULT_BRANCH) -> str:
    """解析 Git Smart-HTTP info/refs?service=git-upload-pack（或 ls-remote）响应，提取目标分支 40 位 SHA。"""
    raw_bytes = raw.encode("utf-8", errors="replace") if isinstance(raw, str) else bytes(raw or b"")
    target_ref = f"refs/heads/{branch}".encode("utf-8")

    # 1) 标准 Git pkt-line 字节解析
    i = 0
    n = len(raw_bytes)
    while i + 4 <= n:
        hdr = raw_bytes[i:i + 4]
        if hdr == b"0000":
            i += 4
            continue
        try:
            pkt_len = int(hdr.decode("ascii"), 16)
        except (ValueError, UnicodeDecodeError):
            break
        if pkt_len < 4 or i + pkt_len > n:
            break
        payload = raw_bytes[i + 4:i + pkt_len]
        i += pkt_len
        head_part = payload.split(b"\x00", 1)[0].strip()
        parts = head_part.split(b" ", 1)
        if len(parts) == 2 and parts[1] == target_ref:
            cand = parts[0].decode("ascii", errors="ignore")
            if _HEX40_RE.fullmatch(cand):
                return cand.lower()

    # 2) 兼容纯文本行（如 git ls-remote 的 `<sha>\trefs/heads/<branch>`）
    text = raw_bytes.decode("utf-8", errors="replace")
    m = re.search(rf"([0-9a-fA-F]{{40}})\s+refs/heads/{re.escape(branch)}(?:[\x00\r\n\s]|$)", text)
    return m.group(1).lower() if m else ""


def _default_info_refs_get(url: str, timeout: float = 10.0) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "git/2.40.0",
            "Accept": "application/x-git-upload-pack-advertisement",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _fetch_remote_branch_sha(
    slug: str,
    branch: str = DEFAULT_BRANCH,
    *,
    timeout: float = 10.0,
    ref_transport=None,
) -> str:
    """以 ~500 字节轻量 HTTP GET 获取 GitHub 分支最新 commit SHA，不走 api.github.com，零限流。"""
    url = f"https://github.com/{slug}.git/info/refs?service=git-upload-pack"
    raw = ref_transport(url) if ref_transport is not None else _default_info_refs_get(url, timeout=timeout)
    sha = _parse_git_info_refs_sha(raw, branch=branch)
    if not sha:
        raise ValueError(f"远端未找到分支 refs/heads/{branch}")
    return sha


def _parse_github_commits_payload(raw_commits: Any) -> list[dict[str, str]]:
    parsed: list[dict[str, str]] = []
    if not isinstance(raw_commits, list):
        return parsed
    for item in raw_commits:
        if not isinstance(item, dict):
            continue
        sha = str(item.get("sha") or "").strip()
        cinfo = item.get("commit") or {}
        subj = str(cinfo.get("message") or "").splitlines()[0].strip() if cinfo.get("message") else ""
        cdate = str(((cinfo.get("committer") or {}).get("date") or (cinfo.get("author") or {}).get("date") or ""))[:19].replace("T", " ")
        if sha:
            parsed.append({"sha": sha, "short": sha[:7], "date": cdate, "subject": subj})
    return parsed


def check_for_updates(
    root: Path,
    *,
    fetch: bool = True,
    branch: str = DEFAULT_BRANCH,
    repo_slug: str = "",
    api_transport=None,
    ref_transport=None,
) -> dict[str, Any]:
    """检查当前安装目录与 GitHub 远端最新版本的差异（优先轻量哈希快检，支持 Git 与 ZIP 双通道）。"""
    t0 = time.perf_counter()
    root = Path(root).resolve()
    _cleanup_stale_exe_backups(root)
    mode = detect_update_mode(root)
    slug = (repo_slug or detect_repo_slug(root)).strip() or DEFAULT_REPO_SLUG
    exe_locked = _is_file_locked_for_write(root / EXE_NAME)
    checked_at = _now_str()

    def _ms() -> int:
        return int(round((time.perf_counter() - t0) * 1000))

    if mode == "git":
        fast_branch, fast_head_sha = _read_git_head_fast(root)
        origin_url = _read_git_origin_url_fast(root)
        origin_gh_slug = _parse_github_slug(origin_url)
        use_http_fast = bool(fetch and (ref_transport is not None or origin_gh_slug))

        remote_sha_fast = ""
        remote_fast_err: Exception | None = None
        use_ls_remote_fast = bool(fetch and not use_http_fast)
        ls_remote_res: tuple[int, str, str] = (1, "", "")

        # 并发拉取远端 ~500B 哈希与本地 git 状态，把总延迟压缩到单次 RTT
        with ThreadPoolExecutor(max_workers=3) as pool:
            fut_log = pool.submit(_run_git, root, ["log", "-1", "--pretty=format:%H\x1f%h\x1f%ci\x1f%s"], 5.0)
            fut_status = pool.submit(_run_git, root, ["status", "--porcelain"], 8.0)
            fut_remote = None
            if use_http_fast:
                fut_remote = pool.submit(
                    _fetch_remote_branch_sha,
                    repo_slug.strip() or origin_gh_slug or slug,
                    branch,
                    timeout=10.0,
                    ref_transport=ref_transport,
                )
            elif use_ls_remote_fast:
                fut_remote = pool.submit(_run_git, root, ["ls-remote", "origin", f"refs/heads/{branch}"], 15.0)

            rc_h, head_line, err_h = fut_log.result()
            rc_s, porcelain, _ = fut_status.result()
            if fut_remote is not None:
                if use_http_fast:
                    try:
                        remote_sha_fast = fut_remote.result()
                    except Exception as exc:
                        remote_fast_err = exc
                else:
                    ls_remote_res = fut_remote.result()
                    if ls_remote_res[0] == 0 and ls_remote_res[1]:
                        remote_sha_fast = _parse_git_info_refs_sha(ls_remote_res[1], branch=branch)

        if rc_h != 0:
            return {
                "ok": False,
                "mode": "git",
                "repo": slug,
                "branch": branch,
                "error": f"读取本地 Git 版本失败：{err_h or '仓库状态异常'}",
                "checked_at": checked_at,
                "elapsed_ms": _ms(),
            }
        parts = head_line.split("\x1f")
        local_sha = (parts[0] if len(parts) > 0 else fast_head_sha).strip()
        local_short = parts[1] if len(parts) > 1 else local_sha[:7]
        local_date = parts[2][:19] if len(parts) > 2 else ""
        local_subject = parts[3] if len(parts) > 3 else ""

        cur_branch = fast_branch
        if not cur_branch:
            rc_b, b_out, _ = _run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=5.0)
            cur_branch = b_out if rc_b == 0 else ""

        dirty_files = _parse_git_dirty_files(porcelain if rc_s == 0 else "")

        # 快路径 1：远端哈希与本地 HEAD 完全一致 -> 跳过 git fetch，直接秒返！
        if fetch and remote_sha_fast and local_sha and remote_sha_fast.lower() == local_sha.lower():
            return {
                "ok": True,
                "mode": "git",
                "repo": slug,
                "branch": branch,
                "current_branch": cur_branch,
                "local_sha": local_sha,
                "local_short": local_short,
                "local_date": local_date,
                "local_subject": local_subject,
                "remote_sha": remote_sha_fast,
                "remote_short": remote_sha_fast[:7],
                "remote_date": local_date,
                "remote_subject": local_subject,
                "has_update": False,
                "behind_count": 0,
                "ahead_count": 0,
                "can_fast_forward": False,
                "dirty": bool(dirty_files),
                "dirty_files": dirty_files,
                "commits": [],
                "changes_summary": _summarize_changed_files([]),
                "exe_locked": exe_locked,
                "protected_paths": PROTECTED_DISPLAY,
                "checked_at": checked_at,
                "fast_check": True,
                "elapsed_ms": _ms(),
                "message": f"当前已是最新版本（{local_short}）",
            }

        # 快路径 2：远端哈希不同，先本地确认是不是“本地领先远端未推送”，无需 git fetch
        if fetch and remote_sha_fast and local_sha:
            rc_anc, _, _ = _run_git(root, ["merge-base", "--is-ancestor", remote_sha_fast, "HEAD"], timeout=4.0)
            if rc_anc == 0:
                rc_ac, ac_out, _ = _run_git(root, ["rev-list", "--count", f"{remote_sha_fast}..HEAD"], timeout=5.0)
                ahead_count = int(ac_out.strip()) if (rc_ac == 0 and ac_out.strip().isdigit()) else 1
                rc_rl, rem_line, _ = _run_git(
                    root,
                    ["log", "-1", remote_sha_fast, "--pretty=format:%H\x1f%h\x1f%ci\x1f%s"],
                    timeout=5.0,
                )
                rparts = rem_line.split("\x1f") if rc_rl == 0 else []
                remote_short = rparts[1] if len(rparts) > 1 else remote_sha_fast[:7]
                remote_date = rparts[2][:19] if len(rparts) > 2 else ""
                remote_subject = rparts[3] if len(rparts) > 3 else ""
                return {
                    "ok": True,
                    "mode": "git",
                    "repo": slug,
                    "branch": branch,
                    "current_branch": cur_branch,
                    "local_sha": local_sha,
                    "local_short": local_short,
                    "local_date": local_date,
                    "local_subject": local_subject,
                    "remote_sha": remote_sha_fast,
                    "remote_short": remote_short,
                    "remote_date": remote_date,
                    "remote_subject": remote_subject,
                    "has_update": False,
                    "behind_count": 0,
                    "ahead_count": ahead_count,
                    "can_fast_forward": False,
                    "dirty": bool(dirty_files),
                    "dirty_files": dirty_files,
                    "commits": [],
                    "changes_summary": _summarize_changed_files([]),
                    "exe_locked": exe_locked,
                    "protected_paths": PROTECTED_DISPLAY,
                    "checked_at": checked_at,
                    "fast_check": True,
                    "elapsed_ms": _ms(),
                    "message": f"当前本地领先远端 {ahead_count} 个提交（{local_short}）",
                }

        # 需要真正同步远端提交详情（发现新提交，或轻量通道不可用需回退 git fetch）
        need_git_fetch = False
        if fetch:
            if remote_sha_fast:
                need_git_fetch = True
            elif remote_fast_err is not None:
                is_auth_or_ssh = (
                    (isinstance(remote_fast_err, urllib.error.HTTPError) and remote_fast_err.code in (401, 403, 404))
                    or origin_url.startswith(("git@", "ssh://"))
                    or _has_git_custom_proxy(root)
                )
                if is_auth_or_ssh:
                    need_git_fetch = True
                else:
                    return {
                        "ok": False,
                        "mode": "git",
                        "repo": slug,
                        "branch": branch,
                        "current_branch": cur_branch,
                        "local_sha": local_sha,
                        "local_short": local_short,
                        "local_date": local_date,
                        "local_subject": local_subject,
                        "dirty": bool(dirty_files),
                        "dirty_files": dirty_files,
                        "exe_locked": exe_locked,
                        "protected_paths": PROTECTED_DISPLAY,
                        "error": f"拉取远端版本信息失败：{_translate_net_error(str(remote_fast_err))}",
                        "checked_at": checked_at,
                        "elapsed_ms": _ms(),
                    }
            else:
                need_git_fetch = True

        if need_git_fetch:
            rc_f, _, err_f = _run_git(root, ["fetch", "origin", branch], timeout=25.0)
            if rc_f != 0:
                return {
                    "ok": False,
                    "mode": "git",
                    "repo": slug,
                    "branch": branch,
                    "current_branch": cur_branch,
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
                    "elapsed_ms": _ms(),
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
                "elapsed_ms": _ms(),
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
            "current_branch": cur_branch,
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
            "fast_check": False,
            "elapsed_ms": _ms(),
            "message": msg,
        }

    # ==================== ZIP 绿色安装版检查通道 ====================
    meta = _resolve_local_zip_meta(root, branch=branch, repo_slug=slug)
    local_sha = str(meta.get("sha") or "").strip()
    local_code_sha256 = str(meta.get("code_sha256") or "").strip()
    if local_sha:
        local_short = local_sha[:7]
    elif local_code_sha256:
        local_short = f"本地#{local_code_sha256[:7]}"
    else:
        local_short = "未知"
    local_date = str(meta.get("commit_date") or meta.get("updated_at") or "").strip()
    local_subject = str(meta.get("commit_subject") or "").strip()

    # 若显式注入了 api_transport（如单元测试），保持原 JSON commits 通道兼容
    if api_transport is not None and ref_transport is None:
        api_url = f"https://api.github.com/repos/{slug}/commits?sha={branch}&per_page=10"
        try:
            raw_commits = api_transport(api_url)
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
                "elapsed_ms": _ms(),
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
                "elapsed_ms": _ms(),
            }

        parsed_commits = _parse_github_commits_payload(raw_commits)
        if not parsed_commits:
            return {
                "ok": False,
                "mode": "zip",
                "repo": slug,
                "branch": branch,
                "error": "远端未返回有效的提交列表",
                "checked_at": checked_at,
                "elapsed_ms": _ms(),
            }
        top = parsed_commits[0]
        remote_sha = top["sha"]
        remote_short = top["short"]
        remote_date = top["date"]
        remote_subject = top["subject"]
    else:
        # 默认生产通道：先发 ~500 字节 info/refs 拿最新 commit SHA，彻底绕开 api.github.com 403 限流
        try:
            remote_sha = _fetch_remote_branch_sha(slug, branch, timeout=10.0, ref_transport=ref_transport)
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
                "elapsed_ms": _ms(),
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
                "elapsed_ms": _ms(),
            }

        remote_short = remote_sha[:7]
        remote_date = ""
        remote_subject = ""
        parsed_commits = []

        if local_sha and local_sha.lower() == remote_sha.lower():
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
                "local_code_sha256": local_code_sha256,
                "remote_sha": remote_sha,
                "remote_short": remote_short,
                "remote_date": local_date,
                "remote_subject": local_subject,
                "has_update": False,
                "behind_count": 0,
                "ahead_count": 0,
                "can_fast_forward": False,
                "dirty": False,
                "dirty_files": [],
                "commits": [],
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
                "fast_check": True,
                "elapsed_ms": _ms(),
                "message": f"当前已是最新版本（{remote_short}）",
            }

        # 确认有更新时，尽力附带拉取提交摘要；若 api.github.com 403 限流或超时也不阻断更新
        try:
            api_url = f"https://api.github.com/repos/{slug}/commits?sha={branch}&per_page=10"
            fetcher = api_transport or (lambda u: _default_json_get(u, timeout=4.0))
            parsed_commits = _parse_github_commits_payload(fetcher(api_url))
            if parsed_commits:
                remote_date = parsed_commits[0]["date"]
                remote_subject = parsed_commits[0]["subject"]
        except Exception:
            parsed_commits = []

    if local_sha and local_sha.lower() == remote_sha.lower():
        has_update = False
        behind_count = 0
        pending_commits: list[dict[str, str]] = []
        msg = f"当前已是最新版本（{remote_short}）"
    else:
        has_update = True
        pending_commits = []
        for c in parsed_commits:
            if local_sha and c["sha"].lower() == local_sha.lower():
                break
            pending_commits.append(c)
        behind_count = len(pending_commits) if pending_commits else 1
        if local_sha:
            if pending_commits:
                msg = f"发现 {behind_count} 个新提交（{local_short} → {remote_short}），可一键安全增量更新"
            else:
                msg = f"发现新版本（{local_short} → {remote_short}），可一键安全增量更新"
        else:
            msg = f"检测到远端最新版本 {remote_short}（当前为绿色压缩包安装，更新时会自动保护 config.json / data / batches / models）"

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
        "local_code_sha256": local_code_sha256,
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
        "fast_check": True,
        "elapsed_ms": _ms(),
        "message": msg,
    }


def apply_update(
    root: Path,
    *,
    allow_dirty_stash: bool = False,
    branch: str = DEFAULT_BRANCH,
    repo_slug: str = "",
    api_transport=None,
    ref_transport=None,
    download_transport=None,
) -> dict[str, Any]:
    """执行一键更新（Git 快进拉取或 ZIP 增量覆盖，全程保护个人数据并妥善处理 exe 文件锁）。"""
    root = Path(root).resolve()
    chk = check_for_updates(
        root,
        fetch=True,
        branch=branch,
        repo_slug=repo_slug,
        api_transport=api_transport,
        ref_transport=ref_transport,
    )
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
    old_manifest_hash = _file_sha256(root / "scripts" / "weights_manifest.json")
    updated_count = 0
    skipped_protected = 0
    exe_updated = False
    pending_exe_replace = False
    weights_changed = False
    zip_comment_sha = ""

    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            try:
                raw_comment = (zf.comment or b"").decode("ascii", errors="ignore").strip()
                if _HEX40_RE.fullmatch(raw_comment):
                    zip_comment_sha = raw_comment.lower()
            except Exception:
                zip_comment_sha = ""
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
    new_manifest_hash = _file_sha256(root / "scripts" / "weights_manifest.json")
    requirements_changed = bool(new_req_hash and new_req_hash != old_req_hash)
    weights_changed = (
        weights_changed
        or bool(new_weights_hash and new_weights_hash != old_weights_hash)
        or bool(new_manifest_hash and new_manifest_hash != old_manifest_hash)
    )

    arch_after = _read_archive_meta(root)
    new_sha = chk.get("remote_sha") or zip_comment_sha or arch_after.get("sha") or ""
    new_short = chk.get("remote_short") or new_sha[:7]
    _write_version_meta(root, {
        "sha": new_sha,
        "short": new_short,
        "branch": branch,
        "repo": slug,
        "mode": "zip",
        "commit_date": chk.get("remote_date") or arch_after.get("commit_date") or "",
        "commit_subject": chk.get("remote_subject") or arch_after.get("commit_subject") or "",
        "source": "zip_apply",
        "updated_at": _now_str(),
    })

    tips = [f"已安全增量更新 {updated_count} 个代码文件至 {new_short}（已保护 config.json / data / batches / models）"]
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
