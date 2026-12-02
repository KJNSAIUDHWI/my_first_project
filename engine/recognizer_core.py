# -*- coding: utf-8 -*-
"""核心检测引擎：YOLO/PaddleOCR/涂卡 CNN 推理封装（Recognizer）、几何配对、VLM 响应合并与启动前体检。"""
from __future__ import annotations

from collections import Counter
import json
import math
import os
os.environ.setdefault('PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK', 'True')
from pathlib import Path
import sys
import time

import cv2
import numpy as np
from PIL import Image, ImageOps
from scipy.optimize import linear_sum_assignment

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine.paths import ROOT, DATA, MODELS
from engine.model_registry import current
from engine.vlm_client import (
    digest,
    load_vlm_config,
    DEFAULT_VLM_MODEL as MODEL,
    PROMPT,
)
from engine.diagnostics import (
    EXIT_ENV_MISSING,
    EXIT_API_CONFIG_ERROR,
    EXIT_IO_PERMISSION,
    EXIT_WEIGHTS_MISSING,
    probe_compute_hardware,
    resolve_infer_device,
    diagnose_exception,
    append_error_log,
)

DEFAULT_SELECTION = ROOT / 'models/对比/m3/20261030_物理20页全链路框回归_1811/selection.json'


SETTINGS = {
    'device': 'auto',
    'precision': 'FP32',
    'imgsz': 1024,
    'conf': {'m1': 0.2, 'm2': 0.5, 'm3': 0.3},
    'iou': 0.5,
    'm3_rect': False,
}


def pair_fill(boxes):
    big = [(i, b['box']) for i, b in enumerate(boxes) if b['cls'] == 5]
    nums = [(i, b['box']) for i, b in enumerate(boxes) if b['cls'] == 6]
    if not big or not nums:
        return []
    cost = np.full((len(big), len(nums) + len(big)), 1e6)
    cost[:, len(nums):] = 100
    for i, (_, a) in enumerate(big):
        for j, (_, b) in enumerate(nums):
            nw, nh = b[2] - b[0], b[3] - b[1]
            cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
            intersection = max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))
            if nw * nh <= 0 or intersection / (nw * nh) < 0.5:
                continue
            if a[0] - nw / 2 <= cx <= a[2] + nw / 2 and a[1] - nh / 2 <= cy <= a[3] + nh / 2:
                cost[i, j] = abs(cx - a[0]) / nw + abs(cy - a[1]) / nh
    rows, cols = linear_sum_assignment(cost)
    return [(big[i][0], nums[j][0], float(cost[i, j])) for i, j in zip(rows, cols) if j < len(nums) and cost[i, j] < 100]


def _box_iou_xyxy(a, b) -> float:
    ax1, ay1, ax2, ay2 = [float(v) for v in a]
    bx1, by1, bx2, by2 = [float(v) for v in b]
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter <= 0.0:
        return 0.0
    ua = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    ub = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    return inter / max(1e-9, ua + ub - inter)


def _center_in_rect(box, rect) -> bool:
    cx = (float(box[0]) + float(box[2])) * 0.5
    cy = (float(box[1]) + float(box[3])) * 0.5
    return float(rect[0]) <= cx <= float(rect[2]) and float(rect[1]) <= cy <= float(rect[3])


def _item_has_valid_qno(it: dict | None) -> bool:
    if not isinstance(it, dict):
        return False
    num = it.get('number')
    if num is not None and str(num).strip().isdigit():
        return True
    tr = it.get('transcription')
    if isinstance(tr, dict):
        qn = str(tr.get('question_number') or '').strip()
        if qn.isdigit():
            return True
    return False


def apply_unmatched_m3_filter_page(page: dict, enabled: bool) -> dict:
    """可逆地过滤/恢复单页中未匹配到大题题号（cls=6）的 M3 单题框（cls=5）及对应 fill 条目。

    安全守卫：绝不过滤人工框（manual）、已确认框（verified）、已配有效数字题号的框，
    以及所在区没有任何 cls=6 的 vlm_api 框（如 block_only 模式）。
    """
    boxes = list(page.get('boxes') or [])
    items = list(page.get('items') or [])
    stashed_boxes = list(page.get('_filtered_unmatched_boxes') or [])
    stashed_items = list(page.get('_filtered_unmatched_items') or [])

    if not enabled:
        if not stashed_boxes and not stashed_items:
            return {'changed': False, 'filtered_boxes': 0, 'filtered_items': 0, 'restored_boxes': 0}
        # 防止把旧 YOLO 杂框还原到已被 API 替换的新区里
        zones = [b['box'] for b in boxes if int(b.get('cls', -1)) == 4 and len(b.get('box') or []) == 4]
        api_zones = [
            z for z in zones
            if any(
                int(b.get('cls', -1)) == 5 and b.get('source') == 'vlm_api'
                and len(b.get('box') or []) == 4 and _center_in_rect(b['box'], z)
                for b in boxes
            )
        ]
        existing_5 = [b['box'] for b in boxes if int(b.get('cls', -1)) == 5 and len(b.get('box') or []) == 4]
        restored_b = 0
        for sb in stashed_boxes:
            sbox = sb.get('box')
            if not isinstance(sbox, list) or len(sbox) != 4:
                continue
            if sb.get('source', 'yolo') != 'vlm_api' and any(_center_in_rect(sbox, az) for az in api_zones):
                continue
            if any(_box_iou_xyxy(sbox, eb) >= 0.85 for eb in existing_5):
                continue
            boxes.append(sb)
            existing_5.append(sbox)
            restored_b += 1

        existing_ids = {str(it.get('id') or '') for it in items if isinstance(it, dict)}
        existing_fill_boxes = [it['box'] for it in items if it.get('kind') == 'fill' and len(it.get('box') or []) == 4]
        restored_i = 0
        for si in stashed_items:
            sbox = si.get('box')
            sid = str(si.get('id') or '')
            if not isinstance(sbox, list) or len(sbox) != 4:
                continue
            if si.get('source_box', 'yolo') != 'vlm_api' and any(_center_in_rect(sbox, az) for az in api_zones):
                continue
            if sid and sid in existing_ids:
                continue
            if any(_box_iou_xyxy(sbox, fb) >= 0.85 for fb in existing_fill_boxes):
                continue
            items.append(si)
            if sid:
                existing_ids.add(sid)
            existing_fill_boxes.append(sbox)
            restored_i += 1

        page['boxes'] = boxes
        page['items'] = items
        page['_filtered_unmatched_boxes'] = []
        page['_filtered_unmatched_items'] = []
        if isinstance(page.get('stage_counts'), dict):
            page['stage_counts']['m3_unmatched_filtered'] = 0
        return {
            'changed': bool(restored_b or restored_i or stashed_boxes or stashed_items),
            'filtered_boxes': 0,
            'filtered_items': 0,
            'restored_boxes': restored_b,
        }

    # enabled=True：按 cls=4 答题区分组运行 pair_fill（无 cls=4 则整页分组）
    zones = [b['box'] for b in boxes if int(b.get('cls', -1)) == 4 and len(b.get('box') or []) == 4]
    group_map: dict[int, list[int]] = {}
    for bi, b in enumerate(boxes):
        cid = int(b.get('cls', -1))
        if cid not in (5, 6) or len(b.get('box') or []) != 4:
            continue
        gid = -1
        for zi, zr in enumerate(zones):
            if _center_in_rect(b['box'], zr):
                gid = zi
                break
        group_map.setdefault(gid, []).append(bi)

    matched_box_indices: set[int] = set()
    zone_has_cls6: dict[int, bool] = {}
    for gid, idxs in group_map.items():
        sub = [boxes[i] for i in idxs]
        zone_has_cls6[gid] = any(int(b.get('cls', -1)) == 6 for b in sub)
        for loc_bi, _loc_ni, _cost in pair_fill(sub):
            matched_box_indices.add(idxs[loc_bi])

    fill_by_id = {str(it.get('id') or ''): it for it in items if it.get('kind') == 'fill' and it.get('id')}
    fill_items = [it for it in items if it.get('kind') == 'fill' and len(it.get('box') or []) == 4]

    def _find_bound_fill(b: dict) -> dict | None:
        iid = str(b.get('item_id') or '')
        if iid and iid in fill_by_id:
            return fill_by_id[iid]
        best, best_iou = None, 0.0
        for it in fill_items:
            ov = _box_iou_xyxy(b['box'], it['box'])
            if ov > best_iou:
                best_iou, best = ov, it
        return best if best_iou >= 0.80 else None

    drop_box_indices: set[int] = set()
    drop_item_ids: set[str] = set()
    drop_boxes_coords: list[list[float]] = []

    for gid, idxs in group_map.items():
        has6 = zone_has_cls6.get(gid, False)
        for bi in idxs:
            b = boxes[bi]
            if int(b.get('cls', -1)) != 5:
                continue
            if bi in matched_box_indices:
                continue
            if b.get('manual') or b.get('verified'):
                continue
            if b.get('source') == 'vlm_api' and not has6:
                continue
            bound_it = _find_bound_fill(b)
            if _item_has_valid_qno(bound_it):
                continue
            drop_box_indices.add(bi)
            drop_boxes_coords.append(b['box'])
            if bound_it and bound_it.get('id'):
                drop_item_ids.add(str(bound_it['id']))

    # 同步过滤与被删 cls=5 对应的无题号 fill 条目
    kept_boxes: list[dict] = []
    newly_stashed_boxes: list[dict] = []
    for bi, b in enumerate(boxes):
        if bi in drop_box_indices:
            newly_stashed_boxes.append(b)
        else:
            kept_boxes.append(b)

    kept_items: list[dict] = []
    newly_stashed_items: list[dict] = []
    for it in items:
        is_drop = False
        if it.get('kind') == 'fill' and not _item_has_valid_qno(it):
            if str(it.get('id') or '') in drop_item_ids:
                is_drop = True
            elif len(it.get('box') or []) == 4 and any(_box_iou_xyxy(it['box'], db) >= 0.85 for db in drop_boxes_coords):
                is_drop = True
        if is_drop:
            newly_stashed_items.append(it)
        else:
            kept_items.append(it)

    all_stashed_boxes = stashed_boxes + newly_stashed_boxes
    all_stashed_items = stashed_items + newly_stashed_items
    changed = bool(newly_stashed_boxes or newly_stashed_items)
    if changed:
        page['boxes'] = kept_boxes
        page['items'] = kept_items
    page['_filtered_unmatched_boxes'] = all_stashed_boxes
    page['_filtered_unmatched_items'] = all_stashed_items
    if isinstance(page.get('stage_counts'), dict):
        page['stage_counts']['m3_unmatched_filtered'] = len(all_stashed_boxes)
    return {
        'changed': changed,
        'filtered_boxes': len(all_stashed_boxes),
        'filtered_items': len(all_stashed_items),
        'restored_boxes': 0,
    }


def bounds(box, width, height):
    return [
        max(0, math.floor(box[0])),
        max(0, math.floor(box[1])),
        min(width, math.ceil(box[2])),
        min(height, math.ceil(box[3])),
    ]


def crop(image, box):
    b = bounds(box, *image.size)
    if b[2] <= b[0] or b[3] <= b[1]:
        raise ValueError('无面积裁区')
    return image.crop(b)


def translated(box, x, y):
    return [box[0] + x, box[1] + y, box[2] + x, box[3] + y]


def _emit_event(payload: dict) -> None:
    """以单行 UTF-8 JSON 输出结构化中文进度或诊断事件（工作台直接解析渲染）。"""
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def _auto_tuning(device: str, requested_batch: int = 0, requested_workers: int = 0) -> tuple[int, int]:
    """根据硬件自动推荐 YOLO 批大小与 CPU 工作线程数。"""
    hw = probe_compute_hardware()
    is_gpu = device.startswith('cuda')
    if requested_batch and requested_batch > 0:
        yolo_batch = max(1, min(16, int(requested_batch)))
    else:
        if is_gpu:
            vram = float(hw.get('vram_gb') or 0.0)
            yolo_batch = 4 if vram >= 6.0 else 2
        else:
            yolo_batch = 1
    if requested_workers and requested_workers > 0:
        workers = max(1, min(12, int(requested_workers)))
    else:
        cpu_n = int(hw.get('cpu_count') or 4)
        workers = max(2, min(4, cpu_n // 2))
    return yolo_batch, workers


class Recognizer:
    """本地四阶段模型封装：方向分类 + M1/M2/M3 YOLO（支持 GPU 批推理）+ 批量 PaddleOCR + 批量涂卡 CNN。"""

    def __init__(self, device: str = 'auto'):
        import torch
        from ultralytics import YOLO
        from engine.choice_mark_cnn import ChoiceReader
        from engine.printed_number_ocr import PaddleNumberReader

        eff_device, eff_label = resolve_infer_device(device)
        self.device = eff_device
        self.device_label = eff_label
        cv2.setNumThreads(1)
        torch.set_num_threads(max(2, min(4, (os.cpu_count() or 4) // 2)))
        self.models = {task: YOLO(str(current(task))) for task in ('orient', 'm1', 'm2', 'm3')}
        self.numbers = PaddleNumberReader(MODELS / 'pretrained/PP-OCRv6_medium_rec_onnx')
        # 小图涂卡 CNN 保留 CPU 批量推理，避免频繁 PCIe 拷贝
        self.choices = ChoiceReader(current('choice'), device='cpu')

    def _parse_yolo_result(self, task: str, yolo_res) -> list[dict]:
        raw = yolo_res.boxes.data.cpu().numpy()
        if not np.isfinite(raw).all():
            raise ValueError(task + '检测存在非有限值')
        mapping = {'m1': {0: 0, 1: 1, 2: 4}, 'm2': {0: 2, 1: 3}, 'm3': {0: 5, 1: 6}}[task]
        min_side = 16 if task == 'm1' else 6
        result = []
        for row in raw:
            cls_id = int(row[5])
            if cls_id not in mapping:
                raise ValueError(f'{task}类别异常（cls={cls_id}）')
            w = float(row[2] - row[0])
            h = float(row[3] - row[1])
            # 边缘裁切偶发零宽/退化噪声框直接过滤，不拖垮整批页面
            if w <= 0 or h <= 0 or min(w, h) < min_side:
                continue
            result.append({
                'cls': mapping[cls_id],
                'box': row[:4].tolist(),
                'confidence': float(row[4]),
                'stage': task,
            })
        return result

    def infer(self, task: str, image) -> list[dict]:
        kwargs = dict(imgsz=1024, device=self.device, conf=SETTINGS['conf'][task], iou=0.5, verbose=False)
        if task == 'm3':
            kwargs['rect'] = False
        res = self.models[task](image, **kwargs)[0]
        return self._parse_yolo_result(task, res)

    def infer_batch(self, task: str, images: list) -> list[list[dict]]:
        """批量 YOLO 推理（GPU 模式下自动吃满批并行；若出现显存不足自动无缝降级逐张推理）。"""
        if not images:
            return []
        if len(images) == 1:
            return [self.infer(task, images[0])]
        kwargs = dict(imgsz=1024, device=self.device, conf=SETTINGS['conf'][task], iou=0.5, verbose=False)
        if task == 'm3':
            kwargs['rect'] = False
        try:
            results = self.models[task](images, **kwargs)
            return [self._parse_yolo_result(task, r) for r in results]
        except RuntimeError as exc:
            if 'out of memory' in str(exc).lower():
                try:
                    import torch
                    if torch.cuda.is_available():
                        torch.cuda.empty_cache()
                except Exception:
                    pass
                return [self.infer(task, im) for im in images]
            raise

    def orient_batch(self, images: list) -> list[tuple[int, float]]:
        """批量方向分类（返回每页 (angle, confidence)）。"""
        if not images:
            return []
        try:
            preds = self.models['orient'](images, imgsz=1024, device=self.device, verbose=False)
            return [(int(r.names[int(r.probs.top1)]), float(r.probs.top1conf)) for r in preds]
        except RuntimeError as exc:
            if 'out of memory' in str(exc).lower():
                try:
                    import torch
                    if torch.cuda.is_available():
                        torch.cuda.empty_cache()
                except Exception:
                    pass
                out = []
                for im in images:
                    r = self.models['orient'](im, imgsz=1024, device=self.device, verbose=False)[0]
                    out.append((int(r.names[int(r.probs.top1)]), float(r.probs.top1conf)))
                return out
            raise

    def finalize_page_from_detections(
        self,
        source: Path,
        index: int,
        out: Path,
        image: Image.Image,
        orientation: dict,
        m1_boxes: list[dict],
        zone_local_boxes: dict[int, tuple[str, list[int], Image.Image, list[dict]]],
        zone_errors: dict[int, str],
        started_mono: float,
        save_crops: bool = True,
        filter_unmatched_m3: bool = False,
    ) -> tuple[dict, list]:
        """在已知 M1/M2/M3 检测框后执行 CPU 后处理（批量 OCR + 涂卡 CNN + 可选内存暂存裁图）。"""
        from engine.choice_reader import read_choice_zone, _crop, crop_option_row, _box_px

        pid = f'p{index:03d}'
        (out / 'images').mkdir(exist_ok=True)
        if save_crops:
            (out / 'crops').mkdir(exist_ok=True)
        image.save(out / 'images' / (pid + '.jpg'), quality=95)
        thumbnail = image.copy()
        thumbnail.thumbnail((280, 400))
        thumbnail.save(out / 'images' / (pid + '_thumb.jpg'))
        thumbnail.close()

        page = {
            'id': pid,
            'name': source.stem,
            'source': str(source),
            'source_sha256': digest(source.read_bytes()),
            'image': 'images/' + pid + '.jpg',
            'thumbnail': 'images/' + pid + '_thumb.jpg',
            'width': image.width,
            'height': image.height,
            'orientation': orientation,
            'boxes': [{**b, 'source': b.get('source') or 'yolo', 'verified': bool(b.get('verified', False))} for b in m1_boxes],
            'items': [],
            'issues': [],
            'timings': {},
            'stage_counts': {
                'm1': len(m1_boxes),
                'm1_choice': sum(1 for z in m1_boxes if z.get('cls') == 1),
                'm1_fill': sum(1 for z in m1_boxes if z.get('cls') == 4),
                'm1_identity': sum(1 for z in m1_boxes if z.get('cls') == 0),
                'm2_zones': 0,
                'm2': 0,
                'm2_ocr': 0,
                'm2_cnn': 0,
                'm3_zones': 0,
                'm3': 0,
                'm3_ocr': 0,
                'm3_fills': 0,
                'ocr': 0,
            },
        }
        tiles = []

        def add(kind, box, number=None, issues=None, extra=None):
            ident = pid + '_' + str(len(page['items'])).zfill(3)
            path = 'crops/' + ident + '.png'
            need_crop_im = save_crops or kind in ('fill', 'identity')
            im = crop(image, box) if need_crop_im else None
            if save_crops and im is not None:
                im.save(out / path)
            item = {
                'id': ident,
                'page_id': pid,
                'kind': kind,
                'box': bounds(box, *image.size),
                'crop': path,
                'crop_in_memory': not save_crops,
                'number': number,
                'issues': list(issues or []),
                'status': '等待视觉转录' if kind != 'choice' else '已识别',
                **(extra or {}),
            }
            page['items'].append(item)
            if kind in ('fill', 'identity') and im is not None:
                tiles.append(({'id': ident, 'kind': kind, 'page_id': pid, 'number': number, 'crop': path}, im))
            elif im is not None:
                try:
                    im.close()
                except Exception:
                    pass
            return item

        for zi, zone in enumerate(list(m1_boxes)):
            area = bounds(zone['box'], *image.size)
            x, y, right, bottom = area
            if zone['cls'] == 0:
                add('identity', area)
                continue
            if zi in zone_errors:
                page['issues'].append(zone_errors[zi])
                continue
            info = zone_local_boxes.get(zi)
            if info is None:
                continue
            task, area, local_image, local = info
            page['stage_counts'][task] += len(local)
            try:
                bgr = cv2.cvtColor(np.array(local_image), cv2.COLOR_RGB2BGR)
                norm = [
                    [
                        b['cls'],
                        (b['box'][0] + b['box'][2]) / 2 / local_image.width,
                        (b['box'][1] + b['box'][3]) / 2 / local_image.height,
                        (b['box'][2] - b['box'][0]) / local_image.width,
                        (b['box'][3] - b['box'][1]) / local_image.height,
                    ]
                    for b in local
                ]
                if task == 'm2':
                    page['boxes'].extend(
                        {
                            **b,
                            'box': translated(b['box'], x, y),
                            'zone': zi,
                            'source': b.get('source') or 'yolo',
                            'verified': bool(b.get('verified', False)),
                        }
                        for b in local
                    )
                    page['stage_counts']['m2_zones'] += 1
                    rows = read_choice_zone(bgr, norm, self.numbers, self.choices, fix_no=True)
                    page['stage_counts']['m2_ocr'] += len(rows)
                    page['stage_counts']['m2_cnn'] += len(rows)
                    page['stage_counts']['ocr'] += len(rows)
                    paired_num, paired_opt = set(), set()
                    for row in rows:
                        ob, nb = row['opt_box'], row['num_box']
                        paired_num.add(tuple(nb))
                        paired_opt.add(tuple(ob))
                        rect = [
                            (ob[0] - ob[2] / 2) * local_image.width,
                            (ob[1] - ob[3] / 2) * local_image.height,
                            (ob[0] + ob[2] / 2) * local_image.width,
                            (ob[1] + ob[3] / 2) * local_image.height,
                        ]
                        issues = [] if row['valid'] else ['题号或涂黑结果待核对']
                        union = [
                            min(rect[0], (nb[0] - nb[2] / 2) * local_image.width),
                            min(rect[1], (nb[1] - nb[3] / 2) * local_image.height),
                            max(rect[2], (nb[0] + nb[2] / 2) * local_image.width),
                            max(rect[3], (nb[1] + nb[3] / 2) * local_image.height),
                        ]
                        item = add('choice', translated(union, x, y), row['no'], issues, {'answer': row['answer'], 'recognition': row})
                        if save_crops:
                            nc = (nb[0] * local_image.width, nb[1] * local_image.height, nb[2] * local_image.width, nb[3] * local_image.height)
                            cin = crop_option_row(bgr, [], *_box_px(*ob, local_image.width, local_image.height), paired=nc)
                            cp = 'crops/' + item['id'] + '_cnn.png'
                            Image.fromarray(cv2.cvtColor(cin, cv2.COLOR_BGR2RGB)).save(out / cp)
                            item['model_input'] = cp
                    for b in norm:
                        paired = paired_num if b[0] == 2 else paired_opt
                        if tuple(b[1:]) not in paired:
                            rect = [
                                (b[1] - b[3] / 2) * local_image.width,
                                (b[2] - b[4] / 2) * local_image.height,
                                (b[1] + b[3] / 2) * local_image.width,
                                (b[2] + b[4] / 2) * local_image.height,
                            ]
                            orphan = add('unmatched', translated(rect, x, y), issues=['未配对题号框' if b[0] == 2 else '未配对选项框'])
                            orphan['status'] = '待复核'
                    if not rows:
                        page['issues'].append('选择题区未配出答案行')
                else:
                    page['stage_counts']['m3_zones'] += 1
                    pairs = pair_fill(local)
                    number_for_big = {bi: ni for bi, ni, _ in pairs}
                    used_numbers = {ni for _, ni, _ in pairs}
                    # 可选过滤无题号 M3 框：未配到 cls=6 的 cls=5 可逆暂存，不进入 page['boxes'] 与下游 VLM 拼图
                    skipped_bi: set[int] = set()
                    for bi, b in enumerate(local):
                        full_b = {
                            **b,
                            'box': translated(b['box'], x, y),
                            'zone': zi,
                            'source': b.get('source') or 'yolo',
                            'verified': bool(b.get('verified', False)),
                        }
                        if filter_unmatched_m3 and b['cls'] == 5 and bi not in number_for_big:
                            skipped_bi.add(bi)
                            page.setdefault('_filtered_unmatched_boxes', []).append(full_b)
                        else:
                            page['boxes'].append(full_b)
                    if skipped_bi:
                        page['stage_counts']['m3_unmatched_filtered'] = int(page['stage_counts'].get('m3_unmatched_filtered', 0)) + len(skipped_bi)

                    # 批量读取本填空区内所有配对题号，避免逐题号多次调 PaddleOCR
                    paired_bis = [bi for bi, b in enumerate(local) if b['cls'] == 5 and bi in number_for_big]
                    num_crops = []
                    for bi in paired_bis:
                        nb = local[number_for_big[bi]]['box']
                        cx, cy = (nb[0] + nb[2]) / 2 / local_image.width, (nb[1] + nb[3]) / 2 / local_image.height
                        num_crops.append(_crop(bgr, cx, cy, (nb[2] - nb[0]) / local_image.width, (nb[3] - nb[1]) / local_image.height))
                    details_by_bi = {}
                    if num_crops:
                        batch_details = self.numbers.read_details(num_crops)
                        page['stage_counts']['m3_ocr'] += len(batch_details)
                        page['stage_counts']['ocr'] += len(batch_details)
                        for bi, det in zip(paired_bis, batch_details):
                            details_by_bi[bi] = det

                    for bi, b in enumerate(local):
                        if b['cls'] != 5 or bi in skipped_bi:
                            continue
                        page['stage_counts']['m3_fills'] += 1
                        issues, number, number_detail = [], None, None
                        if bi in details_by_bi:
                            number_detail = details_by_bi[bi]
                            number = number_detail['number']
                            if not number or number_detail['confidence'] < 0.3:
                                issues.append('Paddle大题号未可靠识别')
                        else:
                            issues.append('大题未配到题号框')
                        add('fill', translated(b['box'], x, y), number, issues, {'number_detail': number_detail})
                    for ni, b in enumerate(local):
                        if b['cls'] == 6 and ni not in used_numbers:
                            item = add('unmatched', translated(b['box'], x, y), issues=['未配对大题号框'])
                            item['status'] = '待复核'
                    if not any(b['cls'] == 5 for b in local):
                        page['issues'].append('填空区未检测出大题')
            except Exception as exc:
                diag = diagnose_exception(exc, default_module=f'{task.upper()} 区域后处理')
                page['issues'].append(f"{diag['module']}失败：{diag['title']}（{diag['reason'][:120]}）")
                append_error_log(out, diag['module'], exc, diag, context={'page': pid, 'zone': zi, 'task': task})

        if not page['boxes']:
            page['issues'].append('未找到可识别的答题区')
        for kind in ('fill', 'choice'):
            counts = Counter(i['number'] for i in page['items'] if i['kind'] == kind and i['number'])
            for item in page['items']:
                if item['kind'] == kind and item['number'] and counts[item['number']] > 1:
                    item['issues'].append('本页重复题号，结果分别保留')
        page['status'] = '本地识别完成，等待视觉转录'
        page['timings']['detection_seconds'] = round(time.monotonic() - started_mono, 3)
        return page, tiles

    def page(self, source: Path, index: int, out: Path, working: bool = False):
        """单页完整本地检测入口（兼容旧脚本直接调用）。"""
        from engine.deskew import detect

        start = time.monotonic()
        image = ImageOps.exif_transpose(Image.open(source)).convert('RGB')
        angle, conf = self.orient_batch([image])[0]
        orientation = {'prediction': angle, 'confidence': conf, 'working_pixels_preserved': working}
        if not working:
            image = image.rotate(-angle, expand=True, fillcolor='white')
            correction, method = detect(np.array(image.convert('L')))
            orientation.update(deskew=correction, deskew_method=method)
            if abs(correction) >= 0.1:
                image = image.rotate(correction, expand=True, resample=Image.Resampling.BICUBIC, fillcolor='white')

        m1_boxes = self.infer('m1', image)
        zone_local_boxes = {}
        zone_errors = {}
        for zi, zone in enumerate(m1_boxes):
            if zone['cls'] == 0:
                continue
            area = bounds(zone['box'], *image.size)
            task = 'm2' if zone['cls'] == 1 else 'm3'
            try:
                local_image = crop(image, area)
                local = self.infer(task, local_image)
                zone_local_boxes[zi] = (task, area, local_image, local)
            except Exception as exc:
                zone_errors[zi] = task + '区域失败：' + type(exc).__name__ + ' ' + str(exc)[:200]
        return self.finalize_page_from_detections(
            source, index, out, image, orientation, m1_boxes, zone_local_boxes, zone_errors, start
        )


def apply_responses(pages, grids, responses, provider_label: str | None = None):
    """将拼图响应增量/全量合并到对应页面条目（兼容单测旧签名与任意视觉模型提供商文案）。"""
    prefix = (provider_label or '视觉模型').strip() + '：'
    lookup = {i['id']: i for p in pages for i in p['items']}
    touched_pages = set()
    for grid, response in zip(grids, responses):
        for tile in grid['items']:
            item = lookup.get(tile['id'])
            if item is None:
                continue
            touched_pages.add(item.get('page_id'))
            item.update(grid=grid['image'], grid_id=grid['id'], grid_box=tile['grid_box'], scale=tile['scale'])
            # 清理同一来源旧 issue，兼容历史「豆包：」前缀
            item['issues'] = [
                x for x in item['issues']
                if not (x.startswith('豆包：') or x.startswith('视觉模型：') or x.startswith(prefix))
            ]
            item.pop('transcription', None)
            parsed = response.get('items', {}).get(item['id'])
            if not parsed:
                item['status'] = '调用失败' if not response.get('ok') else '结构异常'
                err_txt = response.get('errors', {}).get(item['id'], response.get('error', '缺图块输出'))
                item['issues'].append(prefix + str(err_txt))
                continue
            item['transcription'] = parsed
            dup_warnings = (response.get('dup_warnings') or {}).get(item['id']) or []
            item['status'] = '待复核' if dup_warnings else '已识别'
            for dw in dup_warnings:
                item['issues'].append(prefix + str(dw))
            if item['kind'] == 'identity':
                if any(parsed[k] == '看不清' for k in ('name', 'sid')):
                    item['issues'].append(prefix + '身份有看不清字段')
            else:
                number = parsed['question_number']
                if not number.isdecimal() or not item['number'] or int(number) != item['number']:
                    item['issues'].append(prefix + '大题号与Paddle结果不一致或未确定')
                answers = parsed['answers']
                if any('.' in key for blanks in answers.values() for key in blanks):
                    item['issues'].append(prefix + '多级空位按原编号展示，请核对小题对应')
                if '小题号看不清' in answers:
                    item['issues'].append(prefix + '小题号看不清')
                if '无小题号' in answers and len(answers) > 1:
                    item['issues'].append(prefix + '同题同时有编号与无编号空位，请核对归属')
                if any(v == '看不清' for blanks in answers.values() for v in blanks.values()):
                    item['issues'].append(prefix + '手写有看不清空位')
            if response.get('extra_ids'):
                item['issues'].append(prefix + '本拼图含额外输出ID，已隔离未绑定')

    for page in pages:
        if touched_pages and page['id'] not in touched_pages and page.get('status') not in ('识别完成，待人工验收', '部分识别失败'):
            continue
        if page.get('error'):
            page['status'] = '本地识别失败'
        elif any(i['status'] in ('等待视觉转录', '等待豆包') for i in page['items']):
            page['status'] = '本地识别完成，等待视觉转录'
        elif any(i['status'] in ('调用失败', '结构异常') for i in page['items']):
            page['status'] = '部分识别失败'
        else:
            page['status'] = '识别完成，待人工验收'


def _preflight_check(args, out: Path) -> None:
    """启动前校验核心依赖、模型权重与 API Key，避免空跑几百页才发现配置缺失。"""
    # 1. 核心权重存在性检查
    missing_w = []
    for task in ('orient', 'm1', 'm2', 'm3', 'choice'):
        try:
            wp = current(task)
            if not wp.is_file():
                missing_w.append(f'{task} ({wp.name})')
        except Exception as exc:
            missing_w.append(f'{task} ({exc})')
    paddle_dir = MODELS / 'pretrained/PP-OCRv6_medium_rec_onnx'
    for fname in ('inference.onnx', 'inference.yml'):
        if not (paddle_dir / fname).is_file():
            missing_w.append(f'PP-OCRv6/{fname}')
    if missing_w:
        diag = {
            'module': '模型权重加载',
            'title': '缺少必要的推理模型权重文件',
            'reason': '以下权重文件不存在：' + '、'.join(missing_w),
            'fix': '请将权重压缩包（.7z / .zip）放到项目根目录后，回到工作台「第 1 步：运行环境」点击解压模型权重，或在终端运行 python scripts/download_weights.py 补齐官方与自训权重。',
            'exit_code': EXIT_WEIGHTS_MISSING,
            'raw': ', '.join(missing_w),
        }
        append_error_log(out, diag['module'], diag['reason'], diag)
        _emit_event({'event': 'error', 'diagnostic': diag})
        raise SystemExit(EXIT_WEIGHTS_MISSING)

    # 2. 核心 Python 依赖快速导入检查（特别是 paddleocr）
    for mod_name in ('torch', 'ultralytics', 'cv2', 'onnxruntime', 'paddleocr'):
        try:
            __import__(mod_name)
        except Exception as exc:
            diag = diagnose_exception(exc, default_module=f'核心依赖 ({mod_name})')
            append_error_log(out, diag['module'], exc, diag)
            _emit_event({'event': 'error', 'diagnostic': diag})
            raise SystemExit(diag.get('exit_code') or EXIT_ENV_MISSING)

    # 3. 视觉大模型 API Key 校验（非 --detect-only 时强校验）
    if not args.detect_only:
        cfg = load_vlm_config(profile_id=getattr(args, 'vlm_profile', None))
        if not cfg.get('api_key'):
            reason = (
                'config.json 中的 API Key 仍是模板占位文字（your_...），未填入真实密钥。'
                if cfg.get('placeholder_detected')
                else f"未检测到 {cfg.get('profile_label') or cfg.get('provider_label') or '视觉大模型'} 的有效 API Key。"
            )
            diag = {
                'module': '视觉大模型 API 配置',
                'title': '未配置有效的 API Key',
                'reason': reason,
                'fix': '请点击工作台右上角「API」选择服务商档案、填入真实密钥并点击「测试连通性」通过后再启动识别。',
                'exit_code': EXIT_API_CONFIG_ERROR,
                'raw': reason,
            }
            append_error_log(out, diag['module'], reason, diag)
            _emit_event({'event': 'error', 'diagnostic': diag})
            raise SystemExit(EXIT_API_CONFIG_ERROR)
