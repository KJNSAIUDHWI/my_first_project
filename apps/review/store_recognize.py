# -*- coding: utf-8 -*-
"""审校单/连贯多子框即时重识别与手动框批量 VLM 识别 Mixin。"""
from __future__ import annotations

import base64
import io
import json
import time
from datetime import datetime
from pathlib import Path

from PIL import Image

from apps.review.store_base import (
    M1_CLS,
    VLM_RECOG_CLS,
    _read_json_safe,
)
from engine import api_pricing
from engine.vlm_client import SquarePacker, VlmClient, load_vlm_config, save_json


class ReviewRecognizeMixin:
    def re_ocr_subbox(
        self,
        *,
        page_id: str,
        item_id: str,
        subbox: list,
        targets: list[dict],
        reviewer: str = '审阅员',
        client_factory=None,
        crop_image_b64: str | None = None,
    ) -> dict:
        """大框内真子集小框精准局部重识别（支持单空与几何连续多空，绝不改动原 YOLO 大框，绝不传标准答案）。"""
        from engine.exam_schema import get_effective_fill_answers, format_answers_as_text
        if not isinstance(subbox, (list, tuple)) or len(subbox) != 4:
            raise ValueError('请提供合法的局部小框坐标 [x1, y1, x2, y2]')
        if not isinstance(targets, list) or not targets:
            raise ValueError('至少需要锁定 1 个目标空位')
        clean_targets = [
            {'sub': str(t.get('sub') or '无小题号').strip() or '无小题号', 'blank': str(t.get('blank') or '1').strip() or '1'}
            for t in targets if isinstance(t, dict)
        ]
        if not clean_targets:
            raise ValueError('目标空位格式无效')

        with self.page_lock(page_id):
            with self.lock:
                results = _read_json_safe(self.folder / 'results.json')
                page = next((p for p in (results.get('pages') or []) if p.get('id') == page_id), None)
                if not page:
                    raise ValueError(f'目标试卷页不存在：{page_id}')
                item = next((it for it in (page.get('items') or []) if it.get('id') == item_id), None)
                if not item:
                    raise ValueError(f'页面 {page_id} 中不存在题块：{item_id}')
                pbox = item.get('box')
                if not isinstance(pbox, list) or len(pbox) != 4:
                    raise ValueError('父大框坐标缺失')
                img_path = self.folder / (page.get('image') or '')
                has_mem_crop = bool(str(crop_image_b64 or '').strip())
                if not has_mem_crop and not img_path.is_file():
                    raise ValueError('页面原图缺失')

                # 强制约束真子集：裁切在父大框范围内
                px1, py1, px2, py2 = [float(v) for v in pbox]
                sx1, sy1, sx2, sy2 = [float(v) for v in subbox]
                if sx1 > sx2:
                    sx1, sx2 = sx2, sx1
                if sy1 > sy2:
                    sy1, sy2 = sy2, sy1
                cx1 = max(px1, min(px2, sx1))
                cy1 = max(py1, min(py2, sy1))
                cx2 = max(px1, min(px2, sx2))
                cy2 = max(py1, min(py2, sy2))
                if (cx2 - cx1) < 8 or (cy2 - cy1) < 8:
                    raise ValueError('所画小框必须在父大框内部且面积不能过小（至少 8×8 像素）')

                # 多空联合识别：校验空位在父大框内的顺序连续性
                fb_now = self.read()
                prev_rec = (fb_now.get('items') or {}).get(item_id) or {}
                ordered_slots = self._ordered_fill_slots(item, prev_rec)
                if len(clean_targets) > 1 and ordered_slots:
                    idxs = []
                    for t in clean_targets:
                        pair = (t['sub'], t['blank'])
                        if pair in ordered_slots:
                            idxs.append(ordered_slots.index(pair))
                    if len(idxs) == len(clean_targets):
                        idxs_sorted = sorted(set(idxs))
                        if len(idxs_sorted) != len(clean_targets) or (idxs_sorted[-1] - idxs_sorted[0] + 1) != len(idxs_sorted):
                            raise ValueError('多空联合重识别必须选择同一大框内几何连续的空位')
                        # 按卷面顺序排列 targets，确保与从上到下/从左到右一致
                        clean_targets = [{'sub': ordered_slots[k][0], 'blank': ordered_slots[k][1]} for k in idxs_sorted]

                qno = str(((item.get('transcription') or {}).get('question_number') if isinstance(item.get('transcription'), dict) else '') or item.get('number') or '').strip()
                if has_mem_crop:
                    raw_b64 = str(crop_image_b64 or '').strip()
                    if ',' in raw_b64:
                        raw_b64 = raw_b64.split(',', 1)[1]
                    try:
                        with Image.open(io.BytesIO(base64.b64decode(raw_b64))) as mem_im:
                            sub_im = mem_im.convert('RGB')
                    except Exception as exc:
                        raise ValueError(f'前端裁切图解码失败：{exc}') from exc
                else:
                    with Image.open(img_path) as full_im:
                        rgb_im = full_im.convert('RGB')
                        w, h = rgb_im.size
                        crop_rect = (
                            max(0, int(round(cx1))),
                            max(0, int(round(cy1))),
                            min(w, int(round(cx2))),
                            min(h, int(round(cy2))),
                        )
                        if crop_rect[2] <= crop_rect[0] or crop_rect[3] <= crop_rect[1]:
                            raise ValueError('局部裁切区域无效')
                        sub_im = rgb_im.crop(crop_rect)

            # 释放 store.lock 执行网络 VLM 调用，避免阻塞其他页读写（仍持有 page_lock 防止同页竞争）
            try:
                client = client_factory(self.folder) if client_factory else VlmClient(self.folder)
                res = client.transcribe_subbox(sub_im, question_number=qno, targets=clean_targets)
            finally:
                try:
                    sub_im.close()
                except Exception:
                    pass

            values = res.get('values') or {}
            with self.lock:
                results = _read_json_safe(self.folder / 'results.json')
                page = next((p for p in (results.get('pages') or []) if p.get('id') == page_id), None)
                item = next((it for it in ((page or {}).get('items') or []) if it.get('id') == item_id), None)
                state = self.read()
                prev = dict(state['items'].get(item_id) or {}) if isinstance(state['items'].get(item_id), dict) else {}
                ov = {str(k): dict(v) for k, v in (prev.get('answers_override') or {}).items() if isinstance(v, dict)}
                for t in clean_targets:
                    sk, bk = t['sub'], t['blank']
                    slot_key = f'{sk}:{bk}'
                    if slot_key in values:
                        ov.setdefault(sk, {})[bk] = str(values[slot_key] or '').strip()[:4000]
                prev['answers_override'] = ov
                eff = get_effective_fill_answers(item or {}, prev)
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
                    fh.write(json.dumps({
                        'id': item_id,
                        'action': 're_ocr_subbox',
                        'targets': clean_targets,
                        'clamped_box': [round(cx1, 1), round(cy1, 1), round(cx2, 1), round(cy2, 1)],
                        'values': values,
                        **rec,
                    }, ensure_ascii=False) + '\n')
                new_rev = self.bump_page_rev(page_id)
                return {
                    'ok': True,
                    'page_id': page_id,
                    'item_id': item_id,
                    'targets': clean_targets,
                    'values': values,
                    'clamped_box': [round(cx1, 1), round(cy1, 1), round(cx2, 1), round(cy2, 1)],
                    'model': res.get('model') or '',
                    'seconds': res.get('seconds') or 0.0,
                    'page_rev': new_rev,
                    'record': rec,
                    'feedback': state,
                }


    @staticmethod
    def _box_iou(a, b):
        ax1, ay1, ax2, ay2 = [float(v) for v in a]
        bx1, by1, bx2, by2 = [float(v) for v in b]
        ix1, iy1 = max(ax1, bx1), max(ay1, by1)
        ix2, iy2 = min(ax2, bx2), min(ay2, by2)
        inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
        if inter <= 0.0:
            return 0.0
        area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
        area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
        union = area_a + area_b - inter
        return inter / union if union > 0.0 else 0.0


    def recognize_boxes(self, request, client_factory=None):
        """对调框模式下新增或修改的 1~N 个大题/姓名框直接裁图拼图并调用视觉大模型 API 识别。"""
        t0 = time.monotonic()
        page_id = str(request.get('page_id') or '').strip()
        targets = request.get('targets')
        if not isinstance(targets, list) or not targets:
            raise ValueError('请先选中或绘制至少一个待识别的框')
        if len(targets) > 24:
            raise ValueError('单次最多同时识别 24 个框，请分批点击')

        results_path = self.folder / 'results.json'
        with self.lock:
            results = _read_json_safe(results_path)
            pages = results.get('pages') or []
            page = next((p for p in pages if p.get('id') == page_id), None)
            if not page:
                raise ValueError('目标试卷页不存在：' + page_id)
            img_rel = str(page.get('image') or '')
            img_path = (self.folder / img_rel).resolve()
            if not img_rel or not img_path.is_relative_to(self.folder) or not img_path.is_file():
                raise ValueError('找不到该页工作图，无法裁图识别')
            existing_items = {it['id']: dict(it) for it in (page.get('items') or []) if isinstance(it, dict) and it.get('id')}
            used_ids = set(existing_items.keys())
            crops_dir = self.folder / 'crops'
            if crops_dir.is_dir():
                for cp in crops_dir.glob(f'{page_id}_m*.png'):
                    used_ids.add(cp.stem)

        # 校验视觉大模型配置
        if client_factory is not None:
            client = client_factory(self.folder)
        else:
            cfg = load_vlm_config()
            if not cfg.get('api_key'):
                raise ValueError(
                    '未配置有效的视觉大模型 API Key，请先在工作台右上角「⚙ 大模型 API」填入密钥并测试通过'
                )
            client = VlmClient(self.folder)

        # 读取工作图并裁剪每个目标框
        with Image.open(img_path) as im_raw:
            page_img = im_raw.convert('RGB')
        w, h = page_img.size

        def alloc_item_id():
            seq = 1
            while True:
                cand = f'{page_id}_m{seq:03d}'
                if cand not in used_ids:
                    used_ids.add(cand)
                    return cand
                seq += 1

        crops_dir.mkdir(parents=True, exist_ok=True)
        work_entries = []
        skipped_reasons = []
        for idx, raw in enumerate(targets):
            if not isinstance(raw, dict):
                continue
            try:
                cls = int(raw.get('cls'))
            except (TypeError, ValueError):
                skipped_reasons.append(f'第 {idx + 1} 框类别无效')
                continue
            kind = VLM_RECOG_CLS.get(cls)
            if not kind:
                skipped_reasons.append('仅「单题框」与「姓名学号」支持直接调用大模型 API 识别')
                continue
            coords = raw.get('box')
            if not isinstance(coords, list) or len(coords) != 4:
                skipped_reasons.append(f'第 {idx + 1} 框坐标格式错误')
                continue
            try:
                x1, y1, x2, y2 = [float(v) for v in coords]
            except (TypeError, ValueError):
                skipped_reasons.append(f'第 {idx + 1} 框坐标包含非法数值')
                continue
            ix1 = max(0, min(w - 1, int(min(x1, x2))))
            iy1 = max(0, min(h - 1, int(min(y1, y2))))
            ix2 = max(ix1 + 1, min(w, int(round(max(x1, x2)))))
            iy2 = max(iy1 + 1, min(h, int(round(max(y1, y2)))))
            if (ix2 - ix1) < 8 or (iy2 - iy1) < 8:
                skipped_reasons.append(f'第 {idx + 1} 框过小（需至少 8×8 像素）')
                continue

            req_item_id = str(raw.get('item_id') or '').strip()[:80]
            if req_item_id and req_item_id in existing_items and existing_items[req_item_id].get('kind') == kind:
                ident = req_item_id
                base_item = dict(existing_items[ident])
            else:
                ident = alloc_item_id()
                base_item = {}

            crop_rel = f'crops/{ident}.png'
            crop_im = page_img.crop((ix1, iy1, ix2, iy2))
            crop_im.save(self.folder / crop_rel)

            item = {
                **base_item,
                'id': ident,
                'page_id': page_id,
                'kind': kind,
                'box': [round(float(ix1), 2), round(float(iy1), 2), round(float(ix2), 2), round(float(iy2), 2)],
                'crop': crop_rel,
                'number': base_item.get('number') if base_item else None,
                'issues': [],
                'status': '等待视觉转录',
                'manual': True,
            }
            work_entries.append({
                'cls': cls,
                'kind': kind,
                'client_uid': str(raw.get('client_uid') or ''),
                'item': item,
                'crop_im': crop_im,
                'had_paddle_number': bool(base_item.get('number_detail')),
            })

        if not work_entries:
            raise ValueError(skipped_reasons[0] if skipped_reasons else '没有可调用视觉大模型识别的有效框')

        # 用独立时间戳前缀打包拼图，绝不覆盖主流程的 g000/i000 拼图
        tag = f'u{int(time.time() * 100) % 10000000:07d}_'
        packers = {
            'fill': SquarePacker(self.folder, prefix=tag + 'f'),
            'identity': SquarePacker(self.folder, prefix=tag + 'i'),
        }
        grids = []
        for ent in work_entries:
            it = ent['item']
            tile_meta = {'id': it['id'], 'kind': it['kind'], 'page_id': page_id, 'number': it.get('number'), 'crop': it['crop']}
            done_grid = packers[it['kind']].add(tile_meta, ent['crop_im'])
            if done_grid:
                grids.append(done_grid)
        for pk in packers.values():
            rem = pk.finish()
            if rem:
                grids.append(rem)

        # 调用视觉大模型 API
        responses = []
        prompt_tok = 0
        comp_tok = 0
        cached_tok = 0
        for g in grids:
            rec = client.call(g, refresh=True)
            responses.append(rec)
            usage = rec.get('usage') or {}
            prompt_tok += int(usage.get('prompt_tokens') or 0)
            comp_tok += int(usage.get('completion_tokens') or 0)
            cached_tok += int((usage.get('prompt_tokens_details') or {}).get('cached_tokens') or 0)

        # 按与主流程一致的规则合并结果
        prefix = (getattr(client, 'provider_label', None) or '视觉模型').strip() + '：'
        entry_by_id = {e['item']['id']: e for e in work_entries}
        recognized = []
        failed = []
        for grid, response in zip(grids, responses):
            for tile in grid['items']:
                ent = entry_by_id.get(tile['id'])
                if ent is None:
                    continue
                item = ent['item']
                item.update(grid=grid['image'], grid_id=grid['id'], grid_box=tile['grid_box'], scale=tile['scale'])
                item.pop('transcription', None)
                item.pop('error', None)
                parsed = (response.get('items') or {}).get(item['id'])
                if not parsed:
                    item['status'] = '调用失败' if not response.get('ok') else '结构异常'
                    err_txt = (response.get('errors') or {}).get(item['id']) or response.get('error') or '缺图块输出'
                    item['error'] = str(err_txt)
                    item['issues'] = [prefix + str(err_txt)]
                    failed.append({'client_uid': ent['client_uid'], 'item': item, 'error': str(err_txt)})
                    continue
                item['transcription'] = parsed
                item['status'] = '已识别'
                issues = []
                if item['kind'] == 'identity':
                    if any(parsed.get(k) == '看不清' for k in ('name', 'sid')):
                        issues.append(prefix + '身份有看不清字段')
                else:
                    qno = str(parsed.get('question_number') or '').strip()
                    if qno.isdecimal():
                        item['number'] = int(qno)
                    elif qno == '题号看不清':
                        issues.append(prefix + '大题号看不清')
                    answers = parsed.get('answers') or {}
                    if any('.' in key for blanks in answers.values() if isinstance(blanks, dict) for key in blanks):
                        issues.append(prefix + '多级空位按原编号展示，请核对小题对应')
                    if '小题号看不清' in answers:
                        issues.append(prefix + '小题号看不清')
                    if '无小题号' in answers and len(answers) > 1:
                        issues.append(prefix + '同题同时有编号与无编号空位，请核对归属')
                    if any(v == '看不清' for blanks in answers.values() if isinstance(blanks, dict) for v in blanks.values()):
                        issues.append(prefix + '手写有看不清空位')
                if response.get('extra_ids'):
                    issues.append(prefix + '本拼图含额外输出ID，已隔离未绑定')
                item['issues'] = issues
                recognized.append({'client_uid': ent['client_uid'], 'cls': ent['cls'], 'item': item})

        # 将识别成功的条目与统计持久化落盘到 results.json 与 pages/<pid>.json（防止白花 API 费用）
        with self.lock:
            results = _read_json_safe(results_path)
            pages = results.get('pages') or []
            page = next((p for p in pages if p.get('id') == page_id), None)
            if page is not None:
                p_items = list(page.get('items') or [])
                idx_by_id = {it.get('id'): i for i, it in enumerate(p_items) if isinstance(it, dict)}
                p_boxes = list(page.get('boxes') or [])
                for row in recognized:
                    it = row['item']
                    if it['id'] in idx_by_id:
                        p_items[idx_by_id[it['id']]] = it
                    else:
                        idx_by_id[it['id']] = len(p_items)
                        p_items.append(it)
                    # 同步更新或补写对应标框（防止刷新页面时框丢失）
                    matched_bi = -1
                    for bi, b in enumerate(p_boxes):
                        if b.get('item_id') == it['id']:
                            matched_bi = bi
                            break
                    if matched_bi < 0:
                        best_iou = 0.0
                        for bi, b in enumerate(p_boxes):
                            if int(b.get('cls', -1)) != row['cls']:
                                continue
                            ov = self._box_iou(b.get('box') or [0, 0, 0, 0], it['box'])
                            if ov > best_iou:
                                best_iou = ov
                                matched_bi = bi
                        if best_iou < 0.7:
                            matched_bi = -1
                    new_box_obj = {
                        'cls': row['cls'],
                        'box': it['box'],
                        'stage': 'm1' if row['cls'] in M1_CLS else 'm3',
                        'item_id': it['id'],
                        'manual': True,
                    }
                    if matched_bi >= 0:
                        p_boxes[matched_bi] = {**p_boxes[matched_bi], **new_box_obj}
                    else:
                        p_boxes.append(new_box_obj)
                page['items'] = p_items
                page['boxes'] = p_boxes

                # 追加拼图与 token 统计
                if isinstance(results.get('grids'), list):
                    results['grids'].extend(grids)
                stats = results.get('stats')
                if not isinstance(stats, dict):
                    stats = {}
                    results['stats'] = stats
                stats['grids'] = int(stats.get('grids') or 0) + len(grids)
                stats['api_done'] = int(stats.get('api_done') or 0) + len(responses)
                stats['api_success'] = int(stats.get('api_success') or 0) + sum(1 for r in responses if r.get('ok'))
                stats['api_failures'] = int(stats.get('api_failures') or 0) + sum(1 for r in responses if not r.get('ok'))
                stats['prompt_tokens'] = int(stats.get('prompt_tokens') or 0) + prompt_tok
                stats['completion_tokens'] = int(stats.get('completion_tokens') or 0) + comp_tok
                stats['cached_tokens'] = int(stats.get('cached_tokens') or 0) + cached_tok
                self._recompute_results_stats(results)
                save_json(results_path, results)

                page_file = self.folder / 'pages' / (page_id + '.json')
                if page_file.is_file():
                    try:
                        pf = _read_json_safe(page_file, retries=4, delay=0.03)
                        pf['items'] = p_items
                        pf['boxes'] = p_boxes
                        save_json(page_file, pf)
                    except Exception:
                        pass
            mtime = results_path.stat().st_mtime if results_path.is_file() else 0.0

        cost_info = None
        try:
            cost_info = api_pricing.estimate_cost(
                getattr(client, 'model', ''),
                prompt_tokens=prompt_tok,
                completion_tokens=comp_tok,
                cached_tokens=cached_tok,
                pages=1,
            )
        except Exception:
            cost_info = None

        return {
            'ok': len(recognized) > 0,
            'page_id': page_id,
            'recognized': recognized,
            'failed': failed,
            'error': failed[0]['error'] if (not recognized and failed) else '',
            'usage': {
                'prompt_tokens': prompt_tok,
                'completion_tokens': comp_tok,
                'cached_tokens': cached_tok,
            },
            'cost': cost_info,
            'model': getattr(client, 'model', ''),
            'provider_label': getattr(client, 'provider_label', ''),
            'elapsed_seconds': round(time.monotonic() - t0, 2),
            'results_mtime': mtime,
        }

    def prelabel_child_boxes(self, request: dict, transport=None) -> dict:
        """方法 1：8904 调框模式下选中上一级父框后，调用 VLM API 自动生成下一级伪标注子框（M1->M3 / M3->M4）。"""
        from training.vlm_box_infer import (
            infer_m3_vlm_on_image,
            infer_m4_vlm_on_image,
            pad_thin_crop_bounds,
        )

        t0 = time.monotonic()
        page_id = str(request.get('page_id') or '').strip()
        if not page_id:
            raise ValueError('缺少 page_id')
        replace_existing = bool(request.get('replace_existing', True))
        req_target = str(request.get('target') or 'auto').strip().lower()
        m3_mode = str(request.get('m3_mode') or 'block_and_num').strip()
        use_grid_arg = request.get('use_grid')

        results_path = self.folder / 'results.json'
        with self.lock:
            results = _read_json_safe(results_path)
            pages = results.get('pages') or []
            page = next((p for p in pages if p.get('id') == page_id), None)
            if not page:
                raise ValueError('目标试卷页不存在：' + page_id)
            img_rel = str(page.get('image') or '')
            img_path = (self.folder / img_rel).resolve()
            mem_crop_b64 = str(request.get('crop_image_b64') or '').strip()
            if not mem_crop_b64 and (not img_rel or not img_path.is_relative_to(self.folder) or not img_path.is_file()):
                raise ValueError('找不到该页工作图，无法裁图调用 API 标框')

            p_boxes = list(page.get('boxes') or [])
            parent_box = request.get('parent_box') or request.get('box')
            parent_cls = request.get('parent_cls')
            if (not isinstance(parent_box, list) or len(parent_box) != 4) and request.get('box_index') is not None:
                bi = int(request['box_index'])
                if not (0 <= bi < len(p_boxes)):
                    raise ValueError(f'父框索引越界：{bi}')
                parent_box = p_boxes[bi].get('box')
                if parent_cls is None:
                    parent_cls = p_boxes[bi].get('cls')
            if not isinstance(parent_box, list) or len(parent_box) != 4:
                raise ValueError('请提供有效的父框坐标 parent_box 或 box_index')
            if parent_cls is None:
                parent_cls = 4 if req_target == 'm3' else (5 if req_target == 'm4' else -1)
            parent_cls = int(parent_cls)

            if req_target == 'auto':
                if parent_cls == 4:
                    target = 'm3'
                elif parent_cls == 5:
                    target = 'm4'
                else:
                    raise ValueError('仅支持对「非选答题区 (M1)」调用 M3 API 标框，或对「单题框 (M3)」调用 M4 API 标框')
            elif req_target in ('m3', 'm4'):
                target = req_target
            else:
                raise ValueError(f'不支持的目标子层级：{req_target}')

            px1, py1, px2, py2 = [float(v) for v in parent_box]
            if px1 > px2:
                px1, px2 = px2, px1
            if py1 > py2:
                py1, py2 = py2, py1

            if mem_crop_b64:
                raw_b64 = mem_crop_b64.split(',', 1)[1] if ',' in mem_crop_b64 else mem_crop_b64
                try:
                    with Image.open(io.BytesIO(base64.b64decode(raw_b64))) as mem_im:
                        crop_im = mem_im.convert('RGB')
                except Exception as exc:
                    raise ValueError(f'前端裁切图解码失败：{exc}') from exc
                crect = request.get('crop_rect')
                if isinstance(crect, list) and len(crect) == 4:
                    cx1, cy1, cx2, cy2 = [int(round(float(v))) for v in crect]
                else:
                    cx1, cy1, cx2, cy2 = int(round(px1)), int(round(py1)), int(round(px2)), int(round(py2))
                if (cx2 - cx1) < 16 or (cy2 - cy1) < 14:
                    crop_im.close()
                    raise ValueError('选中的父框区域过小，无法调用 API 标框')
            else:
                with Image.open(img_path) as im_raw:
                    rgb_im = im_raw.convert('RGB')
                    pw, ph = rgb_im.size
                    if target == 'm4':
                        cx1, cy1, cx2, cy2 = pad_thin_crop_bounds([px1, py1, px2, py2], pw, ph, min_h=38, pad_x=4, pad_bottom=4)
                    else:
                        cx1 = max(0, min(pw - 1, int(round(px1))))
                        cy1 = max(0, min(ph - 1, int(round(py1))))
                        cx2 = max(cx1 + 1, min(pw, int(round(px2))))
                        cy2 = max(cy1 + 1, min(ph, int(round(py2))))
                    if (cx2 - cx1) < 16 or (cy2 - cy1) < 14:
                        raise ValueError('选中的父框区域过小，无法调用 API 标框')
                    crop_im = rgb_im.crop((cx1, cy1, cx2, cy2))

        # 释放 store.lock 执行 VLM API 推理，避免阻塞其他页读写
        try:
            if target == 'm3':
                eff_grid = True if use_grid_arg is None else bool(use_grid_arg)
                infer_res = infer_m3_vlm_on_image(
                    crop_im,
                    m3_mode=m3_mode,
                    use_grid=eff_grid,
                    offset_x=float(cx1),
                    offset_y=float(cy1),
                    transport=transport,
                )
                child_cls_set = {5, 6}
                stage_name = 'm3'
            else:
                eff_grid = False if use_grid_arg is None else bool(use_grid_arg)
                infer_res = infer_m4_vlm_on_image(
                    crop_im,
                    use_grid=eff_grid,
                    offset_x=float(cx1),
                    offset_y=float(cy1),
                    transport=transport,
                )
                child_cls_set = {7, 9}
                stage_name = 'm4'
        finally:
            try:
                crop_im.close()
            except Exception:
                pass

        added = [{**b, 'stage': stage_name, 'source': 'vlm_api', 'verified': False} for b in (infer_res.get('pixel_boxes') or [])]

        with self.lock:
            results = _read_json_safe(results_path)
            pages = results.get('pages') or []
            page = next((p for p in pages if p.get('id') == page_id), None)
            if not page:
                raise ValueError('目标试卷页不存在：' + page_id)
            cur_boxes = list(page.get('boxes') or [])
            cur_items = list(page.get('items') or [])
            items_updated = False
            removed_count = 0
            if replace_existing:
                kept = []
                for b in cur_boxes:
                    cid = int(b.get('cls', -1))
                    bc = b.get('box') or []
                    if cid in child_cls_set and len(bc) == 4:
                        bcx = (float(bc[0]) + float(bc[2])) * 0.5
                        bcy = (float(bc[1]) + float(bc[3])) * 0.5
                        if cx1 <= bcx <= cx2 and cy1 <= bcy <= cy2:
                            removed_count += 1
                            continue
                    kept.append(b)
                cur_boxes = kept
                if target == 'm3':
                    kept_items = []
                    for it in cur_items:
                        ib = it.get('box') or []
                        if it.get('kind') == 'fill' and len(ib) == 4:
                            icx = (float(ib[0]) + float(ib[2])) * 0.5
                            icy = (float(ib[1]) + float(ib[3])) * 0.5
                            if cx1 <= icx <= cx2 and cy1 <= icy <= cy2:
                                items_updated = True
                                continue
                        kept_items.append(it)
                    cur_items = kept_items
            cur_boxes.extend(added)
            page['boxes'] = cur_boxes
            if items_updated:
                page['items'] = cur_items
                self._recompute_results_stats(results)
            save_json(results_path, results)
            page_file = self.folder / 'pages' / (page_id + '.json')
            if page_file.is_file():
                try:
                    pf = _read_json_safe(page_file, retries=4, delay=0.03)
                    pf['boxes'] = cur_boxes
                    if items_updated:
                        pf['items'] = cur_items
                    save_json(page_file, pf)
                except Exception:
                    pass
            mtime = results_path.stat().st_mtime if results_path.is_file() else 0.0

        return {
            'ok': True,
            'page_id': page_id,
            'target': target,
            'parent_cls': parent_cls,
            'crop_bounds': [cx1, cy1, cx2, cy2],
            'removed_count': removed_count,
            'added_boxes': added,
            'boxes': cur_boxes,
            'items': cur_items,
            'cost_cny': float(infer_res.get('cost_cny') or 0.0),
            'usage': infer_res.get('usage') or {},
            'model': infer_res.get('model') or '',
            'elapsed_seconds': round(time.monotonic() - t0, 2),
            'results_mtime': mtime,
        }
