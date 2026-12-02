# -*- coding: utf-8 -*-
"""试卷结构/标准答案（exam_schema.json）、动态防幻觉提示词、答案 PDF 解析与自动判分引擎。

核心红线：
1. 生成 VLM 整页/局部识别提示词时，只注入题型与空位结构约束，绝不注入任何标准答案文本，防止大模型“作弊脑补”。
2. 多选题默认采用「全对满分、漏选半分（0.5 比例，可配置）、错选 0 分」。
3. 无标准答案时完全可降级运行，自动判分模块优雅返回 has_schema=False。

本文件作为向后兼容门面，具体实现已模块化拆分至：
- engine.schema_io: 规范化、读写、摘要与子空排序
- engine.schema_parse: 动态防幻觉提示词、答案源提取与 VLM 解析
- engine.schema_grading: 答案比对、单页/整批自动判分与 CSV 导出
"""
from __future__ import annotations

from engine.schema_grading import (
    _answers_equivalent,
    _find_enclosing_choice_zone,
    _fmt_num,
    _normalize_fill_answer,
    export_scores_csv,
    format_answers_as_text,
    get_effective_fill_answers,
    grade_batch,
    grade_page,
)
from engine.schema_io import (
    DEFAULT_SCORING,
    _clean_choice_letters,
    _clean_qno,
    _clean_sub_key,
    _now_str,
    _sub_sort_key,
    _to_float,
    load_batch_schema,
    normalize_schema,
    save_batch_schema,
    schema_path_for_batch,
    summarize_schema,
)
from engine.schema_parse import (
    ANSWER_SUPPORTED_EXTS,
    build_answer_schema_parse_prompt,
    build_dynamic_prompt_hint,
    build_subbox_prompt,
    extract_answer_source,
    parse_schema_via_vlm,
    stream_parse_schema_via_vlm,
)

__all__ = [
    "DEFAULT_SCORING",
    "_now_str",
    "_to_float",
    "_clean_choice_letters",
    "_clean_qno",
    "_clean_sub_key",
    "normalize_schema",
    "schema_path_for_batch",
    "load_batch_schema",
    "save_batch_schema",
    "summarize_schema",
    "_sub_sort_key",
    "ANSWER_SUPPORTED_EXTS",
    "build_answer_schema_parse_prompt",
    "build_dynamic_prompt_hint",
    "build_subbox_prompt",
    "extract_answer_source",
    "parse_schema_via_vlm",
    "stream_parse_schema_via_vlm",
    "_normalize_fill_answer",
    "_answers_equivalent",
    "get_effective_fill_answers",
    "format_answers_as_text",
    "_find_enclosing_choice_zone",
    "grade_page",
    "_fmt_num",
    "grade_batch",
    "export_scores_csv",
]
