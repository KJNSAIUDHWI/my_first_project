# -*- coding: utf-8 -*-
"""识别流水线各独立阶段：Manifest 校验、阶段计数汇总、缓存页加载、结构异常单题补修与结果终审落盘。"""
from __future__ import annotations

from concurrent.futures import as_completed
import inspect
import json
from pathlib import Path
import time

from PIL import Image

from engine.diagnostics import (
    EXIT_ALL_PAGES_FAILED,
    EXIT_MANIFEST_CONFLICT,
    EXIT_OK,
    append_error_log,
    diagnose_exception,
    is_json_or_struct_error,
)
from engine.model_registry import current
from engine.paths import MODELS
from engine.recognizer_core import Recognizer, _emit_event, apply_responses, crop
from engine.run_log import collect_runtime_versions, now_iso
from engine.vlm_client import PROMPT, SquarePacker, digest, save_json


def prepare_run_manifest(args, out: Path, sources: list[Path], run_settings: dict) -> tuple[bool, dict]:
    """构建并校验 manifest.json；同批试卷下若模型/代码/参数变动则自动清理过期 pages/ 缓存。"""
    working = args.working_images or not args.input
    model_info = {t: {'path': str(current(t)), 'sha256': digest(current(t).read_bytes())} for t in ('orient', 'm1', 'm2', 'm3', 'choice')}
    paddle_dir = MODELS / 'pretrained/PP-OCRv6_medium_rec_onnx'
    paddle_info = {p.name: digest(p.read_bytes()) for p in sorted(paddle_dir.iterdir()) if p.is_file()}
    manifest = {
        'schema': 2,
        'sources': [{'path': str(p), 'sha256': digest(p.read_bytes()) if p.exists() else None} for p in sources],
        'models': model_info,
        'paddle': paddle_info,
        'settings': {k: run_settings.get(k) for k in ('precision', 'imgsz', 'conf', 'iou', 'm3_rect', 'filter_unmatched_m3')},
        'working_images': working,
        'detection_code_sha256': digest(inspect.getsource(Recognizer).encode()),
        'choice_matching_sha256': digest((Path(__file__).parent / 'choice_matcher.py').read_bytes()),
        'grid_size': 1500,
    }
    frozen = out / 'manifest.json'
    if frozen.exists():
        try:
            old_manifest = json.loads(frozen.read_text(encoding='utf-8'))
        except Exception:
            old_manifest = {}
        if old_manifest != manifest:
            if old_manifest.get('sources') != manifest.get('sources'):
                diag = diagnose_exception('当前输入试卷与历史输出目录不一致；请新建批次或指定新的输出目录', default_module='断点续跑校验')
                append_error_log(out, diag['module'], diag['reason'], diag)
                _emit_event({'event': 'error', 'diagnostic': diag})
                raise SystemExit(EXIT_MANIFEST_CONFLICT)
            # 同一批试卷下：若更换了模型权重、检测参数或核心检测/配对代码，清理旧 pages/ 缓存以使新逻辑生效
            models_changed = (
                old_manifest.get('models') != manifest.get('models')
                or old_manifest.get('paddle') != manifest.get('paddle')
                or old_manifest.get('settings') != manifest.get('settings')
                or old_manifest.get('working_images') != manifest.get('working_images')
                or old_manifest.get('detection_code_sha256') != manifest.get('detection_code_sha256')
                or old_manifest.get('choice_matching_sha256') != manifest.get('choice_matching_sha256')
                or old_manifest.get('grid_size') != manifest.get('grid_size')
            )
            if models_changed and (out / 'pages').is_dir():
                for stale in (out / 'pages').glob('p*.json'):
                    try:
                        stale.unlink()
                    except OSError:
                        pass
    save_json(frozen, manifest)
    (out / 'prompt.txt').write_text(PROMPT, encoding='utf-8')
    return working, manifest


def accumulate_page_counts(page: dict, counters: dict, live_yolo_counted_pages: set[str]) -> None:
    """累加单页（实跑页或缓存页）各阶段 YOLO / OCR / CNN 与题块计数。"""
    if page.get('error'):
        return
    pid = str(page.get('id') or '')
    sc = page.get('stage_counts') if isinstance(page.get('stage_counts'), dict) else None
    boxes = page.get('boxes') or []
    items = page.get('items') or []

    # 缓存页或未提前计数的页：补计上游 orient / M1 / M2 YOLO / M3 YOLO 计数
    if pid not in live_yolo_counted_pages:
        counters['orient_done'] += 1
        counters['m1_pages_done'] += 1
        if sc:
            counters['m1_boxes'] += int(sc.get('m1', 0))
            counters['m1_choice_zones'] += int(sc.get('m1_choice', sum(1 for b in boxes if b.get('cls') == 1)))
            counters['m1_fill_zones'] += int(sc.get('m1_fill', sum(1 for b in boxes if b.get('cls') == 4)))
            counters['m1_identity_zones'] += int(sc.get('m1_identity', sum(1 for b in boxes if b.get('cls') == 0)))
            counters['m2_boxes'] += int(sc.get('m2', 0))
            counters['m3_boxes'] += int(sc.get('m3', 0))
            counters['m2_zones_yolo_done'] += int(sc.get('m2_zones', sum(1 for b in boxes if b.get('cls') == 1)))
            counters['m3_zones_yolo_done'] += int(sc.get('m3_zones', sum(1 for b in boxes if b.get('cls') == 4)))
        else:
            for b in boxes:
                cls = b.get('cls')
                st = b.get('stage')
                if cls in (0, 1, 4) or st == 'm1':
                    counters['m1_boxes'] += 1
                    if cls == 1:
                        counters['m1_choice_zones'] += 1
                        counters['m2_zones_yolo_done'] += 1
                    elif cls == 4:
                        counters['m1_fill_zones'] += 1
                        counters['m3_zones_yolo_done'] += 1
                    elif cls == 0:
                        counters['m1_identity_zones'] += 1
                elif cls in (2, 3) or st == 'm2':
                    counters['m2_boxes'] += 1
                elif cls in (5, 6) or st == 'm3':
                    counters['m3_boxes'] += 1

    # 后处理阶段计数（PaddleOCR / 涂卡 CNN / 题块裁图）
    p_choice = sum(1 for it in items if it.get('kind') == 'choice')
    p_fill = sum(1 for it in items if it.get('kind') == 'fill')
    p_id = sum(1 for it in items if it.get('kind') == 'identity')
    counters['choice_items'] += p_choice
    counters['fill_items'] += p_fill
    counters['identity_items'] += p_id
    counters['tiles_queued'] += p_fill + p_id
    if sc:
        counters['m2_zones_done'] += int(sc.get('m2_zones', sum(1 for b in boxes if b.get('cls') == 1)))
        counters['m3_zones_done'] += int(sc.get('m3_zones', sum(1 for b in boxes if b.get('cls') == 4)))
        m2_o = int(sc.get('m2_ocr', p_choice))
        m2_c = int(sc.get('m2_cnn', p_choice))
        m3_o = int(sc.get('m3_ocr', sum(1 for it in items if it.get('kind') == 'fill' and it.get('number') is not None)))
        counters['m2_ocr_done'] += m2_o
        counters['m2_cnn_done'] += m2_c
        counters['m3_ocr_done'] += m3_o
        counters['ocr_numbers'] += int(sc.get('ocr', m2_o + m3_o))
    else:
        counters['m2_zones_done'] += sum(1 for b in boxes if b.get('cls') == 1)
        counters['m3_zones_done'] += sum(1 for b in boxes if b.get('cls') == 4)
        m3_o = sum(1 for it in items if it.get('kind') == 'fill' and it.get('number') is not None)
        counters['m2_ocr_done'] += p_choice
        counters['m2_cnn_done'] += p_choice
        counters['m3_ocr_done'] += m3_o
        counters['ocr_numbers'] += p_choice + m3_o


def load_cached_page_tiles(
    cache: Path,
    out: Path,
    idx_p: int,
    src_p: Path,
    is_partial_resume: bool,
    prev_item_trans: dict[str, dict],
) -> tuple[dict, list, dict | None]:
    """加载已缓存单页 JSON 及其待转录题块；局部断点续跑时复用旧结果中已成功的转录。"""
    err_diag: dict | None = None
    try:
        page = json.loads(cache.read_text(encoding='utf-8'))
        tiles = []
        for it in page.get('items', []):
            if it.get('kind') not in ('fill', 'identity'):
                continue
            prev_it = prev_item_trans.get(it.get('id') or '') if is_partial_resume else None
            if prev_it is not None:
                for k_copy in ('transcription', 'status', 'provider', 'provider_label', 'grid', 'issues'):
                    if k_copy in prev_it:
                        it[k_copy] = prev_it[k_copy]
                continue
            crop_path = out / it['crop'] if it.get('crop') else None
            if crop_path and crop_path.is_file():
                tiles.append((
                    {'id': it['id'], 'kind': it['kind'], 'page_id': page['id'], 'number': it['number'], 'crop': it['crop']},
                    Image.open(crop_path).convert('RGB'),
                ))
            elif page.get('image') and (out / page['image']).is_file() and it.get('box'):
                with Image.open(out / page['image']) as page_im:
                    tiles.append((
                        {'id': it['id'], 'kind': it['kind'], 'page_id': page['id'], 'number': it['number'], 'crop': it.get('crop') or ''},
                        crop(page_im.convert('RGB'), it['box']),
                    ))
    except Exception as exc:
        err_diag = diagnose_exception(exc, default_module='缓存读取')
        append_error_log(out, err_diag['module'], exc, err_diag, context={'page': f'p{idx_p:03d}'})
        page = {
            'id': f'p{idx_p:03d}',
            'name': src_p.stem,
            'source': str(src_p),
            'items': [],
            'boxes': [],
            'issues': [f"{err_diag['module']}失败：{err_diag['title']}"],
            'error': type(exc).__name__,
            'status': '本地识别失败',
        }
        tiles = []
    return page, tiles, err_diag


def run_auto_repair_pass(
    out: Path,
    pages: list[dict],
    grids: list[dict],
    records: dict[str, dict],
    responses: list[dict],
    client,
    run_log,
    exam_schema,
    use_memory_crops: bool,
    api_pool,
    emit_progress,
) -> dict | None:
    """结构异常与 JSON 解析失败单轮有界单题自动补修（绝不重跑已成功题块或网络/鉴权失败）。"""
    recent_error: dict | None = None
    repair_packer = SquarePacker(out, prefix='r', max_items=1, in_memory=use_memory_crops)
    repair_grids = []
    repaired_tile_ids: set[str] = set()
    for page in pages:
        page_img_cache = None
        try:
            for item in page['items']:
                if item['kind'] not in ('fill', 'identity'):
                    continue
                is_struct = item['status'] == '结构异常'
                is_json_fail = (
                    item['status'] == '调用失败'
                    and is_json_or_struct_error(' '.join(str(x) for x in (item.get('issues') or [])))
                )
                if is_struct or is_json_fail:
                    crop_p = out / item['crop'] if item.get('crop') else None
                    tile_im = None
                    if crop_p and crop_p.is_file():
                        tile_im = Image.open(crop_p).convert('RGB')
                    elif page.get('image') and (out / page['image']).is_file() and item.get('box'):
                        if page_img_cache is None:
                            page_img_cache = Image.open(out / page['image']).convert('RGB')
                        tile_im = crop(page_img_cache, item['box'])
                    if tile_im is None:
                        continue
                    repaired_tile_ids.add(str(item['id']))
                    tile = {k: item[k] for k in ('id', 'kind', 'page_id', 'number', 'crop')}
                    try:
                        finished = repair_packer.add(tile, tile_im)
                    finally:
                        try:
                            tile_im.close()
                        except Exception:
                            pass
                    if finished:
                        repair_grids.append(finished)
        finally:
            if page_img_cache is not None:
                try:
                    page_img_cache.close()
                except Exception:
                    pass
    finished = repair_packer.finish()
    if finished:
        repair_grids.append(finished)
    if repair_grids:
        emit_progress('结构异常自动补修', f'检测到 {len(repaired_tile_ids)} 个结构/解析异常题块，正在按单题模式自动补修（{len(repair_grids)} 图）...')
        run_log.emit('repair.start', f'自动单题补修启动：{len(repaired_tile_ids)} 题 / {len(repair_grids)} 图')
        repair_jobs = {
            api_pool.submit(
                client.call,
                g,
                True,
                run_log.run_id,
                exam_schema,
                repair_packer.pop_buffer(g['id']) if g.get('in_memory') else None,
            ): g['id']
            for g in repair_grids
        }
        repair_responses = {}
        for fut in as_completed(repair_jobs):
            gid = repair_jobs[fut]
            try:
                rec = fut.result()
            except Exception as exc:
                diag = diagnose_exception(exc, default_module=f'{client.provider_label} 补修转录')
                append_error_log(out, diag['module'], exc, diag, context={'grid': gid, 'run_id': run_log.run_id})
                recent_error = diag
                rec = {'grid': gid, 'ok': False, 'error': diag['title'] + '：' + diag['reason'], 'items': {}, 'errors': {}}
            if not rec.get('ok'):
                err_txt = str(rec.get('error') or '补修调用失败')
                diag = diagnose_exception(err_txt, default_module=f'{client.provider_label} 补修转录')
                append_error_log(out, diag['module'], err_txt, diag, context={'grid': gid, 'run_id': run_log.run_id})
                run_log.emit('api.repair_fail', f'补修拼图 {gid} 失败：{err_txt[:160]}', level='ERROR', status='fail', grid_id=gid)
                recent_error = diag
            else:
                run_log.emit('api.repair_ok', f'补修拼图 {gid} 成功', grid_id=gid)
            repair_responses[gid] = rec
            records[gid] = rec
        ordered = [repair_responses[g['id']] for g in repair_grids]
        apply_responses(pages, repair_grids, ordered, provider_label=client.provider_label)
        for g in grids:
            if g.get('superseded'):
                continue
            g_ids = {str(t.get('id') or '') for t in (g.get('items') or []) if t.get('id')}
            prev_ok = bool((records.get(g['id']) or {}).get('ok'))
            if g_ids and (g_ids.issubset(repaired_tile_ids) or (not prev_ok and bool(g_ids & repaired_tile_ids))):
                g['superseded'] = True
                g['superseded_by'] = run_log.run_id
        for g in repair_grids:
            g['run_id'] = run_log.run_id
        grids.extend(repair_grids)
        responses.extend(ordered)
        run_log.emit('repair.end', f'单题自动补修完成：成功 {sum(1 for r in ordered if r.get("ok"))}/{len(ordered)}')
    return recent_error


def finalize_and_save_result(
    *,
    out: Path,
    pages: list[dict],
    grids: list[dict],
    responses: list[dict],
    counters: dict,
    total_pages: int,
    start: float,
    args,
    eff_device: str,
    yolo_batch: int,
    workers: int,
    client,
    run_settings: dict,
    memory_plan: dict | None,
    schema_summary: dict,
    run_log,
    recent_error: dict | None,
    emit_progress,
) -> dict:
    """汇总整批统计、健康判定、生成行版面布局、落盘 results.json 并发出完成事件。"""
    all_records = [json.loads(p.read_text(encoding='utf-8')) for p in (out / 'api').glob('*.json')] if (out / 'api').exists() else []
    returned_models = sorted({str(r.get('returned_model')) for r in all_records if r.get('returned_model')})
    page_failures = sum(bool(p.get('error')) for p in pages)
    active_pairs = [(g, r) for g, r in zip(grids, responses) if not g.get('superseded')]
    superseded_grids = len(grids) - len(active_pairs)
    api_success = sum(bool(r.get('ok')) for _, r in active_pairs)
    api_failures = sum(not r.get('ok') for _, r in active_pairs)
    detect_only = bool(getattr(args, 'detect_only', False))
    remaining_failed_items = 0 if detect_only else sum(
        1
        for p in pages
        for i in p['items']
        if i.get('kind') in ('fill', 'identity') and i.get('status') in ('调用失败', '结构异常', '等待视觉转录', '等待豆包')
    )
    stats = {
        'pages': len(pages),
        'pages_total': total_pages,
        'page_failures': page_failures,
        'detect_only': detect_only,
        'grids': len(active_pairs),
        'grids_total_history': len(grids),
        'superseded_grids': superseded_grids,
        'api_done': api_success + api_failures,
        'api_success': api_success,
        'api_failures': api_failures,
        'reused': sum(bool(r.get('reused')) for _, r in active_pairs),
        'prompt_tokens': sum(r.get('usage', {}).get('prompt_tokens', 0) for r in all_records),
        'completion_tokens': sum(r.get('usage', {}).get('completion_tokens', 0) for r in all_records),
        'cached_tokens': sum((r.get('usage', {}).get('prompt_tokens_details') or {}).get('cached_tokens', 0) for r in all_records),
        'attempts': sum(len(r.get('attempts', [])) for r in all_records),
        'new_api_requests': sum(not r.get('reused', False) for r in responses),
        'structural_failures': sum(i['status'] == '结构异常' for p in pages for i in p['items']),
        'items_with_transcription': sum('transcription' in i for p in pages for i in p['items']),
        'api_sum_seconds': round(sum(r.get('seconds', 0) for r in responses), 2),
        'detection_sum_seconds': round(sum(p.get('timings', {}).get('detection_seconds', 0) for p in pages), 2),
        'wall_seconds': round(time.monotonic() - start, 2),
        'concurrency': args.concurrency,
        'device': eff_device,
        'yolo_batch': yolo_batch,
        'workers': workers,
        'm3_unmatched_filtered': sum(len(p.get('_filtered_unmatched_boxes') or []) for p in pages),
        'human_accuracy': None,
        'api_extra_ids': {g['id']: r['extra_ids'] for g, r in active_pairs if r.get('extra_ids')},
        **counters,
    }

    # 结果级健康判定（绝不把全部失败伪装成“待人工验收”；纯本地检测 detect_only 正常结束不报错）
    all_pages_failed = len(pages) > 0 and page_failures == len(pages)
    if all_pages_failed:
        final_status = '识别失败：全部页面本地检测失败'
    elif page_failures > 0:
        final_status = '部分页面本地失败，待补跑'
    elif detect_only:
        final_status = '本地检测完成（未调用视觉识字）'
    elif api_failures > 0 or remaining_failed_items > 0:
        final_status = '有未完成调用，待补跑'
    else:
        final_status = '待人工验收'

    finished_at = now_iso()
    try:
        from engine.row_layout import build_batch_row_layouts
        row_layouts = build_batch_row_layouts({'pages': pages}, out, allow_cv_fallback=True, use_cache=False)
    except Exception:
        row_layouts = {}
    result = {
        'run_id': run_log.run_id,
        'started_at': run_log.started_at,
        'finished_at': finished_at,
        'runtime': collect_runtime_versions(),
        'pages': pages,
        'grids': grids,
        'row_layouts': row_layouts,
        'model': client.model,
        'returned_model': returned_models[0] if len(returned_models) == 1 else (returned_models or None),
        'provider': client.provider,
        'provider_label': client.provider_label,
        'settings': run_settings,
        'memory_crops_plan': memory_plan,
        'schema_summary': schema_summary,
        'stats': stats,
        'status': final_status,
        'note': (
            '本地 YOLO 框检测已完成，未调用视觉大模型识字；可在工作台按需开启 API 标框或手写识字。'
            if detect_only
            else (
                '已结合试卷结构先验识别；可在审阅工作台查看自动判分与导出成绩。'
                if schema_summary.get('configured')
                else '未配置试卷标准答案与结构（通用模式，空位划分准确率可能略低且不自动判分）。'
            )
        ),
    }
    save_json(out / 'results.json', result)
    # 同步生成前置过滤与版面结构指纹缓存（供工作台自动聚类直读，异常不阻断主流程）
    try:
        from engine.layout_cluster import build_prefilter_entry
        pf_pages = [
            build_prefilter_entry(p, img_path=(out / p['image']) if p.get('image') else None, compute_fp=True)
            for p in pages
        ]
        save_json(out / 'prefilter.json', {'generated_at': finished_at, 'pages': pf_pages})
    except Exception:
        pass
    run_log.finish(
        'error' if all_pages_failed else ('warn' if (page_failures > 0 or api_failures > 0 or remaining_failed_items > 0) else 'ok'),
        stats=stats,
        message=f'状态：{final_status}',
    )
    emit_progress('完成' if not all_pages_failed else '全部失败', f'状态：{final_status}')
    _emit_event({'event': 'summary', 'run_id': run_log.run_id, 'status': final_status, 'stats': stats, 'recent_error': recent_error})

    if all_pages_failed:
        exit_code = int((recent_error or {}).get('exit_code') or EXIT_ALL_PAGES_FAILED)
        if exit_code == EXIT_OK:
            exit_code = EXIT_ALL_PAGES_FAILED
        raise SystemExit(exit_code)
    return result
