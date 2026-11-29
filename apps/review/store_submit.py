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
        """模型迭代模式回流：自动创建 data/m1、data/m2、data/m3 训练目录，写入整页/区域裁图与标注日志。"""
        stem = str(page.get('name') or '').strip()
        if not stem:
            return {'synced': False, 'reason': '缺少页名'}
        w = max(1.0, float(page.get('width') or 1))
        h = max(1.0, float(page.get('height') or 1))
        src_img = self.folder / (page.get('image') or '')
        if not src_img.is_file():
            return {'synced': False, 'reason': '未找到工作图，跳过同步'}

        root_dir = self._resolve_root_dir()
        base_data = Path(data_root) if data_root is not None else (root_dir / 'data')
        created_dirs = []

        def _ensure_stage_dirs(stage_name):
            img_dir = base_data / stage_name / 'images'
            lg_dir = base_data / stage_name / 'log'
            for d in (img_dir, lg_dir):
                if not d.is_dir():
                    d.mkdir(parents=True, exist_ok=True)
                    try:
                        created_dirs.append(str(d.relative_to(root_dir)).replace('\\', '/'))
                    except ValueError:
                        created_dirs.append(str(d))
            return img_dir, lg_dir

        # 1) M1 整页图与版面总区框（0/1/4）
        m1_norm = []
        choice_zones = []
        fill_zones = []
        for b in boxes:
            cid = int(b['cls'])
            if cid not in M1_CLS:
                continue
            x1, y1, x2, y2 = [float(v) for v in b['box']]
            cx = max(0.0, min(1.0, (x1 + x2) / 2.0 / w))
            cy = max(0.0, min(1.0, (y1 + y2) / 2.0 / h))
            bw = max(0.0, min(1.0, (x2 - x1) / w))
            bh = max(0.0, min(1.0, (y2 - y1) / h))
            if bw <= 0 or bh <= 0:
                continue
            m1_norm.append([cid, round(cx, 6), round(cy, 6), round(bw, 6), round(bh, 6)])
            if cid == 1:
                choice_zones.append((x1, y1, x2, y2))
            elif cid == 4:
                fill_zones.append((x1, y1, x2, y2))

        m1_img_dir, _ = _ensure_stage_dirs('m1')
        target_m1_img = m1_img_dir / (stem + '.jpg')
        if not target_m1_img.is_file():
            shutil.copy2(src_img, target_m1_img)
        ev_m1 = {'e': 'review', 'boxes': m1_norm}
        if reviewer:
            ev_m1['reviewer'] = reviewer
        ev1 = label_events.append_event('m1', stem, ev_m1)
        label_events.sync_progress('m1', stem)

        # 2) M2 选择题区裁图与细框（2/3） & 3) M3 非选答题区裁图与单题框（5/6）
        m2_boxes_all = [b for b in boxes if int(b['cls']) in M2_CLS]
        m3_boxes_all = [b for b in boxes if int(b['cls']) in M3_CLS]
        m2_crops = 0
        m3_crops = 0
        any_changed = ev1 is not None

        def _sync_zone_stage(stage_name, zones, suffix_label, child_boxes):
            nonlocal any_changed
            if not zones or not child_boxes:
                return 0
            zones_sorted = sorted(zones, key=lambda z: (round(z[1], 1), round(z[0], 1)))
            img_dir, _ = _ensure_stage_dirs(stage_name)
            synced_n = 0
            with Image.open(src_img) as raw_im:
                im_rgb = raw_im.convert('RGB')
                iw, ih = im_rgb.size
                for z_idx, (zx1, zy1, zx2, zy2) in enumerate(zones_sorted, 1):
                    ix1 = max(0, min(iw - 1, int(round(zx1))))
                    iy1 = max(0, min(ih - 1, int(round(zy1))))
                    ix2 = max(ix1 + 1, min(iw, int(round(zx2))))
                    iy2 = max(iy1 + 1, min(ih, int(round(zy2))))
                    zw = float(ix2 - ix1)
                    zh = float(iy2 - iy1)
                    if zw < 8 or zh < 8:
                        continue
                    rel_boxes = []
                    for cb in child_boxes:
                        bx1, by1, bx2, by2 = [float(v) for v in cb['box']]
                        bcx = (bx1 + bx2) * 0.5
                        bcy = (by1 + by2) * 0.5
                        if not (ix1 <= bcx <= ix2 and iy1 <= bcy <= iy2):
                            continue
                        rx1 = max(0.0, min(zw, bx1 - ix1))
                        ry1 = max(0.0, min(zh, by1 - iy1))
                        rx2 = max(0.0, min(zw, bx2 - ix1))
                        ry2 = max(0.0, min(zh, by2 - iy1))
                        rw = (rx2 - rx1) / zw
                        rh = (ry2 - ry1) / zh
                        if rw <= 0.001 or rh <= 0.001:
                            continue
                        rel_boxes.append([
                            int(cb['cls']),
                            round((rx1 + rx2) * 0.5 / zw, 6),
                            round((ry1 + ry2) * 0.5 / zh, 6),
                            round(rw, 6),
                            round(rh, 6),
                        ])
                    if not rel_boxes:
                        continue
                    crop_stem = f'{stem}.{suffix_label}' if z_idx == 1 else f'{stem}.{suffix_label}.{z_idx}'
                    crop_path = img_dir / (crop_stem + '.jpg')
                    im_rgb.crop((ix1, iy1, ix2, iy2)).save(crop_path, format='JPEG', quality=95)
                    ev_c = {'e': 'review', 'boxes': rel_boxes}
                    if reviewer:
                        ev_c['reviewer'] = reviewer
                    ev_res = label_events.append_event(stage_name, crop_stem, ev_c)
                    label_events.sync_progress(stage_name, crop_stem)
                    if ev_res is not None:
                        any_changed = True
                    synced_n += 1
            return synced_n

        m2_crops = _sync_zone_stage('m2', choice_zones, '选择题区', m2_boxes_all)
        m3_crops = _sync_zone_stage('m3', fill_zones, '填空题区', m3_boxes_all)
        stages = ['data/m1'] + (['data/m2'] if m2_crops else []) + (['data/m3'] if m3_crops else [])
        return {
            'synced': True,
            'stem': stem,
            'm1_boxes': len(m1_norm),
            'm2_crops': m2_crops,
            'm3_crops': m3_crops,
            'stages': stages,
            'created_dirs': created_dirs,
            'unchanged': not any_changed,
        }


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
            results_dirty = False
            clean_boxes = page.get('boxes') or []
            if boxes_modified and isinstance(request.get('boxes'), list):
                clean_boxes = self._sanitize_boxes(request.get('boxes'), page.get('width'), page.get('height'))
                page['boxes'] = clean_boxes
                results_dirty = True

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
                        if boxes_modified and isinstance(request.get('boxes'), list):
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
