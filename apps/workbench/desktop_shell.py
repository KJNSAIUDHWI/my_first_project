# -*- coding: utf-8 -*-
"""自动改卷工作台 · 轻量原生桌面壳（复用 Windows 自带 Edge WebView2）。

核心优势：
1. 本机与家里打开永远是统一的 1440×900 独立桌面窗口，不依赖浏览器标签页；
2. 原生捕获拖拽文件夹/图片的真实 Windows 绝对路径（pywebviewFullPath），零上传、秒级扫描；
3. 原生弹窗选文件夹（始终置顶于本窗口之上，永不卡死在后台）；
4. 若运行环境未安装 pywebview，退出码 42 供启动器自动回退到 Edge --app 模式。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _is_server_healthy(port: int, timeout: float = 0.8) -> bool:
    url = f"http://127.0.0.1:{port}/api/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def _ensure_server_running(port: int, batches_root: Path | None = None) -> None:
    """若工作台后端未启动，则在守护线程内拉起本地 HTTP 服务。"""
    if _is_server_healthy(port):
        return
    from apps.workbench.server import run_server

    t = threading.Thread(
        target=run_server,
        kwargs={"port": port, "open_browser": False, "batches_root": batches_root},
        daemon=True,
        name="workbench-http",
    )
    t.start()
    for _ in range(40):
        if _is_server_healthy(port, timeout=0.5):
            return
        time.sleep(0.15)


class DesktopBridge:
    """暴露给前端 window.pywebview.api 的本机桥接能力。"""

    def __init__(self, root: Path):
        self.root = root
        self.window = None

    def is_desktop(self) -> bool:
        return True

    def pick_folder(self, initial_dir: str = "") -> dict:
        import webview

        win = self.window
        if win is None:
            return {"ok": False, "path": "", "error": "桌面窗口未就绪"}
        init_p = Path(initial_dir).resolve() if initial_dir else self.root
        if not init_p.is_dir():
            init_p = self.root
        try:
            res = win.create_file_dialog(
                webview.FileDialog.FOLDER,
                directory=str(init_p),
            )
            if res and len(res) > 0:
                chosen = str(res[0]).strip()
                return {"ok": True, "path": chosen, "cancelled": not bool(chosen)}
            return {"ok": True, "path": "", "cancelled": True}
        except Exception as exc:
            return {"ok": False, "path": "", "error": f"打开原生文件夹框失败：{exc}"}

    def open_path(self, target_path: str) -> dict:
        p = Path(str(target_path or "").strip())
        if not p.exists():
            return {"ok": False, "error": f"文件或文件夹不存在：{p}"}
        try:
            os.startfile(str(p))  # type: ignore[attr-defined]
            return {"ok": True, "path": str(p)}
        except Exception as exc:
            return {"ok": False, "error": f"系统默认打开失败：{exc}"}

    def open_url(self, target_url: str) -> dict:
        raw = str(target_url or "").strip()
        parsed = urllib.parse.urlparse(raw)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return {"ok": False, "error": f"不支持的网页地址：{raw}"}
        try:
            opened = webbrowser.open(raw, new=2)
            if not opened and os.name == "nt":
                os.startfile(raw)  # type: ignore[attr-defined]
            return {"ok": True, "url": raw}
        except Exception as exc:
            return {"ok": False, "error": f"在浏览器中打开失败：{exc}"}

    def navigate(self, target_url: str) -> dict:
        """在当前桌面壳窗口内无缝导航到本地子页面（8888 / 8904 / 8900 / 8901 / 8905）。"""
        raw = str(target_url or "").strip()
        parsed = urllib.parse.urlparse(raw)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return {"ok": False, "error": f"不支持的网页地址：{raw}"}
        win = self.window
        if win is None:
            return {"ok": False, "error": "桌面窗口未就绪"}
        try:
            win.load_url(raw)
            return {"ok": True, "url": raw}
        except Exception as exc:
            return {"ok": False, "error": f"壳内跳转失败：{exc}"}


def _extract_drop_paths(event: dict) -> list[str]:
    if not isinstance(event, dict):
        return []
    dt = event.get("dataTransfer") or {}
    files = dt.get("files") or []
    paths: list[str] = []
    seen: set[str] = set()
    for item in files:
        if not isinstance(item, dict):
            continue
        fp = str(item.get("pywebviewFullPath") or "").strip()
        if fp and fp not in seen:
            seen.add(fp)
            paths.append(fp)
    return paths


def _acquire_single_instance_mutex(name: str = r"Local\AutoGradeWorkbench_Desktop_8888"):
    """Windows 单实例互斥锁：若已有桌面壳在运行则直接激活前台窗口并返回 None。"""
    if os.name != "nt":
        return object()
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, True, name)
        if not handle:
            return object()
        err = kernel32.GetLastError()
        if err == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            user32 = ctypes.windll.user32
            hwnd = user32.FindWindowW(None, "自动改卷工作台")
            if hwnd:
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                user32.SetForegroundWindow(hwnd)
            return None
        return handle
    except Exception:
        return object()


def _release_single_instance_mutex(handle) -> None:
    if os.name != "nt" or not isinstance(handle, int) or handle <= 0:
        return
    try:
        import ctypes

        ctypes.windll.kernel32.ReleaseMutex(handle)
        ctypes.windll.kernel32.CloseHandle(handle)
    except Exception:
        pass


def launch_desktop(port: int = 8888, batches_root: Path | None = None, debug: bool = False) -> int:
    try:
        import webview
        from webview.dom import DOMEventHandler
    except ImportError:
        return 42

    mutex_handle = _acquire_single_instance_mutex(f"Local\\AutoGradeWorkbench_Desktop_{port}")
    if mutex_handle is None:
        return 0

    try:
        _ensure_server_running(port, batches_root=batches_root)
        url = f"http://127.0.0.1:{port}/"
        bridge = DesktopBridge(ROOT)

        webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
        webview.settings["ALLOW_DOWNLOADS"] = True
        window = webview.create_window(
            title="自动改卷工作台",
            url=url,
            js_api=bridge,
            width=1440,
            height=900,
            min_size=(1060, 680),
            background_color="#f7f3eb",
            text_select=True,
        )
        bridge.window = window

        def _bind_drop_zones():
            try:
                window.run_js("window.__IS_DESKTOP_SHELL__ = true;")
            except Exception:
                pass

            def _make_handler(zone: str):
                def _on_drop(ev):
                    paths = _extract_drop_paths(ev)
                    if not paths:
                        return
                    payload = json.dumps(paths, ensure_ascii=False)
                    try:
                        window.run_js(
                            f"window.__onDesktopDrop && window.__onDesktopDrop({json.dumps(zone)}, {payload});"
                        )
                    except Exception:
                        pass

                return DOMEventHandler(_on_drop, True, True)

            for sel, zone in (
                ("#dropZonePaper", "paper"),
                ("#dropZoneAnswer", "answer"),
            ):
                try:
                    el = window.dom.get_element(sel)
                    if el is not None:
                        el.events.drop += _make_handler(zone)
                except Exception:
                    pass

        window.events.loaded += _bind_drop_zones
        gui_backend = "edgechromium" if os.name == "nt" else None
        storage_dir = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "AutoGradeWorkbench" / "WebView2Py"
        storage_dir.mkdir(parents=True, exist_ok=True)
        webview.start(
            gui=gui_backend,
            debug=debug,
            private_mode=False,
            storage_path=str(storage_dir),
        )
        return 0
    finally:
        _release_single_instance_mutex(mutex_handle)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="自动改卷工作台原生桌面窗口")
    parser.add_argument("--port", type=int, default=8888)
    parser.add_argument("--batches-root", type=str, default="")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args(argv)
    broot = Path(args.batches_root).resolve() if args.batches_root else None
    return launch_desktop(port=args.port, batches_root=broot, debug=args.debug)


if __name__ == "__main__":
    raise SystemExit(main())
