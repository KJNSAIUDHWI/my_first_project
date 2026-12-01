# -*- coding: utf-8 -*-
"""识别审校服务共享常量、安全 JSON 读取、KaTeX 资源准备与 SSE 事件总线。"""
from __future__ import annotations

import io
import json
import queue
import shutil
import sys
import tarfile
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

LABELS = ('已确认', '已订正', '正确', '识别错误', '漏题／漏空', '对应错误', '看不清')
M1_CLS = {0, 1, 4}
M2_CLS = {2, 3}
M3_CLS = {5, 6}
M4_CLS = {7, 9}
ALL_BOX_CLS = M1_CLS | M2_CLS | M3_CLS | M4_CLS
VLM_RECOG_CLS = {0: 'identity', 5: 'fill'}
VALID_ITEM_KINDS = {'choice', 'fill', 'identity', 'unmatched'}


def _read_json_safe(path: Path, retries: int = 8, delay: float = 0.04):
    """带重试读取 JSON，避免后台流水线并发原子替换时偶发读取冲突。"""
    last_exc = None
    for idx in range(max(1, retries)):
        try:
            return json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            last_exc = exc
            if idx + 1 < retries:
                time.sleep(delay)
    raise last_exc  # type: ignore[misc]


def _find_local_katex_cache(exclude_dir: Path) -> Path | None:
    """优先复用本机已有批次或 tools/vendor/katex 缓存，离线也能瞬间加载公式字体。"""
    candidates = [ROOT_DIR / 'tools' / 'vendor' / 'katex']
    batches_dir = ROOT_DIR / 'batches'
    if batches_dir.is_dir():
        for p in sorted(batches_dir.iterdir(), reverse=True):
            kd = p / 'recognized' / 'vendor' / 'katex'
            if kd.resolve() != exclude_dir.resolve():
                candidates.append(kd)
    for kd in candidates:
        if (kd / 'katex.min.js').is_file() and (kd / 'katex.min.css').is_file():
            return kd
    return None


def prepare_math_assets(folder, async_download: bool = False):
    """固定版本静态公式资源放在本次结果内；优先复用本地缓存，网络下载支持后台异步不阻塞 8904 启动。"""
    target = Path(folder).resolve()/'vendor/katex'
    if (target/'katex.min.js').is_file() and (target/'katex.min.css').is_file():
        return
    cached = _find_local_katex_cache(target)
    if cached is not None:
        try:
            shutil.copytree(cached, target, dirs_exist_ok=True)
            return
        except OSError:
            pass

    def _download():
        try:
            raw = urllib.request.urlopen('https://registry.npmjs.org/katex/-/katex-0.16.22.tgz', timeout=25).read()
            with tarfile.open(fileobj=io.BytesIO(raw), mode='r:gz') as archive:
                for member in archive.getmembers():
                    if member.name in ('package/dist/katex.min.js', 'package/dist/katex.min.css') or (member.name.startswith('package/dist/fonts/') and member.name.endswith('.woff2')):
                        dest = (target/member.name.removeprefix('package/dist/')).resolve()
                        if not dest.is_relative_to(target):
                            raise ValueError('公式资源路径异常')
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        fobj = archive.extractfile(member)
                        if fobj is not None:
                            dest.write_bytes(fobj.read())
        except (OSError, ValueError, tarfile.TarError):
            print('公式资源未准备完成，公式暂显示原始转录；联网后刷新即可。', flush=True)

    if async_download:
        threading.Thread(target=_download, daemon=True).start()
    else:
        _download()


class ReviewEventBus:
    """8904 实时事件总线：CLI / AI / 协同修改或焦点投送时即时推送给所有已连浏览器。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._subs: list[queue.Queue] = []
        self._recent: list[dict] = []

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=64)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def publish(self, event: dict) -> None:
        ev = {**event, 'ts': datetime.now().strftime('%H:%M:%S')}
        with self._lock:
            self._recent.append(ev)
            if len(self._recent) > 40:
                self._recent = self._recent[-40:]
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(ev)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(ev)
                except Exception:
                    pass
