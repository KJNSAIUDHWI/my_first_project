"""本地识别验收与合一审阅服务（支持整页确认、原地改答案/改框并同步提交 data/m1 训练日志）。"""
from __future__ import annotations

import argparse
import hashlib
import json
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from engine.lan_collab import ClaimManager, print_access_urls, resolve_host  # noqa: E402
from apps.review.store_base import (  # noqa: E402
    ALL_BOX_CLS,
    LABELS,
    M1_CLS,
    M2_CLS,
    M3_CLS,
    VALID_ITEM_KINDS,
    VLM_RECOG_CLS,
    ReviewEventBus,
    _find_local_katex_cache,
    _read_json_safe,
    prepare_math_assets,
)
from apps.review.store_crud import ReviewCrudMixin  # noqa: E402
from apps.review.store_submit import ReviewSubmitMixin  # noqa: E402
from apps.review.store_recognize import ReviewRecognizeMixin  # noqa: E402
from apps.review.routes_get import handle_get  # noqa: E402
from apps.review.routes_post import handle_post  # noqa: E402


class ReviewStore(ReviewCrudMixin, ReviewSubmitMixin, ReviewRecognizeMixin):
    def __init__(self, folder):
        self.folder = Path(folder).resolve()
        self.path = self.folder/'feedback.json'
        self.lock = threading.RLock()
        self._page_locks_guard = threading.Lock()
        self._page_locks: dict[str, threading.RLock] = {}
        self._page_revs: dict[str, int] = {}
        # Bind feedback to immutable input/model manifest, not changing completion status.
        self.identity = hashlib.sha256((self.folder/'manifest.json').read_bytes()).hexdigest()

    def _resolve_root_dir(self) -> Path:
        return ROOT_DIR


def make_server(folder, port=8903, host='127.0.0.1', lock_ttl=300, allow_sync_data=True, client_factory=None, hub_port=8888, work_mode='grading'):
    store = ReviewStore(folder)
    claims = ClaimManager(ttl_seconds=lock_ttl)
    bus = ReviewEventBus()
    ui_states: dict[str, dict] = {}
    ui_lock = threading.Lock()
    stop_event = threading.Event()
    runtime_cfg = {'work_mode': work_mode if work_mode in ('grading', 'iteration') else 'grading'}
    token = secrets.token_urlsafe(24)
    template_path = Path(__file__).resolve().parent / 'index.html'
    static_dir = (Path(__file__).resolve().parent / 'static').resolve()
    shared_dir = (Path(__file__).resolve().parent.parent / 'shared').resolve()
    _STATIC_MIME = {
        '.js': 'application/javascript; charset=utf-8',
        '.css': 'text/css; charset=utf-8',
        '.svg': 'image/svg+xml',
        '.png': 'image/png',
        '.jpg': 'image/jpeg',
        '.jpeg': 'image/jpeg',
        '.json': 'application/json; charset=utf-8',
        '.woff': 'font/woff',
        '.woff2': 'font/woff2',
        '.ttf': 'font/ttf',
    }

    def _serve_static_file(handler: BaseHTTPRequestHandler, base_dir: Path, rel: str):
        clean_rel = (rel or '').lstrip('/').replace('\\', '/')
        if not clean_rel or '..' in Path(clean_rel).parts:
            return handler.reply({'error': '文件不存在'}, 404)
        try:
            target = (base_dir / clean_rel).resolve()
        except OSError:
            return handler.reply({'error': '文件不存在'}, 404)
        if not target.is_relative_to(base_dir):
            return handler.reply({'error': '禁止访问'}, 403)
        ctype = _STATIC_MIME.get(target.suffix.lower())
        if not ctype or not target.is_file():
            return handler.reply({'error': '文件不存在'}, 404)
        return handler.reply(target.read_bytes(), content_type=ctype)

    def _load_grading_snapshot(result_obj: dict | None = None, fb_obj: dict | None = None) -> tuple[dict | None, dict]:
        from engine.exam_schema import load_batch_schema, grade_batch
        sc = load_batch_schema(store.folder) or load_batch_schema(store.folder.parent)
        res = result_obj if isinstance(result_obj, dict) else _read_json_safe(store.folder / 'results.json')
        fb = fb_obj if isinstance(fb_obj, dict) else store.read()
        return sc, grade_batch(res, fb, sc)

    def _is_loopback_cli(handler: BaseHTTPRequestHandler) -> bool:
        ip = str((handler.client_address or ('', 0))[0])
        if ip not in ('127.0.0.1', '::1', 'localhost'):
            return False
        if handler.headers.get('Origin'):
            return False
        return handler.headers.get('X-AutoGrade-Internal') == 'cli'

    def _proxy_hub(handler: BaseHTTPRequestHandler, method: str, target_path: str, raw_body: bytes | None = None):
        """将 8904 页内 AI 帮手 / Agent 探测 / 离屏截图请求同源代理到 8888 工作台，零 CORS 冲突且共享多会话管理器。"""
        url = f'http://127.0.0.1:{int(hub_port)}{target_path}'
        headers = {}
        if raw_body is not None:
            headers['Content-Type'] = 'application/json'
        req = urllib.request.Request(url, data=raw_body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                data = resp.read()
                ctype = resp.headers.get('Content-Type') or 'application/json; charset=utf-8'
                return handler.reply(data, code=resp.status, content_type=ctype)
        except urllib.error.HTTPError as exc:
            try:
                data = exc.read()
            except Exception:
                data = json.dumps({'ok': False, 'error': f'工作台返回 HTTP {exc.code}'}, ensure_ascii=False).encode()
            return handler.reply(data, code=exc.code)
        except Exception as exc:
            return handler.reply({
                'ok': False,
                'error': f'无法连接工作台控制中心 (127.0.0.1:{hub_port})，请先启动工作台后再使用 AI 帮手：{exc}',
            }, 503)

    def _latest_ui_state(client_id: str = '') -> dict:
        with ui_lock:
            now = time.time()
            # 清理 10 分钟未活跃的客户端 UI 快照
            stale = [k for k, v in ui_states.items() if now - float(v.get('_ts') or 0) > 600]
            for k in stale:
                ui_states.pop(k, None)
            if client_id and client_id in ui_states:
                return dict(ui_states[client_id])
            if not ui_states:
                return {}
            latest = max(ui_states.values(), key=lambda x: float(x.get('_ts') or 0))
            return dict(latest)


    ctx = SimpleNamespace(
        store=store,
        claims=claims,
        bus=bus,
        ui_states=ui_states,
        ui_lock=ui_lock,
        stop_event=stop_event,
        runtime_cfg=runtime_cfg,
        token=token,
        template_path=template_path,
        static_dir=static_dir,
        shared_dir=shared_dir,
        allow_sync_data=allow_sync_data,
        client_factory=client_factory,
        hub_port=hub_port,
        _serve_static_file=_serve_static_file,
        _load_grading_snapshot=_load_grading_snapshot,
        _is_loopback_cli=_is_loopback_cli,
        _proxy_hub=_proxy_hub,
        _latest_ui_state=_latest_ui_state,
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, value, code=200, content_type='application/json; charset=utf-8'):
            body = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            return handle_get(self, ctx)

        def do_POST(self):
            return handle_post(self, ctx)

    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    srv._stop_event = stop_event
    return srv


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dir', type=Path, required=True)
    parser.add_argument('--port', type=int, default=8903)
    parser.add_argument('--hub-port', type=int, default=8888, help='主控工作台端口（用于 8904 内 AI 帮手同源代理）')
    parser.add_argument('--work-mode', default='grading', choices=['grading', 'iteration'], help='工作模式：grading（改试卷模式）/ iteration（模型迭代模式）')
    parser.add_argument('--host', default=None, help='监听地址，默认 127.0.0.1；多人局域网协作传 --lan 或 --host 0.0.0.0')
    parser.add_argument('--lan', action='store_true', help='开启局域网监听（等价于 --host 0.0.0.0）')
    parser.add_argument('--lock-ttl', type=int, default=300, help='多人协作单页锁定超时秒数，默认 300 秒')
    args = parser.parse_args()
    prepare_math_assets(args.dir, async_download=True)
    host = resolve_host(args.host, args.lan)
    server = make_server(args.dir, args.port, host=host, lock_ttl=args.lock_ttl, hub_port=args.hub_port, work_mode=args.work_mode)
    print('识别验收服务已启动', flush=True)
    print_access_urls(host, server.server_port, label='识别验收')
    server.serve_forever()
