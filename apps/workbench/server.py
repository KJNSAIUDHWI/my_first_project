# -*- coding: utf-8 -*-
"""统一工作台本地控制中心（主机 + 局域网协作者总览 + SSE 实时高亮）。

用法：
    python apps/workbench/server.py [--port 8888] [--open]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import core  # noqa: E402
import agent_providers  # noqa: E402
import capture as capture_mod  # noqa: E402
import train_bridge  # noqa: E402
from apps.workbench import updater as updater_mod  # noqa: E402
from engine import exam_schema as exam_schema_mod  # noqa: E402

from apps.workbench.state_services import (  # noqa: E402
    EventBus,
    WorkbenchServicesMixin,
    _load_pricing_mod,
    _load_run_log_mod,
)
from apps.workbench.state_pipeline import WorkbenchPipelineMixin  # noqa: E402
from apps.workbench.state_routing import WorkbenchRoutingMixin  # noqa: E402
from apps.workbench.state_train_ai import WorkbenchTrainAiMixin  # noqa: E402
from apps.workbench.routes_get import handle_get  # noqa: E402
from apps.workbench.routes_routing import handle_get_routing, handle_post_routing  # noqa: E402
from apps.workbench.routes_post_config import (  # noqa: E402
    handle_post_config,
    handle_post_public,
)
from apps.workbench.routes_post_batch_schema import (  # noqa: E402
    handle_post_batch_schema,
    handle_post_raw,
    pick_windows_folder,
)
from apps.workbench.routes_post_ops import handle_post_ops  # noqa: E402


class WorkbenchState(WorkbenchServicesMixin, WorkbenchPipelineMixin, WorkbenchRoutingMixin, WorkbenchTrainAiMixin):
    """工作台运行时状态（子服务进程、最近自检结果、在线协作者心跳、识别流水线任务）。"""

    def __init__(self, root: Path = ROOT, batches_root: Path = core.DEFAULT_BATCHES_ROOT, port: int = 8888):
        self.root = Path(root).resolve()
        self.batches_root = Path(batches_root).resolve()
        self.batches_root.mkdir(parents=True, exist_ok=True)
        self.port = port
        self.bus = EventBus()
        self._lock = threading.RLock()
        self.procs: dict[str, dict] = {}  # task_id -> {proc, port, args, started_at}
        self.presence: dict[str, dict] = {}
        self.pipeline_job: dict = {
            "running": False,
            "kind": "recognize",
            "batch_id": "",
            "source": "gui",
            "logs": [],
            "status": "idle",
            "returncode": None,
            "exit_info": None,
            "progress": None,
            "error_report": None,
            "result_summary": None,
        }
        self.benchmark_job: dict = {
            "running": False,
            "logs": [],
            "status": "idle",
            "result": None,
            "error": "",
        }
        self.repair_job: dict = {"running": False, "logs": [], "status": "idle", "result": None}
        self.ai_job: dict = {
            "running": False,
            "provider": "",
            "mode": "plan",
            "status": "idle",
            "session_id": "",
            "response": "",
            "usage": {},
            "logs": [],
            "error": "",
            "started_at": "",
            "finished_at": "",
        }
        self.train_job: dict = {
            "running": False,
            "task": "",
            "run": "",
            "epochs": 0,
            "completed_epochs": 0,
            "metrics": {},
            "logs": [],
            "status": "idle",
            "returncode": None,
        }
        self.prelabel_job: dict = {
            "running": False,
            "task": "",
            "engine": "",
            "total": 0,
            "done": 0,
            "succeeded": 0,
            "failed": 0,
            "total_boxes": 0,
            "cost_cny": 0.0,
            "max_cost_cny": 0.0,
            "stopped_by": "",
            "status": "idle",
            "message": "",
            "logs": [],
            "errors": [],
        }
        self._prelabel_cancel = threading.Event()
        self.routing_job: dict = {
            "running": False,
            "kind": "",
            "batch_id": "",
            "total": 0,
            "done": 0,
            "succeeded": 0,
            "failed": 0,
            "m3_boxes_added": 0,
            "m4_boxes_added": 0,
            "cost_cny": 0.0,
            "max_cost_cny": 0.0,
            "stopped_by": "",
            "status": "idle",
            "message": "",
            "logs": [],
            "errors": [],
        }
        self._routing_cancel = threading.Event()
        self._schema_parse_active: int = 0
        self._schema_parse_profile: dict | None = None
        self._pipeline_proc: subprocess.Popen | None = None
        self._pipeline_lease_token: str = ""
        self._train_proc: subprocess.Popen | None = None
        self._ai_proc: subprocess.Popen | None = None
        self._stop_event = threading.Event()
        self.last_check: dict | None = None
        self.last_memory_plan: dict | None = None
        self._hw_cache: dict | None = None
        self._agents_cache: tuple[float, dict] | None = None
        self.ui_states: dict[str, dict] = {}
        self.ai_manager = agent_providers.AiSessionManager(
            self.root,
            self.batches_root,
            publish_cb=self.bus.publish,
            config_loader=lambda: core.load_config(self.batches_root),
            env_builder=self._utf8_env,
        )
        # 若本地尚无官方定价永久缓存，在后台静默抓取一次并永久保存（已有缓存时零网络开销）
        self._ensure_pricing_once_async()


def make_handler(state: WorkbenchState):
    html_path = HERE / "index.html"
    static_dir = (HERE / "static").resolve()
    shared_dir = (HERE.parent / "shared").resolve()
    _STATIC_MIME = {
        ".js": "application/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".json": "application/json; charset=utf-8",
        ".woff": "font/woff",
        ".woff2": "font/woff2",
        ".ttf": "font/ttf",
    }

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def handle(self):
            try:
                super().handle()
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                pass

        def _serve_static(self, base_dir: Path, rel: str) -> None:
            clean_rel = urllib.parse.unquote(rel or "").lstrip("/").replace("\\", "/")
            if not clean_rel or ".." in Path(clean_rel).parts:
                self._send_json(404, {"ok": False, "error": "文件不存在"})
                return
            try:
                target = (base_dir / clean_rel).resolve()
            except OSError:
                self._send_json(404, {"ok": False, "error": "文件不存在"})
                return
            if not target.is_relative_to(base_dir):
                self._send_json(403, {"ok": False, "error": "禁止访问"})
                return
            ctype = _STATIC_MIME.get(target.suffix.lower())
            if not ctype or not target.is_file():
                self._send_json(404, {"ok": False, "error": "文件不存在"})
                return
            body = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)


        def log_message(self, format, *args):
            pass


        def _is_host(self) -> bool:
            ip = (self.client_address[0] or "").strip()
            return ip in ("127.0.0.1", "::1", "localhost")


        def _send_json(self, code: int, obj: dict) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.end_headers()
            self.wfile.write(raw)


        def do_OPTIONS(self):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.end_headers()


        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            if length > 2_000_000:
                raise ValueError("请求体过大")
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))


        def _require_host(self) -> bool:
            if not self._is_host():
                self._send_json(403, {"ok": False, "error": "此操作仅限主机（服务端电脑）执行"})
                return False
            return True


        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            if path in ("/", "/index.html"):
                data = html_path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                return

            if path.startswith("/static/"):
                self._serve_static(static_dir, path[len("/static/"):])
                return

            if path.startswith("/shared/"):
                self._serve_static(shared_dir, path[len("/shared/"):])
                return

            if handle_get_routing(self, state, path, parsed):
                return

            if handle_get(self, state, path, parsed):
                return

            self._send_json(404, {"ok": False, "error": "Not found"})

        def do_POST(self):
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            if handle_post_raw(self, state, path, parsed):
                return

            try:
                body = self._read_json()
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": f"无效请求：{exc}"})
                return

            if handle_post_public(self, state, path, body):
                return

            # 以下仅主机可执行
            if not self._require_host():
                return

            if handle_post_config(self, state, path, body):
                return

            if handle_post_batch_schema(self, state, path, body):
                return

            if handle_post_routing(self, state, path, body):
                return

            if handle_post_ops(self, state, path, body):
                return

            self._send_json(404, {"ok": False, "error": "Not found"})

    return Handler


def open_app_window(url: str) -> None:
    """优先用 Edge 独立应用模式打开（无地址栏，像桌面软件），失败则回退默认浏览器。"""
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    ]
    for exe in candidates:
        if os.path.isfile(exe):
            try:
                subprocess.Popen([exe, f"--app={url}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return
            except Exception:
                pass
    import webbrowser
    webbrowser.open(url)


def run_server(port: int = 8888, open_browser: bool = False, batches_root: Path | None = None) -> None:
    state = WorkbenchState(root=ROOT, batches_root=batches_root or core.DEFAULT_BATCHES_ROOT, port=port)
    # 首次启动静默检查并写入本地版本哈希（.app_version.json），已有则直接跳过、不阻塞开机
    threading.Thread(
        target=updater_mod.ensure_local_version_meta,
        args=(state.root,),
        name="updater-init-meta",
        daemon=True,
    ).start()
    # 启动即做一次快速自检缓存
    state.last_check = core.check_environment(state.root, state.batches_root)
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(state))
    server.daemon_threads = True
    lan_ip = core.detect_lan_ip()
    print(f"自动改卷工作台已启动：", flush=True)
    print(f"  本机主控：http://127.0.0.1:{port}/", flush=True)
    print(f"  局域网协作：http://{lan_ip}:{port}/", flush=True)
    if open_browser:
        threading.Timer(0.4, lambda: open_app_window(f"http://127.0.0.1:{port}/")).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        state.shutdown_all()
        server.server_close()


def main():
    ap = argparse.ArgumentParser(description="自动改卷统一工作台控制中心")
    ap.add_argument("--port", type=int, default=8888)
    ap.add_argument("--open", action="store_true", help="启动后自动打开独立应用窗口")
    args = ap.parse_args()
    run_server(port=args.port, open_browser=args.open)


if __name__ == "__main__":
    main()
