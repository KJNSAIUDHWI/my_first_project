# -*- coding: utf-8 -*-
"""Switch 2（手写识字 API）专属转录引擎：严格以当前最新 M3 单题框 (cls=5) 作为唯一识字输入。

设计约束：
1. 无论 M3 单题框来自本地 YOLO、Switch 1 VLM API 蒸馏还是人工调框，均统一以当前 `results.json` 的
   `cls == 5` 框（以及可选 `cls == 0` 姓名/学号区）为输入执行拼图手写转录。
2. 绝不依赖、绝不使用 M4 细框 (`cls == 7` 小题号 / `cls == 9` 填空行) 作为多模态识字输入。
3. 保留每页既有的选择题 (`kind == 'choice'`) 识别结果与已审框；当 `only_missing=True` 时，
   位置未变 (IoU >= 0.85) 且已成功转录的题块直接复用，绝不重复扣费。
"""
from __future__ import annotations

import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from PIL import Image

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from engine.diagnostics import append_error_log, diagnose_exception  # noqa: E402
from engine.exam_schema import load_batch_schema, summarize_schema  # noqa: E402
from engine.recognizer_core import _emit_event, apply_responses, bounds, crop, pair_fill  # noqa: E402
from engine.recognizer_stages import run_auto_repair_pass  # noqa: E402
from engine.run_log import RunLogger, now_iso  # noqa: E402
from engine.vlm_client import SquarePacker, VlmClient, save_json  # noqa: E402


def _rect_iou(a: list[float], b: list[float]) -> float:
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    aa = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    ab = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    return inter / max(1e-9, aa + ab - inter)


def _find_reusable_item(kind: str, box: list[float], prev_items: list[dict]) -> dict | None:
    best = None
    best_iou = 0.0
    for it in prev_items:
        if it.get('kind') != kind or not isinstance(it.get('box'), list) or len(it['box']) != 4:
            continue
        iou = _rect_iou(box, [float(v) for v in it['box']])
        if iou > best_iou:
            best_iou = iou
            best = it
    return best if best_iou >= 0.85 else None


def transcribe_from_results(
    out: Path,
    *,
    schema_path: Path | None = None,
    concurrency: int = 4,
    only_missing: bool = False,
    include_identity: bool = True,
    memory_crops: bool = False,
    filter_unmatched_m3: bool = False,
    client_override=None,
    vlm_profile: str | None = None,
) -> dict:
    """读取 recognized/results.json 中最新的 M3 (cls=5) 与可选姓名区 (cls=0)，执行拼图手写识字并原地写回。"""
    out = Path(out)
    results_path = out / 'results.json'
    if not results_path.is_file():
        raise FileNotFoundError(f'缺少识别结果文件：{results_path}')

    result = json.loads(results_path.read_text(encoding='utf-8'))
    pages = result.get('pages') or []
    if not pages:
        raise ValueError('results.json 中没有任何页面')

    if schema_path and Path(schema_path).is_file():
        exam_schema = load_batch_schema(Path(schema_path).parent)
    else:
        exam_schema = load_batch_schema(out) or load_batch_schema(out.parent)
    schema_summary = summarize_schema(exam_schema)

    client = client_override or VlmClient(out, profile_id=vlm_profile)
    run_log = RunLogger(
        out,
        kind='transcribe',
        source='recognizer_transcribe',
        meta_extra={
            'pages_total': len(pages),
            'concurrency': concurrency,
            'only_missing': bool(only_missing),
            'model': getattr(client, 'model', ''),
            'provider': getattr(client, 'provider', ''),
        },
    )
    run_log.emit('run.start', f'启动按需手写识字（仅以最新 M3 框为输入，共 {len(pages)} 页）')

    (out / 'crops').mkdir(exist_ok=True)
    packers = {
        'fill': SquarePacker(out, prefix='t', in_memory=memory_crops),
        'identity': SquarePacker(out, prefix='ti', in_memory=memory_crops),
    }
    grids: list[dict] = []
    grid_buffers: dict[str, bytes | None] = {}
    queued_tiles = 0
    reused_tiles = 0
    m3_boxes_used = 0
    t_start = time.monotonic()

    def _emit_prog(stage: str, msg: str, api_done: int = 0, api_ok: int = 0, api_fail: int = 0):
        _emit_event({
            'event': 'progress',
            'stage': stage,
            'message': msg,
            'pages_done': len(pages),
            'pages_total': len(pages),
            'page_failures': sum(bool(p.get('error')) for p in pages),
            'tiles_queued': queued_tiles,
            'grids_total': len(grids),
            'api_done': api_done,
            'api_success': api_ok,
            'api_failures': api_fail,
            'api_inflight': max(0, len(grids) - api_done),
            'items_with_transcription': sum('transcription' in it for p in pages for it in (p.get('items') or [])),
            'model': getattr(client, 'model', ''),
            'provider': getattr(client, 'provider', ''),
            'provider_label': getattr(client, 'provider_label', '视觉模型'),
            'elapsed_seconds': round(time.monotonic() - t_start, 2),
        })

    _emit_prog('准备手写识字拼图', f'正在按最新 M3 单题框裁图并拼图（共 {len(pages)} 页）...')

    for page in pages:
        if page.get('error') or not page.get('image'):
            continue
        if filter_unmatched_m3:
            from engine.recognizer_core import apply_unmatched_m3_filter_page
            apply_unmatched_m3_filter_page(page, True)
        img_path = out / page['image']
        if not img_path.is_file():
            continue
        pid = str(page.get('id') or '')
        prev_items = list(page.get('items') or [])
        kept_choices = [it for it in prev_items if it.get('kind') == 'choice']
        prev_fills = [it for it in prev_items if it.get('kind') == 'fill']
        prev_ids = [it for it in prev_items if it.get('kind') == 'identity']

        boxes = [b for b in (page.get('boxes') or []) if isinstance(b, dict) and len(b.get('box') or []) == 4]
        # 严格仅取 M3 (cls=5/6) 和可选姓名区 (cls=0)；彻底忽略 M4 (cls=7/9)
        m3_boxes = [b for b in boxes if int(b.get('cls', -1)) in (5, 6)]
        id_boxes = [b for b in boxes if int(b.get('cls', -1)) == 0] if include_identity else []

        # 为最新 M3 单题框配对大题号（用于提示词上下文）
        m3_pairs = pair_fill(m3_boxes) if m3_boxes else []
        num_idx_for_blk = {bi: ni for bi, ni, _ in m3_pairs}

        new_items = list(kept_choices)
        next_seq = len(new_items)

        def _alloc_id() -> str:
            nonlocal next_seq
            used = {it.get('id') for it in new_items}
            while f'{pid}_{next_seq:03d}' in used:
                next_seq += 1
            ident = f'{pid}_{next_seq:03d}'
            next_seq += 1
            return ident

        with Image.open(img_path) as raw_im:
            im_rgb = raw_im.convert('RGB')
            iw, ih = im_rgb.size

            # 1) 可选姓名/学号区
            for ib in id_boxes:
                rect = bounds(ib['box'], iw, ih)
                prev = _find_reusable_item('identity', rect, prev_ids)
                if only_missing and prev and 'transcription' in prev and prev.get('status') not in ('调用失败', '结构异常', '等待视觉转录', '待可选识字'):
                    new_items.append(prev)
                    reused_tiles += 1
                    continue
                ident = (prev.get('id') if prev and prev.get('id') not in {x.get('id') for x in new_items} else _alloc_id())
                crop_rel = f'crops/{ident}.png'
                tile_im = crop(im_rgb, rect)
                if not memory_crops:
                    tile_im.save(out / crop_rel)
                item = {
                    'id': ident,
                    'page_id': pid,
                    'kind': 'identity',
                    'box': rect,
                    'crop': crop_rel,
                    'crop_in_memory': bool(memory_crops),
                    'number': None,
                    'issues': [],
                    'status': '等待视觉转录',
                }
                new_items.append(item)
                queued_tiles += 1
                try:
                    fin = packers['identity'].add(
                        {'id': ident, 'kind': 'identity', 'page_id': pid, 'number': None, 'crop': crop_rel},
                        tile_im,
                    )
                    if fin:
                        fin['run_id'] = run_log.run_id
                        grids.append(fin)
                        if memory_crops:
                            grid_buffers[fin['id']] = packers['identity'].pop_buffer(fin['id'])
                finally:
                    tile_im.close()

            # 2) M3 单题框（cls=5，唯一手写识字输入）
            blk_indices = [bi for bi, b in enumerate(m3_boxes) if int(b.get('cls', -1)) == 5]
            blk_indices.sort(key=lambda bi: (round(float(m3_boxes[bi]['box'][1]), 1), round(float(m3_boxes[bi]['box'][0]), 1)))
            for bi in blk_indices:
                b5 = m3_boxes[bi]
                m3_boxes_used += 1
                rect = bounds(b5['box'], iw, ih)
                prev = _find_reusable_item('fill', rect, prev_fills)
                if only_missing and prev and 'transcription' in prev and prev.get('status') not in ('调用失败', '结构异常', '等待视觉转录', '待可选识字'):
                    new_items.append(prev)
                    reused_tiles += 1
                    continue
                ident = (prev.get('id') if prev and prev.get('id') not in {x.get('id') for x in new_items} else _alloc_id())
                crop_rel = f'crops/{ident}.png'
                tile_im = crop(im_rgb, rect)
                if not memory_crops:
                    tile_im.save(out / crop_rel)
                prev_num = prev.get('number') if prev else None
                prev_nd = prev.get('number_detail') if prev else None
                issues = []
                if bi not in num_idx_for_blk and prev_num is None:
                    issues.append('大题未配到题号框')
                item = {
                    'id': ident,
                    'page_id': pid,
                    'kind': 'fill',
                    'box': rect,
                    'crop': crop_rel,
                    'crop_in_memory': bool(memory_crops),
                    'number': prev_num,
                    'number_detail': prev_nd,
                    'source_box': b5.get('source') or 'yolo',
                    'issues': issues,
                    'status': '等待视觉转录',
                }
                new_items.append(item)
                queued_tiles += 1
                try:
                    fin = packers['fill'].add(
                        {'id': ident, 'kind': 'fill', 'page_id': pid, 'number': prev_num, 'crop': crop_rel},
                        tile_im,
                    )
                    if fin:
                        fin['run_id'] = run_log.run_id
                        grids.append(fin)
                        if memory_crops:
                            grid_buffers[fin['id']] = packers['fill'].pop_buffer(fin['id'])
                finally:
                    tile_im.close()

        page['items'] = new_items

    for kind_k, pkr in packers.items():
        fin = pkr.finish()
        if fin:
            fin['run_id'] = run_log.run_id
            grids.append(fin)
            if memory_crops:
                grid_buffers[fin['id']] = pkr.pop_buffer(fin['id'])

    records: dict[str, dict] = {}
    recent_error = None
    api_ok = 0
    api_fail = 0
    _emit_prog('大模型视觉转录', f'已按最新 M3 框拼出 {len(grids)} 张图块（共 {queued_tiles} 题，复用 {reused_tiles} 题），正在并发识字...')

    workers = max(1, min(12, int(concurrency or 4)))
    if grids:
        with ThreadPoolExecutor(max_workers=workers) as api_pool:
            fut_map = {
                api_pool.submit(
                    client.call, g, False, run_log.run_id, schema=exam_schema, image_bytes=grid_buffers.pop(g['id'], None)
                ): g
                for g in grids
            }
            for fut in as_completed(fut_map):
                g = fut_map[fut]
                gid = g['id']
                try:
                    rec = fut.result()
                except Exception as exc:
                    diag = diagnose_exception(exc, default_module=f"{getattr(client, 'provider_label', '视觉模型')} 手写转录")
                    append_error_log(out, diag['module'], exc, diag, context={'grid': gid})
                    recent_error = diag
                    rec = {'grid': gid, 'ok': False, 'error': diag['title'] + '：' + diag['reason'], 'items': {}, 'errors': {}}
                records[gid] = rec
                if rec.get('ok'):
                    api_ok += 1
                else:
                    api_fail += 1
                apply_responses(pages, [g], [rec], provider_label=getattr(client, 'provider_label', '视觉模型'))
                _emit_prog('大模型视觉转录', f"手写识字进度：{api_ok + api_fail}/{len(grids)} 图（成功 {api_ok}）", api_ok + api_fail, api_ok, api_fail)

            responses = [records[g['id']] for g in grids]
            if client_override is None:
                repair_err = run_auto_repair_pass(
                    out, pages, grids, records, responses, client, run_log,
                    exam_schema, memory_crops, api_pool,
                    lambda st, m: _emit_prog(st, m, api_ok + api_fail, api_ok, api_fail),
                )
                if repair_err is not None:
                    recent_error = repair_err

    # 同步单页缓存 JSON
    pages_dir = out / 'pages'
    if pages_dir.is_dir():
        for p in pages:
            pf = pages_dir / f"{p['id']}.json"
            if pf.is_file():
                try:
                    save_json(pf, p)
                except Exception:
                    pass

    all_records = [json.loads(p.read_text(encoding='utf-8')) for p in (out / 'api').glob('*.json')] if (out / 'api').exists() else list(records.values())
    old_grids = [g for g in (result.get('grids') or []) if not g.get('superseded')]
    merged_grids = old_grids + grids if only_missing else grids
    remaining_failed = sum(
        1 for p in pages for it in (p.get('items') or [])
        if it.get('kind') in ('fill', 'identity') and it.get('status') in ('调用失败', '结构异常', '等待视觉转录', '等待豆包')
    )
    stats = dict(result.get('stats') or {})
    stats.update({
        'detect_only': False,
        'grids': len([g for g in merged_grids if not g.get('superseded')]),
        'api_done': api_ok + api_fail,
        'api_success': api_ok,
        'api_failures': api_fail,
        'prompt_tokens': sum(int((r.get('usage') or {}).get('prompt_tokens') or 0) for r in all_records),
        'completion_tokens': sum(int((r.get('usage') or {}).get('completion_tokens') or 0) for r in all_records),
        'cached_tokens': sum(int(((r.get('usage') or {}).get('prompt_tokens_details') or {}).get('cached_tokens') or 0) for r in all_records),
        'items_with_transcription': sum('transcription' in it for p in pages for it in (p.get('items') or [])),
        'fill_items': sum(1 for p in pages for it in (p.get('items') or []) if it.get('kind') == 'fill'),
        'identity_items': sum(1 for p in pages for it in (p.get('items') or []) if it.get('kind') == 'identity'),
        'tiles_queued': queued_tiles,
        'm3_boxes_transcribed': m3_boxes_used,
    })
    final_status = '有未完成调用，待补跑' if (api_fail > 0 or remaining_failed > 0) else '待人工验收'
    result.update({
        'pages': pages,
        'grids': merged_grids,
        'model': getattr(client, 'model', result.get('model') or ''),
        'provider': getattr(client, 'provider', result.get('provider') or ''),
        'provider_label': getattr(client, 'provider_label', result.get('provider_label') or ''),
        'schema_summary': schema_summary,
        'stats': stats,
        'status': final_status,
        'finished_at': now_iso(),
    })
    save_json(results_path, result)

    # 同步回写 routing_plan.json 开关状态（如存在）
    plan_path = out / 'routing_plan.json'
    if plan_path.is_file():
        try:
            plan = json.loads(plan_path.read_text(encoding='utf-8'))
            plan.setdefault('switches', {})['ocr_handwriting_enabled'] = True
            plan['updated_at'] = now_iso()
            save_json(plan_path, plan)
        except Exception:
            pass

    run_log.finish('warn' if remaining_failed > 0 else 'ok', stats=stats, message=f'手写识字完成：{final_status}')
    _emit_prog('完成', f'手写识字完成（M3 题块 {m3_boxes_used} 处，已转录 {stats["items_with_transcription"]} 处）', api_ok + api_fail, api_ok, api_fail)
    _emit_event({'event': 'summary', 'run_id': run_log.run_id, 'status': final_status, 'stats': stats, 'recent_error': recent_error})
    return result
