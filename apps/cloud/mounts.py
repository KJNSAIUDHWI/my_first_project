# -*- coding: utf-8 -*-
"""云端零分叉挂载层：按 URL 前缀复用原版 8904 审校与 8900 标框服务（支持多人多任务隔离）。"""
from __future__ import annotations

import csv
import json
import mimetypes
import os
import re
import secrets
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

from apps.cloud.auth import (
    CloudAuthStore,
    DEFAULT_TASKS,
    build_cloud_vlm_client_factory,
    normalize_index_range,
    parse_assignment_target,
    parse_task_target,
    parse_task_target_full,
)
from apps.review.routes_get import handle_get as review_handle_get
from apps.review.routes_post import handle_post as review_handle_post
from apps.review.server import ReviewStore
from apps.review.store_base import ReviewEventBus, _read_json_safe
from engine import data_catalog
from engine.lan_collab import ClaimManager
from training import box_log as events

REPO_ROOT = Path(__file__).resolve().parents[2]
REVIEW_DIR = REPO_ROOT / "apps" / "review"
ANNOTATOR_DIR = REPO_ROOT / "apps" / "annotator"
SHARED_DIR = REPO_ROOT / "apps" / "shared"

_STATIC_MIME = {
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".json": "application/json; charset=utf-8",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
}

_SAFE_ID_RE = re.compile(r"^[^/\\.\x00][^/\\\x00]{0,120}$")


def is_safe_segment(seg: str) -> bool:
    s = str(seg or "").strip()
    if not s or s in (".", "..") or ".." in s:
        return False
    return bool(_SAFE_ID_RE.match(s))


_IMAGE_EXTS = (".jpg", ".jpeg", ".webp", ".png")
_BATCH_DATE8_RE = re.compile(r"^(\d{8})(?:$|[_.\-])")
_BATCH_YM_RE = re.compile(r"^(\d{4})\.(\d{1,2})(?:$|[_.\-])")


def parent_page_stem(stem: str) -> str:
    """将 M2/M3/M4 裁图文件名还原为对应的 M1 整页 stem。"""
    return data_catalog.parent_page_stem(stem)


def normalize_dataset_batch(raw_batch: str, stem: str) -> str:
    """兼容兜底：将 manifest.csv 的 batch 与文件名前缀归一化为跨 M1~M4 一致的试卷批次 ID。"""
    return data_catalog.normalize_legacy_batch(raw_batch, stem)


def _batch_date_rank(batch_id: str) -> int:
    s = str(batch_id or "").strip()
    m8 = _BATCH_DATE8_RE.match(s)
    if m8:
        return int(m8.group(1)) * 10
    mym = _BATCH_YM_RE.match(s)
    if mym:
        y, mo = int(mym.group(1)), int(mym.group(2))
        bonus = 1 if "_" in s else 0
        return (y * 10000 + mo * 100) * 10 + bonus
    return 0


def _strip_enc(name: str) -> str:
    return name[:-4] if name.lower().endswith(".enc") else name


def _is_cloud_image_file(p: Path) -> bool:
    if not p.is_file():
        return False
    base = _strip_enc(p.name)
    return Path(base).suffix.lower() in _IMAGE_EXTS


def _logical_stem(p: Path) -> str:
    return Path(_strip_enc(p.name)).stem


def _logical_mime(p: Path) -> str:
    ext = Path(_strip_enc(p.name)).suffix.lower()
    return _STATIC_MIME.get(ext) or mimetypes.guess_type(_strip_enc(p.name))[0] or "image/jpeg"


def _inject_cloud_shim(
    html: str,
    *,
    prefix: str,
    role: str,
    nickname: str,
    kind: str,
    crypto_enabled: bool = False,
    direct_only: bool = False,
    batch_label: str = "",
) -> str:
    """向原版 8904 / 8900 HTML 注入云端前缀配置与桥接脚本，并改写首屏静态标签路径。"""
    mount_cfg = {
        "prefix": prefix,
        "role": role,
        "nickname": nickname,
        "kind": kind,
        "lobbyUrl": "/",
        "cryptoEnabled": bool(crypto_enabled),
        "directOnly": bool(direct_only),
        "batchLabel": str(batch_label or ""),
    }
    shim_block = (
        "<script>window.__CLOUD_MOUNT__="
        + json.dumps(mount_cfg, ensure_ascii=False)
        + ";</script>\n"
        + '<script src="/cloud/static/cloud_crypto.js"></script>\n'
        + '<script src="/cloud/static/cloud_shim.js"></script>\n'
    )
    # 改写 HTML 静态资源路径，避免首屏加载走裸根路径被 404
    for attr in ("href", "src"):
        for sub in ("/static/", "/shared/", "/asset/"):
            html = html.replace(f'{attr}="{sub}', f'{attr}="{prefix}{sub}')
            html = html.replace(f"{attr}='{sub}", f"{attr}='{prefix}{sub}")
    if "</head>" in html:
        return html.replace("</head>", shim_block + "</head>", 1)
    return shim_block + html


class CloudReviewStore(ReviewStore):
    """云端 ReviewStore 子类：隔离 _resolve_root_dir 到云端数据根目录，并注入 VLM 预算守卫。"""

    def __init__(self, folder: Path, cloud_root: Path):
        self._cloud_root = Path(cloud_root).resolve()
        super().__init__(folder)

    def _resolve_root_dir(self) -> Path:
        return self._cloud_root


class CloudBatchReviewMount:
    """单个试卷批次的 8904 云端挂载上下文（完全复用原版 routes_get / routes_post）。"""

    def __init__(self, batch_id: str, rec_dir: Path, cloud_root: Path, auth_store: CloudAuthStore, lock_ttl: int = 300):
        self.batch_id = batch_id
        self.rec_dir = Path(rec_dir).resolve()
        self.cloud_root = Path(cloud_root).resolve()
        self.auth_store = auth_store
        self.store = CloudReviewStore(self.rec_dir, self.cloud_root)
        self.claims = ClaimManager(ttl_seconds=lock_ttl)
        self.bus = ReviewEventBus()
        self.ui_states: dict[str, dict] = {}
        self.ui_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.token = secrets.token_urlsafe(24)
        self.runtime_cfg = {"work_mode": self._detect_work_mode()}

    def _detect_work_mode(self) -> str:
        meta_p = self.rec_dir.parent / "cloud_batch_meta.json"
        if meta_p.is_file():
            try:
                m = json.loads(meta_p.read_text(encoding="utf-8"))
                wm = str(m.get("work_mode") or "").strip().lower()
                if wm in ("grading", "iteration"):
                    return wm
            except Exception:
                pass
        return "grading"

    def _serve_static(self, handler, base_dir: Path, rel: str):
        clean_rel = (rel or "").lstrip("/").replace("\\", "/")
        if not clean_rel or ".." in Path(clean_rel).parts:
            return handler.reply({"error": "文件不存在"}, 404)
        try:
            target = (base_dir / clean_rel).resolve()
        except OSError:
            return handler.reply({"error": "文件不存在"}, 404)
        if not target.is_relative_to(base_dir):
            return handler.reply({"error": "禁止访问"}, 403)
        ctype = _STATIC_MIME.get(target.suffix.lower())
        if not ctype or not target.is_file():
            return handler.reply({"error": "文件不存在"}, 404)
        return handler.reply(target.read_bytes(), content_type=ctype)

    def _load_grading_snapshot(self, result_obj=None, fb_obj=None):
        from engine.exam_schema import grade_batch, load_batch_schema

        sc = load_batch_schema(self.store.folder) or load_batch_schema(self.store.folder.parent)
        res = result_obj if isinstance(result_obj, dict) else _read_json_safe(self.store.folder / "results.json")
        fb = fb_obj if isinstance(fb_obj, dict) else self.store.read()
        return sc, grade_batch(res, fb, sc)

    def _latest_ui_state(self, client_id: str = "") -> dict:
        with self.ui_lock:
            now = time.time()
            stale = [k for k, v in self.ui_states.items() if now - float(v.get("_ts") or 0) > 600]
            for k in stale:
                self.ui_states.pop(k, None)
            if client_id and client_id in self.ui_states:
                return dict(self.ui_states[client_id])
            if not self.ui_states:
                return {}
            return dict(max(self.ui_states.values(), key=lambda x: float(x.get("_ts") or 0)))

    def _build_ctx(self, session: dict[str, Any]):
        role = session["role"]
        nickname = session["nickname"]

        def _reject_hub(handler, method: str, target_path: str, raw_body=None):
            return handler.reply({"ok": False, "cloud_mode": True, "error": "云端模式不提供本地 8888 AI 帮手"}, 404)

        return SimpleNamespace(
            store=self.store,
            claims=self.claims,
            bus=self.bus,
            ui_states=self.ui_states,
            ui_lock=self.ui_lock,
            stop_event=self.stop_event,
            runtime_cfg=self.runtime_cfg,
            token=self.token,
            template_path=REVIEW_DIR / "index.html",
            static_dir=(REVIEW_DIR / "static").resolve(),
            shared_dir=SHARED_DIR.resolve(),
            allow_sync_data=True,
            client_factory=build_cloud_vlm_client_factory(self.auth_store, role, nickname),
            hub_port=0,
            _serve_static_file=self._serve_static,
            _load_grading_snapshot=self._load_grading_snapshot,
            _is_loopback_cli=lambda _h: False,
            _proxy_hub=_reject_hub,
            _latest_ui_state=self._latest_ui_state,
        )

    def summary(self) -> dict[str, Any]:
        pages_total = 0
        pages_reviewed = 0
        try:
            res = _read_json_safe(self.store.folder / "results.json")
            pages = res.get("pages") or []
            pages_total = len(pages)
            fb_items = (self.store.read() or {}).get("items") or {}
            pages_reviewed = sum(1 for p in pages if fb_items.get(p.get("id"), {}).get("label"))
        except Exception:
            pass
        locks = self.claims.snapshot()
        lock_users = sorted({str(v.get("user") or "") for v in locks.values() if v.get("user")})
        return {
            "id": self.batch_id,
            "work_mode": self.runtime_cfg["work_mode"],
            "pages_total": pages_total,
            "pages_reviewed": pages_reviewed,
            "active_locks": len(locks),
            "lock_users": lock_users,
        }

    def handle_get(self, handler, subpath: str, session: dict[str, Any], *, direct_only: bool = False):
        parsed = urlparse(subpath)
        name = unquote(parsed.path) or "/"
        prefix = f"/r/{quote(self.batch_id, safe='')}"

        # 协作者禁止直接导出整批成绩 CSV（仅管理员可用）
        if name == "/api/grading.csv" and session["role"] != "admin":
            return handler.reply({"ok": False, "error": "仅管理员可导出整批成绩单"}, 403)

        # 云端屏蔽 8888 hub 代理，避免连接 127.0.0.1:8888
        if name == "/api/hub/events" or name.startswith("/api/hub/"):
            return handler.reply({"ok": False, "cloud_mode": True, "error": "云端模式未启用本地 8888 AI 帮手"}, 404)

        if name in ("/", ""):
            tpl = (REVIEW_DIR / "index.html").read_text(encoding="utf-8").replace("__TOKEN__", self.token)
            html = _inject_cloud_shim(
                tpl,
                prefix=prefix,
                role=session["role"],
                nickname=session["nickname"],
                kind="review",
                crypto_enabled=self.auth_store.is_crypto_enabled(),
                direct_only=direct_only,
            )
            return handler.reply(html.encode("utf-8"), content_type="text/html; charset=utf-8")

        # 透明加密与 WebP 加速：优先返回 .webp.enc / .enc（端侧解密，VPS 零明文），兼容明文 WebP/JPEG
        if name.startswith("/asset/"):
            rel = name.removeprefix("/asset/")
            accept = str(handler.headers.get("Accept") or "").lower()
            wants_webp = "image/webp" in accept
            rel_p = Path(rel)
            if rel.startswith("images/") and rel_p.suffix.lower() in _IMAGE_EXTS:
                enc_candidates: list[Path] = []
                if wants_webp and rel_p.suffix.lower() in (".jpg", ".jpeg", ".png"):
                    enc_candidates.append(self.store.folder / (str(rel_p.with_suffix(".webp")) + ".enc"))
                enc_candidates.append(self.store.folder / (rel + ".enc"))
                if not wants_webp:
                    enc_candidates.append(self.store.folder / (str(rel_p.with_suffix(".webp")) + ".enc"))
                for cand in enc_candidates:
                    try:
                        rc = cand.resolve()
                        if rc.is_relative_to(self.store.folder) and rc.is_file():
                            return handler.reply(
                                rc.read_bytes(),
                                content_type="application/octet-stream",
                                extra_headers=[("X-AG-Enc", "1"), ("X-AG-Mime", _logical_mime(rc))],
                            )
                    except OSError:
                        continue
            if wants_webp and rel.startswith("images/") and rel.lower().endswith((".jpg", ".jpeg")):
                webp_candidate = (self.store.folder / rel_p.with_suffix(".webp")).resolve()
                if webp_candidate.is_relative_to(self.store.folder) and webp_candidate.is_file():
                    return handler.reply(webp_candidate.read_bytes(), content_type="image/webp")

        orig_path = handler.path
        handler.path = subpath if subpath.startswith("/") else ("/" + subpath)
        try:
            return review_handle_get(handler, self._build_ctx(session))
        finally:
            handler.path = orig_path

    def handle_post(self, handler, subpath: str, session: dict[str, Any]):
        parsed = urlparse(subpath)
        name = unquote(parsed.path) or "/"

        if name.startswith("/api/hub/"):
            return handler.reply({"ok": False, "cloud_mode": True, "error": "云端模式未启用本地 8888 AI 帮手"}, 404)
        if name == "/api/work-mode" and session["role"] != "admin":
            return handler.reply({"ok": False, "error": "仅管理员可切换工作模式"}, 403)

        # 父框触发下级 API 标框前先走云端 VLM 角色权限与每日预算熔断
        if name == "/api/review/prelabel-child":
            ok, msg = self.auth_store.check_vlm_allowed(session["role"])
            if not ok:
                return handler.reply({"ok": False, "error": msg}, 403)
            vlm = self.auth_store.load_vlm_secret_config()
            # 通过线程安全锁注入临时环境变量供 training/vlm_box_infer.py 读取云端私密凭证
            return self._handle_prelabel_with_vlm_env(handler, subpath, session, vlm)

        orig_path = handler.path
        handler.path = subpath if subpath.startswith("/") else ("/" + subpath)
        try:
            return review_handle_post(handler, self._build_ctx(session))
        finally:
            handler.path = orig_path

    def _handle_prelabel_with_vlm_env(self, handler, subpath: str, session: dict[str, Any], vlm: dict[str, Any]):
        orig_path = handler.path
        handler.path = subpath if subpath.startswith("/") else ("/" + subpath)
        # 仅在服务端内存环境变量内短时注入，绝不落盘到仓库
        env_keys = ("AUTOGRADE_VLM_PROVIDER", "AUTOGRADE_VLM_BASE_URL", "AUTOGRADE_VLM_API_KEY", "AUTOGRADE_VLM_MODEL")
        prev = {k: os.environ.get(k) for k in env_keys}
        try:
            os.environ["AUTOGRADE_VLM_PROVIDER"] = str(vlm.get("provider") or "aliyun")
            os.environ["AUTOGRADE_VLM_BASE_URL"] = str(vlm.get("base_url") or "")
            os.environ["AUTOGRADE_VLM_API_KEY"] = str(vlm.get("api_key") or "")
            os.environ["AUTOGRADE_VLM_MODEL"] = str(vlm.get("model") or "")
            review_handle_post(handler, self._build_ctx(session))
            self.auth_store.record_vlm_usage(nickname=session["nickname"])
        finally:
            handler.path = orig_path
            for k, old_v in prev.items():
                if old_v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old_v


class CloudAnnotatorTaskMount:
    """单个训练任务（m1/m2/m3/m4）的 8900 独立线程安全挂载（彻底解决多用户切换任务冲突）。"""

    def __init__(self, task: str, data_root: Path, auth_store: CloudAuthStore, lock_ttl: int = 300):
        self.task = task
        self.data_root = Path(data_root).resolve()
        self.task_dir = (self.data_root / task).resolve()
        self.images_dir = self.task_dir / "images"
        self.previews_dir = self.task_dir / "previews"
        self.log_dir = self.task_dir / "log"
        self.rot_path = self.task_dir / "rotation.json"
        self.auth_store = auth_store
        self.claims = ClaimManager(ttl_seconds=lock_ttl)
        self._prog_lock = threading.RLock()
        self._rot_lock = threading.RLock()
        self._manifest_lock = threading.RLock()
        self._manifest_sig: tuple[float, float] | None = None
        self._task_manifest_map: dict[str, str] = {}
        self._m1_manifest_map: dict[str, str] = {}
        self._splits_lock = threading.RLock()
        self._splits_mtime: float = -1.0
        self._splits_map: dict[str, str] = {}
        self._edit_cache: dict[str, dict] = {}
        self.images_dir.mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        if not (self.task_dir / "progress.csv").is_file() and self._list_image_files():
            with self._prog_lock:
                events.rebuild_progress(self.task, data_root=self.data_root)

    @staticmethod
    def _read_manifest_batches(manifest_path: Path) -> dict[str, str]:
        if not manifest_path.is_file():
            return {}
        out: dict[str, str] = {}
        try:
            with manifest_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as f:
                for row in csv.DictReader(f):
                    nm = str(row.get("new_name") or "").strip()
                    bt = str(row.get("batch") or "").strip()
                    if nm and bt and bt != "duplicate":
                        out[nm] = bt
        except Exception:
            return {}
        return out

    def _ensure_manifest_maps(self) -> tuple[dict[str, str], dict[str, str]]:
        task_mf = self.task_dir / "manifest.csv"
        m1_mf = self.data_root / "m1" / "manifest.csv"
        t_mt = task_mf.stat().st_mtime if task_mf.is_file() else -1.0
        m1_mt = m1_mf.stat().st_mtime if m1_mf.is_file() else -1.0
        sig = (t_mt, m1_mt)
        with self._manifest_lock:
            if self._manifest_sig != sig:
                self._task_manifest_map = self._read_manifest_batches(task_mf)
                self._m1_manifest_map = self._task_manifest_map if self.task == "m1" else self._read_manifest_batches(m1_mf)
                self._manifest_sig = sig
            return self._task_manifest_map, self._m1_manifest_map

    def _ensure_splits_map(self) -> dict[str, str]:
        sp_path = self.task_dir / "splits.csv"
        mt = sp_path.stat().st_mtime if sp_path.is_file() else -1.0
        with self._splits_lock:
            if self._splits_mtime != mt:
                out: dict[str, str] = {}
                if sp_path.is_file():
                    try:
                        with sp_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as f:
                            for row in csv.DictReader(f):
                                nm = str(row.get("new_name") or "").strip()
                                sp = str(row.get("split") or "").strip().lower()
                                if nm and sp:
                                    out[nm] = sp
                    except Exception:
                        out = {}
                self._splits_map = out
                self._splits_mtime = mt
            return self._splits_map

    def batch_of_stem(self, stem: str) -> str:
        t_map, m1_map = self._ensure_manifest_maps()
        raw = t_map.get(stem) or m1_map.get(parent_page_stem(stem)) or ""
        return data_catalog.batch_of(stem, data_root=self.data_root, fallback_manifest_batch=raw)

    def subject_of_stem(self, stem: str) -> str:
        return data_catalog.subject_of(stem, data_root=self.data_root)

    def matches_scope(
        self,
        stem: str,
        batch_filter: str = "",
        subject_filter: str = "",
        allowed_stems: set[str] | None = None,
    ) -> bool:
        if allowed_stems is not None:
            return stem in allowed_stems
        bf = str(batch_filter or "").strip()
        sf = data_catalog.normalize_subject(subject_filter)
        if bf and self.batch_of_stem(stem) != bf:
            return False
        if sf and self.subject_of_stem(stem) != sf:
            return False
        return True

    def _list_image_files(
        self,
        batch_filter: str = "",
        subject_filter: str = "",
        range_start: int | None = None,
        range_end: int | None = None,
    ) -> list[tuple[str, Path]]:
        """返回按逻辑 stem 排序且去重的 (stem, Path) 列表；支持批次/学科过滤与 1-based 闭区间切片。"""
        if not self.images_dir.is_dir():
            return []
        by_stem: dict[str, Path] = {}
        for p in sorted(self.images_dir.iterdir()):
            if not _is_cloud_image_file(p):
                continue
            stem = _logical_stem(p)
            is_enc = p.name.lower().endswith(".enc")
            ext = Path(_strip_enc(p.name)).suffix.lower()
            prev = by_stem.get(stem)
            if prev is None or (is_enc and not prev.name.lower().endswith(".enc")) or ext == ".webp":
                by_stem[stem] = p
        items = sorted(by_stem.items(), key=lambda x: x[0])
        bf = str(batch_filter or "").strip()
        sf = data_catalog.normalize_subject(subject_filter)
        if bf or sf:
            items = [(s, p) for s, p in items if self.matches_scope(s, bf, sf)]
        if range_start is not None or range_end is not None:
            lo = max(0, (int(range_start) - 1)) if range_start else 0
            hi = int(range_end) if range_end else len(items)
            items = items[lo:hi]
        return items

    def _allowed_stems_set(
        self,
        batch_filter: str = "",
        subject_filter: str = "",
        range_start: int | None = None,
        range_end: int | None = None,
    ) -> set[str] | None:
        if range_start is None and range_end is None:
            return None
        return {
            s
            for s, _ in self._list_image_files(
                batch_filter=batch_filter,
                subject_filter=subject_filter,
                range_start=range_start,
                range_end=range_end,
            )
        }

    def has_batch(
        self,
        batch_filter: str,
        subject_filter: str = "",
        range_start: int | None = None,
        range_end: int | None = None,
    ) -> bool:
        bf = str(batch_filter or "").strip()
        sf = data_catalog.normalize_subject(subject_filter)
        if not bf and not sf and range_start is None and range_end is None:
            return bool(self._list_image_files())
        return bool(
            self._list_image_files(
                batch_filter=bf,
                subject_filter=sf,
                range_start=range_start,
                range_end=range_end,
            )
        )

    def _resolve_image_path(self, raw_name: str, accept_webp: bool) -> Path | None:
        clean = Path(unquote(raw_name)).name
        if not clean or clean in (".", ".."):
            return None
        stem = Path(_strip_enc(clean)).stem
        candidates: list[tuple[Path, Path]] = []
        # 优先使用轻量预览图（例如 m1 的 1600px WebP 密文预览，兼顾原图无损同步与网页秒开）
        if accept_webp and self.previews_dir.is_dir():
            candidates.append((self.previews_dir, self.previews_dir / f"{stem}.webp.enc"))
            candidates.append((self.previews_dir, self.previews_dir / f"{stem}.webp"))
        # 密文优先，随后兼容明文
        if accept_webp:
            candidates.extend([
                (self.images_dir, self.images_dir / f"{stem}.webp.enc"),
                (self.images_dir, self.images_dir / f"{stem}.jpg.enc"),
                (self.images_dir, self.images_dir / f"{stem}.jpeg.enc"),
                (self.images_dir, self.images_dir / f"{stem}.png.enc"),
                (self.images_dir, self.images_dir / f"{stem}.webp"),
                (self.images_dir, self.images_dir / clean),
                (self.images_dir, self.images_dir / f"{stem}.jpg"),
            ])
        else:
            candidates.extend([
                (self.images_dir, self.images_dir / f"{stem}.jpg.enc"),
                (self.images_dir, self.images_dir / f"{stem}.jpeg.enc"),
                (self.images_dir, self.images_dir / f"{stem}.png.enc"),
                (self.images_dir, self.images_dir / f"{stem}.webp.enc"),
                (self.images_dir, self.images_dir / clean),
                (self.images_dir, self.images_dir / f"{stem}.jpg"),
                (self.images_dir, self.images_dir / f"{stem}.webp"),
            ])
        for base, c in candidates:
            try:
                rc = c.resolve()
                if rc.is_relative_to(base.resolve()) and rc.is_file():
                    return rc
            except OSError:
                continue
        return None

    def _edit_of(self, stem: str) -> dict:
        if stem not in self._edit_cache:
            self._edit_cache[stem] = events.edit_stats(self.task, stem, data_root=self.data_root)
        return self._edit_cache[stem]

    def _invalidate(self, stem: str) -> None:
        self._edit_cache.pop(stem, None)

    def _load_rot(self) -> dict:
        with self._rot_lock:
            if self.rot_path.is_file():
                try:
                    return json.loads(self.rot_path.read_text(encoding="utf-8"))
                except Exception:
                    return {}
            return {}

    def _save_rot(self, d: dict) -> None:
        with self._rot_lock:
            tmp = self.rot_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self.rot_path)

    def _sync_progress(self, stem: str) -> None:
        with self._prog_lock:
            events.sync_progress(self.task, stem, data_root=self.data_root)

    def _claim_key(self, stem: str) -> str:
        return f"{self.task}::{stem}"

    def _locks_snapshot(
        self,
        batch_filter: str = "",
        subject_filter: str = "",
        allowed_stems: set[str] | None = None,
    ) -> dict[str, dict]:
        prefix = f"{self.task}::"
        out = {k[len(prefix):]: v for k, v in self.claims.snapshot().items() if k.startswith(prefix)}
        if allowed_stems is not None or batch_filter or subject_filter:
            out = {s: v for s, v in out.items() if self.matches_scope(s, batch_filter, subject_filter, allowed_stems=allowed_stems)}
        return out

    def summary(
        self,
        batch_filter: str = "",
        subject_filter: str = "",
        range_start: int | None = None,
        range_end: int | None = None,
    ) -> dict[str, Any]:
        bf = str(batch_filter or "").strip()
        sf = data_catalog.normalize_subject(subject_filter)
        imgs = self._list_image_files(
            batch_filter=bf,
            subject_filter=sf,
            range_start=range_start,
            range_end=range_end,
        )
        total = len(imgs)
        allowed_stems = {s for s, _ in imgs} if (range_start is not None or range_end is not None) else None
        by = events.read_progress(self.task, data_root=self.data_root) if total else {}
        sp_map = self._ensure_splits_map() if total else {}
        reviewed = 0
        special = 0
        pending = 0
        pending_eval = 0
        api_pending = 0
        for stem, _ in imgs:
            pr = by.get(stem, {})
            st = pr.get("status", "未标")
            if st == "特殊":
                special += 1
            elif st.startswith("已审-"):
                reviewed += 1
            else:
                pending += 1
                if sp_map.get(stem) in ("val", "test"):
                    pending_eval += 1
                if (pr.get("pred_source") or "").strip() == "vlm_api" and int(pr.get("boxes", "0") or 0) > 0:
                    api_pending += 1
        locks = self._locks_snapshot(batch_filter=bf, subject_filter=sf, allowed_stems=allowed_stems)
        lock_users = sorted({str(v.get("user") or "").strip() for v in locks.values() if v.get("user")})
        if bf and sf:
            tid = f"{self.task}@{bf}:{sf}"
        elif bf:
            tid = f"{self.task}@{bf}"
        else:
            tid = self.task
        out: dict[str, Any] = {
            "task": self.task,
            "target_id": tid,
            "batch_id": bf,
            "subject": sf,
            "display_name": data_catalog.batch_display_name(bf, data_root=self.data_root) if bf else "",
            "total": total,
            "reviewed": reviewed,
            "special": special,
            "pending": pending,
            "pending_eval": pending_eval,
            "pending_train": max(0, pending - pending_eval),
            "api_pending": api_pending,
            "active_locks": len(locks),
            "lock_users": lock_users,
            "first_stem": imgs[0][0] if imgs else "",
            "last_stem": imgs[-1][0] if imgs else "",
        }
        return out

    def batch_summaries(self) -> dict[str, dict[str, Any]]:
        """单次线性扫描统计本阶段下各试卷批次及各学科的进度与在线锁，供管理员查看与派发。"""
        imgs = self._list_image_files()
        if not imgs:
            return {}
        by = events.read_progress(self.task, data_root=self.data_root)
        sp_map = self._ensure_splits_map()
        locks = self._locks_snapshot()
        buckets: dict[str, dict[str, Any]] = {}
        for stem, img_p in imgs:
            bid = self.batch_of_stem(stem)
            subj = self.subject_of_stem(stem)
            b = buckets.get(bid)
            if b is None:
                b = {
                    "task": self.task,
                    "target_id": f"{self.task}@{bid}",
                    "batch_id": bid,
                    "total": 0,
                    "reviewed": 0,
                    "special": 0,
                    "pending": 0,
                    "pending_eval": 0,
                    "pending_train": 0,
                    "api_pending": 0,
                    "active_locks": 0,
                    "lock_users": set(),
                    "latest_mtime": 0.0,
                    "by_subject": {},
                }
                buckets[bid] = b
            sb = b["by_subject"].get(subj)
            if sb is None:
                sb = {
                    "task": self.task,
                    "target_id": f"{self.task}@{bid}:{subj}",
                    "batch_id": bid,
                    "subject": subj,
                    "total": 0,
                    "reviewed": 0,
                    "special": 0,
                    "pending": 0,
                    "pending_eval": 0,
                    "pending_train": 0,
                    "api_pending": 0,
                    "active_locks": 0,
                }
                b["by_subject"][subj] = sb
            b["total"] += 1
            sb["total"] += 1
            try:
                mt = float(img_p.stat().st_mtime)
                if mt > b["latest_mtime"]:
                    b["latest_mtime"] = mt
            except OSError:
                pass
            pr = by.get(stem, {})
            st = pr.get("status", "未标")
            if st == "特殊":
                b["special"] += 1
                sb["special"] += 1
            elif st.startswith("已审-"):
                b["reviewed"] += 1
                sb["reviewed"] += 1
            else:
                b["pending"] += 1
                sb["pending"] += 1
                if sp_map.get(stem) in ("val", "test"):
                    b["pending_eval"] += 1
                    sb["pending_eval"] += 1
                else:
                    b["pending_train"] += 1
                    sb["pending_train"] += 1
                if (pr.get("pred_source") or "").strip() == "vlm_api" and int(pr.get("boxes", "0") or 0) > 0:
                    b["api_pending"] += 1
                    sb["api_pending"] += 1
            lk = locks.get(stem)
            if lk:
                b["active_locks"] += 1
                sb["active_locks"] += 1
                u = str(lk.get("user") or "").strip()
                if u:
                    b["lock_users"].add(u)
        for b in buckets.values():
            b["lock_users"] = sorted(b["lock_users"])
        return buckets

    def _api_stats(
        self,
        batch_filter: str = "",
        subject_filter: str = "",
        range_start: int | None = None,
        range_end: int | None = None,
    ) -> dict:
        by = events.read_progress(self.task, data_root=self.data_root)
        counts = {"correct": 0, "fixed": 0, "special": 0, "pending": 0, "api_pending": 0}
        edits = {"moved": 0, "added": 0, "deleted": 0, "total": 0}
        for stem, _ in self._list_image_files(
            batch_filter=batch_filter,
            subject_filter=subject_filter,
            range_start=range_start,
            range_end=range_end,
        ):
            pr = by.get(stem, {})
            status = pr.get("status", "未标")
            if status == "特殊":
                counts["special"] += 1
            elif status.startswith("已审-"):
                counts["fixed" if status == "已审-修正" else "correct"] += 1
            else:
                counts["pending"] += 1
                if (pr.get("pred_source") or "").strip() == "vlm_api" and int(pr.get("boxes", "0") or 0) > 0:
                    counts["api_pending"] += 1
            e = self._edit_of(stem)
            for k in ("moved", "added", "deleted", "total"):
                edits[k] += e.get(k, 0)
        return {"counts": counts, "edits": edits}

    def _api_list(
        self,
        batch_filter: str = "",
        subject_filter: str = "",
        range_start: int | None = None,
        range_end: int | None = None,
    ) -> dict:
        by = events.read_progress(self.task, data_root=self.data_root)
        rot = self._load_rot()
        imgs = self._list_image_files(
            batch_filter=batch_filter,
            subject_filter=subject_filter,
            range_start=range_start,
            range_end=range_end,
        )
        allowed_stems = {s for s, _ in imgs} if (range_start is not None or range_end is not None) else None
        locks = self._locks_snapshot(batch_filter=batch_filter, subject_filter=subject_filter, allowed_stems=allowed_stems)
        items = []
        for stem, img_p in imgs:
            pr = by.get(stem, {})
            status = pr.get("status", "未标")
            lk = locks.get(stem)
            items.append({
                "name": stem + ".jpg",
                "stem": stem,
                "subject": self.subject_of_stem(stem),
                "boxes": int(pr.get("boxes", "0") or 0),
                "mtime": int(img_p.stat().st_mtime),
                "reviewed": status.startswith("已审-"),
                "status": status,
                "pred_source": (pr.get("pred_source") or "").strip(),
                "review_count": int(pr.get("review_count", "0") or 0),
                "last_review": pr.get("last_review", ""),
                "reviewer": pr.get("reviewer", ""),
                "locked_by": lk["user"] if lk else "",
                "locked_client": lk["client_id"] if lk else "",
                "edit": self._edit_of(stem),
                "rotation": int(rot.get(stem, 0) or 0),
                "special": status == "特殊",
                "note": pr.get("note", ""),
            })
        counts = {"correct": 0, "fixed": 0, "special": 0, "pending": 0, "api_pending": 0}
        edits = {"moved": 0, "added": 0, "deleted": 0, "total": 0}
        for x in items:
            if x["special"]:
                counts["special"] += 1
            elif x["reviewed"]:
                counts["fixed" if x["status"] == "已审-修正" else "correct"] += 1
            else:
                counts["pending"] += 1
                if x.get("pred_source") == "vlm_api" and int(x.get("boxes") or 0) > 0:
                    counts["api_pending"] += 1
            for k in ("moved", "added", "deleted", "total"):
                edits[k] += x["edit"].get(k, 0)
        return {
            "data": self.task,
            "batch_filter": batch_filter,
            "subject_filter": subject_filter,
            "total": len(items),
            "reviewed": sum(1 for x in items if x["reviewed"]),
            "special": counts["special"],
            "counts": counts,
            "edits": edits,
            "locks": locks,
            "items": items,
        }

    def gallery_items(self, batch_id: str, subject_filter: str = "") -> list[dict[str, Any]]:
        """管理员纯净看图列表：结合总表元数据与进度，不含标框渲染，附 8900 直达链接。"""
        bf = str(batch_id or "").strip()
        sf = data_catalog.normalize_subject(subject_filter)
        by = events.read_progress(self.task, data_root=self.data_root)
        rot = self._load_rot()
        cat = data_catalog.load_catalog(self.data_root)
        enc_bid = quote(bf, safe="")
        out: list[dict[str, Any]] = []
        for stem, img_p in self._list_image_files(batch_filter=bf, subject_filter=sf):
            pr = by.get(stem, {})
            status = pr.get("status", "未标")
            par = parent_page_stem(stem)
            cr = cat.get(par, {})
            subj = self.subject_of_stem(stem)
            enc_stem = quote(stem, safe="")
            target_scope = f"{self.task}@{bf}"
            out.append({
                "stem": stem,
                "parent": par,
                "subject": subj,
                "status": status,
                "reviewed": status.startswith("已审-"),
                "special": status == "特殊",
                "boxes": int(pr.get("boxes", "0") or 0),
                "rotation": int(rot.get(stem, 0) or 0),
                "captured_at": cr.get("采集时间", ""),
                "ingested_at": cr.get("入库时间", ""),
                "source_type": cr.get("来源方式", ""),
                "session": cr.get("扫描小节", ""),
                "side": cr.get("正反面", ""),
                "width": int(cr["宽"]) if str(cr.get("宽", "")).isdigit() else 0,
                "height": int(cr["高"]) if str(cr.get("高", "")).isdigit() else 0,
                "duplicate_of": cr.get("重复于", ""),
                "orig_name": cr.get("原图名", ""),
                "note": cr.get("备注", "") or pr.get("note", ""),
                "preview_url": f"/api/cloud/gallery/{enc_bid}/img/{enc_stem}?stage={self.task}",
                "full_url": f"/api/cloud/gallery/{enc_bid}/img/{enc_stem}?stage={self.task}&full=1",
                "annotator_url": f"/a/{quote(target_scope, safe='')}/?stem={enc_stem}",
            })
        return out

    def serve_gallery_image(self, handler, batch_id: str, raw_stem: str, *, full: bool = False):
        """为管理员纯净看图提供密文预览图或无损原图（严格校验归属批次）。"""
        bf = str(batch_id or "").strip()
        clean = Path(unquote(raw_stem)).name
        stem = Path(_strip_enc(clean)).stem
        if not stem or (bf and self.batch_of_stem(stem) != bf):
            return handler.reply({"ok": False, "error": "该图片不属于当前批次"}, 403)
        img_p: Path | None = None
        if full:
            for cand in (
                self.images_dir / f"{stem}.jpg.enc",
                self.images_dir / f"{stem}.jpeg.enc",
                self.images_dir / f"{stem}.png.enc",
                self.images_dir / f"{stem}.webp.enc",
                self.images_dir / f"{stem}.jpg",
                self.images_dir / f"{stem}.jpeg",
                self.images_dir / f"{stem}.png",
                self.images_dir / f"{stem}.webp",
            ):
                try:
                    rc = cand.resolve()
                    if rc.is_relative_to(self.images_dir.resolve()) and rc.is_file():
                        img_p = rc
                        break
                except OSError:
                    continue
        if img_p is None:
            img_p = self._resolve_image_path(stem + ".jpg", accept_webp=True)
        if img_p is None:
            return handler.reply({"ok": False, "error": "图片不存在"}, 404)
        if img_p.name.lower().endswith(".enc"):
            return handler.reply(
                img_p.read_bytes(),
                content_type="application/octet-stream",
                extra_headers=[("X-AG-Enc", "1"), ("X-AG-Mime", _logical_mime(img_p))],
            )
        return handler.reply(img_p.read_bytes(), content_type=_logical_mime(img_p))

    def handle_get(
        self,
        handler,
        subpath: str,
        session: dict[str, Any],
        *,
        direct_only: bool = False,
        batch_filter: str = "",
        subject_filter: str = "",
        mount_id: str = "",
        range_start: int | None = None,
        range_end: int | None = None,
        custom_label: str = "",
    ):
        u = urlparse(subpath)
        path = unquote(u.path) or "/"
        bf = str(batch_filter or "").strip()
        sf = data_catalog.normalize_subject(subject_filter)
        default_mid = f"{self.task}@{bf}:{sf}" if (bf and sf) else (f"{self.task}@{bf}" if bf else self.task)
        eff_mount_id = str(mount_id or "").strip() or default_mid
        prefix = f"/a/{quote(eff_mount_id, safe='')}"
        allowed_stems = self._allowed_stems_set(bf, sf, range_start=range_start, range_end=range_end)
        if custom_label:
            batch_label = custom_label
        elif bf and sf:
            batch_label = f"{bf} · {sf} · {self.task.upper()}"
        elif bf:
            batch_label = f"{bf} · {self.task.upper()}"
        else:
            batch_label = ""
        scoped = bool(bf or sf or allowed_stems is not None)

        if path in ("/", "", "/index.html"):
            tpl = (ANNOTATOR_DIR / "index.html").read_text(encoding="utf-8")
            html = _inject_cloud_shim(
                tpl,
                prefix=prefix,
                role=session["role"],
                nickname=session["nickname"],
                kind="annotator",
                crypto_enabled=self.auth_store.is_crypto_enabled(),
                direct_only=direct_only,
                batch_label=batch_label,
            )
            return handler.reply(html.encode("utf-8"), content_type="text/html; charset=utf-8")

        if path.startswith("/shared/"):
            rel = path.removeprefix("/shared/").lstrip("/")
            if not rel or ".." in Path(rel).parts:
                return handler.reply({"error": "文件不存在"}, 404)
            p = (SHARED_DIR / rel).resolve()
            if not p.is_relative_to(SHARED_DIR.resolve()) or not p.is_file():
                return handler.reply({"error": "文件不存在"}, 404)
            ctype = _STATIC_MIME.get(p.suffix.lower(), "application/octet-stream")
            return handler.reply(p.read_bytes(), content_type=ctype)

        if path == "/api/datasets":
            out = []
            if scoped:
                out.append({"name": eff_mount_id, "current": True})
            else:
                for t in DEFAULT_TASKS:
                    if not self.auth_store.is_task_allowed(session, t):
                        continue
                    img_dir = self.data_root / t / "images"
                    if img_dir.is_dir() and any(_is_cloud_image_file(f) for f in img_dir.iterdir()):
                        out.append({"name": t, "current": t == self.task})
            return handler.reply({"datasets": out, "current": eff_mount_id, "default_user_name": session["nickname"]})

        if path == "/api/list":
            return handler.reply(self._api_list(batch_filter=bf, subject_filter=sf, range_start=range_start, range_end=range_end))
        if path == "/api/stats":
            return handler.reply(self._api_stats(batch_filter=bf, subject_filter=sf, range_start=range_start, range_end=range_end))
        if path == "/api/locks":
            return handler.reply({"ok": True, "locks": self._locks_snapshot(batch_filter=bf, subject_filter=sf, allowed_stems=allowed_stems)})

        if path == "/api/label":
            q = parse_qs(u.query)
            stem = (q.get("stem") or [""])[0]
            if scoped and not self.matches_scope(stem, bf, sf, allowed_stems=allowed_stems):
                return handler.reply({"ok": False, "error": "该图片不属于当前分配的任务范围"}, 403)
            img_p = self._resolve_image_path(stem + ".jpg", accept_webp=True)
            if img_p is None:
                return handler.reply({"error": "图片不存在"}, 404)
            st = events.load_state(self.task, stem, data_root=self.data_root)
            pred_event = next(
                (e for e in reversed(events.read_events(self.task, stem, data_root=self.data_root))
                 if e.get("事件") == "预标注" or e.get("e") == "pred"),
                {},
            )
            return handler.reply({
                "stem": stem,
                "file": stem + ".jpg",
                "text": events.to_text(st["boxes"]),
                "reviewed": st["reviewed"],
                "special": st["special"],
                "review_count": st["review_count"],
                "last_review": st["reviewed_at"],
                "rotation": st["rotation"],
                "note": st["note"],
                "prediction_source": st.get("pred_source") or pred_event.get("来源", pred_event.get("source", "")),
                "prediction_model": pred_event.get("模型", pred_event.get("model", "未记录")),
                "prediction_time": pred_event.get("时间", pred_event.get("t", "")),
            })

        if path.startswith("/img/"):
            raw_name = path.removeprefix("/img/")
            clean_stem = Path(_strip_enc(Path(unquote(raw_name)).name)).stem
            if scoped and not self.matches_scope(clean_stem, bf, sf, allowed_stems=allowed_stems):
                return handler.reply({"ok": False, "error": "该图片不属于当前分配的任务范围"}, 403)
            accept_webp = "image/webp" in str(handler.headers.get("Accept") or "").lower()
            img_p = self._resolve_image_path(raw_name, accept_webp=accept_webp)
            if img_p is None:
                return handler.reply({"error": "图片不存在"}, 404)
            if img_p.name.lower().endswith(".enc"):
                return handler.reply(
                    img_p.read_bytes(),
                    content_type="application/octet-stream",
                    extra_headers=[("X-AG-Enc", "1"), ("X-AG-Mime", _logical_mime(img_p))],
                )
            ctype = _logical_mime(img_p)
            return handler.reply(img_p.read_bytes(), content_type=ctype)

        return handler.reply({"error": "接口不存在"}, 404)

    def handle_post(
        self,
        handler,
        subpath: str,
        session: dict[str, Any],
        *,
        batch_filter: str = "",
        subject_filter: str = "",
        range_start: int | None = None,
        range_end: int | None = None,
    ):
        u = urlparse(subpath)
        path = unquote(u.path) or "/"
        bf = str(batch_filter or "").strip()
        sf = data_catalog.normalize_subject(subject_filter)
        allowed_stems = self._allowed_stems_set(bf, sf, range_start=range_start, range_end=range_end)
        scoped = bool(bf or sf or allowed_stems is not None)
        try:
            length = int(handler.headers.get("Content-Length", "0"))
            if length < 0 or length > 2_000_000:
                return handler.reply({"ok": False, "error": "请求体积不合法"}, 400)
            raw = handler.rfile.read(length).decode("utf-8") if length else ""
            body = json.loads(raw) if raw.strip() else {}
            if not isinstance(body, dict):
                return handler.reply({"ok": False, "error": "JSON 请求体格式错误"}, 400)
        except Exception as exc:
            return handler.reply({"ok": False, "error": str(exc)}, 400)

        default_user = session["nickname"]

        if path == "/api/claim":
            client_id = str(body.get("client_id") or "").strip()
            user = str(body.get("user") or default_user).strip() or default_user
            exclude = [self._claim_key(s) for s in (body.get("exclude") or [])]
            with self._prog_lock:
                by = events.read_progress(self.task, data_root=self.data_root)
                stems = [
                    s
                    for s, _ in self._list_image_files(
                        batch_filter=bf,
                        subject_filter=sf,
                        range_start=range_start,
                        range_end=range_end,
                    )
                ]
                candidates = [self._claim_key(s) for s in stems]

                def is_done(k):
                    s = k.split("::", 1)[1]
                    st_str = (by.get(s) or {}).get("status", "未标")
                    return st_str == "特殊" or st_str.startswith("已审-")

                res = self.claims.claim_next(client_id, user, candidates, is_done, exclude=exclude)
            if res.get("key"):
                stem = res["key"].split("::", 1)[1]
                return handler.reply({
                    "ok": True,
                    "stem": stem,
                    "user": res["user"],
                    "ttl": res["ttl"],
                    "remaining_pending": res.get("remaining_pending", 0),
                    "locks": self._locks_snapshot(batch_filter=bf, subject_filter=sf, allowed_stems=allowed_stems),
                })
            return handler.reply({
                "ok": True,
                "stem": None,
                "reason": res.get("reason", "all_done"),
                "remaining_pending": res.get("remaining_pending", 0),
                "locked_by_others": res.get("locked_by_others", 0),
                "locks": self._locks_snapshot(batch_filter=bf, subject_filter=sf, allowed_stems=allowed_stems),
            })

        if path == "/api/acquire":
            stem = str(body.get("stem") or "").strip()
            if scoped and not self.matches_scope(stem, bf, sf, allowed_stems=allowed_stems):
                return handler.reply({"ok": False, "error": "该图片不属于当前分配的任务范围"}, 403)
            client_id = str(body.get("client_id") or "").strip()
            user = str(body.get("user") or default_user).strip() or default_user
            force = bool(body.get("force", False))
            res = self.claims.acquire(self._claim_key(stem), client_id, user, force=force)
            res["locks"] = self._locks_snapshot(batch_filter=bf, subject_filter=sf, allowed_stems=allowed_stems)
            return handler.reply(res, 200 if res.get("ok") else 409)

        if path == "/api/heartbeat":
            stem = str(body.get("stem") or "").strip()
            if scoped and not self.matches_scope(stem, bf, sf, allowed_stems=allowed_stems):
                return handler.reply({"ok": False, "error": "该图片不属于当前分配的任务范围"}, 403)
            client_id = str(body.get("client_id") or "").strip()
            user = str(body.get("user") or default_user).strip() or default_user
            res = self.claims.heartbeat(self._claim_key(stem), client_id, user)
            res["locks"] = self._locks_snapshot(batch_filter=bf, subject_filter=sf, allowed_stems=allowed_stems)
            return handler.reply(res)

        if path == "/api/release":
            client_id = str(body.get("client_id") or "").strip()
            stem = body.get("stem")
            if stem and scoped and not self.matches_scope(str(stem).strip(), bf, sf, allowed_stems=allowed_stems):
                return handler.reply({"ok": False, "error": "该图片不属于当前分配的任务范围"}, 403)
            res = self.claims.release(client_id, self._claim_key(stem) if stem else None)
            return handler.reply(res)

        if path == "/api/switch":
            target = str(body.get("name") or "").strip()
            if not self.auth_store.is_task_allowed(session, target):
                return handler.reply({"ok": False, "error": "无权切换至该数据集"}, 403)
            return handler.reply({"ok": True, "redirect": f"/a/{quote(target, safe='')}/"})

        if path == "/api/review":
            stem = str(body.get("stem") or "").strip()
            if scoped and not self.matches_scope(stem, bf, sf, allowed_stems=allowed_stems):
                return handler.reply({"ok": False, "error": "该图片不属于当前分配的任务范围"}, 403)
            if self._resolve_image_path(stem + ".jpg", accept_webp=True) is None:
                return handler.reply({"error": "图片不存在，无法审核"}, 409)
            boxes = events.from_text(body.get("text", ""))
            reviewer = str(body.get("reviewer") or default_user).strip() or default_user
            client_id = str(body.get("client_id") or "").strip()
            ev_data = {"e": "review", "boxes": boxes, "reviewer": reviewer}
            ev = events.append_event(self.task, stem, ev_data, data_root=self.data_root)
            self._sync_progress(stem)
            self._invalidate(stem)
            if client_id:
                self.claims.release(client_id, self._claim_key(stem))
            st = events.load_state(self.task, stem, data_root=self.data_root)
            return handler.reply({
                "ok": True,
                "unchanged": ev is None,
                "review_count": st["review_count"],
                "last_review": st["reviewed_at"],
                "reviewer": st.get("reviewer", ""),
                "status": events.status_of(st, len(st["boxes"])),
                "edit": self._edit_of(stem),
            })

        if path == "/api/special":
            stem = str(body.get("stem") or "").strip()
            if scoped and not self.matches_scope(stem, bf, sf, allowed_stems=allowed_stems):
                return handler.reply({"ok": False, "error": "该图片不属于当前分配的任务范围"}, 403)
            note = str(body.get("note") or "").strip()
            if not note:
                return handler.reply({"error": "请填写特殊原因"}, 400)
            reviewer = str(body.get("reviewer") or default_user).strip() or default_user
            client_id = str(body.get("client_id") or "").strip()
            ev: dict[str, Any] = {"e": "special", "note": note, "reviewer": reviewer}
            if "text" in body:
                ev["boxes"] = events.from_text(body["text"])
            events.append_event(self.task, stem, ev, data_root=self.data_root)
            self._sync_progress(stem)
            self._invalidate(stem)
            if client_id:
                self.claims.release(client_id, self._claim_key(stem))
            return handler.reply({"ok": True})

        if path == "/api/unreview":
            stem = str(body.get("stem") or "").strip()
            if scoped and not self.matches_scope(stem, bf, sf, allowed_stems=allowed_stems):
                return handler.reply({"ok": False, "error": "该图片不属于当前分配的任务范围"}, 403)
            st = events.load_state(self.task, stem, data_root=self.data_root)
            events.append_event(self.task, stem, {"e": "unreview", "n": st["review_count"]}, data_root=self.data_root)
            self._sync_progress(stem)
            self._invalidate(stem)
            return handler.reply({"ok": True})

        if path == "/api/rotate":
            stem = str(body.get("stem") or "").strip()
            if scoped and not self.matches_scope(stem, bf, sf, allowed_stems=allowed_stems):
                return handler.reply({"ok": False, "error": "该图片不属于当前分配的任务范围"}, 403)
            deg = int(body.get("rotation", 0)) % 360
            events.append_event(self.task, stem, {"e": "rotate", "deg": deg}, data_root=self.data_root)
            rot = self._load_rot()
            rot[stem] = deg
            self._save_rot(rot)
            self._invalidate(stem)
            return handler.reply({"ok": True, "rotation": deg})

        return handler.reply({"error": "接口不存在"}, 404)


class CloudMountRegistry:
    """按需发现并缓存云端批次（8904）与训练任务（8900）挂载实例。"""

    def __init__(self, cloud_root: Path, auth_store: CloudAuthStore, lock_ttl: int = 300):
        self.cloud_root = Path(cloud_root).resolve()
        self.batches_dir = self.cloud_root / "batches"
        self.data_dir = self.cloud_root / "data"
        self.auth_store = auth_store
        self.lock_ttl = lock_ttl
        self._lock = threading.RLock()
        self._reviews: dict[str, CloudBatchReviewMount] = {}
        self._annotators: dict[str, CloudAnnotatorTaskMount] = {}
        self.batches_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def _resolve_rec_dir(self, batch_id: str) -> Path | None:
        if not is_safe_segment(batch_id):
            return None
        bdir = (self.batches_dir / batch_id).resolve()
        if not bdir.is_relative_to(self.batches_dir):
            return None
        rec = bdir / "recognized"
        if (rec / "manifest.json").is_file() and (rec / "results.json").is_file():
            return rec
        if (bdir / "manifest.json").is_file() and (bdir / "results.json").is_file():
            return bdir
        return None

    def get_review_mount(self, batch_id: str) -> CloudBatchReviewMount | None:
        rec = self._resolve_rec_dir(batch_id)
        if rec is None:
            return None
        with self._lock:
            existing = self._reviews.get(batch_id)
            if existing is not None and existing.rec_dir == rec:
                return existing
            mount = CloudBatchReviewMount(batch_id, rec, self.cloud_root, self.auth_store, lock_ttl=self.lock_ttl)
            self._reviews[batch_id] = mount
            return mount

    def get_annotator_mount(self, task: str) -> CloudAnnotatorTaskMount | None:
        if task not in DEFAULT_TASKS:
            return None
        img_dir = self.data_dir / task / "images"
        if not img_dir.is_dir():
            return None
        has_img = any(_is_cloud_image_file(p) for p in img_dir.iterdir())
        if not has_img:
            return None
        with self._lock:
            existing = self._annotators.get(task)
            if existing is not None:
                return existing
            mount = CloudAnnotatorTaskMount(task, self.data_dir, self.auth_store, lock_ttl=self.lock_ttl)
            self._annotators[task] = mount
            return mount

    def resolve_annotator_target_full(self, target_id: str) -> tuple[CloudAnnotatorTaskMount | None, str, str]:
        """解析整库('m1')、批次切片('m1@B003')或批次×学科切片('m1@B003:政治')，验证目标存在且非空。"""
        stage, batch_filter, subject_filter = parse_task_target_full(target_id)
        if not stage:
            return None, "", ""
        mount = self.get_annotator_mount(stage)
        if mount is None:
            return None, "", ""
        if (batch_filter or subject_filter) and not mount.has_batch(batch_filter, subject_filter):
            return None, "", ""
        return mount, batch_filter, subject_filter

    def resolve_annotator_mount_scope(
        self,
        target_id: str,
    ) -> tuple[CloudAnnotatorTaskMount | None, str, str, int | None, int | None, str]:
        """统一解析常规切片或独立派发工单('asg:<id>')，返回 (mount, batch, subject, range_start, range_end, label)。"""
        aid = parse_assignment_target(target_id)
        if aid:
            asg = self.auth_store.get_assignment(aid)
            if not asg or asg.get("kind") != "task":
                return None, "", "", None, None, ""
            stage, bf, sf = parse_task_target_full(str(asg.get("target_id") or ""))
            if not stage:
                return None, "", "", None, None, ""
            mount = self.get_annotator_mount(stage)
            if mount is None:
                return None, "", "", None, None, ""
            rs = asg.get("range_start")
            re_ = asg.get("range_end")
            if not mount.has_batch(bf, sf, range_start=rs, range_end=re_):
                return None, "", "", None, None, ""
            parts: list[str] = []
            if bf:
                parts.append(bf)
            if sf:
                parts.append(sf)
            parts.append(stage.upper())
            if rs or re_:
                parts.append(f"#{rs or 1}~{re_ or '末'}")
            if asg.get("assignee"):
                parts.append(str(asg["assignee"]))
            return mount, bf, sf, rs, re_, " · ".join(parts)

        mount, bf, sf = self.resolve_annotator_target_full(target_id)
        if mount is None:
            return None, "", "", None, None, ""
        return mount, bf, sf, None, None, ""

    def scope_preview(
        self,
        stage: str,
        *,
        batch_filter: str = "",
        subject_filter: str = "",
        range_start: Any = None,
        range_end: Any = None,
    ) -> dict[str, Any]:
        """实时预览指定 (阶段, 批次, 学科, 编号区间) 对应的样本数量、待审数与首尾图名。"""
        st_key = str(stage or "").strip().lower()
        bf = str(batch_filter or "").strip()
        sf = data_catalog.normalize_subject(subject_filter)
        rs, re_ = normalize_index_range(range_start, range_end)
        mount = self.get_annotator_mount(st_key)
        if mount is None:
            return {
                "ok": True,
                "exists": False,
                "stage": st_key,
                "batch_id": bf,
                "subject": sf,
                "total_in_scope": 0,
                "range_total": 0,
                "range_reviewed": 0,
                "range_pending": 0,
                "range_special": 0,
                "pending_eval": 0,
                "pending_train": 0,
                "first_stem": "",
                "last_stem": "",
                "suggested_next_start": 1,
            }
        full_sum = mount.summary(batch_filter=bf, subject_filter=sf)
        total_in_scope = int(full_sum["total"])
        rng_sum = (
            mount.summary(batch_filter=bf, subject_filter=sf, range_start=rs, range_end=re_)
            if (rs is not None or re_ is not None)
            else full_sum
        )
        # 计算同目标上现有活跃区间派发的最大结束序号，方便一键续接下一段
        target_id = f"{st_key}@{bf}:{sf}" if (bf and sf) else (f"{st_key}@{bf}" if bf else st_key)
        max_end = 0
        for rec in self.auth_store.list_assignments_meta():
            if rec.get("kind") == "task" and rec.get("target_id") == target_id and rec.get("range_end"):
                max_end = max(max_end, int(rec["range_end"]))
        next_start = (max_end + 1) if (max_end > 0 and max_end < total_in_scope) else 1
        return {
            "ok": True,
            "exists": total_in_scope > 0,
            "stage": st_key,
            "batch_id": bf,
            "subject": sf,
            "target_id": target_id,
            "total_in_scope": total_in_scope,
            "range_start": rs,
            "range_end": re_,
            "range_total": int(rng_sum["total"]),
            "range_reviewed": int(rng_sum["reviewed"]),
            "range_pending": int(rng_sum["pending"]),
            "range_special": int(rng_sum["special"]),
            "pending_eval": int(rng_sum.get("pending_eval") or 0),
            "pending_train": int(rng_sum.get("pending_train") or 0),
            "first_stem": str(rng_sum.get("first_stem") or ""),
            "last_stem": str(rng_sum.get("last_stem") or ""),
            "suggested_next_start": next_start,
        }

    def list_assignments(self, role_or_sess: str | dict[str, Any]) -> list[dict[str, Any]]:
        """管理员查看全部活跃的独立派发工单，附带实时进度、在线锁与首尾图名。"""
        role = str(role_or_sess.get("role") or "") if isinstance(role_or_sess, dict) else str(role_or_sess or "")
        if role != "admin":
            return []
        out: list[dict[str, Any]] = []
        for rec in self.auth_store.list_assignments_meta():
            aid = rec["id"]
            kind = rec["kind"]
            tid = rec["target_id"]
            rs = rec.get("range_start")
            re_ = rec.get("range_end")
            item = dict(rec)
            if kind == "task":
                stage, bf, sf = parse_task_target_full(tid)
                mount = self.get_annotator_mount(stage) if stage else None
                item["stage"] = stage
                item["batch_id"] = bf
                item["subject"] = sf
                item["batch_display_name"] = data_catalog.batch_display_name(bf, data_root=self.data_dir) if bf else "全库"
                item["mount_url"] = f"/a/{quote('asg:' + aid, safe='')}/"
                if mount is not None:
                    sm = mount.summary(batch_filter=bf, subject_filter=sf, range_start=rs, range_end=re_)
                    item["total"] = sm["total"]
                    item["reviewed"] = sm["reviewed"]
                    item["special"] = sm["special"]
                    item["pending"] = sm["pending"]
                    item["active_locks"] = sm["active_locks"]
                    item["lock_users"] = sm.get("lock_users") or []
                    item["first_stem"] = sm.get("first_stem") or ""
                    item["last_stem"] = sm.get("last_stem") or ""
                else:
                    item.update({"total": 0, "reviewed": 0, "special": 0, "pending": 0, "active_locks": 0, "lock_users": [], "first_stem": "", "last_stem": ""})
            else:
                mount = self.get_review_mount(tid)
                item["stage"] = "review"
                item["batch_id"] = tid
                item["subject"] = ""
                item["batch_display_name"] = tid
                item["mount_url"] = f"/r/{quote(tid, safe='')}/"
                if mount is not None:
                    sm = mount.summary()
                    item["total"] = sm["pages_total"]
                    item["reviewed"] = sm["pages_reviewed"]
                    item["special"] = 0
                    item["pending"] = max(0, sm["pages_total"] - sm["pages_reviewed"])
                    item["active_locks"] = sm["active_locks"]
                    item["lock_users"] = sm.get("lock_users") or []
                else:
                    item.update({"total": 0, "reviewed": 0, "special": 0, "pending": 0, "active_locks": 0, "lock_users": []})
            out.append(item)
        return out

    def resolve_annotator_target(self, target_id: str) -> tuple[CloudAnnotatorTaskMount | None, str]:
        """兼容旧两元组接口：返回 `(mount, batch_or_batch_colon_subject)`。"""
        mount, bf, sf = self.resolve_annotator_target_full(target_id)
        if mount is None:
            return None, ""
        return mount, (f"{bf}:{sf}" if (bf and sf) else bf)

    def list_batches(self, role_or_sess: str | dict[str, Any]) -> list[dict[str, Any]]:
        role = str(role_or_sess.get("role") or "") if isinstance(role_or_sess, dict) else str(role_or_sess or "")
        st = self.auth_store.load_state()
        pub = set(st.get("published_batches") or [])
        tc_meta = self.auth_store.list_task_codes_meta() if role == "admin" else {}
        out = []
        if self.batches_dir.is_dir():
            for child in sorted(self.batches_dir.iterdir()):
                if not child.is_dir() or child.name.startswith("_"):
                    continue
                bid = child.name
                if not self.auth_store.is_batch_allowed(role_or_sess, bid):
                    continue
                mount = self.get_review_mount(bid)
                if mount is None:
                    continue
                info = mount.summary()
                info["published"] = bid in pub
                if role == "admin":
                    tc = tc_meta.get(f"batch:{bid}")
                    info["task_code"] = tc if (tc and tc.get("enabled")) else None
                out.append(info)
        return out

    def list_tasks(self, role_or_sess: str | dict[str, Any]) -> list[dict[str, Any]]:
        role = str(role_or_sess.get("role") or "") if isinstance(role_or_sess, dict) else str(role_or_sess or "")
        sk = str(role_or_sess.get("scope_kind") or "") if isinstance(role_or_sess, dict) else ""
        si = str(role_or_sess.get("scope_id") or "") if isinstance(role_or_sess, dict) else ""
        st = self.auth_store.load_state()
        pub_list = [str(x) for x in (st.get("published_tasks") or [])]
        pub = set(pub_list)
        tc_meta = self.auth_store.list_task_codes_meta() if role == "admin" else {}
        out = []

        if role == "collab" and sk == "assign" and si:
            mount, bf, sf, rs, re_, _ = self.resolve_annotator_mount_scope(f"asg:{si}")
            if mount is not None:
                info = mount.summary(batch_filter=bf, subject_filter=sf, range_start=rs, range_end=re_)
                info["target_id"] = f"asg:{si}"
                info["published"] = False
                out.append(info)
            return out

        if role == "collab" and sk == "task" and si:
            mount, bf, sf = self.resolve_annotator_target_full(si)
            if mount is not None:
                info = mount.summary(batch_filter=bf, subject_filter=sf)
                info["published"] = si in pub
                out.append(info)
            return out

        for task in DEFAULT_TASKS:
            if not self.auth_store.is_task_allowed(role_or_sess, task):
                continue
            mount = self.get_annotator_mount(task)
            if mount is None:
                continue
            info = mount.summary()
            info["published"] = task in pub
            if role == "admin":
                tc = tc_meta.get(f"task:{task}")
                info["task_code"] = tc if (tc and tc.get("enabled")) else None
            out.append(info)

        # 通用候补协作者：同步支持已开放的「批次 × 学科 × 阶段」切片任务
        if role != "admin" and not sk:
            seen_targets = {str(x.get("target_id") or x.get("task") or "") for x in out}
            for target_id in sorted(pub):
                if "@" not in target_id or target_id in seen_targets:
                    continue
                stage, bf, sf = parse_task_target_full(target_id)
                if not stage or not bf or stage in pub:
                    continue
                if sf and f"{stage}@{bf}" in pub:
                    continue
                mount, eff_bf, eff_sf = self.resolve_annotator_target_full(target_id)
                if mount is None:
                    continue
                info = mount.summary(batch_filter=eff_bf, subject_filter=eff_sf)
                info["published"] = True
                out.append(info)
                seen_targets.add(target_id)
        return out

    def list_dataset_batches(self, role_or_sess: str | dict[str, Any]) -> list[dict[str, Any]]:
        """按试卷批次聚合 M1~M4 及各学科进度与专属口令状态，附 batches_meta.json 中文元数据。"""
        role = str(role_or_sess.get("role") or "") if isinstance(role_or_sess, dict) else str(role_or_sess or "")
        if role != "admin":
            return []
        st = self.auth_store.load_state()
        pub = set(st.get("published_tasks") or [])
        tc_meta = self.auth_store.list_task_codes_meta()
        bmeta_map = data_catalog.load_batches_meta(self.data_dir)

        by_batch: dict[str, dict[str, Any]] = {}
        subj_acc: dict[str, dict[str, dict[str, Any]]] = {}

        for task in DEFAULT_TASKS:
            mount = self.get_annotator_mount(task)
            if mount is None:
                continue
            for bid, st_info in mount.batch_summaries().items():
                entry = by_batch.get(bid)
                if entry is None:
                    bm = bmeta_map.get(bid, {})
                    entry = {
                        "batch_id": bid,
                        "display_name": str(bm.get("显示名称") or bid),
                        "ingested_date": str(bm.get("入库日期") or ""),
                        "ingested_at": str(bm.get("入库时间") or ""),
                        "captured_range": str(bm.get("采集时间段") or ""),
                        "source_type": str(bm.get("来源方式") or ""),
                        "purpose": str(bm.get("用途") or ""),
                        "note": str(bm.get("说明") or ""),
                        "total_images": 0,
                        "total_reviewed": 0,
                        "total_special": 0,
                        "total_pending": 0,
                        "total_pending_eval": 0,
                        "total_pending_train": 0,
                        "active_locks": 0,
                        "has_active_code": False,
                        "active_assignments": 0,
                        "latest_mtime": 0.0,
                        "updated_at": "",
                        "stages": {t: None for t in DEFAULT_TASKS},
                        "subjects": [],
                        "active_subject_codes": [],
                    }
                    by_batch[bid] = entry
                    subj_acc[bid] = {}

                target_id = f"{task}@{bid}"
                tc = tc_meta.get(f"task:{target_id}")
                active_tc = tc if (tc and tc.get("enabled")) else None
                stage_obj = {k: v for k, v in st_info.items() if k != "by_subject"}
                stage_obj["published"] = target_id in pub
                stage_obj["task_code"] = active_tc
                entry["stages"][task] = stage_obj
                entry["total_images"] += int(stage_obj["total"])
                entry["total_reviewed"] += int(stage_obj["reviewed"])
                entry["total_special"] += int(stage_obj["special"])
                entry["total_pending"] += int(stage_obj["pending"])
                entry["total_pending_eval"] += int(stage_obj.get("pending_eval") or 0)
                entry["total_pending_train"] += int(stage_obj.get("pending_train") or 0)
                entry["active_locks"] += int(stage_obj["active_locks"])
                st_mt = float(stage_obj.get("latest_mtime") or 0.0)
                if st_mt > entry["latest_mtime"]:
                    entry["latest_mtime"] = st_mt
                    entry["updated_at"] = datetime.fromtimestamp(st_mt).strftime("%Y-%m-%d %H:%M")
                if active_tc:
                    entry["has_active_code"] = True

                # 聚合本批次内各单科在 M1~M4 的进度与分学科口令
                for subj, sb_info in (st_info.get("by_subject") or {}).items():
                    s_entry = subj_acc[bid].get(subj)
                    if s_entry is None:
                        s_entry = {
                            "subject": subj,
                            "total": 0,
                            "reviewed": 0,
                            "special": 0,
                            "pending": 0,
                            "m1_total": 0,
                            "m1_reviewed": 0,
                            "m1_pending": 0,
                            "active_locks": 0,
                            "has_active_code": False,
                            "stages": {t: None for t in DEFAULT_TASKS},
                        }
                        subj_acc[bid][subj] = s_entry
                    sub_tid = f"{task}@{bid}:{subj}"
                    sub_tc = tc_meta.get(f"task:{sub_tid}")
                    active_sub_tc = sub_tc if (sub_tc and sub_tc.get("enabled")) else None
                    sub_stage_obj = dict(sb_info)
                    sub_stage_obj["published"] = sub_tid in pub
                    sub_stage_obj["task_code"] = active_sub_tc
                    s_entry["stages"][task] = sub_stage_obj
                    s_entry["total"] += int(sb_info["total"])
                    s_entry["reviewed"] += int(sb_info["reviewed"])
                    s_entry["special"] += int(sb_info["special"])
                    s_entry["pending"] += int(sb_info["pending"])
                    s_entry["active_locks"] += int(sb_info["active_locks"])
                    if task == "m1":
                        s_entry["m1_total"] = int(sb_info["total"])
                        s_entry["m1_reviewed"] = int(sb_info["reviewed"])
                        s_entry["m1_pending"] = int(sb_info["pending"])
                    if active_sub_tc:
                        s_entry["has_active_code"] = True
                        entry["has_active_code"] = True
                        entry["active_subject_codes"].append({
                            "target_id": sub_tid,
                            "task": task,
                            "subject": subj,
                            "pending": int(sb_info["pending"]),
                            "task_code": active_sub_tc,
                        })

        # 同步统计挂载到各批次的活跃独立派发工单数
        for rec in self.auth_store.list_assignments_meta():
            if rec.get("kind") != "task":
                continue
            _, a_bid, _ = parse_task_target_full(str(rec.get("target_id") or ""))
            if a_bid and a_bid in by_batch:
                by_batch[a_bid]["active_assignments"] += 1
                by_batch[a_bid]["has_active_code"] = True

        for bid, entry in by_batch.items():
            subs = list(subj_acc.get(bid, {}).values())
            subs.sort(key=lambda s: (data_catalog.SUBJECT_ORDER.get(s["subject"], 99), s["subject"]))
            entry["subjects"] = subs

        items = list(by_batch.values())
        items.sort(
            key=lambda x: (
                0 if (x["has_active_code"] or x["total_pending"] > 0) else 1,
                0 if x["has_active_code"] else 1,
                -data_catalog.batch_sort_number(x["batch_id"]),
                -int(float(x.get("latest_mtime") or 0.0) // 600),
                -_batch_date_rank(x["batch_id"]),
                -int(x["total_pending"]),
                x["batch_id"],
            )
        )
        return items

    def get_gallery_payload(self, batch_id: str, stage: str = "m1", subject_filter: str = "") -> dict[str, Any] | None:
        """管理员纯净看图元数据接口：返回指定批次的批次元信息、可用阶段、学科统计与图片列表。"""
        bid = str(batch_id or "").strip()
        if not bid or not is_safe_segment(bid):
            return None
        available_stages = []
        for t in DEFAULT_TASKS:
            m = self.get_annotator_mount(t)
            if m is not None and m.has_batch(bid):
                available_stages.append(t)
        if not available_stages:
            return None
        eff_stage = stage if stage in available_stages else available_stages[0]
        mount = self.get_annotator_mount(eff_stage)
        if mount is None:
            return None
        items = mount.gallery_items(bid, subject_filter=subject_filter)
        # 计算本阶段全学科计数（不受当前 subject_filter 影响，便于前端切换胶囊）
        all_items = items if not subject_filter else mount.gallery_items(bid, subject_filter="")
        subj_counts: dict[str, dict[str, int]] = {}
        for it in all_items:
            s = it["subject"]
            c = subj_counts.setdefault(s, {"total": 0, "reviewed": 0, "pending": 0, "special": 0})
            c["total"] += 1
            if it["special"]:
                c["special"] += 1
            elif it["reviewed"]:
                c["reviewed"] += 1
            else:
                c["pending"] += 1
        subjects_list = [
            {"subject": k, **v}
            for k, v in sorted(subj_counts.items(), key=lambda kv: (data_catalog.SUBJECT_ORDER.get(kv[0], 99), kv[0]))
        ]
        bm = data_catalog.load_batches_meta(self.data_dir).get(bid, {})
        return {
            "ok": True,
            "batch": {
                "batch_id": bid,
                "display_name": str(bm.get("显示名称") or bid),
                "ingested_date": str(bm.get("入库日期") or ""),
                "ingested_at": str(bm.get("入库时间") or ""),
                "captured_range": str(bm.get("采集时间段") or ""),
                "source_type": str(bm.get("来源方式") or ""),
                "note": str(bm.get("说明") or ""),
            },
            "stage": eff_stage,
            "available_stages": available_stages,
            "crypto_enabled": self.auth_store.is_crypto_enabled(),
            "subjects": subjects_list,
            "total": len(items),
            "items": items,
        }

    def resolve_landing(self, sess: dict[str, Any]) -> tuple[str, bool]:
        """根据当前会话角色与派发范围，计算登录后直达地址与是否单任务直通模式。"""
        role = str(sess.get("role") or "")
        if role == "admin":
            return "/", False
        sk = str(sess.get("scope_kind") or "")
        si = str(sess.get("scope_id") or "")
        if sk == "assign" and si:
            asg = self.auth_store.get_assignment(si)
            if not asg or not asg.get("enabled"):
                return "/", True
            if asg.get("kind") == "batch":
                tid = str(asg.get("target_id") or "")
                if self.get_review_mount(tid) is not None:
                    return f"/r/{quote(tid, safe='')}/", True
                return "/", True
            mount, _, _, _, _, _ = self.resolve_annotator_mount_scope(f"asg:{si}")
            if mount is not None:
                return f"/a/{quote('asg:' + si, safe='')}/?filter=pending&auto_claim=1", True
            return "/", True
        if sk == "batch" and si:
            if self.get_review_mount(si) is not None:
                return f"/r/{quote(si, safe='')}/", True
            return "/", True
        if sk == "task" and si:
            mount, _ = self.resolve_annotator_target(si)
            if mount is not None:
                return f"/a/{quote(si, safe='')}/?filter=pending&auto_claim=1", True
            return "/", True
        batches = self.list_batches("collab")
        tasks = self.list_tasks("collab")
        total = len(batches) + len(tasks)
        if total == 1:
            if len(batches) == 1:
                return f"/r/{quote(batches[0]['id'], safe='')}/", True
            tid = str(tasks[0].get("target_id") or tasks[0]["task"])
            return f"/a/{quote(tid, safe='')}/?filter=pending&auto_claim=1", True
        return "/", False
