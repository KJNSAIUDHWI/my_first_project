# -*- coding: utf-8 -*-
"""工作台 POST 批次导入/上传、答案模板解析与目录选择路由模块。"""
from __future__ import annotations

import json
import os
import subprocess
import urllib.parse
import webbrowser
from pathlib import Path

from apps.workbench import core
from apps.workbench.state_services import ROOT
from engine import exam_schema as exam_schema_mod


def pick_windows_folder(initial_dir: Path | str | None = None, timeout_seconds: int = 60) -> dict:
    """弹出 Windows 现代原生文件夹选择框（优先 tkinter IFileOpenDialog 强制置顶，避免旧版弹窗卡在后台）。"""
    if os.name != "nt":
        return {"ok": True, "path": "", "cancelled": True, "message": "当前非 Windows 系统，请手动粘贴文件夹路径"}
    init_p = Path(initial_dir).resolve() if initial_dir else ROOT
    if not init_p.is_dir():
        init_p = ROOT
    import sys as _sys
    py_code = (
        "import os, sys, tkinter as tk\n"
        "from tkinter import filedialog\n"
        "r = tk.Tk()\n"
        "r.withdraw()\n"
        "r.attributes('-topmost', True)\n"
        "r.lift()\n"
        "r.focus_force()\n"
        "r.update()\n"
        "p = filedialog.askdirectory(parent=r, initialdir=os.environ.get('AGY_PICK_INIT_DIR') or os.getcwd(), title='请选择存放试卷照片的文件夹', mustexist=True)\n"
        "r.destroy()\n"
        "if p:\n"
        "    sys.stdout.buffer.write(p.encode('utf-8'))\n"
    )
    env = dict(os.environ, AGY_PICK_INIT_DIR=str(init_p))
    try:
        proc = subprocess.run(
            [_sys.executable, "-B", "-c", py_code],
            capture_output=True,
            timeout=max(10, int(timeout_seconds)),
            env=env,
        )
        chosen = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
        if chosen:
            chosen = str(Path(chosen).resolve())
        return {"ok": True, "path": chosen, "cancelled": not bool(chosen)}
    except subprocess.TimeoutExpired:
        return {
            "ok": True,
            "path": "",
            "cancelled": True,
            "timeout": True,
            "message": "文件夹选择弹窗超过 60 秒未操作已自动关闭；可直接拖入文件夹或粘贴路径。",
        }
    except Exception as exc:
        return {"ok": False, "path": "", "error": f"打开系统文件夹弹窗失败：{exc}"}


_SAFE_OPEN_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".pdf", ".doc", ".docx", ".txt", ".md", ".json", ".csv"}


def _send_sse_event(handler, event_name: str, data: dict) -> None:
    payload = f"event: {event_name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")
    handler.wfile.write(payload)
    handler.wfile.flush()


def handle_post_raw(self, state, path: str, parsed) -> bool:
    # 轻量单文件/多文件暂存通道：供浏览器拖入文件夹/图片或 Ctrl+V 截图立刻落地到 _staging/，无 64MB 总量限制
    if path == "/api/ingest/stage-files":
        if not self._require_host():
            return True
        try:
            import base64
            qs = urllib.parse.parse_qs(parsed.query)
            ctype = (self.headers.get("Content-Type") or "").lower()
            length = int(self.headers.get("Content-Length") or 0)
            if length > 42_000_000:
                self._send_json(413, {"ok": False, "error": "单个请求超过 40MB 限制，请分批上传"})
                return True
            sid = str((qs.get("session_id") or [""])[0] or "").strip()
            staged: list[dict] = []
            if "application/json" in ctype:
                payload = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                sid = str(payload.get("session_id") or sid).strip()
                for idx_f, item in enumerate(payload.get("files") or [], 1):
                    if not isinstance(item, dict):
                        continue
                    b64 = str(item.get("data_b64") or "").strip()
                    if "," in b64 and b64.startswith("data:"):
                        b64 = b64.split(",", 1)[1]
                    if not b64:
                        continue
                    fname = str(item.get("name") or f"paper_{idx_f}.png").strip()
                    rel = str(item.get("rel_path") or fname).strip()
                    res_item = core.stage_uploaded_file(
                        fname,
                        base64.b64decode(b64),
                        batches_root=state.batches_root,
                        session_id=sid,
                        rel_path=rel,
                    )
                    sid = res_item["session_id"]
                    staged.append(res_item)
            else:
                raw_bytes = self.rfile.read(length) if length > 0 else b""
                fname = str((qs.get("filename") or ["paper.png"])[0] or "paper.png").strip()
                rel = str((qs.get("rel_path") or [fname])[0] or fname).strip()
                if raw_bytes:
                    res_item = core.stage_uploaded_file(
                        fname,
                        raw_bytes,
                        batches_root=state.batches_root,
                        session_id=sid,
                        rel_path=rel,
                    )
                    sid = res_item["session_id"]
                    staged.append(res_item)
            if not staged:
                self._send_json(400, {"ok": False, "error": "未收到有效文件"})
                return True
            self._send_json(200, {"ok": True, "session_id": sid, "files": staged})
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": f"暂存文件失败：{exc}"})
        return True

    # 答案独立流式解析通道（无需先建批次！放手即自动走 VLM stream=True 并实时推送 tok/s）
    if path == "/api/schema/stage-and-stream":
        if not self._require_host():
            return True
        import base64
        import time as _time
        from engine.exam_schema import extract_answer_source, normalize_schema, stream_parse_schema_via_vlm, summarize_schema

        qs = urllib.parse.parse_qs(parsed.query)
        ctype = (self.headers.get("Content-Type") or "").lower()
        length = int(self.headers.get("Content-Length") or 0)
        if length > 42_000_000:
            self._send_json(413, {"ok": False, "error": "答案文件超过 40MB 限制"})
            return True

        raw_filename = str((qs.get("filename") or [""])[0] or "").strip()
        subject = str((qs.get("subject") or [""])[0] or "").strip()
        req_vlm_profile = str((qs.get("vlm_profile") or [""])[0] or "").strip() or None
        src_file_path: Path | None = None
        raw_bytes: bytes | None = None
        try:
            if "application/json" in ctype and not (qs.get("filename") or [""])[0]:
                payload = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                raw_filename = str(payload.get("filename") or raw_filename).strip()
                subject = str(payload.get("subject") or subject).strip()
                req_vlm_profile = str(payload.get("vlm_profile") or req_vlm_profile or "").strip() or None
                sp = core._clean_path_str(str(payload.get("source_path") or ""))
                text_content = str(payload.get("text_content") or "")
                if sp:
                    src_file_path = Path(sp).expanduser().resolve()
                elif payload.get("data_b64"):
                    b64 = str(payload["data_b64"])
                    if "," in b64 and b64.startswith("data:"):
                        b64 = b64.split(",", 1)[1]
                    raw_bytes = base64.b64decode(b64)
                elif text_content.strip():
                    raw_bytes = text_content.encode("utf-8")
                    if not raw_filename:
                        raw_filename = "pasted_answer.txt"
            else:
                raw_bytes = self.rfile.read(length) if length > 0 else b""
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": f"读取答案输入失败：{exc}"})
            return True

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        try:
            stage_dir = (state.batches_root / "_staging" / f"ans_{int(_time.time() * 1000)}").resolve()
            stage_dir.mkdir(parents=True, exist_ok=True)
            if src_file_path is None:
                if not raw_bytes:
                    _send_sse_event(self, "error", {"ok": False, "error": "未收到答案文件内容"})
                    return True
                safe_name = Path(raw_filename or "answer.pdf").name
                if not Path(safe_name).suffix:
                    safe_name += ".pdf"
                tmp_in = stage_dir / ("source_" + safe_name)
                tmp_in.write_bytes(raw_bytes)
                src_file_path = tmp_in
            elif not src_file_path.is_file():
                _send_sse_event(self, "error", {"ok": False, "error": f"找不到答案文件：{src_file_path}"})
                return True

            # 若直接拖入的是 .json，免 API 秒级验证并直接完成
            if src_file_path.suffix.lower() == ".json":
                parsed_json = json.loads(src_file_path.read_text(encoding="utf-8-sig"))
                if not isinstance(parsed_json, dict):
                    raise ValueError("JSON 文件根节点必须是对象")
                norm = normalize_schema(parsed_json)
                summ = summarize_schema(norm)
                _send_sse_event(self, "done", {
                    "ok": True,
                    "direct_json": True,
                    "source_path": str(src_file_path),
                    "source_name": src_file_path.name,
                    "schema": norm,
                    "summary": summ,
                    "tokens": 0,
                    "tok_per_sec": 0,
                    "elapsed_s": 0.05,
                })
                return True

            is_word = src_file_path.suffix.lower() in (".doc", ".docx")
            _send_sse_event(self, "status", {
                "stage": "extracting",
                "source_path": str(src_file_path),
                "source_name": src_file_path.name,
                "message": (
                    f"正在转换 Word 答案并提取页面：{src_file_path.name}..."
                    if is_word else f"正在提取答案页：{src_file_path.name}..."
                ),
            })
            manifest = extract_answer_source(src_file_path, stage_dir)
            conv_note = ""
            cm = str(manifest.get("conversion_method") or "")
            if cm in ("word_com", "wps_com", "libreoffice"):
                conv_note = "（Word 无损转 PDF）"
            elif cm == "docx_xml_fallback":
                conv_note = "（DOCX 正文与内嵌图直提）"
            _send_sse_event(self, "status", {
                "stage": "streaming",
                "source_path": str(manifest.get("source_copy") or src_file_path),
                "source_name": manifest.get("source_name") or src_file_path.name,
                "page_count": manifest.get("page_count") or 1,
                "message": f"已提取 {manifest.get('page_count') or 1} 页{conv_note}，正在流式生成标准答案 JSON...",
            })
            frozen_vlm, vlm_summary = state._resolve_frozen_vlm(req_vlm_profile)
            with state.track_schema_parse(vlm_summary):
                res = stream_parse_schema_via_vlm(
                    manifest,
                    root=state.root,
                    subject=subject,
                    vlm_cfg=frozen_vlm,
                    on_event=lambda ev: _send_sse_event(self, ev.get("event") or "delta", ev),
                )
            summ = summarize_schema(res["schema"])
            _send_sse_event(self, "done", {
                "ok": True,
                "source_path": str(manifest.get("source_copy") or src_file_path),
                "source_name": manifest.get("source_name") or src_file_path.name,
                "schema": res["schema"],
                "summary": summ,
                "tokens": res["tokens"],
                "tok_per_sec": res["tok_per_sec"],
                "elapsed_s": res["elapsed_s"],
                "model": res.get("model") or "",
            })
        except Exception as exc:
            try:
                _send_sse_event(self, "error", {"ok": False, "error": str(exc)})
            except Exception:
                pass
        return True

    # 大文件上传通道：单张/多张试卷照片直接上传入库（支持拖放图片或 Ctrl+V 剪贴板贴图）
    if path == "/api/ingest/upload":
        if not self._require_host():
            return True
        try:
            import base64
            qs = urllib.parse.parse_qs(parsed.query)
            ctype = (self.headers.get("Content-Type") or "").lower()
            length = int(self.headers.get("Content-Length") or 0)
            if length > 68_000_000:
                self._send_json(413, {"ok": False, "error": "上传试卷图片总大小超过 64MB 限制，大批量请直接使用文件夹路径导入"})
                return True
            files_to_ingest: list[tuple[str, bytes]] = []
            subject = str((qs.get("subject") or ["通用"])[0] or "通用").strip()
            batch_name = str((qs.get("batch_name") or [""])[0] or "").strip() or None
            if "application/json" in ctype:
                payload = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                subject = str(payload.get("subject") or subject or "通用").strip()
                batch_name = str(payload.get("batch_name") or batch_name or "").strip() or None
                for idx_f, item in enumerate(payload.get("files") or [], 1):
                    if not isinstance(item, dict):
                        continue
                    b64 = str(item.get("data_b64") or "").strip()
                    if "," in b64 and b64.startswith("data:"):
                        b64 = b64.split(",", 1)[1]
                    if not b64:
                        continue
                    fname = str(item.get("name") or f"paper_{idx_f}.png").strip()
                    files_to_ingest.append((fname, base64.b64decode(b64)))
            else:
                raw_bytes = self.rfile.read(length) if length > 0 else b""
                fname = str((qs.get("filename") or ["paper.png"])[0] or "paper.png").strip()
                if raw_bytes:
                    files_to_ingest.append((fname, raw_bytes))
            if not files_to_ingest:
                self._send_json(400, {"ok": False, "error": "未收到有效试卷图片"})
                return True
            state.bus.publish({"source": "gui", "step": "ingest", "status": "running", "message": f"正在导入 {len(files_to_ingest)} 张试卷图片..."})
            meta = core.ingest_uploaded_images(
                files=files_to_ingest,
                subject=subject,
                batches_root=state.batches_root,
                batch_name=batch_name,
                progress_cb=lambda m: state.bus.publish({"source": "gui", "step": "ingest", "status": "running", "message": m}),
            )
            msg = f"入库完成：{meta['batch_id']}，新增 {meta['last_imported']} 张（跳过重复 {meta['last_skipped_dup']} 张）"
            state.bus.publish({"source": "gui", "step": "ingest", "status": "done", "message": msg})
            self._send_json(200, {"ok": True, "batch": meta, "message": msg})
        except Exception as exc:
            state.bus.publish({"source": "gui", "step": "ingest", "status": "error", "message": f"图片入库失败：{exc}"})
            self._send_json(400, {"ok": False, "error": str(exc)})
        return True

    # 大文件上传通道：答案 PDF/图片/剪贴板文本直传（最高 40MB，支持二进制直传、JSON base64、纯文本或本机路径）
    if path == "/api/schema/upload-source":
        if not self._require_host():
            return True
        try:
            import base64
            from engine.exam_schema import extract_answer_source
            qs = urllib.parse.parse_qs(parsed.query)
            ctype = (self.headers.get("Content-Type") or "").lower()
            length = int(self.headers.get("Content-Length") or 0)
            if length > 42_000_000:
                self._send_json(413, {"ok": False, "error": "答案文件超过 40MB 限制"})
                return True
            bid = str((qs.get("batch_id") or [""])[0] or "").strip()
            raw_filename = str((qs.get("filename") or [""])[0] or "").strip()
            auto_ai = (qs.get("auto_ai") or ["0"])[0] in ("1", "true", "yes")
            src_file_path: Path | None = None
            raw_bytes: bytes | None = None
            if "application/json" in ctype:
                payload = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                bid = str(payload.get("batch_id") or bid).strip()
                raw_filename = str(payload.get("filename") or raw_filename).strip()
                auto_ai = bool(payload.get("auto_ai", auto_ai))
                sp = core._clean_path_str(str(payload.get("source_path") or ""))
                text_content = str(payload.get("text_content") or "")
                if sp:
                    src_file_path = Path(sp).expanduser().resolve()
                elif payload.get("data_b64"):
                    b64 = str(payload["data_b64"])
                    if "," in b64 and b64.startswith("data:"):
                        b64 = b64.split(",", 1)[1]
                    raw_bytes = base64.b64decode(b64)
                elif text_content.strip():
                    raw_bytes = text_content.encode("utf-8")
                    if not raw_filename:
                        raw_filename = "pasted_answer.txt"
            else:
                raw_bytes = self.rfile.read(length) if length > 0 else b""

            batch = (
                next((b for b in core.list_batches(state.batches_root) if b["batch_id"] == bid), None)
                if bid else core.get_active_batch(state.batches_root)
            )
            if not batch:
                self._send_json(400, {"ok": False, "error": "请先选择或导入一个试卷批次"})
                return True
            bdir = core.batch_root_dir(batch)
            out_src_dir = bdir / "answer_source"
            out_src_dir.mkdir(parents=True, exist_ok=True)
            if src_file_path is None:
                if not raw_bytes:
                    self._send_json(400, {"ok": False, "error": "未收到答案文件内容"})
                    return True
                safe_name = Path(raw_filename or "answer.pdf").name
                if not Path(safe_name).suffix:
                    safe_name += ".pdf"
                tmp_in = out_src_dir / ("upload_" + safe_name)
                tmp_in.write_bytes(raw_bytes)
                src_file_path = tmp_in
            manifest = extract_answer_source(src_file_path, out_src_dir)
            imgs = manifest.get("rendered_images") or []
            txt_file = manifest.get("extracted_text_file") or ""
            ai_prompt = (
                f"用户刚刚为批次「{batch['batch_id']}」上传了一份试卷标准答案文件：{manifest['source_name']}（共 {manifest['page_count']} 页）。\n"
                f"- 已提取的清晰答案页图片：{json.dumps(imgs, ensure_ascii=False)}\n"
                + (f"- 已提取的 PDF 文本文件：{txt_file}\n" if txt_file else "")
                + "请你以图片视觉印刷内容为准（结合提取文本交叉校验），完整整理出所有选择题与填空/实验题，严格遵守以下规范：\n"
                + "1. 先读取原卷真实分值写入 scoring 与每题 score/scores；选择题键用纯数字，多选题字母升序无空格，漏选分 partial_score 优先按原卷否则默认 score*0.5；\n"
                + "2. 填空/实验题按严格逐空 0/1 拆槽（answers/scores 长度等于 blanks），无子问用 \"无小题号\"，有子问用纯编号 \"1\"/\"2\"；同一空多个等价答案用 \" | \" 分隔，严禁合并独立空；\n"
                + "3. 剥离【解析】【详解】、答：、分值括号等冗余说明；开放主观空（合理即可等）以 \"开放:\" 开头；画图/连线题设 discard_if_figure=true；公式用 LaTeX `$...$` 且反斜杠双写。\n"
                + f"请先将标准 exam_schema JSON 写入 `{out_src_dir / 'parsed_schema.json'}`，再立即执行同构 CLI 生效并推送界面：\n"
                + f"`python -m apps.workbench schema set --batch \"{batch['batch_id']}\" --file \"{out_src_dir / 'parsed_schema.json'}\" --hub http://127.0.0.1:{state.port} --json`\n"
                + "完成后用简明中文向用户汇报已解析的选择题数、填空题大题数与总分。"
            )
            ai_started = None
            if auto_ai:
                ai_started = state.start_ai_helper({
                    "message": ai_prompt,
                    "surface": "workbench",
                    "mode": "yolo",
                    "attach_screenshot": False,
                })
            state.bus.publish({"source": "gui", "step": "schema", "status": "done", "message": f"已提取答案源文件：{manifest['source_name']}（{manifest['page_count']} 页）"})
            self._send_json(200, {
                "ok": True,
                "batch_id": batch["batch_id"],
                "manifest": manifest,
                "ai_prompt": ai_prompt,
                "ai_started": ai_started,
            })
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": f"答案源文件提取失败：{exc}"})
        return True

    return False


def handle_post_batch_schema(self, state, path: str, body: dict) -> bool:
    if path == "/api/schema":
        try:
            from engine.exam_schema import load_batch_schema, save_batch_schema, summarize_schema
            bid = str(body.get("batch_id") or "").strip()
            batch = (
                next((b for b in core.list_batches(state.batches_root) if b["batch_id"] == bid), None)
                if bid else core.get_active_batch(state.batches_root)
            )
            if not batch:
                self._send_json(400, {"ok": False, "error": "请先选择或导入批次"})
                return True
            bdir = core.batch_root_dir(batch)
            raw_schema = body.get("schema")
            if raw_schema is None and ("multi_choice_partial_ratio" in body or "scoring" in body):
                # 仅更新判分规则（如修改多选题漏选比例），保留现有题目答案
                existing = load_batch_schema(bdir) or {}
                sc_cfg = dict(existing.get("scoring") or {})
                if isinstance(body.get("scoring"), dict):
                    sc_cfg.update(body["scoring"])
                if "multi_choice_partial_ratio" in body:
                    ratio = float(body["multi_choice_partial_ratio"])
                    sc_cfg["multi_choice_partial_ratio"] = ratio
                    # 同步按新比例更新未手动指定的多选题漏选分
                    for c in (existing.get("choices") or {}).values():
                        if isinstance(c, dict) and c.get("type") == "multi":
                            c["partial_score"] = round(float(c.get("score") or sc_cfg.get("default_choice_multi_score") or 6.0) * ratio, 2)
                existing["scoring"] = sc_cfg
                raw_schema = existing
            if not isinstance(raw_schema, dict):
                self._send_json(400, {"ok": False, "error": "缺少有效的 schema JSON 对象"})
                return True
            saved = save_batch_schema(bdir, raw_schema)
            summ = summarize_schema(saved)
            state.bus.publish({
                "source": str(body.get("source") or "gui"),
                "step": "schema",
                "status": "done",
                "batch_id": batch["batch_id"],
                "schema_summary": summ,
                "message": f"已保存试卷标准答案（选择 {summ['choice_count']} 题 / 填空 {summ['fill_question_count']} 大题 {summ['fill_blank_count']} 空 / 满分 {summ['total_possible_score']}）",
            })
            self._send_json(200, {"ok": True, "batch_id": batch["batch_id"], "schema": saved, "summary": summ})
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": f"保存试卷答案失败：{exc}"})
        return True

    if path == "/api/schema/clear":
        bid = str(body.get("batch_id") or "").strip()
        batch = (
            next((b for b in core.list_batches(state.batches_root) if b["batch_id"] == bid), None)
            if bid else core.get_active_batch(state.batches_root)
        )
        if batch:
            sp = core.batch_root_dir(batch) / "exam_schema.json"
            if sp.is_file():
                sp.unlink()
            state.bus.publish({"source": "gui", "step": "schema", "status": "done", "message": "已清除当前批次标准答案（恢复通用识别模式）"})
        self._send_json(200, {"ok": True})
        return True

    if path == "/api/schema/parse-vlm":
        try:
            from engine.exam_schema import parse_schema_via_vlm, save_batch_schema, summarize_schema
            bid = str(body.get("batch_id") or "").strip()
            batch = (
                next((b for b in core.list_batches(state.batches_root) if b["batch_id"] == bid), None)
                if bid else core.get_active_batch(state.batches_root)
            )
            if not batch:
                self._send_json(400, {"ok": False, "error": "当前无活跃批次"})
                return True
            bdir = core.batch_root_dir(batch)
            manifest = core.read_json(bdir / "answer_source" / "manifest.json", None)
            if not manifest:
                self._send_json(400, {"ok": False, "error": "请先上传答案 PDF 或图片文件"})
                return True
            req_vlm_profile = str(body.get("vlm_profile") or "").strip() or None
            frozen_vlm, vlm_summary = state._resolve_frozen_vlm(req_vlm_profile)
            with state.track_schema_parse(vlm_summary):
                parsed_sc = parse_schema_via_vlm(
                    manifest,
                    root=state.root,
                    subject=str(batch.get("subject") or ""),
                    title=str(batch.get("batch_id") or ""),
                    vlm_cfg=frozen_vlm,
                )
            saved = save_batch_schema(bdir, parsed_sc)
            summ = summarize_schema(saved)
            state.bus.publish({
                "source": "gui",
                "step": "schema",
                "status": "done",
                "batch_id": batch["batch_id"],
                "schema_summary": summ,
                "message": f"VLM 直连解析答案完成：选择 {summ['choice_count']} 题 / 填空 {summ['fill_blank_count']} 空",
            })
            self._send_json(200, {"ok": True, "batch_id": batch["batch_id"], "schema": saved, "summary": summ})
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": f"VLM 解析答案失败：{exc}"})
        return True

    if path == "/api/pick-folder":
        init_dir = body.get("initial_dir") or state.root
        res = pick_windows_folder(initial_dir=init_dir)
        self._send_json(200 if res.get("ok") else 500, res)
        return True

    if path == "/api/ingest/inspect-path":
        res = core.inspect_ingest_path(str(body.get("path") or ""), state.batches_root)
        self._send_json(200 if res.get("ok") else 400, res)
        return True

    if path == "/api/schema/inspect-path":
        cleaned = core._clean_path_str(str(body.get("path") or ""))
        if not cleaned:
            self._send_json(400, {"ok": False, "error": "路径为空"})
            return True
        p = Path(cleaned).expanduser()
        try:
            p = p.resolve()
        except OSError:
            self._send_json(400, {"ok": False, "error": f"无效文件路径：{cleaned}"})
            return True
        allowed_ext = set(exam_schema_mod.ANSWER_SUPPORTED_EXTS)
        if not p.is_file():
            self._send_json(400, {"ok": False, "error": f"找不到该答案文件：{p}"})
            return True
        if p.suffix.lower() not in allowed_ext:
            self._send_json(400, {"ok": False, "error": f"暂不支持该答案文件类型：{p.suffix}（支持 PDF / Word(.doc/.docx) / 图片 / TXT / JSON）"})
            return True
        self._send_json(200, {
            "ok": True,
            "path": str(p),
            "name": p.name,
            "ext": p.suffix.lower(),
            "size_bytes": p.stat().st_size,
        })
        return True

    if path == "/api/system/open-path":
        if not self._require_host():
            return True
        raw_p = core._clean_path_str(str(body.get("path") or ""))
        if not raw_p:
            self._send_json(400, {"ok": False, "error": "路径为空"})
            return True
        try:
            p = Path(raw_p).expanduser().resolve()
            if not p.exists():
                self._send_json(404, {"ok": False, "error": f"找不到目标文件或文件夹：{p}"})
                return True
            if p.is_file() and p.suffix.lower() not in _SAFE_OPEN_EXTS:
                self._send_json(403, {"ok": False, "error": f"出于安全考虑，不允许直接打开此后缀文件：{p.suffix}"})
                return True
            if os.name == "nt":
                os.startfile(str(p))  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["xdg-open", str(p)])
            self._send_json(200, {"ok": True, "path": str(p)})
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": f"打开文件失败：{exc}"})
        return True

    if path == "/api/system/open-url":
        if not self._require_host():
            return True
        raw_url = str(body.get("url") or "").strip()
        parsed_u = urllib.parse.urlparse(raw_url)
        allowed_ports = {state.port, 8888, 8900, 8901, 8904, 8905}
        if parsed_u.scheme not in ("http", "https") or not parsed_u.hostname:
            self._send_json(400, {"ok": False, "error": f"无效的网页地址：{raw_url}"})
            return True
        if parsed_u.port not in allowed_ports:
            self._send_json(403, {"ok": False, "error": f"仅允许打开本工作台关联端口，拒绝端口：{parsed_u.port}"})
            return True
        try:
            opened = webbrowser.open(raw_url, new=2)
            if not opened and os.name == "nt":
                os.startfile(raw_url)  # type: ignore[attr-defined]
            self._send_json(200, {"ok": True, "url": raw_url})
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": f"打开网页失败：{exc}"})
        return True

    if path == "/api/ingest":
        source_dir = core._clean_path_str(str(body.get("source_dir") or ""))
        subject = str(body.get("subject") or "物理").strip() or "物理"
        batch_name = str(body.get("batch_name") or "").strip() or None
        selected_files = body.get("selected_files") if isinstance(body.get("selected_files"), list) else None
        file_subjects = body.get("file_subjects") if isinstance(body.get("file_subjects"), dict) else None
        work_mode = str(body.get("work_mode") or core.get_work_mode(state.batches_root)).strip()
        if "copy_images" in body:
            copy_images = bool(body.get("copy_images"))
        else:
            copy_images = work_mode == "iteration"
        staged_schema = body.get("staged_schema") if isinstance(body.get("staged_schema"), dict) else None
        try:
            act_tip = "正在整理试卷入库..." if copy_images else "正在建立轻量改卷索引（不复制原图）..."
            state.bus.publish({"source": "gui", "step": "ingest", "status": "running", "message": act_tip})
            meta = core.ingest_batch(
                source_dir=source_dir,
                subject=subject,
                batches_root=state.batches_root,
                batch_name=batch_name,
                selected_files=selected_files,
                file_subjects=file_subjects,
                copy_images=copy_images,
                progress_cb=lambda m: state.bus.publish({"source": "gui", "step": "ingest", "status": "running", "message": m}),
            )
            if staged_schema:
                from engine.exam_schema import save_batch_schema
                save_batch_schema(core.batch_root_dir(meta), staged_schema)
            mode_tag = "入库完成" if copy_images else "改卷就绪（零拷贝引用）"
            msg = f"{mode_tag}：{meta['batch_id']}，共 {meta['last_imported']} 张（跳过重复 {meta['last_skipped_dup']} 张）"
            state.bus.publish({"source": "gui", "step": "ingest", "status": "done", "message": msg})
            self._send_json(200, {"ok": True, "batch": meta, "message": msg})
        except Exception as exc:
            state.bus.publish({"source": "gui", "step": "ingest", "status": "error", "message": f"导入失败：{exc}"})
            self._send_json(400, {"ok": False, "error": str(exc)})
        return True

    if path == "/api/batch/select":
        bid = str(body.get("batch_id") or "").strip()
        meta = core.set_active_batch(bid, state.batches_root)
        if not meta:
            self._send_json(404, {"ok": False, "error": "找不到指定批次"})
            return True
        # 切换批次时关闭旧批次的 8904 服务，防止再次点击进入时停留在旧批次
        with state._lock:
            rev_info = state.procs.get("review")
        if rev_info:
            prev_dir = str((rev_info.get("extra") or {}).get("recognize_dir") or "")
            next_dir = str(Path(meta["recognize_dir"]).resolve())
            if prev_dir and prev_dir != next_dir:
                state.stop_service("review")
        state.bus.publish({"source": "gui", "step": "overview", "status": "done", "message": f"已切换到批次：{bid}"})
        self._send_json(200, {"ok": True, "batch": meta})
        return True

    return False
