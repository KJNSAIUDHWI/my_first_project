# -*- coding: utf-8 -*-
"""识别审校服务 POST 路由处理模块（改字/判分/重识别/删框/提交/认领与工作台代理）。"""
from __future__ import annotations

import json
import time
from urllib.parse import unquote, urlparse

from apps.review.store_base import _read_json_safe


def handle_post(self, ctx):
    store = ctx.store
    claims = ctx.claims
    bus = ctx.bus
    ui_states = ctx.ui_states
    ui_lock = ctx.ui_lock
    runtime_cfg = ctx.runtime_cfg
    token = ctx.token
    allow_sync_data = ctx.allow_sync_data
    client_factory = ctx.client_factory
    _load_grading_snapshot = ctx._load_grading_snapshot
    _is_loopback_cli = ctx._is_loopback_cli
    _proxy_hub = ctx._proxy_hub

    parsed = urlparse(self.path)
    path = unquote(parsed.path)
    origin = self.headers.get('Origin')
    if origin and origin != 'http://' + self.headers.get('Host', ''):
        try:
            drain_len = int(self.headers.get('Content-Length', '0'))
            if 0 < drain_len <= 65536:
                self.rfile.read(drain_len)
        except (ValueError, OSError):
            pass
        return self.reply({'error': '禁止跨站修改'}, 403)
    try:
        size = int(self.headers.get('Content-Length', '0'))
        if not 0 < size <= 2000000:
            raise ValueError('请求过长或为空')
        raw_bytes = self.rfile.read(size)
        value = json.loads(raw_bytes)
    except (ValueError, KeyError, TypeError) as exc:
        return self.reply({'error': str(exc)}, 400)

    req_token = self.headers.get('X-Review-Token') or (value.get('token') if isinstance(value, dict) else None)
    is_cli = _is_loopback_cli(self)
    if req_token != token and not is_cli:
        return self.reply({'error': '请求无效'}, 403)

    if path.startswith('/api/hub/'):
        target_path = '/api/' + path[len('/api/hub/'):]
        if parsed.query:
            target_path += '?' + parsed.query
        return _proxy_hub(self, 'POST', target_path, raw_bytes)

    if path == '/api/ui-state':
        cid = str(value.get('client_id') or 'default').strip()[:64] or 'default'
        snap = {
            'client_id': cid,
            'page_id': str(value.get('page_id') or '')[:64],
            'page_name': str(value.get('page_name') or '')[:120],
            'mode': str(value.get('mode') or 'view')[:24],
            'selected_item_id': str(value.get('selected_item_id') or '')[:80],
            'selected_box_idx': int(value.get('selected_box_idx') if value.get('selected_box_idx') is not None else -1),
            'zoom': float(value.get('zoom') or 1.0),
            'fill_display_mode': str(value.get('fill_display_mode') or 'hover')[:24],
            'show_overlay': bool(value.get('show_overlay', True)),
            'show_conf': bool(value.get('show_conf', False)),
            'reviewer': str(value.get('reviewer') or '')[:32],
            'recent_errors': [str(x)[:200] for x in (value.get('recent_errors') or [])[:8]] if isinstance(value.get('recent_errors'), list) else [],
            '_ts': time.time(),
        }
        with ui_lock:
            ui_states[cid] = snap
        return self.reply({'ok': True})

    if path == '/api/ui/command':
        cmd_ev = {
            'type': 'ui_command',
            'source': str(value.get('source') or ('cli' if is_cli else 'gui')),
            'action': str(value.get('action') or 'focus').strip()[:32],
            'target': str(value.get('target') or '').strip()[:160],
            'page_id': str(value.get('page_id') or '').strip()[:64],
            'item_id': str(value.get('item_id') or '').strip()[:80],
            'client_id': str(value.get('client_id') or '').strip()[:64],
            'label': str(value.get('label') or '').strip()[:120],
            'force_nav': bool(value.get('force_nav', False)),
        }
        bus.publish(cmd_ev)
        return self.reply({'ok': True, 'dispatched': cmd_ev})

    if path == '/api/review/set-text':
        try:
            out = store.set_item_text(
                page_id=str(value.get('page_id') or '').strip(),
                item_id=str(value.get('item_id') or '').strip(),
                text=str(value.get('text') if 'text' in value else value.get('correction', '')),
                answer=value.get('answer'),
                label=str(value.get('label') or '已订正'),
                reviewer=str(value.get('reviewer') or 'AI助手'),
                expected_page_rev=value.get('expected_page_rev'),
            )
            bus.publish({
                'type': 'data_updated',
                'source': 'ai' if is_cli else 'gui',
                'action': 'set_text',
                'page_id': out['page_id'],
                'item_id': out['item_id'],
                'page_rev': out['page_rev'],
                'message': f"AI 已更新 {out['page_id']} / {out['item_id']} 订正内容",
            })
            return self.reply(out)
        except ValueError as exc:
            return self.reply({'ok': False, 'error': str(exc)}, 409)

    if path == '/api/review/set-choice':
        try:
            ans = str(value.get('answer') or '').strip().upper()[:16]
            out = store.set_item_text(
                page_id=str(value.get('page_id') or '').strip(),
                item_id=str(value.get('item_id') or '').strip(),
                text=ans,
                answer=ans,
                label=str(value.get('label') or '已订正'),
                reviewer=str(value.get('reviewer') or 'AI助手'),
                expected_page_rev=value.get('expected_page_rev'),
            )
            bus.publish({
                'type': 'data_updated',
                'source': 'ai' if is_cli else 'gui',
                'action': 'set_choice',
                'page_id': out['page_id'],
                'item_id': out['item_id'],
                'page_rev': out['page_rev'],
                'message': f"AI 已修改选择题 {out['item_id']} 为 {ans}",
            })
            return self.reply(out)
        except ValueError as exc:
            return self.reply({'ok': False, 'error': str(exc)}, 409)

    if path == '/api/work-mode':
        wm = str(value.get('work_mode') or 'grading').strip().lower()
        if wm not in ('grading', 'iteration'):
            return self.reply({'ok': False, 'error': 'work_mode 仅支持 grading 或 iteration'}, 400)
        runtime_cfg['work_mode'] = wm
        bus.publish({'type': 'work_mode', 'work_mode': wm, 'message': f"已切换到{'改试卷模式' if wm == 'grading' else '模型迭代模式'}"})
        return self.reply({'ok': True, 'work_mode': wm})

    if path == '/api/review/set-blank':
        try:
            out = store.set_item_blank(
                page_id=str(value.get('page_id') or '').strip(),
                item_id=str(value.get('item_id') or '').strip(),
                sub=str(value.get('sub') or '无小题号'),
                blank=str(value.get('blank') or '1'),
                text=str(value.get('text') or ''),
                reviewer=str(value.get('reviewer') or ('AI助手' if is_cli else '审阅员')),
                expected_page_rev=value.get('expected_page_rev'),
            )
            _, grading_now = _load_grading_snapshot(None, out.get('feedback'))
            out['grading'] = grading_now
            bus.publish({
                'type': 'data_updated',
                'source': 'ai' if is_cli else 'gui',
                'action': 'set_blank',
                'page_id': out['page_id'],
                'item_id': out['item_id'],
                'sub': out['sub'],
                'blank': out['blank'],
                'page_rev': out['page_rev'],
                'message': f"已更新 {out['item_id']} ({out['sub']})第{out['blank']}空",
            })
            return self.reply(out)
        except ValueError as exc:
            return self.reply({'ok': False, 'error': str(exc)}, 409)

    if path == '/api/review/judge-blank':
        try:
            out = store.judge_item_slot(
                page_id=str(value.get('page_id') or '').strip(),
                item_id=str(value.get('item_id') or '').strip(),
                slot=str(value.get('slot') or 'choice'),
                status=str(value.get('status') or 'auto'),
                score=value.get('score'),
                reviewer=str(value.get('reviewer') or ('AI助手' if is_cli else '审阅员')),
            )
            _, grading_now = _load_grading_snapshot(None, out.get('feedback'))
            out['grading'] = grading_now
            bus.publish({
                'type': 'data_updated',
                'source': 'ai' if is_cli else 'gui',
                'action': 'judge_blank',
                'page_id': out['page_id'],
                'item_id': out['item_id'],
                'page_rev': out['page_rev'],
                'message': f"已改判 {out['item_id']} ({out['slot']}) -> {out['status']}",
            })
            return self.reply(out)
        except ValueError as exc:
            return self.reply({'ok': False, 'error': str(exc)}, 400)

    if path == '/api/review/re-ocr-subbox':
        try:
            out = store.re_ocr_subbox(
                page_id=str(value.get('page_id') or '').strip(),
                item_id=str(value.get('item_id') or '').strip(),
                subbox=value.get('box') or [],
                targets=value.get('targets') or [],
                reviewer=str(value.get('reviewer') or ('AI助手' if is_cli else '审阅员')),
                client_factory=client_factory,
                crop_image_b64=value.get('crop_image_b64'),
            )
            _, grading_now = _load_grading_snapshot(None, out.get('feedback'))
            out['grading'] = grading_now
            bus.publish({
                'type': 'data_updated',
                'source': 'ai' if is_cli else 'gui',
                'action': 're_ocr_subbox',
                'page_id': out['page_id'],
                'item_id': out['item_id'],
                'values': out['values'],
                'page_rev': out['page_rev'],
                'message': f"局部真子集小框重识别完成：{len(out['values'])} 空已直接回填",
            })
            return self.reply(out)
        except ValueError as exc:
            return self.reply({'ok': False, 'error': str(exc)}, 400)
        except Exception as exc:
            return self.reply({'ok': False, 'error': f'局部重识别失败：{exc}'}, 502)

    if path == '/api/review/prelabel-child':
        try:
            pid = str(value.get('page_id') or '').strip()
            with store.page_lock(pid):
                out = store.prelabel_child_boxes(value)
                new_rev = store.bump_page_rev(pid)
            out['page_rev'] = new_rev
            bus.publish({
                'type': 'data_updated',
                'source': 'ai' if is_cli else 'gui',
                'action': 'prelabel_child',
                'page_id': pid,
                'target': out.get('target') or '',
                'added_count': len(out.get('added_boxes') or []),
                'page_rev': new_rev,
                'results_mtime': out.get('results_mtime'),
                'message': f"已对 {pid} 选中区域完成 {str(out.get('target') or '').upper()} API 标框（+{len(out.get('added_boxes') or [])} 伪框）",
            })
            return self.reply(out)
        except (ValueError, KeyError, TypeError) as exc:
            return self.reply({'ok': False, 'error': str(exc)}, 400)
        except RuntimeError as exc:
            return self.reply({'ok': False, 'error': str(exc)}, 400)
        except Exception as exc:
            return self.reply({'ok': False, 'error': f'下级 API 标框失败：{exc}'}, 502)

    if path == '/api/review/purge-unmatched-fills':
        try:
            out = store.purge_unmatched_fills(
                scope=str(value.get('scope') or 'page'),
                page_id=str(value.get('page_id') or '').strip(),
                reviewer=str(value.get('reviewer') or ('AI助手' if is_cli else '审阅员')),
            )
            bus.publish({
                'type': 'data_updated',
                'source': 'ai' if is_cli else 'gui',
                'action': 'purge_unmatched_fills',
                'removed_count': out['removed_count'],
                'affected_pages': out['affected_pages'],
                'results_mtime': out['results_mtime'],
                'message': f"已一键清理 {out['removed_count']} 个未匹配大题号填空框",
            })
            return self.reply(out)
        except ValueError as exc:
            return self.reply({'ok': False, 'error': str(exc)}, 400)

    if path == '/api/review/delete-box':
        try:
            out = store.delete_item_or_box(
                page_id=str(value.get('page_id') or '').strip(),
                item_id=str(value.get('item_id') or '').strip(),
                box_index=value.get('box_index'),
                reviewer=str(value.get('reviewer') or 'AI助手'),
                expected_page_rev=value.get('expected_page_rev'),
            )
            bus.publish({
                'type': 'data_updated',
                'source': 'ai' if is_cli else 'gui',
                'action': 'delete_box',
                'page_id': out['page_id'],
                'deleted_item_ids': out['deleted_item_ids'],
                'page_rev': out['page_rev'],
                'results_mtime': out['results_mtime'],
                'message': f"AI 已删除 {out['page_id']} 中的标框",
            })
            return self.reply(out)
        except ValueError as exc:
            return self.reply({'ok': False, 'error': str(exc)}, 409)

    if path == '/api/claim':
        client_id = str(value.get('client_id') or '').strip()
        user = str(value.get('user') or '成员').strip() or '成员'
        exclude = value.get('exclude') or []
        result = _read_json_safe(store.folder/'results.json')
        fb = store.read().get('items', {})
        pages = result.get('pages', [])
        def page_done(pid):
            return bool(fb.get(pid, {}).get('label'))
        res = claims.claim_next(client_id, user, [p['id'] for p in pages], page_done, exclude=exclude)
        res['page_id'] = res.get('key')
        res['locks'] = claims.snapshot()
        return self.reply(res)
    if path == '/api/submit-page':
        try:
            pid = str(value.get('page_id') or '').strip()
            eff_sync = bool(allow_sync_data and runtime_cfg['work_mode'] == 'iteration')
            with store.page_lock(pid):
                out = store.submit_page(value, allow_sync_data=eff_sync)
                new_rev = store.bump_page_rev(pid)
            client_id = str(value.get('client_id') or '').strip()
            if client_id and pid:
                claims.release(client_id, pid)
            out['locks'] = claims.snapshot()
            out['page_rev'] = new_rev
            bus.publish({
                'type': 'data_updated',
                'source': 'ai' if is_cli else 'gui',
                'action': 'submit_page',
                'page_id': pid,
                'page_rev': new_rev,
                'results_mtime': out.get('results_mtime'),
                'message': f"已保存并确认 {pid}",
            })
            return self.reply(out)
        except (ValueError, KeyError, TypeError) as exc:
            return self.reply({'ok': False, 'error': str(exc)}, 409)
        except OSError:
            return self.reply({'ok': False, 'error': '保存失败，请重试'}, 500)
    if path == '/api/recognize-box':
        try:
            pid = str(value.get('page_id') or '').strip()
            with store.page_lock(pid):
                out = store.recognize_boxes(value, client_factory=client_factory)
                new_rev = store.bump_page_rev(pid)
            out['page_rev'] = new_rev
            if out.get('ok'):
                bus.publish({
                    'type': 'data_updated',
                    'source': 'ai' if is_cli else 'gui',
                    'action': 'recognize_box',
                    'page_id': pid,
                    'page_rev': new_rev,
                    'results_mtime': out.get('results_mtime'),
                    'message': f"已重新识别 {pid} 中的 {len(out.get('recognized') or [])} 个框",
                })
            return self.reply(out, 200 if out.get('ok') else 502)
        except (ValueError, KeyError, TypeError) as exc:
            return self.reply({'ok': False, 'error': str(exc)}, 400)
        except OSError as exc:
            return self.reply({'ok': False, 'error': '裁图或保存失败：' + str(exc)}, 500)
        except Exception as exc:
            return self.reply({'ok': False, 'error': '识别调用异常：' + str(exc)}, 500)
    if path == '/api/acquire':
        pid = str(value.get('page_id') or '').strip()
        client_id = str(value.get('client_id') or '').strip()
        user = str(value.get('user') or '成员').strip() or '成员'
        res = claims.acquire(pid, client_id, user, force=bool(value.get('force', False)))
        res['locks'] = claims.snapshot()
        return self.reply(res, 200 if res.get('ok') else 409)
    if path == '/api/heartbeat':
        pid = str(value.get('page_id') or '').strip()
        client_id = str(value.get('client_id') or '').strip()
        user = str(value.get('user') or '成员').strip() or '成员'
        res = claims.heartbeat(pid, client_id, user)
        res['locks'] = claims.snapshot()
        return self.reply(res)
    if path == '/api/release':
        client_id = str(value.get('client_id') or '').strip()
        pid = value.get('page_id')
        return self.reply(claims.release(client_id, pid if pid else None))
    if path != '/api/feedback':
        return self.reply({'error': '请求无效'}, 403)
    try:
        out = store.update(value)
        bus.publish({'type': 'data_updated', 'source': 'ai' if is_cli else 'gui', 'action': 'feedback', 'id': value.get('id')})
        self.reply(out)
    except (ValueError, KeyError, TypeError) as exc:
        self.reply({'error': str(exc)}, 409)
    except OSError:
        self.reply({'error': '保存失败，草稿保留，请重试'}, 500)
