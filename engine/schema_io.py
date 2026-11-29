# -*- coding: utf-8 -*-
"""试卷结构/标准答案（exam_schema.json）规范化、读写与摘要。"""
from __future__ import annotations

import json
import math
import re
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any

DEFAULT_SCORING = {
    'default_choice_single_score': 4.0,
    'default_choice_multi_score': 6.0,
    'multi_choice_partial_ratio': 0.5,
    'default_fill_blank_score': 2.0,
}


def _now_str() -> str:
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _to_float(val: Any, default: float) -> float:
    try:
        v = float(val)
        if math.isfinite(v) and v >= 0:
            return round(v, 4)
    except (TypeError, ValueError):
        pass
    return float(default)


def _clean_choice_letters(raw: Any) -> str:
    s = unicodedata.normalize('NFKC', str(raw or '')).upper()
    letters = sorted({ch for ch in s if ch in 'ABCDEFG'})
    return ''.join(letters)


def _clean_qno(raw: Any) -> str:
    s = unicodedata.normalize('NFKC', str(raw or '')).strip()
    m = re.search(r'\d+', s)
    return m.group(0) if m else s


def _clean_sub_key(raw: Any) -> str:
    s = unicodedata.normalize('NFKC', str(raw or '')).strip()
    if not s or s in ('无小题号', 'none', 'None'):
        return '无小题号'
    s = s.strip('()（）【】[] .、')
    return s or '无小题号'


def normalize_schema(raw: dict | None) -> dict:
    """将人工/AI/VLM 产出的试卷结构与标准答案规范化为统一 exam_schema.json 结构。"""
    src = raw if isinstance(raw, dict) else {}
    sc_in = src.get('scoring') if isinstance(src.get('scoring'), dict) else {}
    single_def = _to_float(sc_in.get('default_choice_single_score', src.get('default_choice_single_score')), DEFAULT_SCORING['default_choice_single_score'])
    multi_def = _to_float(sc_in.get('default_choice_multi_score', src.get('default_choice_multi_score')), DEFAULT_SCORING['default_choice_multi_score'])
    partial_ratio = _to_float(sc_in.get('multi_choice_partial_ratio', src.get('multi_choice_partial_ratio')), DEFAULT_SCORING['multi_choice_partial_ratio'])
    if partial_ratio > 1.0:
        partial_ratio = 0.5
    fill_def = _to_float(sc_in.get('default_fill_blank_score', src.get('default_fill_blank_score')), DEFAULT_SCORING['default_fill_blank_score'])

    choices_out: dict[str, dict] = {}
    raw_choices = src.get('choices')
    if isinstance(raw_choices, dict):
        for k, v in raw_choices.items():
            qno = _clean_qno(k)
            if not qno:
                continue
            if isinstance(v, str):
                ans = _clean_choice_letters(v)
                ctype = 'multi' if len(ans) > 1 else 'single'
                score = multi_def if ctype == 'multi' else single_def
                item = {'answer': ans, 'type': ctype, 'score': score}
                if ctype == 'multi':
                    item['partial_score'] = round(score * partial_ratio, 2)
                choices_out[qno] = item
            elif isinstance(v, dict):
                ans = _clean_choice_letters(v.get('answer') or v.get('ans') or '')
                raw_type = str(v.get('type') or '').strip().lower()
                if raw_type in ('multi', 'multiple', '多选', '多选题'):
                    ctype = 'multi'
                elif raw_type in ('single', '单选', '单选题'):
                    ctype = 'single'
                else:
                    ctype = 'multi' if len(ans) > 1 else 'single'
                score = _to_float(v.get('score'), multi_def if ctype == 'multi' else single_def)
                item = {'answer': ans, 'type': ctype, 'score': score}
                if ctype == 'multi':
                    if v.get('partial_score') is not None:
                        item['partial_score'] = _to_float(v.get('partial_score'), round(score * partial_ratio, 2))
                    else:
                        item['partial_score'] = round(score * partial_ratio, 2)
                choices_out[qno] = item
    elif isinstance(raw_choices, list):
        for entry in raw_choices:
            if not isinstance(entry, dict):
                continue
            qno = _clean_qno(entry.get('number') or entry.get('qno') or entry.get('id'))
            if not qno:
                continue
            ans = _clean_choice_letters(entry.get('answer') or entry.get('ans') or '')
            raw_type = str(entry.get('type') or '').strip().lower()
            ctype = 'multi' if (raw_type in ('multi', 'multiple', '多选', '多选题') or len(ans) > 1) else 'single'
            score = _to_float(entry.get('score'), multi_def if ctype == 'multi' else single_def)
            item = {'answer': ans, 'type': ctype, 'score': score}
            if ctype == 'multi':
                item['partial_score'] = _to_float(entry.get('partial_score'), round(score * partial_ratio, 2))
            choices_out[qno] = item

    fills_out: dict[str, dict] = {}
    raw_fills = src.get('fills')
    if isinstance(raw_fills, dict):
        for k, v in raw_fills.items():
            qno = _clean_qno(k)
            if not qno:
                continue
            f_entry: dict[str, Any] = {'score_per_blank': fill_def, 'sub_questions': {}}
            if isinstance(v, dict):
                spb = _to_float(v.get('score_per_blank', v.get('score')), fill_def)
                f_entry['score_per_blank'] = spb
                sub_src = v.get('sub_questions') if isinstance(v.get('sub_questions'), dict) else None
                if sub_src is None:
                    # 兼容简写：{"14": {"1": ["答案1", "答案2"], "2": ["答案3"]}}
                    sub_src = {sk: sv for sk, sv in v.items() if sk not in ('score_per_blank', 'score', 'title', 'note', 'question_number')}
                for sk, sv in (sub_src or {}).items():
                    sub_key = _clean_sub_key(sk)
                    if isinstance(sv, list):
                        ans_list = [str(x if x is not None else '').strip() for x in sv]
                        blanks_n = len(ans_list)
                        f_entry['sub_questions'][sub_key] = {
                            'blanks': blanks_n,
                            'answers': ans_list,
                            'scores': [spb] * blanks_n,
                            'discard_if_figure': False,
                        }
                    elif isinstance(sv, str):
                        sval = sv.strip()
                        if sval in ('舍弃', '含图舍弃'):
                            f_entry['sub_questions'][sub_key] = {
                                'blanks': 0,
                                'answers': [],
                                'scores': [],
                                'discard_if_figure': True,
                            }
                        else:
                            f_entry['sub_questions'][sub_key] = {
                                'blanks': 1,
                                'answers': [sval],
                                'scores': [spb],
                                'discard_if_figure': False,
                            }
                    elif isinstance(sv, dict):
                        discard = bool(sv.get('discard_if_figure') or sv.get('discard') or sv.get('舍弃'))
                        raw_ans = sv.get('answers')
                        if isinstance(raw_ans, dict):
                            ordered = sorted(raw_ans.items(), key=lambda kv: (int(kv[0]) if str(kv[0]).isdigit() else 999, str(kv[0])))
                            ans_list = [str(val if val is not None else '').strip() for _, val in ordered]
                        elif isinstance(raw_ans, list):
                            ans_list = [str(x if x is not None else '').strip() for x in raw_ans]
                        elif raw_ans is not None:
                            ans_list = [str(raw_ans).strip()]
                        else:
                            ans_list = []
                        blanks_n = int(sv.get('blanks') or len(ans_list) or (0 if discard else 1))
                        if not discard and len(ans_list) < blanks_n:
                            ans_list.extend([''] * (blanks_n - len(ans_list)))
                        raw_scores = sv.get('scores')
                        if isinstance(raw_scores, list) and raw_scores:
                            scores_list = [_to_float(x, spb) for x in raw_scores]
                            while len(scores_list) < blanks_n:
                                scores_list.append(spb)
                        else:
                            one_sc = _to_float(sv.get('score'), spb)
                            scores_list = [one_sc] * blanks_n
                        f_entry['sub_questions'][sub_key] = {
                            'blanks': 0 if discard else blanks_n,
                            'answers': [] if discard else ans_list[:blanks_n],
                            'scores': [] if discard else scores_list[:blanks_n],
                            'discard_if_figure': discard,
                        }
            elif isinstance(v, list):
                ans_list = [str(x if x is not None else '').strip() for x in v]
                f_entry['sub_questions']['无小题号'] = {
                    'blanks': len(ans_list),
                    'answers': ans_list,
                    'scores': [fill_def] * len(ans_list),
                    'discard_if_figure': False,
                }
            if f_entry['sub_questions']:
                fills_out[qno] = f_entry

    return {
        'version': 1,
        'title': str(src.get('title') or '').strip(),
        'subject': str(src.get('subject') or '').strip(),
        'source_file': str(src.get('source_file') or '').strip(),
        'updated_at': str(src.get('updated_at') or _now_str()),
        'scoring': {
            'default_choice_single_score': single_def,
            'default_choice_multi_score': multi_def,
            'multi_choice_partial_ratio': partial_ratio,
            'default_fill_blank_score': fill_def,
        },
        'choices': choices_out,
        'fills': fills_out,
    }


def schema_path_for_batch(batch_dir: Path) -> Path:
    return Path(batch_dir) / 'exam_schema.json'


def load_batch_schema(batch_dir: Path | None) -> dict | None:
    if not batch_dir:
        return None
    base = Path(batch_dir)
    for cand in (base / 'exam_schema.json', base.parent / 'exam_schema.json'):
        if cand.is_file():
            try:
                raw = json.loads(cand.read_text(encoding='utf-8'))
                if isinstance(raw, dict):
                    return normalize_schema(raw)
            except Exception:
                return None
    return None


def save_batch_schema(batch_dir: Path, raw_schema: dict) -> dict:
    norm = normalize_schema(raw_schema)
    norm['updated_at'] = _now_str()
    p = schema_path_for_batch(batch_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix('.json.writing')
    tmp.write_text(json.dumps(norm, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(p)
    return norm


def summarize_schema(schema: dict | None) -> dict:
    if not schema:
        return {
            'configured': False,
            'choice_count': 0,
            'single_count': 0,
            'multi_count': 0,
            'fill_question_count': 0,
            'fill_blank_count': 0,
            'total_possible_score': 0.0,
            'multi_choice_partial_ratio': DEFAULT_SCORING['multi_choice_partial_ratio'],
            'title': '',
        }
    norm = normalize_schema(schema)
    choices = norm.get('choices') or {}
    fills = norm.get('fills') or {}
    single_n = sum(1 for c in choices.values() if c.get('type') != 'multi')
    multi_n = sum(1 for c in choices.values() if c.get('type') == 'multi')
    choice_score = sum(float(c.get('score') or 0) for c in choices.values())
    fill_blanks = 0
    fill_score = 0.0
    for f in fills.values():
        for sq in (f.get('sub_questions') or {}).values():
            if sq.get('discard_if_figure'):
                continue
            b = int(sq.get('blanks') or 0)
            fill_blanks += b
            scores = sq.get('scores') or []
            fill_score += sum(float(s) for s in scores[:b]) if scores else b * float(f.get('score_per_blank') or 2.0)
    return {
        'configured': bool(choices or fills),
        'title': norm.get('title') or '',
        'subject': norm.get('subject') or '',
        'source_file': norm.get('source_file') or '',
        'updated_at': norm.get('updated_at') or '',
        'choice_count': len(choices),
        'single_count': single_n,
        'multi_count': multi_n,
        'fill_question_count': len(fills),
        'fill_blank_count': fill_blanks,
        'total_possible_score': round(choice_score + fill_score, 2),
        'multi_choice_partial_ratio': float((norm.get('scoring') or {}).get('multi_choice_partial_ratio', 0.5)),
    }


def _sub_sort_key(sub: str) -> tuple:
    s = str(sub or '')
    if s == '无小题号':
        return (9999, (), s)
    parts = re.findall(r'\d+', s)
    if parts:
        return (0, tuple(int(x) for x in parts[:4]), s)
    return (1, (), s)
