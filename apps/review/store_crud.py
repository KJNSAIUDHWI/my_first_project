# -*- coding: utf-8 -*-
"""审校数据存储 CRUD、页级锁/版本号、改字/判分/空题/删框与数据清洗 Mixin。"""
from __future__ import annotations

import hashlib
import json
import shutil
import threading
from datetime import datetime
from pathlib import Path

from apps.review.store_base import (
    ALL_BOX_CLS,
    LABELS,
    M1_CLS,
    M2_CLS,
    M3_CLS,
    M4_CLS,
    VALID_ITEM_KINDS,
    _read_json_safe,
)
from engine.vlm_client import save_json


class ReviewCrudMixin:
    def page_lock(self, page_id: str) -> threading.RLock:
        """单页细粒度可重入锁：不同页并发操作互不阻塞，同一页写操作自动串行化防竞争冒险。"""
        pid = str(page_id or '')
        with self._page_locks_guard:
            lk = self._page_locks.get(pid)
            if lk is None:
                lk = threading.RLock()
                self._page_locks[pid] = lk
            return lk


    def bump_page_rev(self, page_id: str) -> int:
        pid = str(page_id or '')
        with self._page_locks_guard:
            nxt = int(self._page_revs.get(pid) or 0) + 1
            self._page_revs[pid] = nxt
            return nxt


    def page_rev(self, page_id: str) -> int:
        with self._page_locks_guard:
            return int(self._page_revs.get(str(page_id or '')) or 0)


    def page_revs_snapshot(self) -> dict[str, int]:
        with self._page_locks_guard:
            return dict(self._page_revs)


    def get_page_detail(self, page_id: str) -> dict:
        results = _read_json_safe(self.folder / 'results.json')
        pages = results.get('pages') or []
        page = next((p for p in pages if p.get('id') == page_id or p.get('name') == page_id), None)
        if not page:
            raise ValueError(f'目标试卷页不存在：{page_id}')
        fb = self.read()
        fb_items = fb.get('items') or {}
        pid = page['id']
        item_fb = {it['id']: fb_items[it['id']] for it in (page.get('items') or []) if it.get('id') in fb_items}
        return {
            'ok': True,
            'page_id': pid,
            'page_rev': self.page_rev(pid),
            'page': page,
            'page_feedback': fb_items.get(pid),
            'item_feedback': item_fb,
            'feedback_revision': fb.get('revision', 0),
        }


    def set_item_text(
        self,
        *,
        page_id: str,
        item_id: str,
        text: str = '',
        answer: str | None = None,
        label: str = '已订正',
        reviewer: str = 'AI助手',
        expected_page_rev: int | None = None,
    ) -> dict:
        """页级加锁订正单道手写题文字或选择题答案（同时写入 feedback.json，供 CLI/AI 同构调用）。"""
        with self.page_lock(page_id):
            if expected_page_rev is not None and int(expected_page_rev) != self.page_rev(page_id):
                raise ValueError(f'页面 {page_id} 已被其他操作更新（期望 rev={expected_page_rev}，当前 rev={self.page_rev(page_id)}），请先刷新再写')
            with self.lock:
                results = _read_json_safe(self.folder / 'results.json')
                pages = results.get('pages') or []
                page = next((p for p in pages if p.get('id') == page_id), None)
                if not page:
                    raise ValueError(f'目标试卷页不存在：{page_id}')
                item = next((it for it in (page.get('items') or []) if it.get('id') == item_id), None)
                if not item:
                    raise ValueError(f'页面 {page_id} 中不存在题块：{item_id}')
                clean_label = label if label in LABELS + ('',) else '已订正'
                state = self.read()
                now_iso = datetime.now().isoformat(timespec='seconds')
                state['revision'] += 1
                rec = {
                    'label': clean_label,
                    'correction': str(text or '')[:20000],
                    'updated': now_iso,
                    'revision': state['revision'],
                    'reviewer': str(reviewer or 'AI助手')[:32],
                }
                if answer is not None:
                    rec['answer'] = str(answer).strip()[:32]
                state['items'][item_id] = rec
                save_json(self.path, state)
                with (self.folder / 'feedback_history.jsonl').open('a', encoding='utf-8') as fh:
                    fh.write(json.dumps({'id': item_id, **rec}, ensure_ascii=False) + '\n')
                new_rev = self.bump_page_rev(page_id)
                return {
                    'ok': True,
                    'page_id': page_id,
                    'item_id': item_id,
                    'page_rev': new_rev,
                    'record': rec,
                    'feedback': state,
                }


    def delete_item_or_box(
        self,
        *,
        page_id: str,
        item_id: str = '',
        box_index: int | None = None,
        reviewer: str = 'AI助手',
        expected_page_rev: int | None = None,
    ) -> dict:
        """页级加锁删除指定题块/标框并同步持久化到 results.json 与 pages/<pid>.json。"""
        with self.page_lock(page_id):
            if expected_page_rev is not None and int(expected_page_rev) != self.page_rev(page_id):
                raise ValueError(f'页面 {page_id} 已被其他操作更新（期望 rev={expected_page_rev}，当前 rev={self.page_rev(page_id)}）')
            with self.lock:
                results_path = self.folder / 'results.json'
                results = _read_json_safe(results_path)
                pages = results.get('pages') or []
                page = next((p for p in pages if p.get('id') == page_id), None)
                if not page:
                    raise ValueError(f'目标试卷页不存在：{page_id}')
                items = list(page.get('items') or [])
                boxes = list(page.get('boxes') or [])
                deleted_ids = []
                if item_id:
                    target_it = next((it for it in items if it.get('id') == item_id), None)
                    if not target_it:
                        raise ValueError(f'页面 {page_id} 中不存在题块：{item_id}')
                    items = [it for it in items if it.get('id') != item_id]
                    boxes = [b for b in boxes if b.get('item_id') != item_id and self._box_iou(b.get('box') or [0, 0, 0, 0], target_it.get('box') or [0, 0, 0, 0]) < 0.85]
                    deleted_ids.append(item_id)
                elif box_index is not None:
                    bi = int(box_index)
                    if not (0 <= bi < len(boxes)):
                        raise ValueError(f'标框索引越界：{bi}（共 {len(boxes)} 个）')
                    removed = boxes.pop(bi)
                    rid = str(removed.get('item_id') or '')
                    if rid:
                        items = [it for it in items if it.get('id') != rid]
                        deleted_ids.append(rid)
                else:
                    raise ValueError('请提供 item_id 或 box_index')
                page['items'] = items
                page['boxes'] = boxes
                self._recompute_results_stats(results)
                save_json(results_path, results)
                page_file = self.folder / 'pages' / (page_id + '.json')
                if page_file.is_file():
                    try:
                        pf = _read_json_safe(page_file, retries=4, delay=0.03)
                        pf['items'] = items
                        pf['boxes'] = boxes
                        save_json(page_file, pf)
                    except Exception:
                        pass
                new_rev = self.bump_page_rev(page_id)
                mtime = results_path.stat().st_mtime if results_path.is_file() else 0.0
                return {
                    'ok': True,
                    'page_id': page_id,
                    'deleted_item_ids': deleted_ids,
                    'remaining_items': len(items),
                    'remaining_boxes': len(boxes),
                    'page_rev': new_rev,
                    'results_mtime': mtime,
                    'reviewer': reviewer,
                }


    @staticmethod
    def _ordered_fill_slots(item: dict, fb_rec: dict | None = None) -> list[tuple[str, str]]:
        from engine.exam_schema import get_effective_fill_answers, _sub_sort_key
        eff = get_effective_fill_answers(item, fb_rec)
        slots: list[tuple[str, str]] = []
        for sub in sorted(eff.keys(), key=_sub_sort_key):
            blanks = eff[sub]
            if not isinstance(blanks, dict) or blanks.get('舍弃') == '舍弃':
                continue
            for bk in sorted(blanks.keys(), key=lambda x: (int(x) if str(x).isdigit() else 999, str(x))):
                slots.append((str(sub), str(bk)))
        return slots


    def set_item_blank(
        self,
        *,
        page_id: str,
        item_id: str,
        sub: str = '无小题号',
        blank: str = '1',
        text: str = '',
        reviewer: str = '审阅员',
        expected_page_rev: int | None = None,
    ) -> dict:
        """原地单空结构化订正：只改目标 (sub, blank) 并同步更新 answers_override 与 correction，不破坏其他空位胶囊。"""
        from engine.exam_schema import get_effective_fill_answers, format_answers_as_text
        with self.page_lock(page_id):
            if expected_page_rev is not None and int(expected_page_rev) != self.page_rev(page_id):
                raise ValueError(f'页面 {page_id} 已被其他操作更新（期望 rev={expected_page_rev}，当前 rev={self.page_rev(page_id)}）')
            with self.lock:
                results = _read_json_safe(self.folder / 'results.json')
                page = next((p for p in (results.get('pages') or []) if p.get('id') == page_id), None)
                if not page:
                    raise ValueError(f'目标试卷页不存在：{page_id}')
                item = next((it for it in (page.get('items') or []) if it.get('id') == item_id), None)
                if not item:
                    raise ValueError(f'页面 {page_id} 中不存在题块：{item_id}')
                sub_k = str(sub or '无小题号').strip() or '无小题号'
                blank_k = str(blank or '1').strip() or '1'
                state = self.read()
                prev = dict(state['items'].get(item_id) or {}) if isinstance(state['items'].get(item_id), dict) else {}
                ov = {str(k): dict(v) for k, v in (prev.get('answers_override') or {}).items() if isinstance(v, dict)}
                ov.setdefault(sub_k, {})[blank_k] = str(text or '').strip()[:4000]
                prev['answers_override'] = ov
                eff = get_effective_fill_answers(item, prev)
                now_iso = datetime.now().isoformat(timespec='seconds')
                state['revision'] += 1
                rec = {
                    **prev,
                    'label': '已订正',
                    'answers_override': ov,
                    'correction': format_answers_as_text(eff),
                    'updated': now_iso,
                    'revision': state['revision'],
                    'reviewer': str(reviewer or '审阅员')[:32],
                }
                state['items'][item_id] = rec
                save_json(self.path, state)
                with (self.folder / 'feedback_history.jsonl').open('a', encoding='utf-8') as fh:
                    fh.write(json.dumps({'id': item_id, 'action': 'set_blank', 'sub': sub_k, 'blank': blank_k, **rec}, ensure_ascii=False) + '\n')
                new_rev = self.bump_page_rev(page_id)
                return {
                    'ok': True,
                    'page_id': page_id,
                    'item_id': item_id,
                    'sub': sub_k,
                    'blank': blank_k,
                    'text': ov[sub_k][blank_k],
                    'page_rev': new_rev,
                    'record': rec,
                    'feedback': state,
                }


    def judge_item_slot(
        self,
        *,
        page_id: str,
        item_id: str,
        slot: str = 'choice',
        status: str = 'correct',
        score: float | None = None,
        reviewer: str = '审阅员',
    ) -> dict:
        """人工翻判单道选择题或填空单空（correct / partial / wrong / auto 恢复自动判分）。"""
        with self.page_lock(page_id):
            with self.lock:
                results = _read_json_safe(self.folder / 'results.json')
                page = next((p for p in (results.get('pages') or []) if p.get('id') == page_id), None)
                if not page:
                    raise ValueError(f'目标试卷页不存在：{page_id}')
                item = next((it for it in (page.get('items') or []) if it.get('id') == item_id), None)
                if not item:
                    raise ValueError(f'页面 {page_id} 中不存在题块：{item_id}')
                slot_k = str(slot or 'choice').strip()[:64] or 'choice'
                st = str(status or 'auto').strip().lower()
                if st not in ('correct', 'partial', 'wrong', 'auto'):
                    raise ValueError(f'无效判分状态：{st}')
                if item.get('kind') == 'fill' and st == 'partial':
                    raise ValueError('填空题单空仅支持对/错（0/1），半对仅适用于多选题')
                state = self.read()
                prev = dict(state['items'].get(item_id) or {}) if isinstance(state['items'].get(item_id), dict) else {}
                mj = dict(prev.get('manual_judges') or {}) if isinstance(prev.get('manual_judges'), dict) else {}
                if st == 'auto':
                    mj.pop(slot_k, None)
                else:
                    entry = {'status': st}
                    if score is not None:
                        entry['score'] = round(max(0.0, float(score)), 2)
                    mj[slot_k] = entry
                now_iso = datetime.now().isoformat(timespec='seconds')
                state['revision'] += 1
                rec = {
                    **prev,
                    'label': prev.get('label') or '已确认',
                    'manual_judges': mj,
                    'updated': now_iso,
                    'revision': state['revision'],
                    'reviewer': str(reviewer or '审阅员')[:32],
                }
                state['items'][item_id] = rec
                save_json(self.path, state)
                new_rev = self.bump_page_rev(page_id)
                return {
                    'ok': True,
                    'page_id': page_id,
                    'item_id': item_id,
                    'slot': slot_k,
                    'status': st,
                    'page_rev': new_rev,
                    'record': rec,
                    'feedback': state,
                }


    def purge_unmatched_fills(self, *, scope: str = 'page', page_id: str = '', reviewer: str = '审阅员') -> dict:
        """一键清理未匹配到大题题号的 M3 填空框（支持单页或整批，清理前自动留备份）。"""
        with self.lock:
            results_path = self.folder / 'results.json'
            results = _read_json_safe(results_path)
            pages = results.get('pages') or []
            target_pages = pages if scope == 'batch' else [p for p in pages if p.get('id') == page_id]
            if not target_pages:
                raise ValueError(f'目标页面不存在：{page_id}')

            # 自动保留一次备份以便极端情况恢复
            bak_path = self.folder / 'results.before_purge.json'
            try:
                if results_path.is_file():
                    shutil.copy2(results_path, bak_path)
            except OSError:
                pass

            removed_ids: list[str] = []
            affected_pages: list[str] = []
            for p in target_pages:
                pid = str(p.get('id') or '')
                items = list(p.get('items') or [])
                boxes = list(p.get('boxes') or [])
                drop_items = [
                    it for it in items
                    if it.get('kind') == 'fill' and (
                        '大题未配到题号框' in (it.get('issues') or [])
                        or (it.get('number') in (None, '') and not ((it.get('transcription') or {}).get('question_number') or '').strip().isdigit())
                    )
                ]
                if not drop_items:
                    continue
                drop_id_set = {it['id'] for it in drop_items if it.get('id')}
                drop_boxes = [it.get('box') for it in drop_items if isinstance(it.get('box'), list) and len(it['box']) == 4]
                new_items = [it for it in items if it.get('id') not in drop_id_set]
                new_boxes = []
                for b in boxes:
                    if b.get('item_id') in drop_id_set:
                        continue
                    if int(b.get('cls', -1)) == 5 and isinstance(b.get('box'), list) and len(b['box']) == 4:
                        if any(self._box_iou(b['box'], db) >= 0.85 for db in drop_boxes):
                            continue
                    new_boxes.append(b)
                p['items'] = new_items
                p['boxes'] = new_boxes
                removed_ids.extend(sorted(drop_id_set))
                affected_pages.append(pid)
                self.bump_page_rev(pid)
                pfile = self.folder / 'pages' / (pid + '.json')
                if pfile.is_file():
                    try:
                        pf = _read_json_safe(pfile, retries=4, delay=0.03)
                        pf['items'] = new_items
                        pf['boxes'] = new_boxes
                        save_json(pfile, pf)
                    except Exception:
                        pass

            if removed_ids:
                self._recompute_results_stats(results)
                save_json(results_path, results)
            mtime = results_path.stat().st_mtime if results_path.is_file() else 0.0
            return {
                'ok': True,
                'scope': scope,
                'removed_count': len(removed_ids),
                'removed_item_ids': removed_ids,
                'affected_pages': affected_pages,
                'results_mtime': mtime,
                'reviewer': reviewer,
            }


    def read(self):
        if not self.path.exists():
            return {'run': self.identity, 'revision': 0, 'items': {}}
        value = _read_json_safe(self.path)
        if value['run'] != self.identity:
            raise ValueError('反馈属于另一批输入')
        return value


    def update(self, request):
        results = _read_json_safe(self.folder/'results.json')
        allowed = {p['id'] for p in results['pages']} | {i['id'] for p in results['pages'] for i in p['items']}
        ident, label = request.get('id'), request.get('label')
        if ident not in allowed or label not in LABELS + ('',):
            raise ValueError('反馈目标或类型不合法')
        correction = request.get('correction', '')
        if not isinstance(correction, str) or len(correction) > 20000:
            raise ValueError('修正文字不合法或过长')
        with self.lock:
            state = self.read()
            req_rev = request.get('revision')
            existing = state['items'].get(ident)
            # 细粒度并发控制：若两人同时改不同题目则自动合并；改同一题且版本过期则拦截。
            if req_rev != state['revision']:
                if not isinstance(req_rev, int) or req_rev < 0 or req_rev > state['revision']:
                    raise ValueError('反馈已被另一页面更新，请刷新后重试；当前草稿保留')
                if existing is not None and int(existing.get('revision', state['revision'])) > req_rev:
                    raise ValueError('反馈已被另一页面更新，请刷新后重试；当前草稿保留')
            state['revision'] += 1
            reviewer = str(request.get('reviewer') or '').strip()[:32]
            item_record = {
                'label': label,
                'correction': correction,
                'updated': datetime.now().isoformat(timespec='seconds'),
                'revision': state['revision'],
            }
            if reviewer:
                item_record['reviewer'] = reviewer
            state['items'][ident] = item_record
            save_json(self.path, state)
            with (self.folder/'feedback_history.jsonl').open('a', encoding='utf-8') as file:
                file.write(json.dumps({'id': ident, **item_record}, ensure_ascii=False) + '\n')
            return state


    def _sanitize_boxes(self, boxes, width, height):
        clean = []
        w = max(1.0, float(width or 1))
        h = max(1.0, float(height or 1))
        for b in boxes or []:
            if not isinstance(b, dict):
                continue
            try:
                cls = int(b.get('cls'))
                coords = b.get('box') or []
                if cls not in ALL_BOX_CLS or len(coords) != 4:
                    continue
                x1, y1, x2, y2 = [float(v) for v in coords]
                x1, x2 = max(0.0, min(w, min(x1, x2))), max(0.0, min(w, max(x1, x2)))
                y1, y2 = max(0.0, min(h, min(y1, y2))), max(0.0, min(h, max(y1, y2)))
                if (x2 - x1) < 4 or (y2 - y1) < 4:
                    continue
                stage = (
                    'm1' if cls in M1_CLS
                    else ('m2' if cls in M2_CLS else ('m3' if cls in M3_CLS else 'm4'))
                )
                item = {'cls': cls, 'box': [round(x1, 2), round(y1, 2), round(x2, 2), round(y2, 2)], 'stage': stage}
                if 'confidence' in b and b['confidence'] is not None:
                    item['confidence'] = float(b['confidence'])
                elif 'conf' in b and b['conf'] is not None:
                    item['conf'] = float(b['conf'])
                if b.get('trusted'):
                    item['trusted'] = True
                if b.get('manual'):
                    item['manual'] = True
                if b.get('source'):
                    item['source'] = str(b['source']).strip()[:32]
                if 'verified' in b:
                    item['verified'] = bool(b['verified'])
                if b.get('model'):
                    item['model'] = str(b['model']).strip()[:80]
                item_id = b.get('item_id')
                if isinstance(item_id, str) and item_id.strip():
                    item['item_id'] = item_id.strip()[:80]
                clean.append(item)
            except (TypeError, ValueError):
                continue
        return clean


    def _sanitize_items(self, items, page_id, width, height, existing_by_id):
        """清洗前端提交的页面答案条目：以磁盘现有数据为安全基线，支持删项、移框及保留新识别项。"""
        clean = []
        seen = set()
        w = max(1.0, float(width or 1))
        h = max(1.0, float(height or 1))
        for raw in items or []:
            if not isinstance(raw, dict):
                continue
            ident = str(raw.get('id') or '').strip()[:80]
            if not ident or ident in seen:
                continue
            base = dict(existing_by_id[ident]) if ident in existing_by_id else {}
            kind = str(raw.get('kind') or base.get('kind') or '').strip()
            if kind not in VALID_ITEM_KINDS:
                continue
            coords = raw.get('box') if isinstance(raw.get('box'), list) else base.get('box')
            if not isinstance(coords, list) or len(coords) != 4:
                continue
            try:
                x1, y1, x2, y2 = [float(v) for v in coords]
            except (TypeError, ValueError):
                continue
            x1, x2 = max(0.0, min(w, min(x1, x2))), max(0.0, min(w, max(x1, x2)))
            y1, y2 = max(0.0, min(h, min(y1, y2))), max(0.0, min(h, max(y1, y2)))
            if (x2 - x1) < 4 or (y2 - y1) < 4:
                continue
            box_clean = [round(x1, 2), round(y1, 2), round(x2, 2), round(y2, 2)]

            if base:
                merged = base
                merged['box'] = box_clean
                if 'number' in raw and raw['number'] is not None:
                    merged['number'] = raw['number']
                if isinstance(raw.get('status'), str) and raw['status'].strip():
                    merged['status'] = raw['status'].strip()[:64]
                if isinstance(raw.get('issues'), list):
                    merged['issues'] = [str(x)[:300] for x in raw['issues'][:20]]
                if isinstance(raw.get('transcription'), dict):
                    merged['transcription'] = raw['transcription']
                for k in ('crop', 'grid', 'grid_id', 'grid_box', 'scale', 'manual', 'error'):
                    if k in raw and raw[k] is not None:
                        merged[k] = raw[k]
            else:
                merged = {
                    'id': ident,
                    'page_id': page_id,
                    'kind': kind,
                    'box': box_clean,
                    'number': raw.get('number'),
                    'issues': [str(x)[:300] for x in (raw.get('issues') or [])[:20]] if isinstance(raw.get('issues'), list) else [],
                    'status': str(raw.get('status') or '已识别')[:64],
                }
                for k in ('crop', 'grid', 'grid_id', 'grid_box', 'scale', 'transcription', 'answer', 'recognition', 'manual', 'error'):
                    if k in raw and raw[k] is not None:
                        merged[k] = raw[k]
            seen.add(ident)
            clean.append(merged)
        return clean


    @staticmethod
    def _recompute_results_stats(results):
        stats = results.get('stats')
        if not isinstance(stats, dict):
            stats = {}
            results['stats'] = stats
        pages = results.get('pages') or []
        all_items = [it for p in pages for it in (p.get('items') or [])]
        stats['choice_items'] = sum(1 for it in all_items if it.get('kind') == 'choice')
        stats['fill_items'] = sum(1 for it in all_items if it.get('kind') == 'fill')
        stats['identity_items'] = sum(1 for it in all_items if it.get('kind') == 'identity')
        stats['items_with_transcription'] = sum(1 for it in all_items if 'transcription' in it and it.get('transcription'))
