# -*- coding: utf-8 -*-
"""填空答案等价性比对、单页/整批自动判分与成绩 CSV 导出。"""
from __future__ import annotations

import csv
import io
import json
import math
import re
import unicodedata
from pathlib import Path
from typing import Any

from engine.schema_io import (
    DEFAULT_SCORING,
    _clean_choice_letters,
    _clean_qno,
    _clean_sub_key,
    _now_str,
    _sub_sort_key,
    _to_float,
    normalize_schema,
    summarize_schema,
)

def _normalize_fill_answer(raw: str) -> str:
    s = unicodedata.normalize('NFKC', str(raw or '')).strip()
    if not s:
        return ''
    # 去掉公式外层美元符号以便与纯文本答案比对
    s = s.replace('$', '')
    # 剥离常见 LaTeX 字体/文本封装命令（如 \mathrm{m/s} -> m/s，\text{北} -> 北）
    s = re.sub(r'\\(?:mathrm|text|textbf|textit|rm|bf)\s*\{([^{}]*)\}', r'\1', s)
    s = re.sub(r'\\(?:left|right|quad|qquad)\b', '', s)
    # 简单分数 \frac{a}{b} / \dfrac{a}{b} -> a/b
    s = re.sub(r'\\d?frac\s*\{([^{}]+)\}\s*\{([^{}]+)\}', r'\1/\2', s)
    # 角度/摄氏度符号归一化
    s = re.sub(r'\^\s*\{\s*\\circ\s*\}|\^\s*\\circ|\\circ', '°', s)
    s = s.replace('℃', '°c').replace('°C', '°c')
    s = s.replace('×', '*').replace('·', '*').replace('\\times', '*').replace('\\cdot', '*')
    s = s.replace('÷', '/').replace('\\div', '/')
    s = s.replace('−', '-').replace('—', '-').replace('–', '-')
    s = s.replace('，', ',').replace('。', '.').replace('；', ';').replace('（', '(').replace('）', ')')
    s = re.sub(r'\s+', '', s)
    return s.lower()


def _try_parse_real(s: str) -> float | None:
    try:
        v = float(s)
        return v if math.isfinite(v) else None
    except ValueError:
        pass
    m = re.fullmatch(r'([+-]?\d+(?:\.\d+)?)/([+-]?\d+(?:\.\d+)?)', s)
    if m:
        num = float(m.group(1))
        den = float(m.group(2))
        if math.isfinite(num) and math.isfinite(den) and abs(den) > 1e-12:
            return num / den
    return None


def _answers_equivalent(student_raw: str, std_raw: str) -> bool:
    s_norm = _normalize_fill_answer(student_raw)
    if not s_norm:
        return False
    sf = _try_parse_real(s_norm)
    # 支持 | 分隔多组等价参考答案
    variants = [v.strip() for v in re.split(r'\s*\|\s*', str(std_raw or '')) if v.strip()]
    for v in variants:
        v_norm = _normalize_fill_answer(v)
        if not v_norm:
            continue
        if s_norm == v_norm:
            return True
        # 纯数值及简单分数等价（如 2.50 == 2.5 == 5/2 == \frac{5}{2}, +3 == 3）
        if sf is not None:
            vf = _try_parse_real(v_norm)
            if vf is not None and abs(sf - vf) <= 1e-6:
                return True
    return False


def get_effective_fill_answers(item: dict, fb_rec: dict | None = None) -> dict[str, dict[str, str]]:
    """合并原始 VLM 结构化转录与人工/局部重识别订正（answers_override）。"""
    base_ans = ((item.get('transcription') or {}).get('answers')) if isinstance(item.get('transcription'), dict) else None
    merged: dict[str, dict[str, str]] = {}
    if isinstance(base_ans, dict):
        for sub, blanks in base_ans.items():
            sub_k = str(sub)
            if isinstance(blanks, dict):
                merged[sub_k] = {str(bk): str(bv if bv is not None else '') for bk, bv in blanks.items()}
            else:
                merged[sub_k] = {'1': str(blanks if blanks is not None else '')}
    ov = (fb_rec or {}).get('answers_override')
    if isinstance(ov, dict):
        for sub, blanks in ov.items():
            sub_k = str(sub)
            if isinstance(blanks, dict):
                merged.setdefault(sub_k, {})
                for bk, bv in blanks.items():
                    merged[sub_k][str(bk)] = str(bv if bv is not None else '')
    return merged


def format_answers_as_text(answers: dict[str, dict[str, str]]) -> str:
    """将结构化 answers 字典格式化为可读多行文本（向后兼容旧 correction/导出展示）。"""
    lines = []
    for sub in sorted(answers.keys(), key=_sub_sort_key):
        blanks = answers[sub]
        if not isinstance(blanks, dict):
            lines.append(str(blanks))
            continue
        if blanks.get('舍弃') == '舍弃':
            prefix = '' if sub == '无小题号' else f'({sub}) '
            lines.append(f'{prefix}[含图舍弃]')
            continue
        ordered = sorted(blanks.items(), key=lambda kv: (int(kv[0]) if str(kv[0]).isdigit() else 999, str(kv[0])))
        vals = [str(v).strip() or '[空白]' for _, v in ordered]
        prefix = '' if sub == '无小题号' else f'({sub}) '
        lines.append(prefix + ' | '.join(vals))
    return '\n'.join(lines)


def _find_enclosing_choice_zone(item_box: list[float], choice_zones: list[tuple[int, list[float]]]) -> int | None:
    if not item_box or len(item_box) != 4 or not choice_zones:
        return None
    cx = (item_box[0] + item_box[2]) / 2.0
    cy = (item_box[1] + item_box[3]) / 2.0
    for zi, zb in choice_zones:
        if zb[0] - 8 <= cx <= zb[2] + 8 and zb[1] - 8 <= cy <= zb[3] + 8:
            return zi
    # 若中心略微越界，取交集面积最大的选择区
    best_zi, best_inter = None, 0.0
    for zi, zb in choice_zones:
        ix = max(0.0, min(item_box[2], zb[2]) - max(item_box[0], zb[0]))
        iy = max(0.0, min(item_box[3], zb[3]) - max(item_box[1], zb[1]))
        inter = ix * iy
        if inter > best_inter:
            best_inter = inter
            best_zi = zi
    return best_zi


def grade_page(page: dict, feedback_items: dict | None, schema: dict | None) -> dict:
    """对单页试卷执行自动判分，返回逐题/逐空得分与每个选择题大框（M1 cls=1）的边缘统计。"""
    fb_items = feedback_items if isinstance(feedback_items, dict) else {}
    pid = str(page.get('id') or '')

    # 提取学生姓名与学号
    stu_name = ''
    stu_sid = ''
    for it in page.get('items') or []:
        if it.get('kind') == 'identity':
            rec = fb_items.get(it.get('id') or '') or {}
            tr = it.get('transcription') if isinstance(it.get('transcription'), dict) else {}
            if rec.get('correction'):
                parts = re.split(r'[\s/|,，]+', str(rec['correction']).strip())
                if parts:
                    stu_name = parts[0]
                if len(parts) > 1:
                    stu_sid = parts[1]
            else:
                stu_name = str(tr.get('name') or '').strip()
                stu_sid = str(tr.get('sid') or '').strip()
            break

    if not schema:
        return {
            'has_schema': False,
            'page_id': pid,
            'page_name': str(page.get('name') or pid),
            'student_name': stu_name,
            'student_sid': stu_sid,
            'items': {},
            'choice_zones': [],
            'summary': {
                'choice_earned': 0.0,
                'choice_possible': 0.0,
                'fill_earned': 0.0,
                'fill_possible': 0.0,
                'total_earned': 0.0,
                'total_possible': 0.0,
                'choice_correct': 0,
                'choice_partial': 0,
                'choice_wrong': 0,
                'fill_correct': 0,
                'fill_partial': 0,
                'fill_wrong': 0,
                'pending_count': 0,
            },
        }

    norm = normalize_schema(schema)
    choices_cfg = norm.get('choices') or {}
    fills_cfg = norm.get('fills') or {}
    partial_ratio = float((norm.get('scoring') or {}).get('multi_choice_partial_ratio', 0.5))

    m1_choice_zones: list[tuple[int, list[float]]] = []
    for idx, b in enumerate(page.get('boxes') or []):
        if b.get('cls') == 1 and isinstance(b.get('box'), list) and len(b['box']) == 4:
            m1_choice_zones.append((idx, [float(v) for v in b['box']]))

    zone_stats: dict[int, dict[str, Any]] = {
        zi: {
            'zone_box_index': zi,
            'box': zb,
            'single_total': 0,
            'single_correct': 0,
            'single_wrong': 0,
            'single_earned': 0.0,
            'single_possible': 0.0,
            'multi_total': 0,
            'multi_correct': 0,
            'multi_partial': 0,
            'multi_wrong': 0,
            'multi_earned': 0.0,
            'multi_possible': 0.0,
            'total': 0,
            'correct': 0,
            'partial': 0,
            'wrong': 0,
            'earned': 0.0,
            'possible': 0.0,
        }
        for zi, zb in m1_choice_zones
    }

    item_grades: dict[str, dict] = {}
    choice_earned = choice_possible = 0.0
    fill_earned = fill_possible = 0.0
    c_ok = c_part = c_bad = 0
    f_ok = f_part = f_bad = pending_cnt = 0

    for it in page.get('items') or []:
        iid = str(it.get('id') or '')
        kind = it.get('kind')
        fb_rec = fb_items.get(iid) or {}
        if kind == 'choice':
            qno = _clean_qno(it.get('number'))
            spec = choices_cfg.get(qno)
            if not spec or not spec.get('answer'):
                continue
            std = _clean_choice_letters(spec['answer'])
            ctype = spec.get('type') or ('multi' if len(std) > 1 else 'single')
            full_sc = float(spec.get('score') or 0.0)
            part_sc = float(spec.get('partial_score') if spec.get('partial_score') is not None else round(full_sc * partial_ratio, 2))
            stu_raw = fb_rec.get('answer') if fb_rec.get('answer') is not None else (it.get('answer') or '')
            stu = _clean_choice_letters(stu_raw)

            manual = (fb_rec.get('manual_judges') or {}).get('choice')
            if isinstance(manual, dict) and manual.get('status') in ('correct', 'partial', 'wrong'):
                status = manual['status']
                earned = _to_float(manual.get('score'), full_sc if status == 'correct' else (part_sc if status == 'partial' else 0.0))
                is_manual = True
            else:
                is_manual = False
                if stu == std:
                    status = 'correct'
                    earned = full_sc
                elif ctype == 'multi' and stu and set(stu).issubset(set(std)) and len(stu) < len(std):
                    status = 'partial'
                    earned = part_sc
                else:
                    status = 'wrong'
                    earned = 0.0

            choice_earned += earned
            choice_possible += full_sc
            if status == 'correct':
                c_ok += 1
            elif status == 'partial':
                c_part += 1
            else:
                c_bad += 1

            zi = _find_enclosing_choice_zone(it.get('box') or [], m1_choice_zones)
            if zi is not None and zi in zone_stats:
                zs = zone_stats[zi]
                zs['total'] += 1
                zs['earned'] = round(zs['earned'] + earned, 2)
                zs['possible'] = round(zs['possible'] + full_sc, 2)
                if status == 'correct':
                    zs['correct'] += 1
                elif status == 'partial':
                    zs['partial'] += 1
                else:
                    zs['wrong'] += 1
                if ctype == 'multi':
                    zs['multi_total'] += 1
                    zs['multi_earned'] = round(zs['multi_earned'] + earned, 2)
                    zs['multi_possible'] = round(zs['multi_possible'] + full_sc, 2)
                    if status == 'correct':
                        zs['multi_correct'] += 1
                    elif status == 'partial':
                        zs['multi_partial'] += 1
                    else:
                        zs['multi_wrong'] += 1
                else:
                    zs['single_total'] += 1
                    zs['single_earned'] = round(zs['single_earned'] + earned, 2)
                    zs['single_possible'] = round(zs['single_possible'] + full_sc, 2)
                    if status == 'correct':
                        zs['single_correct'] += 1
                    else:
                        zs['single_wrong'] += 1

            item_grades[iid] = {
                'kind': 'choice',
                'number': qno,
                'type': ctype,
                'student': stu,
                'standard': std,
                'status': status,
                'earned': round(earned, 2),
                'possible': round(full_sc, 2),
                'partial_score': round(part_sc, 2) if ctype == 'multi' else 0.0,
                'manual': is_manual,
                'zone_box_index': zi,
            }

        elif kind == 'fill':
            tr = it.get('transcription') if isinstance(it.get('transcription'), dict) else {}
            qno = _clean_qno(tr.get('question_number') or it.get('number'))
            spec = fills_cfg.get(qno)
            if not spec:
                continue
            sub_specs = spec.get('sub_questions') or {}
            eff_answers = get_effective_fill_answers(it, fb_rec)
            manual_map = fb_rec.get('manual_judges') if isinstance(fb_rec.get('manual_judges'), dict) else {}

            blanks_out: dict[str, dict] = {}
            it_earned = 0.0
            it_possible = 0.0

            # 遍历所有卷面空位和配置空位的并集
            all_subs = sorted(set(eff_answers.keys()) | set(sub_specs.keys()), key=_sub_sort_key)
            for sub in all_subs:
                sq_spec = sub_specs.get(sub)
                stu_blanks = eff_answers.get(sub) or {}
                if sq_spec and sq_spec.get('discard_if_figure'):
                    blanks_out[f'{sub}:舍弃'] = {
                        'sub': sub,
                        'blank': '舍弃',
                        'status': 'discarded',
                        'earned': 0.0,
                        'possible': 0.0,
                        'student': '含图舍弃',
                        'standard': '含图舍弃',
                    }
                    continue
                if stu_blanks.get('舍弃') == '舍弃':
                    blanks_out[f'{sub}:舍弃'] = {
                        'sub': sub,
                        'blank': '舍弃',
                        'status': 'discarded',
                        'earned': 0.0,
                        'possible': 0.0,
                        'student': '含图舍弃',
                        'standard': '',
                    }
                    continue
                max_blanks = max(
                    int((sq_spec or {}).get('blanks') or 0),
                    len(stu_blanks),
                )
                blank_keys = sorted(
                    set(stu_blanks.keys()) | {str(k) for k in range(1, max_blanks + 1)},
                    key=lambda x: (int(x) if str(x).isdigit() else 999, str(x)),
                )
                for bk in blank_keys:
                    slot_key = f'{sub}:{bk}'
                    stu_val = str(stu_blanks.get(bk) or '').strip()
                    idx0 = int(bk) - 1 if str(bk).isdigit() and int(bk) >= 1 else -1
                    std_val = ''
                    full_sc = float(spec.get('score_per_blank') or 2.0)
                    has_std = False
                    if sq_spec and 0 <= idx0 < int(sq_spec.get('blanks') or 0):
                        has_std = True
                        ans_arr = sq_spec.get('answers') or []
                        sc_arr = sq_spec.get('scores') or []
                        std_val = str(ans_arr[idx0]).strip() if idx0 < len(ans_arr) else ''
                        full_sc = float(sc_arr[idx0]) if idx0 < len(sc_arr) else full_sc
                    if not has_std:
                        blanks_out[slot_key] = {
                            'sub': sub,
                            'blank': bk,
                            'status': 'unconfigured',
                            'earned': 0.0,
                            'possible': 0.0,
                            'student': stu_val,
                            'standard': '',
                        }
                        continue

                    manual = manual_map.get(slot_key)
                    if isinstance(manual, dict) and manual.get('status') in ('correct', 'wrong'):
                        status = manual['status']
                        default_m = full_sc if status == 'correct' else 0.0
                        earned = _to_float(manual.get('score'), default_m)
                        is_manual = True
                    else:
                        is_manual = False
                        if not std_val or std_val.startswith(('开放:', '主观:', '酌情:')):
                            status = 'pending'
                            earned = 0.0
                        elif stu_val == '看不清':
                            status = 'pending'
                            earned = 0.0
                        elif not stu_val:
                            status = 'wrong'
                            earned = 0.0
                        elif _answers_equivalent(stu_val, std_val):
                            status = 'correct'
                            earned = full_sc
                        else:
                            status = 'wrong'
                            earned = 0.0

                    it_earned += earned
                    it_possible += full_sc
                    fill_earned += earned
                    fill_possible += full_sc
                    if status == 'correct':
                        f_ok += 1
                    elif status == 'partial':
                        f_part += 1
                    elif status == 'pending':
                        pending_cnt += 1
                    else:
                        f_bad += 1

                    blanks_out[slot_key] = {
                        'sub': sub,
                        'blank': bk,
                        'status': status,
                        'earned': round(earned, 2),
                        'possible': round(full_sc, 2),
                        'student': stu_val,
                        'standard': std_val,
                        'manual': is_manual,
                    }

            item_grades[iid] = {
                'kind': 'fill',
                'number': qno,
                'earned': round(it_earned, 2),
                'possible': round(it_possible, 2),
                'blanks': blanks_out,
            }

    # 为每个有选择题的 M1 选择区生成紧凑边缘标签
    zones_out = []
    for zi, zs in zone_stats.items():
        if zs['total'] <= 0:
            continue
        segs = []
        if zs['single_total'] > 0:
            segs.append(f"单选 对{zs['single_correct']}错{zs['single_wrong']} ({_fmt_num(zs['single_earned'])}/{_fmt_num(zs['single_possible'])}分)")
        if zs['multi_total'] > 0:
            m_txt = f"多选 对{zs['multi_correct']}"
            if zs['multi_partial'] > 0:
                m_txt += f"漏{zs['multi_partial']}"
            m_txt += f"错{zs['multi_wrong']} ({_fmt_num(zs['multi_earned'])}/{_fmt_num(zs['multi_possible'])}分)"
            segs.append(m_txt)
        zs['label'] = ' · '.join(segs)
        zs['total_label'] = f"区得分 {_fmt_num(zs['earned'])}/{_fmt_num(zs['possible'])}"
        zones_out.append(zs)

    return {
        'has_schema': True,
        'page_id': pid,
        'page_name': str(page.get('name') or pid),
        'student_name': stu_name,
        'student_sid': stu_sid,
        'items': item_grades,
        'choice_zones': zones_out,
        'summary': {
            'choice_earned': round(choice_earned, 2),
            'choice_possible': round(choice_possible, 2),
            'fill_earned': round(fill_earned, 2),
            'fill_possible': round(fill_possible, 2),
            'total_earned': round(choice_earned + fill_earned, 2),
            'total_possible': round(choice_possible + fill_possible, 2),
            'choice_correct': c_ok,
            'choice_partial': c_part,
            'choice_wrong': c_bad,
            'fill_correct': f_ok,
            'fill_partial': f_part,
            'fill_wrong': f_bad,
            'pending_count': pending_cnt,
        },
    }


def _fmt_num(val: float) -> str:
    if abs(val - round(val)) < 1e-6:
        return str(int(round(val)))
    return f'{val:.1f}'.rstrip('0').rstrip('.')


def grade_batch(results: dict, feedback: dict | None, schema: dict | None) -> dict:
    """汇总整批次所有试卷页的自动判分结果。"""
    fb_items = (feedback or {}).get('items') if isinstance(feedback, dict) else {}
    pages_out = [grade_page(p, fb_items, schema) for p in (results.get('pages') or [])]
    totals = [p['summary']['total_earned'] for p in pages_out if p['has_schema']]
    avg_score = round(sum(totals) / len(totals), 2) if totals else 0.0
    max_score = round(max(totals), 2) if totals else 0.0
    min_score = round(min(totals), 2) if totals else 0.0
    return {
        'has_schema': bool(schema),
        'schema_summary': summarize_schema(schema),
        'page_count': len(pages_out),
        'average_score': avg_score,
        'max_score': max_score,
        'min_score': min_score,
        'pages': pages_out,
    }


def export_scores_csv(results: dict, feedback: dict | None, schema: dict | None) -> str:
    """导出带 UTF-8 BOM 的 Excel 友好成绩汇总 CSV 字符串。"""
    graded = grade_batch(results, feedback, schema)
    norm = normalize_schema(schema) if schema else None
    choice_qnos = sorted((norm.get('choices') or {}).keys(), key=lambda x: (int(x) if x.isdigit() else 9999, x)) if norm else []
    fill_qnos = sorted((norm.get('fills') or {}).keys(), key=lambda x: (int(x) if x.isdigit() else 9999, x)) if norm else []

    buf = io.StringIO()
    writer = csv.writer(buf)
    header = ['页码', '试卷文件名', '姓名', '学号', '选择题得分', '填空题得分', '总分', '满分', '待人工确认空数']
    for q in choice_qnos:
        header.append(f'选择{q}')
    for q in fill_qnos:
        header.append(f'大题{q}得分')
    writer.writerow(header)

    for gp in graded['pages']:
        s = gp['summary']
        by_choice: dict[str, dict] = {}
        by_fill: dict[str, float] = {}
        for ig in (gp.get('items') or {}).values():
            if ig.get('kind') == 'choice':
                by_choice[str(ig.get('number') or '')] = ig
            elif ig.get('kind') == 'fill':
                qn = str(ig.get('number') or '')
                by_fill[qn] = round(by_fill.get(qn, 0.0) + float(ig.get('earned') or 0.0), 2)
        row = [
            gp['page_id'],
            gp['page_name'],
            gp['student_name'],
            gp['student_sid'],
            _fmt_num(s['choice_earned']),
            _fmt_num(s['fill_earned']),
            _fmt_num(s['total_earned']),
            _fmt_num(s['total_possible']),
            s['pending_count'],
        ]
        for q in choice_qnos:
            ig = by_choice.get(q)
            if not ig:
                row.append('')
            else:
                mark = '✓' if ig['status'] == 'correct' else ('½' if ig['status'] == 'partial' else '✗')
                row.append(f"{ig['student'] or '-'}({mark}{_fmt_num(ig['earned'])})")
        for q in fill_qnos:
            row.append(_fmt_num(by_fill.get(q, 0.0)) if q in by_fill else '')
        writer.writerow(row)
    return '\ufeff' + buf.getvalue()
