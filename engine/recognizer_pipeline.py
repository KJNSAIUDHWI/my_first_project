# -*- coding: utf-8 -*-
"""整页识别主流式并发流水线（GPU 批量 YOLO + CPU 双缓冲后处理 + 异步拼图与增量合并）。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import threading
import time
import warnings

import numpy as np
from PIL import Image, ImageOps

from engine.diagnostics import (
    append_error_log,
    diagnose_exception,
    resolve_infer_device,
)
from engine.paths import DATA, ROOT
from engine.recognizer_core import (
    SETTINGS,
    Recognizer,
    _auto_tuning,
    _emit_event,
    _preflight_check,
    apply_responses,
    bounds,
    crop,
)
from engine.recognizer_stages import (
    accumulate_page_counts,
    finalize_and_save_result,
    load_cached_page_tiles,
    prepare_run_manifest,
    run_auto_repair_pass,
)
from engine.run_log import RunLogger
from engine.vlm_client import SquarePacker, VlmClient, save_json


def run(args):
    warnings.filterwarnings('ignore', message='.*quantize.*', category=DeprecationWarning)
    start = time.monotonic()
    out = args.out.resolve()
    if out == ROOT or out.is_relative_to(DATA.resolve()):
        raise ValueError('输出不能覆盖项目根或训练数据目录')
    out.mkdir(parents=True, exist_ok=True)

    _preflight_check(args, out)

    if args.input:
        inp = Path(args.input)
        if inp.is_file() and inp.suffix.lower() == '.json':
            raw_list = json.loads(inp.read_text(encoding='utf-8'))
            items = raw_list.get('files', raw_list) if isinstance(raw_list, dict) else raw_list
            sources = [Path(x) for x in items if Path(x).is_file()]
        else:
            sources = sorted(
                p for p in inp.iterdir()
                if p.is_file() and p.suffix.lower() in ('.jpg', '.jpeg', '.png', '.bmp', '.webp')
            )
    else:
        if not args.selection.is_file():
            raise FileNotFoundError(
                f'未提供 --input 且默认清单不存在：{args.selection}\n'
                '请通过 --input 指定待识别的试卷图片目录，或通过 --selection 指定有效的清单 JSON。'
            )
        selected = json.loads(args.selection.read_text(encoding='utf-8'))['selected']
        sources = [DATA / 'm1/images' / (r['new_name'] + '.jpg') for r in selected]
    if not sources:
        raise ValueError('输入名单为空')

    eff_device, device_label = resolve_infer_device(getattr(args, 'device', 'auto'))
    yolo_batch, workers = _auto_tuning(
        eff_device,
        requested_batch=getattr(args, 'yolo_batch', 0),
        requested_workers=getattr(args, 'workers', 0),
    )

    # 加载可选试卷结构/答案（仅注入空位结构约束，绝不传标准答案）
    from engine.exam_schema import load_batch_schema, summarize_schema
    from engine.memory_budget import run_memory_crop_preflight

    schema_arg = getattr(args, 'schema', None)
    if schema_arg and Path(schema_arg).is_file():
        exam_schema = load_batch_schema(Path(schema_arg).parent)
    else:
        exam_schema = load_batch_schema(out) or load_batch_schema(out.parent)
    schema_summary = summarize_schema(exam_schema)

    # 改卷模式内存暂存 Crop：启动前默认跑一遍自动内存压测与分配评估
    requested_mem = bool(getattr(args, 'memory_crops', False))
    memory_plan: dict | None = None
    use_memory_crops = False
    max_inflight_grids = max(4, int(args.concurrency) * 2)
    if requested_mem:
        memory_plan = run_memory_crop_preflight(
            sources,
            grid_size=1500,
            requested_concurrency=args.concurrency,
            requested_yolo_batch=yolo_batch,
        )
        use_memory_crops = bool(memory_plan.get('use_memory_crops'))
        max_inflight_grids = int(memory_plan.get('max_inflight_grids') or max_inflight_grids)
        if use_memory_crops and memory_plan.get('recommended_yolo_batch'):
            yolo_batch = min(yolo_batch, int(memory_plan['recommended_yolo_batch']))
        _emit_event({'event': 'memory_preflight', 'plan': memory_plan})

    filter_unmatched_m3 = bool(getattr(args, 'filter_unmatched_m3', False))
    run_settings = {
        **SETTINGS,
        'device': eff_device,
        'yolo_batch': yolo_batch,
        'workers': workers,
        'memory_crops': use_memory_crops,
        'has_schema': bool(schema_summary.get('configured')),
        'filter_unmatched_m3': filter_unmatched_m3,
    }

    working, _manifest = prepare_run_manifest(args, out, sources, run_settings)

    client = VlmClient(out, profile_id=getattr(args, 'vlm_profile', None))
    run_log = RunLogger(
        out,
        kind='recognize',
        source='recognizer',
        meta_extra={
            'pages_total': len(sources),
            'device': eff_device,
            'yolo_batch': yolo_batch,
            'workers': workers,
            'concurrency': args.concurrency,
            'profile_id': getattr(client, 'profile_id', ''),
            'model': client.model,
            'provider': client.provider,
            'detect_only': bool(args.detect_only),
        },
    )
    run_log.emit(
        'run.start',
        f'启动自动识别，共 {len(sources)} 页（设备 {eff_device}，{"内存暂存Crop" if use_memory_crops else "磁盘缓存"}，{"已载入试卷结构约束" if schema_summary.get("configured") else "无试卷答案·通用模式"}）',
        detail={'memory_plan': memory_plan, 'schema_summary': schema_summary},
    )
    packers = {
        'fill': SquarePacker(out, in_memory=use_memory_crops),
        'identity': SquarePacker(out, prefix='i', in_memory=use_memory_crops),
    }
    inflight_grid_sem = threading.Semaphore(max(2, max_inflight_grids)) if use_memory_crops else None
    recognizer: Recognizer | None = None

    pages: list[dict] = []
    grids: list[dict] = []
    grid_by_id: dict[str, dict] = {}
    records: dict[str, dict] = {}
    futures: dict = {}
    merged_grid_ids: set[str] = set()
    counters = {
        'orient_done': 0,
        'm1_pages_done': 0,
        'm1_boxes': 0,
        'm1_choice_zones': 0,
        'm1_fill_zones': 0,
        'm1_identity_zones': 0,
        'm2_zones_yolo_done': 0,
        'm2_zones_done': 0,
        'm2_boxes': 0,
        'm2_ocr_done': 0,
        'm2_cnn_done': 0,
        'm3_zones_yolo_done': 0,
        'm3_zones_done': 0,
        'm3_boxes': 0,
        'm3_ocr_done': 0,
        'ocr_numbers': 0,
        'choice_items': 0,
        'fill_items': 0,
        'identity_items': 0,
        'tiles_queued': 0,
    }
    live_yolo_counted_pages: set[str] = set()
    recent_error: dict | None = None
    last_checkpoint_ts = 0.0
    total_pages = len(sources)

    def current_stats_snapshot():
        api_done = len(records)
        api_success = sum(1 for r in records.values() if r.get('ok'))
        api_failures = sum(1 for r in records.values() if not r.get('ok'))
        reused_cnt = sum(1 for r in records.values() if r.get('reused'))
        prompt_tok = sum(int((r.get('usage') or {}).get('prompt_tokens') or 0) for r in records.values())
        comp_tok = sum(int((r.get('usage') or {}).get('completion_tokens') or 0) for r in records.values())
        cached_tok = sum(
            int(((r.get('usage') or {}).get('prompt_tokens_details') or {}).get('cached_tokens') or 0)
            for r in records.values()
        )
        page_failures = sum(1 for p in pages if p.get('error'))
        items_trans = sum(1 for p in pages for i in p.get('items', []) if 'transcription' in i)
        return {
            'pages': len(pages),
            'pages_total': total_pages,
            'page_failures': page_failures,
            'grids': len(grids),
            'api_done': api_done,
            'api_success': api_success,
            'api_failures': api_failures,
            'api_inflight': max(0, len(futures) - api_done),
            'reused': reused_cnt,
            'prompt_tokens': prompt_tok,
            'completion_tokens': comp_tok,
            'cached_tokens': cached_tok,
            'items_with_transcription': items_trans,
            **counters,
        }

    def emit_progress(stage: str, message: str = '', force_error: dict | None = None):
        snap = current_stats_snapshot()
        elapsed = round(time.monotonic() - start, 1)
        done_p = snap['pages']
        ppm = round(done_p / (elapsed / 60.0), 1) if elapsed >= 1.0 and done_p > 0 else 0.0
        eta = None
        if done_p > 0 and done_p < total_pages and elapsed >= 1.0:
            eta = round((elapsed / done_p) * (total_pages - done_p), 1)
        elif done_p >= total_pages and snap['api_inflight'] > 0 and snap['api_done'] > 0:
            avg_api = elapsed / max(1, snap['api_done'])
            eta = round(avg_api * snap['api_inflight'] / max(1, args.concurrency), 1)
        _emit_event({
            'event': 'progress',
            'stage': stage,
            'message': message,
            'pages_done': done_p,
            'pages_total': total_pages,
            'page_failures': snap['page_failures'],
            **counters,
            'grids_total': snap['grids'],
            'api_done': snap['api_done'],
            'api_success': snap['api_success'],
            'api_failures': snap['api_failures'],
            'api_inflight': snap['api_inflight'],
            'reused': snap['reused'],
            'prompt_tokens': snap['prompt_tokens'],
            'completion_tokens': snap['completion_tokens'],
            'cached_tokens': snap['cached_tokens'],
            'items_with_transcription': snap['items_with_transcription'],
            'device': eff_device,
            'device_label': device_label,
            'model': client.model,
            'provider': client.provider,
            'provider_label': client.provider_label,
            'yolo_batch': yolo_batch,
            'workers': workers,
            'concurrency': args.concurrency,
            'elapsed_seconds': elapsed,
            'pages_per_min': ppm,
            'eta_seconds': eta,
            'recent_error': force_error or recent_error,
        })

    def checkpoint(phase: str, force: bool = False):
        nonlocal last_checkpoint_ts
        now_m = time.monotonic()
        if not force and (now_m - last_checkpoint_ts) < 0.8:
            return
        last_checkpoint_ts = now_m
        snap = current_stats_snapshot()
        save_json(out / 'results.json', {
            'pages': pages,
            'grids': grids,
            'model': client.model,
            'provider': client.provider,
            'provider_label': client.provider_label,
            'status': phase,
            'settings': run_settings,
            'stats': snap,
            'elapsed_seconds': round(now_m - start, 2),
            'note': '仅识别，无标准答案、未评分；正确性须人工核对；识别进行中会实时合并已完成图块。',
        })

    def harvest_ready_api(block_wait: bool = False) -> bool:
        """收割已完成的视觉大模型拼图响应，并立刻增量合并到 pages！"""
        nonlocal recent_error
        changed = False
        pending = [f for f in list(futures.keys()) if futures[f] not in records]
        if not pending:
            return False
        iterator = as_completed(pending) if block_wait else [f for f in pending if f.done()]
        for fut in iterator:
            gid = futures[fut]
            if gid in records:
                continue
            try:
                rec = fut.result()
            except Exception as exc:
                diag = diagnose_exception(exc, default_module=f'{client.provider_label} 视觉转录')
                append_error_log(out, diag['module'], exc, diag, context={'grid': gid})
                recent_error = diag
                rec = {'grid': gid, 'ok': False, 'error': diag['title'] + '：' + diag['reason'], 'items': {}, 'errors': {}}
            records[gid] = rec
            if not rec.get('ok'):
                err_txt = str(rec.get('error') or '调用失败')
                diag = diagnose_exception(err_txt, default_module=f'{client.provider_label} 视觉转录')
                append_error_log(out, diag['module'], err_txt, diag, context={'grid': gid, 'run_id': run_log.run_id})
                run_log.emit(
                    'api.grid_fail',
                    f'拼图 {gid} 失败：{err_txt[:160]}',
                    level='ERROR',
                    status='fail',
                    grid_id=gid,
                    duration_ms=round(float(rec.get('seconds') or 0) * 1000, 1),
                    error_code=str(rec.get('error_code') or ''),
                    detail={'error': err_txt[:240]},
                )
                recent_error = diag
            else:
                dup_w = rec.get('dup_warnings') or {}
                tile_errs = rec.get('errors') or {}
                run_log.emit(
                    'api.grid_ok',
                    f'拼图 {gid} 完成（{len(rec.get("items") or {})} 题）',
                    level='WARN' if (dup_w or tile_errs) else 'INFO',
                    status='ok',
                    grid_id=gid,
                    duration_ms=round(float(rec.get('seconds') or 0) * 1000, 1),
                    detail={'reused': bool(rec.get('reused')), 'dup_warning_tiles': list(dup_w.keys()), 'tile_error_count': len(tile_errs)},
                )
            if gid not in merged_grid_ids and gid in grid_by_id:
                apply_responses(pages, [grid_by_id[gid]], [rec], provider_label=client.provider_label)
                merged_grid_ids.add(gid)
            changed = True
            if block_wait:
                emit_progress('大模型视觉转录', f"拼图 {gid} {'完成' if rec.get('ok') else '失败'}")
                checkpoint('大模型拼图转录与实时合并中', force=True)
        return changed

    emit_progress('准备模型与环境', f'启动识别（设备：{device_label}，YOLO 批大小 {yolo_batch}，工作线程 {workers}，API 并发 {args.concurrency}）')

    def _load_rgb(src: Path) -> Image.Image:
        return ImageOps.exif_transpose(Image.open(src)).convert('RGB')

    def _deskew_image(im: Image.Image, angle: int) -> tuple[Image.Image, dict]:
        from engine.deskew import detect
        info = {'working_pixels_preserved': working}
        if not working:
            im = im.rotate(-angle, expand=True, fillcolor='white')
            correction, method = detect(np.array(im.convert('L')))
            info.update(deskew=correction, deskew_method=method)
            if abs(correction) >= 0.1:
                im = im.rotate(correction, expand=True, resample=Image.Resampling.BICUBIC, fillcolor='white')
        return im, info

    with (
        ThreadPoolExecutor(max_workers=args.concurrency) as api_pool,
        ThreadPoolExecutor(max_workers=workers) as cpu_pool,
    ):
        def _run_grid_call(grid_obj: dict, raw_bytes: bytes | None):
            try:
                return client.call(grid_obj, False, run_log.run_id, schema=exam_schema, image_bytes=raw_bytes)
            finally:
                raw_bytes = None
                if inflight_grid_sem is not None:
                    inflight_grid_sem.release()

        def submit_grid(grid, packer_ref=None):
            if grid:
                grid['run_id'] = run_log.run_id
                grids.append(grid)
                grid_by_id[grid['id']] = grid
                raw_bytes = packer_ref.pop_buffer(grid['id']) if (packer_ref is not None and grid.get('in_memory')) else None
                if not args.detect_only:
                    if inflight_grid_sem is not None:
                        inflight_grid_sem.acquire()
                    futures[api_pool.submit(_run_grid_call, grid, raw_bytes)] = grid['id']
                else:
                    raw_bytes = None

        def commit_finished_page(page: dict, tiles: list):
            pages.append(page)
            accumulate_page_counts(page, counters, live_yolo_counted_pages)
            for item, tile_im in tiles:
                if args.detect_only:
                    try:
                        tile_im.close()
                    except Exception:
                        pass
                    continue
                pkr = packers[item['kind']]
                try:
                    finished_g = pkr.add(item, tile_im)
                finally:
                    try:
                        tile_im.close()
                    except Exception:
                        pass
                if finished_g:
                    submit_grid(finished_g, pkr)
            merged = harvest_ready_api(block_wait=False)
            checkpoint('本地检测与拼图处理中', force=merged or len(pages) == total_pages)
            emit_progress(
                '本地检测与并行转录',
                f"已完成第 {len(pages)}/{total_pages} 页（{page.get('name', '')}）",
            )

        # 异步后处理队列（让 CPU OCR/涂卡 与 下一批 GPU YOLO 重叠并行）
        pending_post_futs: list = []

        def drain_post(max_keep: int = 0):
            nonlocal pending_post_futs, recent_error
            while len(pending_post_futs) > max_keep:
                idx_p, src_p, fut_p = pending_post_futs.pop(0)
                try:
                    page, tiles = fut_p.result()
                    save_json(out / 'pages' / f'p{idx_p:03d}.json', page)
                except Exception as exc:
                    diag = diagnose_exception(exc, default_module='本地检测与后处理')
                    append_error_log(out, diag['module'], exc, diag, context={'page': f'p{idx_p:03d}', 'source': str(src_p)})
                    recent_error = diag
                    page = {
                        'id': f'p{idx_p:03d}',
                        'name': src_p.stem,
                        'source': str(src_p),
                        'items': [],
                        'boxes': [],
                        'issues': [f"{diag['module']}失败：{diag['title']}（{diag['reason'][:180]}）"],
                        'error': type(exc).__name__,
                        'error_detail': diag,
                        'status': '本地识别失败',
                    }
                    tiles = []
                commit_finished_page(page, tiles)

        # 断点续跑检测：若存在部分已缓存页与部分缺失页，复用旧 results.json 中已成功的转录，避免重排拼图触发重复扣费
        cached_count = sum(1 for k in range(total_pages) if (out / 'pages' / f'p{k:03d}.json').exists())
        is_partial_resume = 0 < cached_count < total_pages
        prev_item_trans: dict[str, dict] = {}
        if is_partial_resume and (out / 'results.json').is_file():
            try:
                prev_res = json.loads((out / 'results.json').read_text(encoding='utf-8'))
                for pp in prev_res.get('pages') or []:
                    for it in pp.get('items') or []:
                        if (
                            it.get('id')
                            and it.get('kind') in ('fill', 'identity')
                            and 'transcription' in it
                            and it.get('status') not in ('调用失败', '结构异常', '等待视觉转录', '等待豆包')
                        ):
                            prev_item_trans[it['id']] = it
            except Exception:
                prev_item_trans = {}

        # 按批次窗口流式推进（支持断点缓存与未缓存页混排）
        i = 0
        preload_map: dict[int, any] = {}

        def schedule_preload(start_idx: int):
            end_idx = min(total_pages, start_idx + yolo_batch)
            for k in range(start_idx, end_idx):
                if k not in preload_map and not (out / 'pages' / f'p{k:03d}.json').exists():
                    preload_map[k] = cpu_pool.submit(_load_rgb, sources[k])

        schedule_preload(0)

        while i < total_pages:
            cache = out / 'pages' / f'p{i:03d}.json'
            if cache.exists():
                drain_post(0)
                page, tiles, err_diag = load_cached_page_tiles(
                    cache, out, i, sources[i], is_partial_resume, prev_item_trans
                )
                if err_diag is not None:
                    recent_error = err_diag
                commit_finished_page(page, tiles)
                i += 1
                schedule_preload(i)
                continue

            # 收集连续最多 yolo_batch 个未缓存页组成一个 GPU 批次窗口
            batch_indices = []
            while i < total_pages and len(batch_indices) < yolo_batch and not (out / 'pages' / f'p{i:03d}.json').exists():
                batch_indices.append(i)
                i += 1
            schedule_preload(i)

            # 懒加载模型（仅真正需要本地检测时加载）
            if recognizer is None:
                emit_progress('加载本地检测模型', f'正在将 orient / M1 / M2 / M3 加载至 {device_label}...')
                recognizer = Recognizer(device=eff_device)

            batch_start = time.monotonic()
            # 1) 取本批原图（并行预读已完成或等待）
            loaded_entries = []
            failed_entries: dict[int, tuple[BaseException, dict]] = {}
            for idx_p in batch_indices:
                fut_img = preload_map.pop(idx_p, None)
                try:
                    im = fut_img.result() if fut_img is not None else _load_rgb(sources[idx_p])
                    loaded_entries.append((idx_p, sources[idx_p], im))
                except Exception as exc:
                    diag = diagnose_exception(exc, default_module='原图读取')
                    append_error_log(out, diag['module'], exc, diag, context={'page': f'p{idx_p:03d}', 'source': str(sources[idx_p])})
                    failed_entries[idx_p] = (exc, diag)

            # 2) GPU 批量方向检测 + CPU 并发纠偏
            oriented_entries = []
            if loaded_entries:
                try:
                    orient_preds = recognizer.orient_batch([e[2] for e in loaded_entries])
                    deskew_futs = [
                        cpu_pool.submit(_deskew_image, e[2], angle)
                        for e, (angle, _) in zip(loaded_entries, orient_preds)
                    ]
                    for (idx_p, src_p, _), (angle, conf), dfut in zip(loaded_entries, orient_preds, deskew_futs):
                        try:
                            rot_im, d_info = dfut.result()
                            ori = {'prediction': angle, 'confidence': conf, **d_info}
                            oriented_entries.append((idx_p, src_p, rot_im, ori))
                        except Exception as exc:
                            diag = diagnose_exception(exc, default_module='方向与纠偏')
                            append_error_log(out, diag['module'], exc, diag, context={'page': f'p{idx_p:03d}'})
                            failed_entries[idx_p] = (exc, diag)
                    if oriented_entries:
                        counters['orient_done'] += len(oriented_entries)
                        emit_progress('原图方向纠偏', f"已纠偏 {counters['orient_done']}/{total_pages} 页，正送入 M1 版面分区")
                except Exception as exc:
                    diag = diagnose_exception(exc, default_module='方向分类模型 (orient)')
                    for idx_p, src_p, _ in loaded_entries:
                        append_error_log(out, diag['module'], exc, diag, context={'page': f'p{idx_p:03d}'})
                        failed_entries[idx_p] = (exc, diag)

            # 3) GPU 批量 M1 版面检测 + 跨页汇总 M2/M3 裁剪批量检测
            m1_by_idx: dict[int, list[dict]] = {}
            zone_local_by_idx: dict[int, dict[int, tuple]] = {}
            zone_err_by_idx: dict[int, dict[int, str]] = {}
            if oriented_entries:
                try:
                    m1_pairs: list[tuple[tuple, list[dict]]] = []
                    try:
                        m1_batch_res = recognizer.infer_batch('m1', [e[2] for e in oriented_entries])
                        m1_pairs = list(zip(oriented_entries, m1_batch_res))
                    except Exception:
                        good_entries = []
                        for entry in oriented_entries:
                            idx_p, _, rot_im, _ = entry
                            try:
                                boxes_one = recognizer.infer('m1', rot_im)
                                m1_pairs.append((entry, boxes_one))
                                good_entries.append(entry)
                            except Exception as exc_one:
                                diag_one = diagnose_exception(exc_one, default_module='M1 版面检测')
                                append_error_log(out, diag_one['module'], exc_one, diag_one, context={'page': f'p{idx_p:03d}'})
                                failed_entries[idx_p] = (exc_one, diag_one)
                        oriented_entries = good_entries

                    m2_tasks = []
                    m3_tasks = []
                    for (idx_p, _, rot_im, _), m1_boxes in m1_pairs:
                        pid_live = f'p{idx_p:03d}'
                        live_yolo_counted_pages.add(pid_live)
                        counters['m1_pages_done'] += 1
                        counters['m1_boxes'] += len(m1_boxes)
                        m1_by_idx[idx_p] = m1_boxes
                        zone_local_by_idx[idx_p] = {}
                        zone_err_by_idx[idx_p] = {}
                        for zi, zone in enumerate(m1_boxes):
                            if zone['cls'] == 0:
                                counters['m1_identity_zones'] += 1
                                continue
                            area = bounds(zone['box'], *rot_im.size)
                            task = 'm2' if zone['cls'] == 1 else 'm3'
                            if task == 'm2':
                                counters['m1_choice_zones'] += 1
                            else:
                                counters['m1_fill_zones'] += 1
                            try:
                                local_im = crop(rot_im, area)
                                if task == 'm2':
                                    m2_tasks.append((idx_p, zi, area, local_im))
                                else:
                                    m3_tasks.append((idx_p, zi, area, local_im))
                            except Exception as exc:
                                zone_err_by_idx[idx_p][zi] = f'{task}裁剪失败：{exc}'
                    emit_progress(
                        'M1 版面分区',
                        f"M1 已完成 {counters['m1_pages_done']}/{total_pages} 页，切出选择区 {counters['m1_choice_zones']} · 填空区 {counters['m1_fill_zones']} · 姓名 {counters['m1_identity_zones']}",
                    )

                    for task_name, task_list in (('m2', m2_tasks), ('m3', m3_tasks)):
                        if not task_list:
                            continue
                        step = max(2, yolo_batch * 2)
                        for s0 in range(0, len(task_list), step):
                            chunk = task_list[s0:s0 + step]
                            try:
                                dets = recognizer.infer_batch(task_name, [c[3] for c in chunk])
                                for (idx_p, zi, area, local_im), local_boxes in zip(chunk, dets):
                                    zone_local_by_idx[idx_p][zi] = (task_name, area, local_im, local_boxes)
                                    counters[f'{task_name}_zones_yolo_done'] += 1
                                    counters[f'{task_name}_boxes'] += len(local_boxes)
                            except Exception:
                                for idx_p, zi, area, local_im in chunk:
                                    try:
                                        local_boxes = recognizer.infer(task_name, local_im)
                                        zone_local_by_idx[idx_p][zi] = (task_name, area, local_im, local_boxes)
                                        counters[f'{task_name}_zones_yolo_done'] += 1
                                        counters[f'{task_name}_boxes'] += len(local_boxes)
                                    except Exception as exc:
                                        diag = diagnose_exception(exc, default_module=f'{task_name.upper()} 检测')
                                        zone_err_by_idx[idx_p][zi] = f"{diag['module']}失败：{diag['title']}"
                                        append_error_log(out, diag['module'], exc, diag, context={'page': f'p{idx_p:03d}', 'zone': zi})
                    emit_progress(
                        'M2/M3 本地定位',
                        f"M2 已定位 {counters['m2_zones_yolo_done']}/{counters['m1_choice_zones']} 区 · M3 已定位 {counters['m3_zones_yolo_done']}/{counters['m1_fill_zones']} 区，正在执行 PaddleOCR 与 CNN 涂卡",
                    )
                except Exception as exc:
                    diag = diagnose_exception(exc, default_module='M1 版面检测')
                    for idx_p, _, _, _ in oriented_entries:
                        append_error_log(out, diag['module'], exc, diag, context={'page': f'p{idx_p:03d}'})
                        failed_entries[idx_p] = (exc, diag)
                    oriented_entries = []

            # 4) 把本批的 OCR/涂卡/落盘后处理交给 CPU 后台池，并排干前一批后处理（双缓冲重叠）
            drain_post(max_keep=yolo_batch)
            oriented_map = {e[0]: e for e in oriented_entries}
            for idx_p in batch_indices:
                if idx_p in failed_entries:
                    drain_post(0)
                    exc, diag = failed_entries[idx_p]
                    recent_error = diag
                    page = {
                        'id': f'p{idx_p:03d}',
                        'name': sources[idx_p].stem,
                        'source': str(sources[idx_p]),
                        'items': [],
                        'boxes': [],
                        'issues': [f"{diag['module']}失败：{diag['title']}（{diag['reason'][:180]}）"],
                        'error': type(exc).__name__,
                        'error_detail': diag,
                        'status': '本地识别失败',
                    }
                    commit_finished_page(page, [])
                elif idx_p in oriented_map:
                    _, src_p, rot_im, ori = oriented_map[idx_p]
                    fut_post = cpu_pool.submit(
                        recognizer.finalize_page_from_detections,
                        src_p,
                        idx_p,
                        out,
                        rot_im,
                        ori,
                        m1_by_idx.get(idx_p, []),
                        zone_local_by_idx.get(idx_p, {}),
                        zone_err_by_idx.get(idx_p, {}),
                        batch_start,
                        not use_memory_crops,
                        filter_unmatched_m3,
                    )
                    pending_post_futs.append((idx_p, src_p, fut_post))

        drain_post(0)

        if args.detect_only:
            grids.clear()
            responses = []
            for p in pages:
                if not p.get('error'):
                    p['status'] = '本地检测完成'
                    for it in p.get('items') or []:
                        if it.get('kind') in ('fill', 'identity') and 'transcription' not in it:
                            it['status'] = '待可选识字'
                    pf = out / 'pages' / f"{p['id']}.json"
                    if pf.is_file():
                        save_json(pf, p)
        else:
            for packer in packers.values():
                submit_grid(packer.finish(), packer)
            checkpoint('大模型拼图转录与实时合并中', force=True)
            emit_progress('大模型视觉转录', f'本地检测已全部完成，正在等待最后 {max(0, len(futures) - len(records))} 个拼图返回...')
            harvest_ready_api(block_wait=True)
            responses = [records[g['id']] for g in grids]
            unmerged = [(g, r) for g, r in zip(grids, responses) if g['id'] not in merged_grid_ids]
            if unmerged:
                apply_responses(pages, [x[0] for x in unmerged], [x[1] for x in unmerged], provider_label=client.provider_label)

        if not args.detect_only:
            repair_err = run_auto_repair_pass(
                out, pages, grids, records, responses, client, run_log,
                exam_schema, use_memory_crops, api_pool, emit_progress,
            )
            if repair_err is not None:
                recent_error = repair_err

    return finalize_and_save_result(
        out=out,
        pages=pages,
        grids=grids,
        responses=responses,
        counters=counters,
        total_pages=total_pages,
        start=start,
        args=args,
        eff_device=eff_device,
        yolo_batch=yolo_batch,
        workers=workers,
        client=client,
        run_settings=run_settings,
        memory_plan=memory_plan,
        schema_summary=schema_summary,
        run_log=run_log,
        recent_error=recent_error,
        emit_progress=emit_progress,
    )
