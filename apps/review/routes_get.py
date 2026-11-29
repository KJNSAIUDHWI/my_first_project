# -*- coding: utf-8 -*-
"""识别审校服务 GET 路由处理模块（静态资源、状态、判分导出、SSE 与工作台代理）。"""
from __future__ import annotations

import io
import json
import mimetypes
import queue
import time
import urllib.parse
import urllib.request
from pathlib import Path
from urllib.parse import unquote, urlparse

from PIL import Image

from apps.review.store_base import LABELS, _read_json_safe


def handle_get(self, ctx):
    store = ctx.store
    claims = ctx.claims
    bus = ctx.bus
    ui_states = ctx.ui_states
    ui_lock = ctx.ui_lock
    stop_event = ctx.stop_event
    runtime_cfg = ctx.runtime_cfg
    token = ctx.token
    template_path = ctx.template_path
    static_dir = ctx.static_dir
    shared_dir = ctx.shared_dir
    allow_sync_data = ctx.allow_sync_data
    hub_port = ctx.hub_port
    _serve_static_file = ctx._serve_static_file
    _load_grading_snapshot = ctx._load_grading_snapshot
    _proxy_hub = ctx._proxy_hub
    _latest_ui_state = ctx._latest_ui_state

    parsed = urlparse(self.path)
    name = unquote(parsed.path)
    qs = urllib.parse.parse_qs(parsed.query)
    if name == '/':
        template = template_path.read_text(encoding='utf-8')
        return self.reply(template.replace('__TOKEN__', token).encode(), content_type='text/html; charset=utf-8')
    if name.startswith('/static/'):
        return _serve_static_file(self, static_dir, name.removeprefix('/static/'))
    if name.startswith('/shared/'):
        return _serve_static_file(self, shared_dir, name.removeprefix('/shared/'))
    if name == '/api/events':
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Connection', 'keep-alive')
        self.end_headers()
        q = bus.subscribe()
        try:
            self.wfile.write(b': connected\n\n')
            self.wfile.flush()
            while not stop_event.is_set():
                try:
                    ev = q.get(timeout=5)
                    chunk = ('data: ' + json.dumps(ev, ensure_ascii=False) + '\n\n').encode('utf-8')
                    self.wfile.write(chunk)
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b': keepalive\n\n')
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            bus.unsubscribe(q)
        return
    if name == '/api/ui-state':
        cid = str((qs.get('client_id') or [''])[0] or '').strip()
        with ui_lock:
            all_clients = {k: {kk: vv for kk, vv in v.items() if kk != '_ts'} for k, v in ui_states.items()}
        cur = _latest_ui_state(cid)
        cur.pop('_ts', None)
        return self.reply({'ok': True, 'active': cur, 'clients': all_clients, 'page_revs': store.page_revs_snapshot()})
    if name == '/api/review/status':
        try:
            results = _read_json_safe(store.folder / 'results.json')
            fb = store.read()
            fb_items = fb.get('items') or {}
            pages = results.get('pages') or []
            reviewed = sum(1 for p in pages if fb_items.get(p.get('id'), {}).get('label'))
            issue_items = []
            for p in pages:
                for it in (p.get('items') or []):
                    if (it.get('issues') or []) or it.get('status') in ('调用失败', '结构异常', '待复核'):
                        issue_items.append({
                            'page_id': p.get('id'),
                            'item_id': it.get('id'),
                            'kind': it.get('kind'),
                            'number': it.get('number'),
                            'status': it.get('status'),
                            'issues': it.get('issues') or [],
                        })
            cur_ui = _latest_ui_state()
            cur_ui.pop('_ts', None)
            return self.reply({
                'ok': True,
                'folder': str(store.folder),
                'pages_total': len(pages),
                'pages_reviewed': reviewed,
                'issue_count': len(issue_items),
                'issue_items': issue_items[:60],
                'stats': results.get('stats') or {},
                'locks': claims.snapshot(),
                'ui_state': cur_ui,
                'page_revs': store.page_revs_snapshot(),
            })
        except (OSError, ValueError) as exc:
            return self.reply({'ok': False, 'error': str(exc)}, 409)
    if name.startswith('/api/review/page/'):
        pid = name[len('/api/review/page/'):].strip('/')
        try:
            return self.reply(store.get_page_detail(pid))
        except ValueError as exc:
            return self.reply({'ok': False, 'error': str(exc)}, 404)
    if name == '/api/hub/events':
        # SSE 代理：把 8888 的 AI 会话实时事件转发给 8904 抽屉
        url = f'http://127.0.0.1:{int(hub_port)}/api/events'
        try:
            req = urllib.request.Request(url, method='GET')
            with urllib.request.urlopen(req, timeout=15) as resp:
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
                self.send_header('Cache-Control', 'no-cache')
                self.send_header('Connection', 'keep-alive')
                self.end_headers()
                while not stop_event.is_set():
                    line = resp.readline()
                    if not line:
                        break
                    self.wfile.write(line)
                    self.wfile.flush()
        except Exception:
            pass
        return
    if name.startswith('/api/hub/'):
        target_path = '/api/' + name[len('/api/hub/'):]
        if parsed.query:
            target_path += '?' + parsed.query
        return _proxy_hub(self, 'GET', target_path)
    if name == '/api/state':
        try:
            results_path = store.folder/'results.json'
            result = _read_json_safe(results_path)
            live = store.folder/'benchmark_live.json'
            if live.is_file() and not result.get('benchmark'):
                result['benchmark'] = _read_json_safe(live)
            mtime = results_path.stat().st_mtime if results_path.is_file() else 0.0
            fb_now = store.read()
            sc_now, grading_now = _load_grading_snapshot(result, fb_now)
            try:
                from engine.row_layout import build_batch_row_layouts
                row_layouts_now = build_batch_row_layouts(result, store.folder, allow_cv_fallback=True)
            except Exception:
                row_layouts_now = result.get('row_layouts') if isinstance(result.get('row_layouts'), dict) else {}
            from engine.lan_collab import resolve_default_user_name
            return self.reply({
                'result': result,
                'feedback': fb_now,
                'locks': claims.snapshot(),
                'results_mtime': mtime,
                'page_revs': store.page_revs_snapshot(),
                'work_mode': runtime_cfg['work_mode'],
                'schema': sc_now,
                'grading': grading_now,
                'row_layouts': row_layouts_now,
                'default_user_name': resolve_default_user_name((self.client_address or ('', 0))[0]),
            })
        except (OSError, ValueError) as exc:
            return self.reply({'error': str(exc)}, 409)
    if name in ('/api/grading', '/api/grading.csv'):
        try:
            from engine.exam_schema import export_scores_csv
            res_now = _read_json_safe(store.folder / 'results.json')
            fb_now = store.read()
            sc_now, grading_now = _load_grading_snapshot(res_now, fb_now)
            if name == '/api/grading.csv':
                csv_bytes = export_scores_csv(res_now, fb_now, sc_now).encode('utf-8')
                fname = urllib.parse.quote(f'{store.folder.parent.name or "exam"}_成绩单.csv')
                self.send_response(200)
                self.send_header('Content-Type', 'text/csv; charset=utf-8')
                self.send_header('Content-Disposition', f"attachment; filename*=UTF-8''{fname}")
                self.send_header('Content-Length', str(len(csv_bytes)))
                self.end_headers()
                self.wfile.write(csv_bytes)
                return
            return self.reply({'ok': True, 'work_mode': runtime_cfg['work_mode'], **grading_now})
        except (OSError, ValueError) as exc:
            return self.reply({'ok': False, 'error': str(exc)}, 409)
    if name == '/api/locks':
        return self.reply({'ok': True, 'locks': claims.snapshot()})
    if name == '/api/live':
        try:
            results_path = store.folder/'results.json'
            mtime = results_path.stat().st_mtime if results_path.is_file() else 0.0
            res_meta = {}
            res_loaded = None
            try:
                res = _read_json_safe(results_path, retries=3, delay=0.02)
                res_loaded = res
                st = res.get('stats') or {}
                pages_list = res.get('pages') or []
                res_meta = {
                    'result_status': str(res.get('status') or ''),
                    'pages_count': len(pages_list),
                    'items_with_transcription': int(st.get('items_with_transcription') if 'items_with_transcription' in st else sum('transcription' in it for p in pages_list for it in (p.get('items') or []))),
                    'stats': st,
                }
            except Exception:
                pass
            fb_now = store.read()
            _, grading_now = _load_grading_snapshot(res_loaded, fb_now)
            return self.reply({
                'ok': True,
                'feedback': fb_now,
                'locks': claims.snapshot(),
                'results_mtime': mtime,
                'page_revs': store.page_revs_snapshot(),
                'work_mode': runtime_cfg['work_mode'],
                'grading': grading_now,
                **res_meta,
            })
        except (OSError, ValueError) as exc:
            return self.reply({'ok': False, 'error': str(exc)}, 409)
    if name.startswith('/asset/'):
        rel = name.removeprefix('/asset/')
        path = (store.folder/rel).resolve()
        if not path.is_relative_to(store.folder) or path.suffix.lower() not in ('.png', '.jpg', '.jpeg', '.svg', '.js', '.css', '.woff', '.woff2', '.ttf'):
            return self.reply({'error': '文件不存在'}, 404)
        if path.is_file():
            return self.reply(path.read_bytes(), content_type=mimetypes.guess_type(str(path))[0] or 'application/octet-stream')
        # 兼容内存暂存 Crop 模式：若 crops/<id>.png 未落盘，按需从原图内存裁切返回
        if rel.startswith('crops/') and rel.endswith('.png'):
            try:
                item_id = Path(rel).stem
                res = _read_json_safe(store.folder / 'results.json')
                for pg in (res.get('pages') or []):
                    it = next((x for x in (pg.get('items') or []) if x.get('id') == item_id), None)
                    if it and it.get('box') and pg.get('image'):
                        src_im_p = store.folder / pg['image']
                        if src_im_p.is_file():
                            with Image.open(src_im_p) as full_im:
                                rgb = full_im.convert('RGB')
                                b = [max(0, int(it['box'][0])), max(0, int(it['box'][1])), min(rgb.width, int(it['box'][2])), min(rgb.height, int(it['box'][3]))]
                                if b[2] > b[0] and b[3] > b[1]:
                                    crop_im = rgb.crop(b)
                                    buf = io.BytesIO()
                                    crop_im.save(buf, format='PNG')
                                    crop_im.close()
                                    return self.reply(buf.getvalue(), content_type='image/png')
            except Exception:
                pass
        return self.reply({'error': '文件不存在'}, 404)
    self.reply({'error': '接口不存在'}, 404)
