# -*- coding: utf-8 -*-
"""工作台 Step 3 分层路由与蒸馏（GET/POST /api/routing/*）HTTP 路由模块。"""
from __future__ import annotations

import urllib.parse
from io import BytesIO
from pathlib import Path

from PIL import Image

from apps.workbench import core


def handle_get_routing(self, state, path: str, parsed) -> bool:
    if path == "/api/routing/plan":
        if not self._require_host():
            return True
        qs = urllib.parse.parse_qs(parsed.query)
        bid = str((qs.get("batch_id") or [""])[0] or "").strip() or None
        auto_c = str((qs.get("auto_cluster") or ["1"])[0] or "1") not in ("0", "false", "no")
        res = state.routing_get_plan(batch_id=bid, auto_cluster=auto_c)
        self._send_json(200 if res.get("ok") else 400, res)
        return True

    if path == "/api/routing/page-image":
        if not self._require_host():
            return True
        qs = urllib.parse.parse_qs(parsed.query)
        bid = str((qs.get("batch_id") or [""])[0] or "").strip() or None
        pid = str((qs.get("page_id") or [""])[0] or "").strip()
        max_w = max(320, min(1800, int((qs.get("w") or ["1200"])[0] or 1200)))
        try:
            active = core.set_active_batch(bid, state.batches_root) if bid else core.get_active_batch(state.batches_root)
            if not active:
                self._send_json(404, {"ok": False, "error": "无活跃批次"})
                return True
            rec_dir = Path(active["recognize_dir"])
            results = core.read_json(rec_dir / "results.json", {}) or {}
            pg = next((p for p in (results.get("pages") or []) if p.get("id") == pid), None)
            if not pg or not pg.get("image"):
                self._send_json(404, {"ok": False, "error": f"未找到页面图片：{pid}"})
                return True
            img_path = (rec_dir / pg["image"]).resolve()
            if not img_path.is_file() or not img_path.is_relative_to(rec_dir.resolve()):
                self._send_json(404, {"ok": False, "error": "图片不存在"})
                return True
            with Image.open(img_path) as raw_im:
                im = raw_im.convert("RGB")
                if im.width > max_w:
                    im.thumbnail((max_w, int(max_w * 2.2)), Image.Resampling.BILINEAR)
                buf = BytesIO()
                im.save(buf, format="JPEG", quality=86)
                raw = buf.getvalue()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "private, max-age=60")
            self.end_headers()
            self.wfile.write(raw)
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        return True

    return False


def handle_post_routing(self, state, path: str, body: dict) -> bool:
    src = str(body.get("source") or body.get("actor") or "gui").strip() or "gui"
    if path == "/api/routing/cluster":
        try:
            res = state.routing_cluster(
                batch_id=body.get("batch_id"),
                preserve_existing=bool(body.get("preserve_existing", True)),
                source=src,
            )
            self._send_json(200, res)
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        return True

    if path == "/api/routing/switches":
        try:
            res = state.routing_set_switches(body, source=src)
            self._send_json(200, res)
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        return True

    if path == "/api/routing/view":
        try:
            res = state.routing_set_view(body, source=src)
            self._send_json(200, res)
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        return True

    if path == "/api/routing/select":
        try:
            res = state.routing_select_slot(body, source=src)
            self._send_json(200, res)
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        return True

    if path == "/api/routing/auto-plan":
        try:
            res = state.routing_auto_plan(body, source=src)
            self._send_json(200 if res.get("ok") else 400, res)
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        return True

    if path == "/api/routing/execute":
        try:
            res = state.routing_execute(body, source=src)
            self._send_json(200 if res.get("ok") else 400, res)
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        return True

    if path == "/api/routing/stop":
        self._send_json(200, state.routing_stop())
        return True

    if path == "/api/routing/transcribe":
        res = state.start_pipeline(
            body.get("batch_id"),
            source=src,
            mode="transcribe_only",
            only_missing=bool(body.get("only_missing", False)),
            vlm_profile=body.get("vlm_profile"),
        )
        self._send_json(200 if res.get("ok") else 400, res)
        return True

    return False
