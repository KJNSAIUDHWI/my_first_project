# -*- coding: utf-8 -*-
"""自动改卷 · 单端口云端远程协作 HTTP 服务器。

核心安全设计：
- 除 /robots.txt、/login、/cloud/static/*、/api/cloud/login 与 /api/cloud/logout 外，
  其余全部路由（大厅、API、8904 页面/资源/试卷图、8900 页面/资源/训练图）均强制校验 HMAC 会话 Cookie。
- 协作者仅能访问管理员已显式开放（published）的批次和任务；管理员专属接口与未开放资源一律返回 403。
- 绝不暴露本地 8888 工作台、config.json、API Key 或宿主机文件系统。
"""
from __future__ import annotations

import http.cookies
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

from apps.cloud.auth import COOKIE_NAME, CloudAuthStore, DEFAULT_COOKIE_TTL, normalize_index_range, parse_task_target_full
from apps.cloud.mounts import CloudMountRegistry, REPO_ROOT, _STATIC_MIME

CLOUD_STATIC_DIR = (Path(__file__).resolve().parent / "static").resolve()
DEMO_PAGE_DIR = (REPO_ROOT / "docs" / "项目展示页").resolve()
DEMO_ASSETS_DIR = (REPO_ROOT / "docs" / "宣传视频" / "public" / "assets").resolve()
_DEMO_ALLOWED_FILES = frozenset({"demo.css", "demo.js", "journey_data.js"})


def _parse_cookie(cookie_header: str, name: str) -> str:
    if not cookie_header:
        return ""
    c = http.cookies.SimpleCookie()
    try:
        c.load(cookie_header)
    except Exception:
        return ""
    morsel = c.get(name)
    return str(morsel.value) if morsel else ""


def _client_ip(handler: BaseHTTPRequestHandler) -> str:
    fwd = str(handler.headers.get("X-Real-IP") or "").strip()
    if fwd:
        return fwd.split(",")[0].strip()[:64]
    return str((handler.client_address or ("127.0.0.1", 0))[0])


def make_cloud_server(
    cloud_root: Path,
    *,
    host: str = "0.0.0.0",
    port: int = 15498,
    lock_ttl: int = 300,
    admin_code: str | None = None,
    collab_code: str | None = None,
) -> tuple[ThreadingHTTPServer, CloudAuthStore, CloudMountRegistry, dict[str, Any]]:
    root = Path(cloud_root).resolve()
    auth_store = CloudAuthStore(root)
    init_info = auth_store.ensure_initialized(admin_code=admin_code, collab_code=collab_code)
    registry = CloudMountRegistry(root, auth_store, lock_ttl=lock_ttl)

    class CloudHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def _send_security_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Robots-Tag", "noindex, nofollow")

        def reply(
            self,
            payload: Any,
            code: int = 200,
            content_type: str = "application/json; charset=utf-8",
            extra_headers: list[tuple[str, str]] | None = None,
            cache_control: str = "no-store",
        ):
            if isinstance(payload, (dict, list)):
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            elif isinstance(payload, str):
                data = payload.encode("utf-8")
            else:
                data = bytes(payload)
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache_control)
            self._send_security_headers()
            for hk, hv in (extra_headers or []):
                self.send_header(hk, hv)
            self.end_headers()
            self.wfile.write(data)

        def _redirect(self, location: str, extra_headers: list[tuple[str, str]] | None = None):
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self._send_security_headers()
            for hk, hv in (extra_headers or []):
                self.send_header(hk, hv)
            self.end_headers()

        def _cookie_header(self, token: str, max_age: int = DEFAULT_COOKIE_TTL) -> tuple[str, str]:
            return ("Set-Cookie", f"{COOKIE_NAME}={token}; Path=/; Max-Age={int(max_age)}; HttpOnly; SameSite=Lax")

        def _session(self) -> dict[str, Any] | None:
            tok = _parse_cookie(str(self.headers.get("Cookie") or ""), COOKIE_NAME)
            return auth_store.verify_session_token(tok)

        def _read_json_body(self) -> dict[str, Any]:
            size = int(self.headers.get("Content-Length", "0"))
            if size < 0 or size > 10_000_000:
                raise ValueError("请求体积不合法")
            raw = self.rfile.read(size).decode("utf-8") if size else ""
            obj = json.loads(raw) if raw.strip() else {}
            if not isinstance(obj, dict):
                raise ValueError("JSON 请求体必须为对象")
            return obj

        def _serve_cloud_static(self, rel: str):
            clean = (rel or "").lstrip("/").replace("\\", "/")
            if not clean or ".." in Path(clean).parts:
                return self.reply({"error": "文件不存在"}, 404)
            target = (CLOUD_STATIC_DIR / clean).resolve()
            if not target.is_relative_to(CLOUD_STATIC_DIR) or not target.is_file():
                return self.reply({"error": "文件不存在"}, 404)
            ctype = _STATIC_MIME.get(target.suffix.lower(), "application/octet-stream")
            return self.reply(target.read_bytes(), content_type=ctype)

        def _serve_demo_route(self, path: str):
            """公开交互式原理演示页（仅读取仓库脱敏静态素材，零接触云端加密业务库）。"""
            if path == "/demo":
                return self._redirect("/demo/")
            if path in ("/demo/", "/demo/index.html"):
                idx = (DEMO_PAGE_DIR / "index.html").resolve()
                if not idx.is_relative_to(DEMO_PAGE_DIR) or not idx.is_file():
                    return self.reply({"error": "原理展示页未部署"}, 404)
                html = idx.read_text(encoding="utf-8").replace(
                    "<!-- __DEMO_ASSET_BASE__ -->",
                    '<script>window.__DEMO_ASSET_BASE__="/demo/";</script>',
                )
                return self.reply(html, content_type="text/html; charset=utf-8", cache_control="public, max-age=300")
            if path.startswith("/demo/assets/"):
                raw_name = path.removeprefix("/demo/assets/").lstrip("/")
                if not raw_name or "/" in raw_name or "\\" in raw_name or ".." in raw_name:
                    return self.reply({"error": "素材不存在"}, 404)
                p_req = (DEMO_ASSETS_DIR / raw_name).resolve()
                if not p_req.is_relative_to(DEMO_ASSETS_DIR):
                    return self.reply({"error": "禁止访问"}, 403)
                if p_req.suffix.lower() not in (".png", ".webp", ".jpg", ".jpeg"):
                    return self.reply({"error": "素材类型不支持"}, 404)
                accept = str(self.headers.get("Accept") or "").lower()
                wants_webp = "image/webp" in accept
                webp_cand = p_req.with_suffix(".webp")
                is_tensor = p_req.name.lower().endswith("_tensor.png")
                if wants_webp and not is_tensor and webp_cand.is_file():
                    return self.reply(webp_cand.read_bytes(), content_type="image/webp", cache_control="public, max-age=86400")
                if p_req.is_file():
                    ctype = _STATIC_MIME.get(p_req.suffix.lower(), "application/octet-stream")
                    return self.reply(p_req.read_bytes(), content_type=ctype, cache_control="public, max-age=86400")
                if webp_cand.is_file():
                    return self.reply(webp_cand.read_bytes(), content_type="image/webp", cache_control="public, max-age=86400")
                return self.reply({"error": "素材不存在"}, 404)
            rel = path.removeprefix("/demo/").lstrip("/")
            if rel in _DEMO_ALLOWED_FILES:
                target = (DEMO_PAGE_DIR / rel).resolve()
                if target.is_relative_to(DEMO_PAGE_DIR) and target.is_file():
                    ctype = _STATIC_MIME.get(target.suffix.lower(), "application/octet-stream")
                    return self.reply(target.read_bytes(), content_type=ctype, cache_control="public, max-age=3600")
            return self.reply({"error": "页面或素材不存在"}, 404)

        def _require_auth(self, path: str, *, is_html: bool = False) -> dict[str, Any] | None:
            sess = self._session()
            if sess is not None:
                return sess
            if is_html:
                self._redirect("/login")
            else:
                self.reply({"ok": False, "error": "未登录或会话已过期"}, 401)
            return None

        def _split_mount(self, raw_path: str, prefix_char: str) -> tuple[str, str] | None:
            # 匹配 /r/<id> 或 /r/<id>/...
            parsed = urlparse(raw_path)
            p = parsed.path
            lead = f"/{prefix_char}/"
            if not p.startswith(lead):
                return None
            rest = p[len(lead):]
            if not rest:
                return None
            if "/" in rest:
                seg, sub = rest.split("/", 1)
                subpath = "/" + sub
            else:
                seg, subpath = rest, "/"
            if parsed.query:
                subpath = subpath + "?" + parsed.query
            return unquote(seg), subpath

        def do_GET(self):
            parsed = urlparse(self.path)
            path = unquote(parsed.path) or "/"

            # 1. 公开白名单（绝不包含任何试卷/标注数据）
            if path == "/robots.txt":
                return self.reply("User-agent: *\nDisallow: /\n", content_type="text/plain; charset=utf-8")
            if path == "/api/cloud/health":
                return self.reply({"ok": True, "service": "autograde-cloud"})
            if path == "/api/cloud/auth-params":
                return self.reply({"ok": True, **auth_store.public_kdf_params()})
            if path == "/login":
                qstr = parsed.query or ""
                existing = self._session()
                if existing is not None and "code=" not in qstr and "unlock=1" not in qstr and "invite=1" not in qstr and "switch=1" not in qstr:
                    landing_url, _ = registry.resolve_landing(existing)
                    return self._redirect(landing_url)
                return self.reply((CLOUD_STATIC_DIR / "login.html").read_bytes(), content_type="text/html; charset=utf-8")
            if path.startswith("/cloud/static/"):
                return self._serve_cloud_static(path.removeprefix("/cloud/static/"))
            if path == "/demo" or path.startswith("/demo/"):
                return self._serve_demo_route(path)

            # 2. 强制鉴权门禁
            wants_html = (
                path == "/"
                or path.startswith("/gallery/")
                or (path.startswith("/r/") and path.count("/") <= 3 and path.endswith("/"))
                or (path.startswith("/a/") and path.count("/") <= 3 and path.endswith("/"))
            )
            sess = self._require_auth(path, is_html=wants_html)
            if sess is None:
                return

            # 3. 云端大厅与总览 API（单任务直达协作者访问 / 时直接跳进对应审校页）
            if path == "/":
                if sess["role"] != "admin":
                    landing_url, _ = registry.resolve_landing(sess)
                    if landing_url != "/":
                        return self._redirect(landing_url)
                return self.reply((CLOUD_STATIC_DIR / "lobby.html").read_bytes(), content_type="text/html; charset=utf-8")

            if path == "/api/cloud/overview":
                role = sess["role"]
                landing_url, direct_only = registry.resolve_landing(sess)
                payload: dict[str, Any] = {
                    "ok": True,
                    "me": {
                        "role": role,
                        "nickname": sess["nickname"],
                        "scope_kind": sess.get("scope_kind", ""),
                        "scope_id": sess.get("scope_id", ""),
                        "landing_url": landing_url,
                        "direct_only": direct_only,
                    },
                    "crypto": auth_store.public_kdf_params(),
                    "batches": registry.list_batches(sess),
                    "tasks": registry.list_tasks(sess),
                }
                if role == "admin":
                    payload["dataset_batches"] = registry.list_dataset_batches(sess)
                    payload["assignments"] = registry.list_assignments(sess)
                    payload["auth_meta"] = auth_store.public_auth_meta()
                    payload["vlm"] = auth_store.get_vlm_summary()
                return self.reply(payload)

            if path == "/api/cloud/admin/scope-preview":
                if sess["role"] != "admin":
                    return self.reply({"ok": False, "error": "仅管理员可预览派发范围"}, 403)
                q = parse_qs(parsed.query)
                stage = str((q.get("stage") or ["m1"])[0] or "m1").strip().lower()
                bid = str((q.get("batch") or [""])[0] or "").strip()
                subj = str((q.get("subject") or [""])[0] or "").strip()
                rs = (q.get("range_start") or [""])[0]
                re_ = (q.get("range_end") or [""])[0]
                try:
                    data = registry.scope_preview(stage, batch_filter=bid, subject_filter=subj, range_start=rs, range_end=re_)
                except ValueError as exc:
                    return self.reply({"ok": False, "error": str(exc)}, 400)
                return self.reply(data)

            # 3.5 管理员专属：无标框纯净看图页 /gallery/<batch_id>/ 与 API
            if path.startswith("/gallery/"):
                if sess["role"] != "admin":
                    return self.reply({"ok": False, "error": "仅管理员可进入纯净看图"}, 403)
                rest = path.removeprefix("/gallery/").strip("/")
                if not rest or "/" in rest:
                    return self.reply({"ok": False, "error": "批次标识无效"}, 404)
                if not path.endswith("/"):
                    q_suffix = ("?" + parsed.query) if parsed.query else ""
                    return self._redirect(f"/gallery/{quote(rest, safe='')}/{q_suffix}")
                return self.reply((CLOUD_STATIC_DIR / "gallery.html").read_bytes(), content_type="text/html; charset=utf-8")

            if path.startswith("/api/cloud/gallery/"):
                if sess["role"] != "admin":
                    return self.reply({"ok": False, "error": "仅管理员可访问纯净看图接口"}, 403)
                rest = path.removeprefix("/api/cloud/gallery/").strip("/")
                q = parse_qs(parsed.query)
                stage = str((q.get("stage") or ["m1"])[0] or "m1").strip().lower()
                if "/img/" in rest:
                    bid, raw_stem = rest.split("/img/", 1)
                    bid = unquote(bid).strip()
                    mount = registry.get_annotator_mount(stage)
                    if mount is None:
                        return self.reply({"ok": False, "error": "对应阶段不存在"}, 404)
                    want_full = str((q.get("full") or ["0"])[0]).strip() in ("1", "true", "yes")
                    return mount.serve_gallery_image(self, bid, raw_stem, full=want_full)
                bid = unquote(rest).strip()
                subj = str((q.get("subject") or [""])[0] or "").strip()
                data = registry.get_gallery_payload(bid, stage=stage, subject_filter=subj)
                if data is None:
                    return self.reply({"ok": False, "error": "未找到该训练批次或尚无图片"}, 404)
                return self.reply(data)

            # 4. 8904 审校挂载：/r/<batch_id>/...
            rm = self._split_mount(self.path, "r")
            if rm is not None:
                batch_id, subpath = rm
                if unquote(parsed.path) == f"/r/{batch_id}":
                    return self._redirect(f"/r/{quote(batch_id, safe='')}/")
                if not auth_store.is_batch_allowed(sess, batch_id):
                    return self.reply({"ok": False, "error": "无权访问该试卷批次"}, 403)
                mount = registry.get_review_mount(batch_id)
                if mount is None:
                    return self.reply({"ok": False, "error": "批次不存在"}, 404)
                _, direct_only = registry.resolve_landing(sess)
                return mount.handle_get(self, subpath, sess, direct_only=direct_only)

            # 5. 8900 标框挂载：/a/<task>、/a/<task>@<batch>、/a/<task>@<batch>:<subject> 或 /a/asg:<id>/...
            am = self._split_mount(self.path, "a")
            if am is not None:
                target_id, subpath = am
                if unquote(parsed.path) == f"/a/{target_id}":
                    return self._redirect(f"/a/{quote(target_id, safe='')}/")
                if not auth_store.is_task_allowed(sess, target_id):
                    return self.reply({"ok": False, "error": "无权访问该训练标框库"}, 403)
                mount, batch_filter, subject_filter, range_start, range_end, custom_label = registry.resolve_annotator_mount_scope(target_id)
                if mount is None:
                    return self.reply({"ok": False, "error": "训练任务不存在或尚无图片"}, 404)
                _, direct_only = registry.resolve_landing(sess)
                return mount.handle_get(
                    self,
                    subpath,
                    sess,
                    direct_only=direct_only,
                    batch_filter=batch_filter,
                    subject_filter=subject_filter,
                    mount_id=target_id,
                    range_start=range_start,
                    range_end=range_end,
                    custom_label=custom_label,
                )

            return self.reply({"ok": False, "error": "页面或接口不存在"}, 404)

        def do_POST(self):
            parsed = urlparse(self.path)
            path = unquote(parsed.path) or "/"

            # 登录 / 登出
            if path == "/api/cloud/login":
                try:
                    body = self._read_json_body()
                except ValueError as exc:
                    return self.reply({"ok": False, "error": str(exc)}, 400)
                if body.get("login_token"):
                    res = auth_store.authenticate_token(
                        str(body.get("login_token") or ""),
                        client_ip=_client_ip(self),
                    )
                else:
                    res = auth_store.authenticate(str(body.get("code") or ""), client_ip=_client_ip(self))
                if not res.get("ok"):
                    return self.reply(res, int(res.get("code") or 401))
                role = res["role"]
                scope_kind = str(res.get("scope_kind") or "")
                scope_id = str(res.get("scope_id") or "")
                default_nick = str(res.get("assignee") or "").strip() or ("管理员" if role == "admin" else "协作者")
                nick = str(body.get("nickname") or "").strip()[:24] or default_nick
                tok = auth_store.issue_session_token(role, nick, scope_kind=scope_kind, scope_id=scope_id)
                landing_url, direct_only = registry.resolve_landing(
                    {"role": role, "scope_kind": scope_kind, "scope_id": scope_id}
                )
                resp_payload: dict[str, Any] = {
                    "ok": True,
                    "role": role,
                    "scope_kind": scope_kind,
                    "scope_id": scope_id,
                    "nickname": nick,
                    "landing_url": landing_url,
                    "direct_only": direct_only,
                    "crypto_enabled": bool(res.get("crypto_enabled")),
                }
                if res.get("key_envelope"):
                    resp_payload["key_envelope"] = res["key_envelope"]
                return self.reply(
                    resp_payload,
                    200,
                    extra_headers=[self._cookie_header(tok)],
                )

            if path == "/api/cloud/logout":
                return self.reply({"ok": True}, 200, extra_headers=[self._cookie_header("", max_age=0)])

            # 其余所有 POST 强制登录
            sess = self._require_auth(path, is_html=False)
            if sess is None:
                return

            if path == "/api/cloud/nickname":
                try:
                    body = self._read_json_body()
                except ValueError as exc:
                    return self.reply({"ok": False, "error": str(exc)}, 400)
                nick = str(body.get("nickname") or "").strip()[:24]
                if not nick:
                    return self.reply({"ok": False, "error": "昵称不能为空"}, 400)
                tok = auth_store.issue_session_token(
                    sess["role"],
                    nick,
                    scope_kind=sess.get("scope_kind", ""),
                    scope_id=sess.get("scope_id", ""),
                )
                return self.reply({"ok": True, "nickname": nick}, 200, extra_headers=[self._cookie_header(tok)])

            # 管理员专属控制接口
            if path.startswith("/api/cloud/admin/"):
                if sess["role"] != "admin":
                    return self.reply({"ok": False, "error": "仅管理员可执行此操作"}, 403)
                try:
                    body = self._read_json_body()
                except ValueError as exc:
                    return self.reply({"ok": False, "error": str(exc)}, 400)

                if path == "/api/cloud/admin/publish":
                    kind = str(body.get("kind") or "").strip()
                    target_id = str(body.get("id") or "").strip()
                    if kind not in ("batch", "task") or not target_id:
                        return self.reply({"ok": False, "error": "参数无效"}, 400)
                    try:
                        out = auth_store.set_publish(kind=kind, target_id=target_id, published=bool(body.get("published")))
                    except ValueError as exc:
                        return self.reply({"ok": False, "error": str(exc)}, 400)
                    return self.reply(out)

                if path == "/api/cloud/admin/rotate-code":
                    target_role = str(body.get("role") or "").strip()
                    try:
                        if body.get("new_login_token") and body.get("new_envelope"):
                            out = auth_store.rotate_code_zk(
                                target_role,
                                new_login_token=str(body.get("new_login_token") or ""),
                                new_envelope=str(body.get("new_envelope") or ""),
                                collab_hint=str(body.get("collab_hint") or ""),
                            )
                        elif auth_store.is_crypto_enabled():
                            raise ValueError("已启用零知识加密模式，请通过前端零知识载荷轮换口令以保护密钥信封")
                        else:
                            out = auth_store.rotate_code(target_role, body.get("new_code"))
                    except ValueError as exc:
                        return self.reply({"ok": False, "error": str(exc)}, 400)
                    extra = []
                    # 修改管理员自身口令时自动续签当前浏览器会话
                    if target_role == "admin":
                        tok = auth_store.issue_session_token("admin", sess["nickname"])
                        extra.append(self._cookie_header(tok))
                    return self.reply(out, 200, extra_headers=extra)

                if path == "/api/cloud/admin/task-code":
                    kind = str(body.get("kind") or "").strip()
                    target_id = str(body.get("id") or "").strip()
                    if kind == "batch" and registry.get_review_mount(target_id) is None:
                        return self.reply({"ok": False, "error": "目标试卷批次不存在"}, 404)
                    if kind == "task" and registry.resolve_annotator_target(target_id)[0] is None:
                        return self.reply({"ok": False, "error": "目标训练集任务或批次切片不存在"}, 404)
                    try:
                        if body.get("login_token") and body.get("envelope"):
                            out = auth_store.set_task_code_zk(
                                kind,
                                target_id,
                                login_token=str(body.get("login_token") or ""),
                                envelope=str(body.get("envelope") or ""),
                                hint=str(body.get("hint") or ""),
                            )
                        elif auth_store.is_crypto_enabled():
                            raise ValueError("已启用零知识加密模式，请通过前端派生任务口令与密钥信封")
                        else:
                            out = auth_store.set_task_code(kind, target_id, body.get("new_code"))
                    except ValueError as exc:
                        return self.reply({"ok": False, "error": str(exc)}, 400)
                    return self.reply(out)

                if path == "/api/cloud/admin/task-code/revoke":
                    kind = str(body.get("kind") or "").strip()
                    target_id = str(body.get("id") or "").strip()
                    try:
                        out = auth_store.revoke_task_code(kind, target_id)
                    except ValueError as exc:
                        return self.reply({"ok": False, "error": str(exc)}, 400)
                    return self.reply(out)

                if path == "/api/cloud/admin/assignments":
                    kind = str(body.get("kind") or "task").strip()
                    target_id = str(body.get("target_id") or body.get("id") or "").strip()
                    assignee = str(body.get("assignee") or "").strip()
                    note = str(body.get("note") or "").strip()
                    try:
                        rs, re_ = normalize_index_range(body.get("range_start"), body.get("range_end"))
                    except ValueError as exc:
                        return self.reply({"ok": False, "error": str(exc)}, 400)
                    if kind == "batch":
                        if registry.get_review_mount(target_id) is None:
                            return self.reply({"ok": False, "error": "目标试卷批次不存在"}, 404)
                    elif kind == "task":
                        stage, bf, sf = parse_task_target_full(target_id)
                        mount = registry.get_annotator_mount(stage) if stage else None
                        if mount is None or not mount.has_batch(bf, sf, range_start=rs, range_end=re_):
                            return self.reply({"ok": False, "error": "所选任务范围下没有可用图片，请检查批次、学科或序号区间"}, 400)
                    else:
                        return self.reply({"ok": False, "error": "任务类型无效"}, 400)
                    try:
                        if body.get("login_token") and body.get("envelope"):
                            out = auth_store.create_assignment_zk(
                                kind,
                                target_id,
                                login_token=str(body.get("login_token") or ""),
                                envelope=str(body.get("envelope") or ""),
                                hint=str(body.get("hint") or ""),
                                range_start=rs,
                                range_end=re_,
                                assignee=assignee,
                                note=note,
                            )
                        elif auth_store.is_crypto_enabled():
                            raise ValueError("已启用零知识加密模式，请通过前端派生任务口令与密钥信封")
                        else:
                            out = auth_store.create_assignment(
                                kind,
                                target_id,
                                new_code=body.get("new_code"),
                                range_start=rs,
                                range_end=re_,
                                assignee=assignee,
                                note=note,
                            )
                    except ValueError as exc:
                        return self.reply({"ok": False, "error": str(exc)}, 400)
                    return self.reply(out)

                if path == "/api/cloud/admin/assignments/rotate":
                    aid = str(body.get("assignment_id") or body.get("id") or "").strip()
                    try:
                        if body.get("login_token") and body.get("envelope"):
                            out = auth_store.rotate_assignment_code_zk(
                                aid,
                                login_token=str(body.get("login_token") or ""),
                                envelope=str(body.get("envelope") or ""),
                                hint=str(body.get("hint") or ""),
                            )
                        elif auth_store.is_crypto_enabled():
                            raise ValueError("已启用零知识加密模式，请通过前端派生任务口令与密钥信封")
                        else:
                            out = auth_store.rotate_assignment_code(aid, body.get("new_code"))
                    except ValueError as exc:
                        return self.reply({"ok": False, "error": str(exc)}, 400)
                    return self.reply(out)

                if path == "/api/cloud/admin/assignments/revoke":
                    aid = str(body.get("assignment_id") or body.get("id") or "").strip()
                    try:
                        out = auth_store.revoke_assignment(aid)
                    except ValueError as exc:
                        return self.reply({"ok": False, "error": str(exc)}, 400)
                    return self.reply(out)

                if path == "/api/cloud/admin/vlm-policy":
                    out = auth_store.update_vlm_policy(
                        enabled=body.get("enabled") if "enabled" in body else None,
                        allow_collab=body.get("allow_collab") if "allow_collab" in body else None,
                        daily_budget_cny=body.get("daily_budget_cny") if "daily_budget_cny" in body else None,
                        daily_max_calls=body.get("daily_max_calls") if "daily_max_calls" in body else None,
                    )
                    return self.reply({"ok": True, "vlm": out})

                return self.reply({"ok": False, "error": "管理员接口不存在"}, 404)

            # 8904 POST 挂载
            rm = self._split_mount(self.path, "r")
            if rm is not None:
                batch_id, subpath = rm
                if not auth_store.is_batch_allowed(sess, batch_id):
                    return self.reply({"ok": False, "error": "无权操作该试卷批次"}, 403)
                mount = registry.get_review_mount(batch_id)
                if mount is None:
                    return self.reply({"ok": False, "error": "批次不存在"}, 404)
                return mount.handle_post(self, subpath, sess)

            # 8900 POST 挂载
            am = self._split_mount(self.path, "a")
            if am is not None:
                target_id, subpath = am
                if not auth_store.is_task_allowed(sess, target_id):
                    return self.reply({"ok": False, "error": "无权操作该训练标框库"}, 403)
                mount, batch_filter, subject_filter, range_start, range_end, _ = registry.resolve_annotator_mount_scope(target_id)
                if mount is None:
                    return self.reply({"ok": False, "error": "训练任务不存在"}, 404)
                return mount.handle_post(
                    self,
                    subpath,
                    sess,
                    batch_filter=batch_filter,
                    subject_filter=subject_filter,
                    range_start=range_start,
                    range_end=range_end,
                )

            return self.reply({"ok": False, "error": "接口不存在"}, 404)

    class ReusableThreadingHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    srv = ReusableThreadingHTTPServer((host, int(port)), CloudHandler)
    return srv, auth_store, registry, init_info
