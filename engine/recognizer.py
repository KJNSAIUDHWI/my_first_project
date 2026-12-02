# -*- coding: utf-8 -*-
"""整页识别与流式并发流水线（GPU 优先 + 批量 YOLO/OCR + 异步拼图与增量合并）；仅输出本次结果，不评分、不回写训练库。

本文件作为向后兼容入口与门面，具体实现已模块化拆分至：
- engine.recognizer_core: Recognizer 检测引擎、几何配对、VLM 响应合并与启动前体检
- engine.recognizer_stages: Manifest 校验、计数汇总、缓存页加载、自动单题补修与结果终审落盘
- engine.recognizer_pipeline: run() 主流式并发调度流水线
"""
from __future__ import annotations

import argparse
import os
os.environ.setdefault('PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK', 'True')
from pathlib import Path
import sys

if hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass
if hasattr(sys.stderr, 'reconfigure'):
    try:
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine.diagnostics import EXIT_GENERAL_ERROR, append_error_log, diagnose_exception  # noqa: E402
from engine.recognizer_core import (  # noqa: E402
    DEFAULT_SELECTION,
    MODEL,
    PROMPT,
    SETTINGS,
    Recognizer,
    _auto_tuning,
    _emit_event,
    _preflight_check,
    apply_responses,
    bounds,
    crop,
    pair_fill,
    translated,
)
from engine.recognizer_pipeline import run  # noqa: E402

__all__ = [
    'DEFAULT_SELECTION',
    'SETTINGS',
    'MODEL',
    'PROMPT',
    'pair_fill',
    'bounds',
    'crop',
    'translated',
    '_emit_event',
    '_auto_tuning',
    'Recognizer',
    'apply_responses',
    '_preflight_check',
    'run',
    'main',
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--input', type=Path, help='新扫描图目录；不提供则沿用固定20页')
    parser.add_argument('--selection', type=Path, default=DEFAULT_SELECTION)
    parser.add_argument('--working-images', action='store_true', help='已转正工作图，保留像素，不再次旋转')
    parser.add_argument('--detect-only', action='store_true')
    parser.add_argument('--filter-unmatched-m3', action='store_true', help='过滤未匹配到大题题号(cls=6)的 M3 单题框（可逆暂存，减少重框杂框）')
    parser.add_argument('--transcribe-from-results', action='store_true', help='仅基于现有 results.json 中最新 M3 单题框执行手写识字 API')
    parser.add_argument('--only-missing', action='store_true', help='配合 --transcribe-from-results，跳过位置未变且已成功转录的题块')
    parser.add_argument('--device', default='auto', help='推理设备：auto（默认优先GPU）/ cpu / cuda:0')
    parser.add_argument('--yolo-batch', type=int, default=0, help='YOLO 批大小（0=自动按硬件选择）')
    parser.add_argument('--workers', type=int, default=0, help='CPU 读图/纠偏/后处理线程数（0=自动）')
    parser.add_argument('--concurrency', type=int, default=4, choices=range(1, 13))
    parser.add_argument('--memory-crops', action='store_true', help='内存暂存 Crop 与拼图（启动前自动内存评估，API 返回即释放）')
    parser.add_argument('--schema', type=Path, default=None, help='可选试卷结构与标准答案 exam_schema.json 路径')
    parser.add_argument('--vlm-profile', default=None, help='本次识别使用的 VLM 配置档案 ID（默认使用 config.json 当前激活档案）')
    args = parser.parse_args()
    try:
        if args.transcribe_from_results:
            from engine.recognizer_transcribe import transcribe_from_results
            transcribe_from_results(
                args.out,
                schema_path=args.schema,
                concurrency=args.concurrency,
                only_missing=args.only_missing,
                memory_crops=args.memory_crops,
                filter_unmatched_m3=args.filter_unmatched_m3,
                vlm_profile=args.vlm_profile,
            )
        else:
            run(args)
    except SystemExit:
        raise
    except Exception as exc:
        diag = diagnose_exception(exc, default_module='自动识别主程序')
        try:
            append_error_log(args.out, diag['module'], exc, diag)
        except Exception:
            pass
        _emit_event({'event': 'error', 'diagnostic': diag})
        raise SystemExit(int(diag.get('exit_code') or EXIT_GENERAL_ERROR))


if __name__ == '__main__':
    main()
