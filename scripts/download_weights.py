# -*- coding: utf-8 -*-
"""一键准备模型权重（零第三方依赖，可在 Windows CMD 直接运行）。

功能：
1. 读取 `scripts/weights_manifest.json` 校验清单（含全套权重与压缩包 SHA-256）；
2. 自动从百度飞桨官方源下载 PP-OCRv6 印刷题号 ONNX 权重（约 73 MB）并校验 SHA-256；
3. 自动检测项目根目录（兼容旧 `weights/` 目录）的权重压缩包（支持 `.7z`、`.7z.001` 与 `.zip`），缺失时从 GitHub Releases 下载至项目根目录并校验 SHA-256；
4. 支持在终端或桌面工作台安全解压至 `models/`（自动核验 5 个核心自训权重落盘）；
5. 解压并核验成功后支持**可选删除**原权重压缩包（默认保留，加 `--delete-archive` 或在交互/界面勾选后才删除；失败绝不删除）。

用法：
  python scripts/download_weights.py                      # 下载官方 PP-OCRv6 + 权重包到根目录（按提示输密码解压）
  python scripts/download_weights.py --only-paddle        # 仅下载百度飞桨官方 PP-OCRv6 权重
  python scripts/download_weights.py --no-extract         # 只下载不解压（随后可在桌面工作台一键解压）
  python scripts/download_weights.py --delete-archive     # 解压并核验全部自训权重就绪后自动删除原压缩包
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import zipfile
import zlib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
MANIFEST_REL = Path("scripts") / "weights_manifest.json"
LEGACY_MANIFEST_REL = Path("weights") / "manifest.json"
PADDLE_DIR = ROOT / "models" / "pretrained" / "PP-OCRv6_medium_rec_onnx"

DEFAULT_RELEASE_TAG = "v2026.11.27"
DEFAULT_ARCHIVE_NAME = "autograde_weights_v20261127.7z"
DEFAULT_ARCHIVE_SHA256 = "79a91ac256ee5ff48f66225eeecc8d17bbbf5595bc7bb3da9c1c25190b677f2c"
DEFAULT_PADDLE_URL = (
    "https://paddle-model-ecology.bj.bcebos.com/paddlex/official_inference_model/"
    "paddle3.0.0/PP-OCRv6_medium_rec_onnx_infer.tar"
)
DEFAULT_PADDLE_TARGET = "models/pretrained/PP-OCRv6_medium_rec_onnx"
DEFAULT_PADDLE_SHA256 = {
    "inference.onnx": "9c09abf0957f7968c7586464b7397b84ad2387a0497a351af40e9acc71b673ba",
    "inference.yml": "991b700facf5b50a7de193468207d5f4255b538dde0d312ae3b7c7a9b6873129",
}
REQUIRED_SELF_TRAINED_WEIGHTS = (
    ("orient", "models/orient/orient_page.pt"),
    ("m1", "models/m1/m1.pt"),
    ("m2", "models/m2/m2.pt"),
    ("m3", "models/m3/m3.pt"),
    ("choice", "models/cnn/choice.pt"),
)
KNOWN_MODEL_SUBDIRS = frozenset({"orient", "m1", "m2", "m3", "m4", "cnn", "pretrained"})
_SOURCE_ARCHIVE_HINTS = ("my_first_project", "-main", "-master", "source_code", "src_backup")
_WEIGHT_NAME_HINTS = ("weight", "autograde", "权重", "model")
_PART_7Z_RE = re.compile(r"^(.+\.7z)\.\d{3}$", re.IGNORECASE)


def load_manifest(root: Path = ROOT) -> dict[str, Any]:
    """加载权重清单（优先 scripts/weights_manifest.json，兼容旧 weights/manifest.json）。"""
    root = Path(root)
    for rel in (MANIFEST_REL, LEGACY_MANIFEST_REL):
        p = root / rel
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
    return {
        "release_tag": DEFAULT_RELEASE_TAG,
        "archive": DEFAULT_ARCHIVE_NAME,
        "archive_sha256": DEFAULT_ARCHIVE_SHA256,
        "deployment": {k: {"path": rel} for k, rel in REQUIRED_SELF_TRAINED_WEIGHTS},
        "official_pretrained": {
            "paddle_ocr": {
                "model": "PP-OCRv6_medium_rec",
                "source": DEFAULT_PADDLE_URL,
                "target_dir": DEFAULT_PADDLE_TARGET,
                "sha256": dict(DEFAULT_PADDLE_SHA256),
            }
        },
    }


def get_archive_spec(root: Path = ROOT) -> dict[str, Any]:
    """从清单解析官方压缩包与 PaddleOCR 校验规格。"""
    m = load_manifest(root)
    tag = str(m.get("release_tag") or DEFAULT_RELEASE_TAG).strip()
    archive_name = str(m.get("archive") or DEFAULT_ARCHIVE_NAME).strip()
    archive_sha256 = str(m.get("archive_sha256") or DEFAULT_ARCHIVE_SHA256).strip().lower()
    release_url = (
        f"https://github.com/KJNSAIUDHWI/my_first_project/releases/download/{tag}/{archive_name}"
    )
    paddle = ((m.get("official_pretrained") or {}).get("paddle_ocr") or {})
    paddle_url = str(paddle.get("source") or DEFAULT_PADDLE_URL).strip()
    paddle_target = str(paddle.get("target_dir") or DEFAULT_PADDLE_TARGET).strip()
    paddle_sha = paddle.get("sha256") if isinstance(paddle.get("sha256"), dict) else dict(DEFAULT_PADDLE_SHA256)
    return {
        "release_tag": tag,
        "archive_name": archive_name,
        "archive_sha256": archive_sha256,
        "release_url": release_url,
        "paddle_url": paddle_url,
        "paddle_target_dir": paddle_target,
        "paddle_sha256": dict(paddle_sha),
        "manifest": m,
    }


_DEFAULT_SPEC = get_archive_spec(ROOT)
RELEASE_TAG = _DEFAULT_SPEC["release_tag"]
ARCHIVE_NAME = _DEFAULT_SPEC["archive_name"]
ARCHIVE_SHA256 = _DEFAULT_SPEC["archive_sha256"]
RELEASE_URL = _DEFAULT_SPEC["release_url"]
PADDLE_URL = _DEFAULT_SPEC["paddle_url"]
PADDLE_SHA256 = _DEFAULT_SPEC["paddle_sha256"]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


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


def _subproc_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _is_probable_source_archive(name_lower: str) -> bool:
    return any(tok in name_lower for tok in _SOURCE_ARCHIVE_HINTS)


def _archive_format(path: Path) -> str:
    low = path.name.lower()
    if low.endswith(".zip"):
        return "zip"
    if low.endswith(".7z") or low.endswith(".7z.001"):
        return "7z"
    return ""


def _zip_contains_weights(path: Path) -> bool:
    """快速检测普通/加密 ZIP 目录结构，判断是否包含 models/ 或模型权重文件（避免误认源码 ZIP）。"""
    try:
        with zipfile.ZipFile(path, "r") as zf:
            names = [n.replace("\\", "/").lstrip("./").lstrip("/") for n in zf.namelist()]
    except Exception:
        return False
    for n in names:
        low = n.lower()
        if not low or low.endswith("/"):
            continue
        parts = [seg for seg in low.split("/") if seg]
        if not parts:
            continue
        if "models" in parts[:2]:
            return True
        if low.endswith((".pt", ".onnx")):
            return True
    return False


def is_zip_encrypted(path: Path) -> bool:
    """检测 ZIP 压缩包是否包含加密条目。"""
    try:
        with zipfile.ZipFile(path, "r") as zf:
            for info in zf.infolist():
                if not info.is_dir() and (info.flag_bits & 0x1):
                    return True
        return False
    except Exception:
        return True


def is_archive_encrypted(path: Path) -> bool:
    """判断权重压缩包是否需要密码（ZIP 精确检测 flag_bits，.7z 默认视为加密包）。"""
    fmt = _archive_format(path)
    if fmt == "zip":
        return is_zip_encrypted(path)
    return True


def collect_archive_parts(archive: Path) -> list[Path]:
    """返回该权重包对应的全部物理文件（单文件返回自身，.7z.001 分卷返回全套 .001/.002...）。"""
    archive = Path(archive)
    if not archive.exists():
        return []
    m = _PART_7Z_RE.match(archive.name)
    if not m:
        return [archive] if archive.is_file() else []
    base_prefix = m.group(1).lower()
    parts: list[Path] = []
    if archive.parent.is_dir():
        for p in sorted(archive.parent.iterdir(), key=lambda x: x.name.lower()):
            if not p.is_file():
                continue
            pm = _PART_7Z_RE.match(p.name)
            if pm and pm.group(1).lower() == base_prefix:
                parts.append(p)
    return parts or ([archive] if archive.is_file() else [])


def find_weight_archive(root: Path = ROOT) -> Path | None:
    """查找权重压缩包：优先项目根目录（支持 .7z / .zip / .7z.001），向后兼容旧 weights/ 目录。"""
    root = Path(root)
    spec = get_archive_spec(root)
    official_name = spec["archive_name"]
    official_stem = Path(official_name).stem.lower()
    exact_names = {
        official_name.lower(),
        f"{official_stem}.zip",
        f"{official_stem}.7z",
        f"{official_stem}.7z.001",
    }

    search_dirs: list[tuple[Path, bool]] = [(root, False)]
    legacy_dir = root / "weights"
    if legacy_dir.is_dir():
        search_dirs.append((legacy_dir, True))

    for d, is_legacy in search_dirs:
        if not d.is_dir():
            continue
        files = [p for p in d.iterdir() if p.is_file() and _archive_format(p)]
        if not files:
            continue
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)

        # Tier 1: 精确匹配官方清单文件名（含同名 .zip 变体）
        tier1 = [p for p in files if p.name.lower() in exact_names]
        if tier1:
            return tier1[0]

        # Tier 2: 文件名明确含 weight / autograde / 权重 / model 的 .7z / .zip
        tier2 = [
            p for p in files
            if not _is_probable_source_archive(p.name.lower())
            and any(h in p.name.lower() for h in _WEIGHT_NAME_HINTS)
        ]
        if tier2:
            # 对命名为 model/weight 的 zip 再核验内部确实是权重（若能打开）
            for p in tier2:
                if _archive_format(p) == "zip" and not _zip_contains_weights(p):
                    continue
                return p
            # 若全都是加密头无法读或非 zip，直接返回第一个匹配项
            non_zip = [p for p in tier2 if _archive_format(p) != "zip"]
            if non_zip:
                return non_zip[0]

        # Tier 3: 通用兜底
        if is_legacy:
            return files[0]
        # 根目录其他 .7z / .7z.001（排除源码归档）
        other_7z = [
            p for p in files
            if _archive_format(p) == "7z" and not _is_probable_source_archive(p.name.lower())
        ]
        if other_7z:
            return other_7z[0]
        # 根目录其他 .zip：必须通过 zip 内容探测确认为权重包，绝不误抓代码 Download ZIP
        for p in files:
            if _archive_format(p) == "zip" and not _is_probable_source_archive(p.name.lower()):
                if _zip_contains_weights(p):
                    return p
    return None


def describe_weight_archive(root: Path = ROOT, archive: Path | None = None) -> dict[str, Any]:
    """返回当前探测到的权重压缩包元信息（供工作台 UI 与 CLI 展示）。"""
    root = Path(root).resolve()
    arch = Path(archive).resolve() if archive else find_weight_archive(root)
    if not arch or not arch.is_file():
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
    parts = collect_archive_parts(arch)
    total_bytes = sum(p.stat().st_size for p in parts if p.is_file())
    try:
        rel_path = arch.relative_to(root).as_posix()
    except ValueError:
        rel_path = arch.name
    rel_parts: list[str] = []
    for p in parts:
        try:
            rel_parts.append(p.relative_to(root).as_posix())
        except ValueError:
            rel_parts.append(p.name)
    return {
        "found": True,
        "path": str(arch),
        "rel_path": rel_path,
        "name": arch.name,
        "format": _archive_format(arch),
        "size_bytes": total_bytes,
        "size_mb": round(total_bytes / 1048576.0, 1),
        "encrypted": is_archive_encrypted(arch),
        "in_legacy_dir": rel_path.lower().startswith("weights/"),
        "parts": rel_parts,
    }


def verify_extracted_weights(root: Path = ROOT, *, check_sha256: bool = False) -> dict[str, Any]:
    """核验核心自训模型（orient / M1 / M2 / M3 / choice）是否已正确落地在 models/。"""
    root = Path(root)
    spec = get_archive_spec(root)
    manifest_files = (spec.get("manifest") or {}).get("files") or {}
    present: list[str] = []
    missing: list[str] = []
    mismatched: list[str] = []
    for _task, rel in REQUIRED_SELF_TRAINED_WEIGHTS:
        p = root / rel
        if not p.is_file() or p.stat().st_size <= 0:
            missing.append(rel)
            continue
        present.append(rel)
        if check_sha256 and isinstance(manifest_files.get(rel), dict):
            exp = str(manifest_files[rel].get("sha256") or "").strip().lower()
            if exp and sha256_file(p).lower() != exp:
                mismatched.append(rel)
    return {
        "ok": len(missing) == 0 and len(mismatched) == 0,
        "present": present,
        "missing": missing,
        "mismatched_sha256": mismatched,
    }


def _normalize_member_rel(raw_name: str) -> str | None:
    """安全规范化压缩包成员路径；含绝对路径、盘符或 `..` 越权路径一律抛出异常。"""
    norm = raw_name.replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[a-zA-Z]:", norm):
        raise RuntimeError(f"压缩包包含不安全的绝对路径，已拒绝解压：{raw_name}")
    parts = [seg for seg in norm.split("/") if seg and seg != "."]
    if any(seg == ".." for seg in parts):
        raise RuntimeError(f"压缩包包含路径穿越成员，已拒绝解压：{raw_name}")
    if not parts:
        return None
    return "/".join(parts)


def _plan_model_extract_mapping(rel_paths: list[str]) -> dict[str, str]:
    """计算压缩包成员到 `models/...` 的安全映射（自动剥离多余外层目录，绝不写入 models/ 之外）。"""
    cleaned: list[str] = []
    for raw in rel_paths:
        c = _normalize_member_rel(raw)
        if c:
            cleaned.append(c)
    if not cleaned:
        return {}

    # 识别是否所有文件都包在同一个顶层目录里（如 autograde_weights/models/...）
    top_dirs = {p.split("/", 1)[0] for p in cleaned if "/" in p}
    all_have_slash = all("/" in p for p in cleaned)
    single_top = next(iter(top_dirs)) if (all_have_slash and len(top_dirs) == 1) else ""

    mapping: dict[str, str] = {}
    for orig, c in zip(rel_paths, cleaned):
        parts = c.split("/")
        target: str | None = None
        if parts[0].lower() == "models" and len(parts) >= 2:
            target = "models/" + "/".join(parts[1:])
        elif single_top and len(parts) >= 3 and parts[1].lower() == "models":
            target = "models/" + "/".join(parts[2:])
        elif parts[0].lower() in KNOWN_MODEL_SUBDIRS and len(parts) >= 2:
            target = "models/" + "/".join(parts)
        elif single_top and len(parts) >= 3 and parts[1].lower() in KNOWN_MODEL_SUBDIRS:
            target = "models/" + "/".join(parts[1:])
        if target:
            mapping[orig] = target
    return mapping


def _extract_via_7z_staging(archive: Path, password: str, root: Path) -> list[str]:
    """使用 7-Zip 解压到隔离临时目录，再安全合并 `models/` 文件（防覆盖项目代码）。"""
    seven_zip = find_7z()
    if not seven_zip:
        raise RuntimeError("未检测到 7-Zip，请先安装 7-Zip（https://www.7-zip.org/）后再解压。")

    # 若未提供密码，快速探测该包是否加密，避免误以为空密码可行
    if not password:
        probe = subprocess.run(
            [seven_zip, "l", "-p", str(archive)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_subproc_flags(),
        )
        out_low = ((probe.stderr or "") + "\n" + (probe.stdout or "")).lower()
        if probe.returncode != 0 or "wrong password" in out_low or "can not open encrypted" in out_low:
            raise ValueError("请输入解压密码")

    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".weights_unpack_", dir=str(root)) as td:
        tmp_dir = Path(td)
        cmd = [seven_zip, "x", str(archive), f"-o{tmp_dir}", f"-p{password}", "-y"]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_subproc_flags(),
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[-800:]
            raise RuntimeError("解压失败（请检查密码是否正确）" + (f"：\n{detail}" if detail else ""))

        rel_files = [
            p.relative_to(tmp_dir).as_posix()
            for p in tmp_dir.rglob("*")
            if p.is_file()
        ]
        mapping = _plan_model_extract_mapping(rel_files)
        if not mapping:
            raise RuntimeError("压缩包内未找到有效的 models/ 权重文件，已取消写入并保留原压缩包")

        extracted: list[str] = []
        for src_rel, dst_rel in mapping.items():
            src_p = (tmp_dir / src_rel).resolve()
            dst_p = (root / dst_rel).resolve()
            dst_p.relative_to(root / "models")
            dst_p.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_p, dst_p)
            extracted.append(dst_rel)
        return extracted


def _extract_zip_safe(archive: Path, password: str, root: Path) -> list[str]:
    """使用标准库安全解压 ZIP 权重包；如遇 AES 加密则自动回退到 7-Zip 安全隔离解压。"""
    encrypted = is_zip_encrypted(archive)
    if encrypted and not password:
        raise ValueError("该 ZIP 权重包已加密，请输入解压密码")

    root = Path(root).resolve()
    try:
        with zipfile.ZipFile(archive, "r") as zf:
            file_infos = [info for info in zf.infolist() if not info.is_dir()]
            raw_names = [info.filename for info in file_infos]
            mapping = _plan_model_extract_mapping(raw_names)
            if not mapping:
                raise RuntimeError("ZIP 压缩包内未找到有效的 models/ 权重文件，已取消写入并保留原压缩包")

            pwd_bytes = password.encode("utf-8") if password else None
            extracted: list[str] = []
            for info in file_infos:
                dst_rel = mapping.get(info.filename)
                if not dst_rel:
                    continue
                dst_p = (root / dst_rel).resolve()
                dst_p.relative_to(root / "models")
                dst_p.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r", pwd=pwd_bytes) as src_f, dst_p.open("wb") as out_f:
                    shutil.copyfileobj(src_f, out_f)
                extracted.append(dst_rel)
            return extracted
    except NotImplementedError:
        # 例如 WinZip AES-256 加密 ZIP：Python zipfile 不支持，自动回退 7-Zip 隔离解压
        if find_7z():
            return _extract_via_7z_staging(archive, password, root)
        raise RuntimeError("该 ZIP 权重包使用了 AES 加密，Python 内置解压不支持，请先安装 7-Zip（https://www.7-zip.org/）后重试。")
    except (RuntimeError, zlib.error) as exc:
        msg = str(exc)
        low = msg.lower()
        if "bad password" in low or "password required" in low or "bad crc" in low or isinstance(exc, zlib.error):
            raise RuntimeError("解压失败（请检查密码是否正确）") from exc
        raise
    except zipfile.BadZipFile as exc:
        raise RuntimeError("ZIP 压缩包已损坏或格式无效，请重新下载") from exc


def download_file(url: str, dst: Path, label: str) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "AutoGradeDownloader/1.0"})
    print(f"[下载] {label}")
    print(f"       来源: {url}")
    with urllib.request.urlopen(req, timeout=60) as resp, tmp.open("wb") as out:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        last_pct = -1
        while True:
            buf = resp.read(256 * 1024)
            if not buf:
                break
            out.write(buf)
            done += len(buf)
            if total > 0:
                pct = int(done * 100 / total)
                if pct >= last_pct + 5 or pct == 100:
                    last_pct = pct
                    print(
                        f"\r       进度: {pct:3d}% ({done / 1048576:.1f} / {total / 1048576:.1f} MB)",
                        end="",
                        flush=True,
                    )
        print()
    os.replace(tmp, dst)


def ensure_paddle_ocr(root: Path = ROOT) -> bool:
    root = Path(root)
    spec = get_archive_spec(root)
    paddle_sha = spec["paddle_sha256"]
    paddle_url = spec["paddle_url"]
    target_dir = root / spec["paddle_target_dir"]

    all_ok = True
    for name, expected in paddle_sha.items():
        p = target_dir / name
        if not p.is_file() or sha256_file(p) != expected:
            all_ok = False
            break
    if all_ok:
        print(f"[跳过] 官方 PP-OCRv6 权重已就绪：{target_dir}")
        return True

    with tempfile.TemporaryDirectory(prefix="paddle_ocr_") as td:
        tar_path = Path(td) / "PP-OCRv6_medium_rec_onnx_infer.tar"
        download_file(paddle_url, tar_path, "百度飞桨官方 PP-OCRv6 印刷题号模型 (约 73 MB)")
        target_dir.mkdir(parents=True, exist_ok=True)
        with tarfile.open(tar_path, "r:*") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                base = Path(member.name).name
                if base in paddle_sha:
                    src_f = tf.extractfile(member)
                    if src_f is None:
                        continue
                    dst_p = target_dir / base
                    with dst_p.open("wb") as out:
                        shutil.copyfileobj(src_f, out)
        for name, expected in paddle_sha.items():
            p = target_dir / name
            if not p.is_file():
                raise RuntimeError(f"官方压缩包内未找到 {name}")
            actual = sha256_file(p)
            if actual != expected:
                raise RuntimeError(f"{name} SHA256 校验失败: 期望 {expected}, 实际 {actual}")
        prov = {
            "model": "PP-OCRv6_medium_rec",
            "engine": "ONNX Runtime CPU",
            "source": paddle_url,
            "sha256": paddle_sha,
        }
        (target_dir / "provenance.json").write_text(
            json.dumps(prov, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(f"[完成] 官方 PP-OCRv6 权重已就绪：{target_dir}")
    return True


def ensure_release_archive(root: Path = ROOT, url: str = "") -> Path:
    """查找或下载权重压缩包到项目根目录（不再使用独立 weights/ 目录，同时兼容旧路径）。"""
    root = Path(root)
    spec = get_archive_spec(root)
    archive_name = spec["archive_name"]
    expected_sha = spec["archive_sha256"]
    dl_url = url or spec["release_url"]

    # 1. 先检查根目录或旧 weights/ 是否已有校验通过的官方包，或用户自行拖入根目录的权重 .zip/.7z
    existing = find_weight_archive(root)
    if existing and existing.is_file():
        if existing.name.lower() == archive_name.lower() and expected_sha:
            if sha256_file(existing).lower() == expected_sha:
                print(f"[跳过] 精简推理权重包已存在且校验通过：{existing}")
                return existing
            print(f"[提示] 发现同名权重包但 SHA256 不一致，将重新下载：{existing}")
        else:
            print(f"[复用] 检测到本地权重压缩包：{existing}")
            return existing

    # 2. 直接下载到项目根目录
    dst = root / archive_name
    download_file(dl_url, dst, f"GitHub Release 自训推理权重包 ({archive_name}, 约 45.7 MB)")
    if expected_sha:
        actual = sha256_file(dst).lower()
        if actual != expected_sha:
            raise RuntimeError(f"{archive_name} SHA256 校验失败: 期望 {expected_sha}, 实际 {actual}")
    print(f"[完成] 权重包已下载至根目录并校验通过：{dst}")
    return dst


def delete_weight_archive(
    root: Path = ROOT,
    *,
    archive: Path | None = None,
    require_weights_ready: bool = True,
) -> dict[str, Any]:
    """安全删除权重压缩包（默认仅在 models/ 5 个核心自训模型均已就绪后才允许删除）。"""
    root = Path(root).resolve()
    arch = Path(archive).resolve() if archive else find_weight_archive(root)
    if not arch or not arch.is_file():
        return {
            "ok": True,
            "deleted": False,
            "deleted_files": [],
            "freed_mb": 0.0,
            "message": "根目录未检测到待清理的权重压缩包",
        }
    if require_weights_ready:
        chk = verify_extracted_weights(root)
        if not chk["ok"]:
            return {
                "ok": False,
                "deleted": False,
                "error": f"models/ 下的自训推理权重尚未完整就绪（缺少：{', '.join(chk['missing'])}），为防丢失已拒绝删除压缩包",
            }
    parts = collect_archive_parts(arch)
    deleted_files: list[str] = []
    freed_bytes = 0
    for p in parts:
        if not p.is_file():
            continue
        sz = p.stat().st_size
        p.unlink()
        freed_bytes += sz
        try:
            deleted_files.append(p.relative_to(root).as_posix())
        except ValueError:
            deleted_files.append(p.name)

    # 若原压缩包位于旧版 weights/ 目录且删后为空，顺手清理空目录
    legacy_dir = root / "weights"
    if legacy_dir.is_dir():
        try:
            if not any(legacy_dir.iterdir()):
                legacy_dir.rmdir()
        except OSError:
            pass

    freed_mb = round(freed_bytes / 1048576.0, 1)
    return {
        "ok": True,
        "deleted": len(deleted_files) > 0,
        "deleted_files": deleted_files,
        "freed_mb": freed_mb,
        "message": f"已删除权重压缩包 {', '.join(deleted_files)}（释放 {freed_mb} MB）",
    }


def extract_archive(
    archive: Path,
    password: str = "",
    root: Path = ROOT,
    *,
    verify_archive_sha256: bool = True,
    delete_archive: bool = False,
) -> dict[str, Any]:
    """校验并安全解压权重压缩包（支持 .7z / .7z.001 / .zip）至 models/，支持成功后可选删除。"""
    root = Path(root).resolve()
    archive = Path(archive).resolve()
    if not archive.is_file():
        raise RuntimeError(f"未找到权重压缩包：{archive}")

    spec = get_archive_spec(root)
    if verify_archive_sha256 and archive.name.lower() == spec["archive_name"].lower() and spec["archive_sha256"]:
        actual = sha256_file(archive).lower()
        if actual != spec["archive_sha256"]:
            raise RuntimeError(
                f"权重压缩包 {archive.name} SHA256 校验失败（文件可能下载不完整或损坏），原压缩包已保留"
            )

    fmt = _archive_format(archive)
    if fmt == "zip":
        extracted = _extract_zip_safe(archive, password, root)
    elif fmt == "7z":
        extracted = _extract_via_7z_staging(archive, password, root)
    else:
        raise RuntimeError(f"不支持的权重压缩包格式：{archive.name}（仅支持 .7z / .7z.001 / .zip）")

    verify = verify_extracted_weights(root)
    if not verify["ok"]:
        raise RuntimeError(
            f"解压完成，但 models/ 中仍缺少自训推理权重（{', '.join(verify['missing'])}），原压缩包已保留"
        )

    deleted_files: list[str] = []
    freed_mb = 0.0
    deleted_archive = False
    if delete_archive:
        del_res = delete_weight_archive(root, archive=archive, require_weights_ready=True)
        deleted_archive = bool(del_res.get("deleted"))
        deleted_files = list(del_res.get("deleted_files") or [])
        freed_mb = float(del_res.get("freed_mb") or 0.0)

    print(f"[完成] 自训推理权重已解压并校验就绪：{root / 'models'}")
    if deleted_archive:
        print(f"[清理] 已按选择删除原权重压缩包：{', '.join(deleted_files)}（释放 {freed_mb} MB）")

    return {
        "ok": True,
        "archive": str(archive),
        "archive_name": archive.name,
        "format": fmt,
        "extracted_count": len(extracted),
        "verified_weights": verify["present"],
        "deleted_archive": deleted_archive,
        "deleted_files": deleted_files,
        "freed_mb": freed_mb,
        "archive_kept": "" if deleted_archive else str(archive),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="下载官方 PP-OCRv6 与根目录权重压缩包并校验解压")
    parser.add_argument("--only-paddle", action="store_true", help="仅下载百度飞桨官方 PP-OCRv6 模型")
    parser.add_argument("--skip-paddle", action="store_true", help="跳过官方 PP-OCRv6 模型下载")
    parser.add_argument("--no-extract", action="store_true", help="下载权重压缩包后不自动解压")
    parser.add_argument("--password", default="", help="加密权重包解压密码（未加密 .zip 可留空）")
    parser.add_argument("--archive", default="", help="显式指定本地 .7z / .zip 权重压缩包路径（默认自动扫描根目录）")
    parser.add_argument("--delete-archive", action="store_true", help="解压并核验全部自训模型就绪后自动删除原压缩包（默认保留）")
    parser.add_argument("--release-url", default="", help="自定义权重包下载链接")
    args = parser.parse_args()

    spec = get_archive_spec(ROOT)
    try:
        if not args.skip_paddle:
            ensure_paddle_ocr(ROOT)
        if args.only_paddle:
            return 0
        if args.archive:
            archive = Path(args.archive).expanduser().resolve()
            if not archive.is_file():
                raise RuntimeError(f"指定的权重压缩包不存在：{archive}")
        else:
            archive = ensure_release_archive(ROOT, url=args.release_url)

        if args.no_extract:
            print("已跳过解压。你可以稍后打开「自动改卷工作台」一键解压。")
            return 0

        pwd = args.password
        need_pwd = is_archive_encrypted(archive)
        if need_pwd and not pwd and sys.stdin.isatty():
            pwd = getpass.getpass("请输入权重压缩包解压密码（直接回车则稍后在工作台解压）: ").strip()
        if need_pwd and not pwd:
            print("未输入密码，已跳过解压。稍后运行「自动改卷工作台.exe」输入密码即可自动解压。")
            return 0

        res = extract_archive(archive, pwd, ROOT, delete_archive=bool(args.delete_archive))
        if not res["deleted_archive"] and sys.stdin.isatty():
            try:
                ans = input(f"权重已校验就绪，是否删除根目录压缩包 {archive.name}？[y/N]: ").strip().lower()
            except EOFError:
                ans = ""
            if ans in ("y", "yes"):
                del_res = delete_weight_archive(ROOT, archive=archive, require_weights_ready=True)
                print(del_res.get("message") or del_res.get("error") or "")
        return 0
    except urllib.error.URLError as exc:
        print(f"[网络错误] 下载失败：{exc}", file=sys.stderr)
        print("提示：若 GitHub 访问较慢，可手动在浏览器打开 Releases 页面下载权重压缩包（.7z 或 .zip）直接放入项目根目录：", file=sys.stderr)
        print(f"      https://github.com/KJNSAIUDHWI/my_first_project/releases/tag/{spec['release_tag']}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
