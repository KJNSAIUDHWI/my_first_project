# -*- coding: utf-8 -*-
"""审校整页提交与模型迭代训练库（M1/M2/M3）增量同步 Mixin。"""
from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime
from pathlib import Path

from PIL import Image

from apps.review.store_base import (
    LABELS,
    M1_CLS,
    M2_CLS,
    M3_CLS,
    ROOT_DIR,
    _read_json_safe,
)
from engine.vlm_client import save_json
from training import box_log as label_events


class ReviewSubmitMixin:
    def _resolve_root_dir(self) -> Path:
        return ROOT_DIR

    def _sync_training_data(self, page, boxes, reviewer, data_root=None):
        """模型迭代模式回流：委托统一 training/crop_sync.py 自动写入 data/m1~m4 裁图与标注日志。"""
        from training.crop_sync import sync_page_to_training_data
        stem = str(page.get('name') or '').strip()
        src_img = self.folder / (page.get('image') or '')
        root_dir = self._resolve_root_dir()
        base_data = Path(data_root) if data_root is not None else (root_dir / 'data')
        return sync_page_to_training_data(
            src_img,
            stem,
            boxes,
            reviewer=reviewer,
            data_root=base_data,
            root_dir=root_dir,
            only_verified=True,
            sync_empty_zones=False,
            overwrite_crops=True,
        )


    def _sync_m1_log(self, page, boxes, reviewer):
        return self._sync_training_data(page, boxes, reviewer)


    def submit_page(self, request, allow_sync_data=True):
        """整页提交：保存整页确认状态、答案/手写文字订正、原地改框与删/改答案同步，并同步提交 data/m1 log。"""
        page_id = str(request.get('page_id') or '').strip()
        reviewer = str(request.get('reviewer') or '').strip()[:32]
        page_status = str(request.get('page_status') or '已确认').strip()
        if page_status not in LABELS:
            page_status = '已确认'
        item_edits = request.get('item_edits') or {}
        if not isinstance(item_edits, dict):
            raise ValueError('item_edits 格式错误')
        boxes_modified = bool(request.get('boxes_modified'))
        items_modified = bool(request.get('items_modified'))
        sync_log = bool(request.get('sync_log', True)) and allow_sync_data

        with self.lock:
            results_path = self.folder / 'results.json'
            results = _read_json_safe(results_path)
            pages = results.get('pages') or []
            page = next((p for p in pages if p.get('id') == page_id), None)
            if not page:
                raise ValueError('目标试卷页不存在：' + page_id)

            prev_items = list(page.get('items') or [])
            prev_item_map = {it['id']: it for it in prev_items if isinstance(it, dict) and it.get('id')}

            # 1. 保存标框与关联答案条目改动到 results.json & pages/<pid>.json
            # 人工整页确认时，将本页保留的伪标注框转正为 verified=True（此后才允许同步进训练库）
            results_dirty = False
            clean_boxes = list(page.get('boxes') or [])
            if boxes_modified and isinstance(request.get('boxes'), list):
                clean_boxes = self._sanitize_boxes(request.get('boxes'), page.get('width'), page.get('height'))
                results_dirty = True
            if page_status in ('已确认', '已订正', '正确'):
                promoted_any = False
                verified_boxes = []
                for b in clean_boxes:
                    if isinstance(b, dict) and not b.get('verified'):
                        nb = dict(b)
                        nb['verified'] = True
                        verified_boxes.append(nb)
                        promoted_any = True
                    else:
                        verified_boxes.append(b)
                if promoted_any:
                    clean_boxes = verified_boxes
                    results_dirty = True
            if results_dirty:
                page['boxes'] = clean_boxes

            clean_items = prev_items
            deleted_item_ids = []
            if (items_modified or boxes_modified) and isinstance(request.get('items'), list):
                clean_items = self._sanitize_items(
                    request.get('items'),
                    page_id,
                    page.get('width'),
                    page.get('height'),
                    prev_item_map,
                )
                kept_ids = {it['id'] for it in clean_items}
                deleted_item_ids = sorted(set(prev_item_map.keys()) - kept_ids)
                page['items'] = clean_items
                self._recompute_results_stats(results)
                results_dirty = True

            if results_dirty:
                save_json(results_path, results)
                page_file = self.folder / 'pages' / (page_id + '.json')
                if page_file.is_file():
                    try:
                        pf = _read_json_safe(page_file, retries=4, delay=0.03)
                        if results_dirty:
                            pf['boxes'] = clean_boxes
                        if (items_modified or boxes_modified) and isinstance(request.get('items'), list):
                            pf['items'] = clean_items
                        save_json(page_file, pf)
                    except Exception:
                        pass

            item_map = {it['id']: it for it in clean_items if isinstance(it, dict) and it.get('id')}
            state = self.read()
            now_iso = datetime.now().isoformat(timespec='seconds')
            history_rows = []

            # 2. 保存每题的文字/选项订正（只存用户改过的，保留结构化 answers_override 与 manual_judges）
            for item_id, patch in item_edits.items():
                if item_id not in item_map or not isinstance(patch, dict):
                    continue
                prev_item_rec = dict(state['items'].get(item_id) or {}) if isinstance(state['items'].get(item_id), dict) else {}
                correction = str(patch.get('correction', prev_item_rec.get('correction', '')) or '')[:20000]
                label = str(patch.get('label') or prev_item_rec.get('label') or '已订正').strip()
                if label not in LABELS + ('',):
                    label = '已订正'
                state['revision'] += 1
                rec = {
                    **prev_item_rec,
                    'label': label,
                    'correction': correction,
                    'updated': now_iso,
                    'revision': state['revision'],
                }
                if 'answer' in patch and patch['answer'] is not None:
                    rec['answer'] = str(patch['answer']).strip()[:32]
                if isinstance(patch.get('answers_override'), dict):
                    rec['answers_override'] = patch['answers_override']
                if isinstance(patch.get('manual_judges'), dict):
                    rec['manual_judges'] = patch['manual_judges']
                if patch.get('trusted'):
                    rec['trusted'] = True
                if reviewer:
                    rec['reviewer'] = reviewer
                state['items'][item_id] = rec
                history_rows.append({'id': item_id, **rec})

            # 3. 写入页级已确认记录（背面 0 题同样走这里，按页记账，不再误判）
            prev_page_rec = state['items'].get(page_id) if isinstance(state['items'].get(page_id), dict) else {}
            state['revision'] += 1
            page_rec = {
                'label': page_status,
                'correction': str(request.get('note') or '').strip()[:2000],
                'boxes_modified': boxes_modified or bool(prev_page_rec.get('boxes_modified')),
                'items_modified': items_modified or bool(prev_page_rec.get('items_modified')),
                'updated': now_iso,
                'revision': state['revision'],
            }
            if boxes_modified:
                page_rec['boxes'] = clean_boxes
            elif isinstance(prev_page_rec.get('boxes'), list):
                page_rec['boxes'] = prev_page_rec['boxes']
            if deleted_item_ids:
                prev_del = prev_page_rec.get('deleted_item_ids') if isinstance(prev_page_rec.get('deleted_item_ids'), list) else []
                page_rec['deleted_item_ids'] = sorted(set(prev_del) | set(deleted_item_ids))
            elif isinstance(prev_page_rec.get('deleted_item_ids'), list):
                page_rec['deleted_item_ids'] = prev_page_rec['deleted_item_ids']
            if reviewer:
                page_rec['reviewer'] = reviewer
            state['items'][page_id] = page_rec
            history_rows.append({'id': page_id, **page_rec})
            save_json(self.path, state)

            with (self.folder / 'feedback_history.jsonl').open('a', encoding='utf-8') as fh:
                for row in history_rows:
                    fh.write(json.dumps(row, ensure_ascii=False) + '\n')

            # 4. 迭代模式下同步回流 M1/M2/M3 训练目录（整页图/区域裁图与标注日志）
            sync_info = {'synced': False, 'reason': '未开启同步'}
            if sync_log:
                try:
                    sync_info = self._sync_training_data(page, clean_boxes, reviewer)
                except Exception as exc:
                    sync_info = {'synced': False, 'reason': str(exc)}

            mtime = results_path.stat().st_mtime if results_path.is_file() else 0.0
            return {
                'ok': True,
                'feedback': state,
                'boxes': clean_boxes,
                'items': clean_items,
                'deleted_item_ids': deleted_item_ids,
                'sync': sync_info,
                'results_mtime': mtime,
            }
