# -*- coding: utf-8 -*-
"""动态防幻觉 VLM 提示词生成、答案 PDF/图片提取与 VLM 结构解析。"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

from PIL import Image

from engine.schema_io import _clean_qno, _now_str, _sub_sort_key, normalize_schema

ANSWER_SUPPORTED_EXTS = (
    '.pdf', '.doc', '.docx',
    '.png', '.jpg', '.jpeg', '.bmp', '.webp',
    '.txt', '.md', '.json', '.csv',
)
_WORD_MEDIA_IMG_EXTS = {'.png', '.jpg', '.jpeg', '.bmp', '.webp', '.gif', '.tif', '.tiff'}

def build_dynamic_prompt_hint(grid_items: list[dict], schema: dict | None) -> str:
    """为当前拼图生成动态结构约束提示词。

    【安全红线】：只输出大题号、小题号、空位数量、含图舍弃标记，绝不包含任何标准答案文本！
    """
    if not schema:
        return ''
    fills = (schema.get('fills') or {}) if isinstance(schema, dict) else {}
    if not fills:
        return ''
    lines = []
    for item in grid_items:
        if item.get('kind') != 'fill':
            continue
        qno = _clean_qno(item.get('number'))
        if not qno or qno not in fills:
            continue
        spec = fills[qno]
        sub_qs = spec.get('sub_questions') or {}
        if not sub_qs:
            continue
        parts = []
        for sk in sorted(sub_qs.keys(), key=_sub_sort_key):
            sq = sub_qs[sk]
            lbl = '无小题号' if sk == '无小题号' else f'小题"{sk}"'
            if sq.get('discard_if_figure'):
                parts.append(f'{lbl}含图需固定输出{{"舍弃":"舍弃"}}')
            else:
                bn = int(sq.get('blanks') or 1)
                parts.append(f'{lbl}共{bn}空')
        if parts:
            lines.append(f'- 图块 {item["id"]}（推测大题号 {qno}）：预期卷面结构为 {"，".join(parts)}。')
    if not lines:
        return ''
    return (
        '\n【试卷结构先验约束（仅提供空位布局参考，不含任何参考答案；若图块卷面与结构不符请以图块真实印刷与笔迹为准）】\n'
        + '\n'.join(lines)
        + '\n请严格按实际卷面手写内容忠实转录，不要凭结构提示编造未作答内容；空白处必须输出空字符串""。'
    )


def build_subbox_prompt(question_number: str, targets: list[dict]) -> str:
    """生成大框真子集小框的精准局部重识别提示词（支持单空与几何连续多空，绝不传入标准答案）。"""
    q_label = f'第 {question_number} 题' if question_number else '当前填空题'
    if len(targets) <= 1:
        t = targets[0] if targets else {'sub': '无小题号', 'blank': '1'}
        sub_desc = '' if t.get('sub') in ('', '无小题号', None) else f'第({t["sub"]})小题 '
        blank_desc = f'第 {t.get("blank") or "1"} 空'
        return (
            f'你是答题卡高精度局部转录工具，不解题、不纠错、不评分。\n'
            f'这张裁剪图来自{q_label}的局部手写区域，只对应唯一的 1 个空位（{sub_desc}{blank_desc}）。\n'
            '请严格遵守以下规则：\n'
            '1. 只转录这一处最终有效的学生手写答案；明确划掉/涂黑删除的旧字不要进入结果，不要与新字拼接。\n'
            '2. 忠实保留学生的错别字、错误数字、正负号和单位，不按常识改正；未写完不续写。\n'
            '3. 公式用合法 LaTeX 并以单个美元符号包围（如 $...$），JSON 字符串内每个反斜杠必须双写（例如 \\\\frac{1}{2}）。\n'
            '4. 若确认空白或仅划掉未重写，返回 ""；若笔迹确实无法辨认，返回 "看不清"。\n'
            '只返回一个合法 JSON 对象：{"text": "最终手写答案"}，不要输出任何额外解释。'
        )

    slot_lines = []
    example_map = {}
    for idx, t in enumerate(targets, 1):
        sub = str(t.get('sub') or '无小题号')
        blank = str(t.get('blank') or '1')
        key = f'{sub}:{blank}'
        sub_txt = '无小题号' if sub == '无小题号' else f'({sub})'
        slot_lines.append(f'{idx}. 键 "{key}" -> {sub_txt} 第 {blank} 空')
        example_map[key] = '...'
    return (
        f'你是答题卡高精度局部转录工具，不解题、不纠错、不评分。\n'
        f'这张局部裁剪图来自{q_label}，按从上到下、从左到右的几何连续顺序，恰好包含以下 {len(targets)} 个已知空位（图内已包含对应印刷小题号）：\n'
        + '\n'.join(slot_lines)
        + '\n请严格遵守以下规则：\n'
        '1. 严格按上述给定键名逐一对应转录每个空位的最终有效手写答案，绝不合并空位、不漏空、不错位，也不新增或遗漏任何键。\n'
        '2. 明确划掉/涂黑删除的旧字不进入结果；忠实保留学生的错别字、错误数字、正负号与单位，绝不按常识纠错。\n'
        '3. 公式用合法 LaTeX 并以单个美元符号包围（如 $...$），JSON 字符串中反斜杠必须双写（如 \\\\frac{a}{b}）。\n'
        '4. 真正空白输出 ""；无法辨认输出 "看不清"；印刷小题号和题干不作为学生答案。\n'
        '只返回一个合法 JSON 对象，格式严格为：'
        + json.dumps({'values': example_map}, ensure_ascii=False)
        + '，不要输出任何额外说明。'
    )


def _render_pdf_to_images_and_text(
    pdf_path: Path,
    dest: Path,
    max_pages: int = 16,
    dpi: int = 170,
) -> tuple[int, list[str], list[str]]:
    """使用 PyMuPDF 将 PDF 高清渲染为 PNG 页图并提取文字层。"""
    import fitz  # PyMuPDF

    images: list[str] = []
    text_parts: list[str] = []
    doc = fitz.open(str(pdf_path))
    try:
        page_count = len(doc)
        zoom = dpi / 72.0
        mat = fitz.Matrix(zoom, zoom)
        for idx in range(min(page_count, max_pages)):
            page = doc.load_page(idx)
            txt = (page.get_text('text') or '').strip()
            if txt:
                text_parts.append(f'--- 第 {idx + 1} 页文本 ---\n{txt}')
            pix = page.get_pixmap(matrix=mat, alpha=False)
            im = Image.frombytes('RGB', [pix.width, pix.height], pix.samples)
            if max(im.width, im.height) > 1800:
                im.thumbnail((1800, 1800), Image.Resampling.LANCZOS)
            img_path = dest / f'page_{idx + 1:02d}.png'
            im.save(img_path, format='PNG', optimize=True)
            im.close()
            images.append(str(img_path))
    finally:
        doc.close()
    return page_count, images, text_parts


def _find_libreoffice_exe() -> str | None:
    """探测本机 LibreOffice (soffice) 可执行文件路径。"""
    for name in ('soffice', 'libreoffice'):
        found = shutil.which(name)
        if found:
            return found
    if os.name == 'nt':
        candidates = (
            Path(os.environ.get('PROGRAMFILES', r'C:\Program Files')) / 'LibreOffice' / 'program' / 'soffice.exe',
            Path(os.environ.get('PROGRAMFILES(X86)', r'C:\Program Files (x86)')) / 'LibreOffice' / 'program' / 'soffice.exe',
        )
        for p in candidates:
            if p.is_file():
                return str(p)
    return None


def _convert_word_via_office_com(src_path: Path, out_pdf: Path, timeout: float = 45.0) -> tuple[bool, str]:
    """Windows 下优先尝试 Microsoft Word / WPS Office COM 无损导出 PDF（完整保留理科公式与排版）。"""
    if os.name != 'nt':
        return False, ''
    ps_exe = shutil.which('powershell') or shutil.which('pwsh')
    if not ps_exe:
        return False, ''
    ps_script = r"""
$ErrorActionPreference = 'Stop'
$src = $env:AGY_WORD_SRC
$dst = $env:AGY_WORD_PDF
$progIds = @('Word.Application', 'KWPS.Application', 'wps.Application')
foreach ($pidName in $progIds) {
  $app = $null
  $doc = $null
  try {
    $app = New-Object -ComObject $pidName
    try { $app.Visible = $false } catch {}
    try { $app.DisplayAlerts = 0 } catch {}
    $doc = $app.Documents.Open($src, $false, $true)
    try {
      $doc.ExportAsFixedFormat($dst, 17)
    } catch {
      try {
        $doc.SaveAs2($dst, 17)
      } catch {
        $doc.SaveAs($dst, 17)
      }
    }
    if ((Test-Path -LiteralPath $dst) -and ((Get-Item -LiteralPath $dst).Length -gt 100)) {
      Write-Output ("OK:" + $pidName)
      exit 0
    }
  } catch {
    # 尝试下一个 COM ProgID
  } finally {
    if ($doc -ne $null) { try { $doc.Close($false) } catch {} }
    if ($app -ne $null) { try { $app.Quit() } catch {} }
  }
}
exit 1
"""
    env = dict(os.environ, AGY_WORD_SRC=str(src_path.resolve()), AGY_WORD_PDF=str(out_pdf.resolve()))
    creationflags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0
    try:
        proc = subprocess.run(
            [ps_exe, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-Command', ps_script],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            creationflags=creationflags,
        )
        if proc.returncode == 0 and out_pdf.is_file() and out_pdf.stat().st_size > 100:
            out_line = (proc.stdout or '').strip().splitlines()
            tag = out_line[-1].strip() if out_line else ''
            if 'WPS' in tag.upper():
                return True, 'wps_com'
            return True, 'word_com'
    except Exception:
        pass
    return False, ''


def _convert_word_via_libreoffice(src_path: Path, out_pdf: Path, timeout: float = 45.0) -> tuple[bool, str]:
    """使用 LibreOffice headless 将 .doc / .docx 无损转换为 PDF。"""
    soffice = _find_libreoffice_exe()
    if not soffice:
        return False, ''
    creationflags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0
    with tempfile.TemporaryDirectory(prefix='agy_lo_') as tmp_dir:
        tmp_p = Path(tmp_dir)
        profile_uri = (tmp_p / 'profile').resolve().as_uri()
        try:
            proc = subprocess.run(
                [
                    soffice,
                    '--headless',
                    '--nologo',
                    '--nodefault',
                    '--nofirststartwizard',
                    f'-env:UserInstallation={profile_uri}',
                    '--convert-to', 'pdf',
                    '--outdir', str(tmp_p),
                    str(src_path.resolve()),
                ],
                capture_output=True,
                text=True,
                timeout=timeout,
                creationflags=creationflags,
            )
            if proc.returncode == 0:
                candidate = tmp_p / (src_path.stem + '.pdf')
                if not candidate.is_file():
                    pdfs = sorted(tmp_p.glob('*.pdf'))
                    candidate = pdfs[0] if pdfs else candidate
                if candidate.is_file() and candidate.stat().st_size > 100:
                    shutil.move(str(candidate), str(out_pdf))
                    return True, 'libreoffice'
        except Exception:
            pass
    return False, ''


def _convert_word_to_pdf(
    src_path: Path,
    out_pdf: Path,
    *,
    allow_com: bool = True,
    allow_libreoffice: bool = True,
) -> tuple[bool, str]:
    """按优先级检测本机 Word/WPS COM 或 LibreOffice，将 .doc/.docx 无损转为 PDF。"""
    if allow_com:
        ok, method = _convert_word_via_office_com(src_path, out_pdf)
        if ok:
            return True, method
    if allow_libreoffice:
        ok, method = _convert_word_via_libreoffice(src_path, out_pdf)
        if ok:
            return True, method
    return False, ''


def _local_tag(tag: str) -> str:
    return tag.rsplit('}', 1)[-1] if '}' in tag else tag


def _omml_to_text(node: ET.Element) -> str:
    """将 Word OMML 公式节点（m:oMath / m:f / m:sSup / m:sSub / m:rad）轻量还原为可读 LaTeX 风格文本。"""
    lname = _local_tag(node.tag)
    if lname == 't':
        return node.text or ''
    if lname == 'f':
        num = ''.join(_omml_to_text(c) for c in node if _local_tag(c.tag) == 'num').strip()
        den = ''.join(_omml_to_text(c) for c in node if _local_tag(c.tag) == 'den').strip()
        return f'\\frac{{{num}}}{{{den}}}' if (num or den) else ''
    if lname == 'sSup':
        base = ''.join(_omml_to_text(c) for c in node if _local_tag(c.tag) == 'e').strip()
        sup = ''.join(_omml_to_text(c) for c in node if _local_tag(c.tag) == 'sup').strip()
        return f'{base}^{{{sup}}}' if sup else base
    if lname == 'sSub':
        base = ''.join(_omml_to_text(c) for c in node if _local_tag(c.tag) == 'e').strip()
        sub = ''.join(_omml_to_text(c) for c in node if _local_tag(c.tag) == 'sub').strip()
        return f'{base}_{{{sub}}}' if sub else base
    if lname == 'sSubSup':
        base = ''.join(_omml_to_text(c) for c in node if _local_tag(c.tag) == 'e').strip()
        sub = ''.join(_omml_to_text(c) for c in node if _local_tag(c.tag) == 'sub').strip()
        sup = ''.join(_omml_to_text(c) for c in node if _local_tag(c.tag) == 'sup').strip()
        return f'{base}_{{{sub}}}^{{{sup}}}'
    if lname == 'rad':
        deg = ''.join(_omml_to_text(c) for c in node if _local_tag(c.tag) == 'deg').strip()
        body = ''.join(_omml_to_text(c) for c in node if _local_tag(c.tag) == 'e').strip()
        return f'\\sqrt[{deg}]{{{body}}}' if deg else f'\\sqrt{{{body}}}'
    if lname == 'd':
        inner = ''.join(_omml_to_text(c) for c in node if _local_tag(c.tag) == 'e').strip()
        return f'({inner})' if inner else ''
    return ''.join(_omml_to_text(c) for c in node)


def _extract_docx_paragraph_text(p_elem: ET.Element) -> str:
    """按顺序提取 Word 段落（w:p）中的正文、换行、制表符与 OMML 公式。"""
    parts: list[str] = []

    def _walk(el: ET.Element) -> None:
        lname = _local_tag(el.tag)
        if lname in ('oMath', 'oMathPara'):
            formula = _omml_to_text(el).strip()
            if formula:
                parts.append(f'${formula}$')
            return
        if lname == 't':
            if el.text:
                parts.append(el.text)
            return
        if lname == 'tab':
            parts.append('\t')
            return
        if lname in ('br', 'cr'):
            parts.append('\n')
            return
        for child in el:
            _walk(child)

    _walk(p_elem)
    return ''.join(parts).strip()


def _extract_docx_xml_fallback(
    docx_path: Path,
    dest: Path,
    max_images: int = 12,
) -> tuple[list[str], list[str]]:
    """无 Office/LibreOffice 环境下纯标准库解析 .docx（提取段落、表格、OMML 公式与 word/media/* 内嵌图片）。"""
    text_lines: list[str] = []
    images: list[str] = []

    with zipfile.ZipFile(docx_path, 'r') as zf:
        names = zf.namelist()
        if 'word/document.xml' in names:
            xml_bytes = zf.read('word/document.xml')
            root = ET.fromstring(xml_bytes)
            body = None
            for el in root:
                if _local_tag(el.tag) == 'body':
                    body = el
                    break
            container = body if body is not None else root
            for block in container:
                btag = _local_tag(block.tag)
                if btag == 'p':
                    line = _extract_docx_paragraph_text(block)
                    if line:
                        text_lines.append(line)
                elif btag == 'tbl':
                    for tr in block:
                        if _local_tag(tr.tag) != 'tr':
                            continue
                        cells: list[str] = []
                        for tc in tr:
                            if _local_tag(tc.tag) != 'tc':
                                continue
                            c_lines = [
                                _extract_docx_paragraph_text(p)
                                for p in tc
                                if _local_tag(p.tag) == 'p'
                            ]
                            c_txt = ' '.join(x for x in c_lines if x).strip()
                            cells.append(c_txt)
                        if any(cells):
                            text_lines.append(' | '.join(cells))

        # 提取 word/media/* 内嵌图片（含公式截图/扫描答案图），过滤极小装饰图标
        media_names = sorted(
            n for n in names
            if n.lower().startswith('word/media/')
            and not n.endswith('/')
            and Path(n).suffix.lower() in _WORD_MEDIA_IMG_EXTS
        )
        img_idx = 0
        for mname in media_names:
            if img_idx >= max_images:
                break
            try:
                raw = zf.read(mname)
                if not raw:
                    continue
                with Image.open(io.BytesIO(raw)) as im_raw:
                    if min(im_raw.width, im_raw.height) < 24:
                        continue
                    im = im_raw.convert('RGB')
                    if max(im.width, im.height) > 2000:
                        im.thumbnail((2000, 2000), Image.Resampling.LANCZOS)
                    img_idx += 1
                    out_p = dest / f'media_{img_idx:02d}.png'
                    im.save(out_p, format='PNG', optimize=True)
                    im.close()
                    images.append(str(out_p))
            except Exception:
                continue

    text_parts = ['\n'.join(text_lines)] if text_lines else []
    return images, text_parts


def _try_extract_text_like_doc(doc_path: Path) -> str:
    """兼容部分题库网站导出为 HTML/XML/RTF 但后缀命名为 .doc 的答案文件。"""
    raw = doc_path.read_bytes()
    head = raw[:512].lstrip().lower()
    if head.startswith((b'<html', b'<!doctype', b'<?xml', b'<w:worddocument')):
        txt = raw.decode('utf-8', errors='ignore')
        if not txt.strip() or txt.count('\ufffd') > len(txt) * 0.15:
            txt = raw.decode('gb18030', errors='ignore')
        txt = re.sub(r'(?is)<(script|style)[^>]*>.*?</\1>', ' ', txt)
        txt = re.sub(r'(?i)<(br|/p|/div|/tr|/li)[^>]*>', '\n', txt)
        txt = re.sub(r'<[^>]+>', ' ', txt)
        txt = re.sub(r'[ \t]+', ' ', txt)
        txt = re.sub(r'\n{3,}', '\n\n', txt).strip()
        return txt
    return ''


def extract_answer_source(
    source_path: Path,
    out_dir: Path,
    max_pages: int = 16,
    dpi: int = 170,
    *,
    word_converter=None,
) -> dict:
    """将答案 PDF / Word(.doc/.docx) / 图片 / 文本规范化提取到批次 answer_source/ 目录，供 AI 帮手或 VLM 解析。"""
    src = Path(source_path)
    if not src.is_file():
        raise FileNotFoundError(f'答案源文件不存在：{src}')
    dest = Path(out_dir)
    dest.mkdir(parents=True, exist_ok=True)
    ext = src.suffix.lower()
    copied = dest / ('source' + ext)
    if src.resolve() != copied.resolve():
        shutil.copy2(src, copied)

    images: list[str] = []
    text_parts: list[str] = []
    page_count = 0
    conversion_method = ''

    if ext == '.pdf':
        page_count, images, text_parts = _render_pdf_to_images_and_text(copied, dest, max_pages=max_pages, dpi=dpi)
        conversion_method = 'pdf_native'
    elif ext in ('.doc', '.docx'):
        conv_pdf = dest / 'converted_word.pdf'
        converter_fn = word_converter or _convert_word_to_pdf
        converted_ok, method = converter_fn(copied, conv_pdf)
        if converted_ok and conv_pdf.is_file() and conv_pdf.stat().st_size > 100:
            page_count, images, text_parts = _render_pdf_to_images_and_text(
                conv_pdf, dest, max_pages=max_pages, dpi=dpi
            )
            conversion_method = method or 'word_pdf'
        else:
            is_zip_docx = zipfile.is_zipfile(copied)
            if ext == '.docx' or is_zip_docx:
                images, text_parts = _extract_docx_xml_fallback(copied, dest, max_images=min(max_pages, 12))
                if not images and not text_parts:
                    raise ValueError(f'未能从 Word 文档中提取到正文或图片：{src.name}')
                page_count = max(1, len(images))
                conversion_method = 'docx_xml_fallback'
            else:
                html_txt = _try_extract_text_like_doc(copied)
                if html_txt:
                    text_parts.append(html_txt)
                    page_count = 1
                    conversion_method = 'doc_html_fallback'
                else:
                    raise ValueError(
                        '本机未检测到 Microsoft Word、WPS Office 或 LibreOffice，无法直接解析旧版 .doc 二进制文档；'
                        '请安装 WPS/Office，或将文件另存为 .docx / .pdf 后再拖入。'
                    )
    elif ext in ('.png', '.jpg', '.jpeg', '.bmp', '.webp'):
        im = Image.open(copied).convert('RGB')
        if max(im.width, im.height) > 2000:
            im.thumbnail((2000, 2000), Image.Resampling.LANCZOS)
        img_path = dest / 'page_01.png'
        im.save(img_path, format='PNG', optimize=True)
        im.close()
        images.append(str(img_path))
        page_count = 1
        conversion_method = 'image_native'
    elif ext in ('.txt', '.md', '.json', '.csv'):
        txt = copied.read_text(encoding='utf-8-sig', errors='ignore').strip()
        if txt:
            text_parts.append(txt)
        page_count = 1
        conversion_method = 'text_native'
    else:
        raise ValueError(f'暂不支持该答案文件类型：{ext}（支持 PDF / Word(.doc/.docx) / 图片 / TXT / JSON）')

    full_text = '\n\n'.join(text_parts)
    if full_text:
        (dest / 'extracted_text.txt').write_text(full_text, encoding='utf-8')
    manifest = {
        'source_name': src.name,
        'source_copy': str(copied),
        'ext': ext,
        'conversion_method': conversion_method,
        'page_count': page_count,
        'rendered_images': images,
        'text_length': len(full_text),
        'text_preview': full_text[:1200],
        'extracted_text_file': str(dest / 'extracted_text.txt') if full_text else '',
        'created_at': _now_str(),
    }
    (dest / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    return manifest


def build_answer_schema_parse_prompt(
    manifest: dict | None = None,
    *,
    subject: str = '',
    title: str = '',
) -> str:
    """生成高精度的试卷标准答案解析提示词（供直连与流式 VLM 解析共用，与手写转录及 0/1 判分引擎严格对齐）。"""
    prompt = (
        '你是高精度的中小学/理科试卷标准答案与结构化解析引擎。请根据提供的参考答案页面（图片与提取文本），'
        '完整、准确地整理并输出严格合法的 JSON 对象 exam_schema，供自动判分引擎直接比对学生手写转录结果。\n'
        '返回格式必须严格遵守以下 Schema：\n'
        '{\n'
        '  "title": "试卷标题（没有可留空）",\n'
        '  "subject": "学科名（如 物理 / 数学 / 化学）",\n'
        '  "scoring": {\n'
        '    "default_choice_single_score": 3,\n'
        '    "default_choice_multi_score": 4,\n'
        '    "multi_choice_partial_ratio": 0.5,\n'
        '    "default_fill_blank_score": 1\n'
        '  },\n'
        '  "choices": {\n'
        '    "1": {"answer": "A", "type": "single", "score": 3},\n'
        '    "11": {"answer": "BD", "type": "multi", "score": 4, "partial_score": 2}\n'
        '  },\n'
        '  "fills": {\n'
        '    "13": {\n'
        '      "score_per_blank": 1,\n'
        '      "sub_questions": {\n'
        '        "无小题号": {"blanks": 2, "answers": ["运动", "静止"], "scores": [1, 1], "discard_if_figure": false}\n'
        '      }\n'
        '    },\n'
        '    "20": {\n'
        '      "score_per_blank": 2,\n'
        '      "sub_questions": {\n'
        '        "1": {"blanks": 2, "answers": ["2.5 | 5/2", "变大"], "scores": [2, 2], "discard_if_figure": false},\n'
        '        "2": {"blanks": 1, "answers": ["开放:合理即可"], "scores": [2], "discard_if_figure": false},\n'
        '        "3": {"blanks": 0, "answers": [], "scores": [], "discard_if_figure": true}\n'
        '      }\n'
        '    }\n'
        '  }\n'
        '}\n'
        '【必须严格遵守的解析规则】\n'
        '1. 【图文交叉校验与完整性】：同时提供图片与 PDF 文本时，以图片视觉印刷内容为准（防止 PDF 文字层公式乱码或丢符号），结合文本互相校验；跨页题目必须合并完整，严禁漏题、跳号或凭空编造未出现的题号。\n'
        '2. 【真实分值提取】：先读取原卷各题型真实分值填入 scoring 与每题 score / score_per_blank / scores（如每空 1 分或每空 2 分），切勿盲目套用示例中的默认数字。\n'
        '3. 【选择题规范】：键名用纯数字字符串（如 "1"、"12"，不含“第”“题”“.”）；answer 只含去重且按字母升序拼接的大写选项字母（如 "A"、"BD"，严禁含逗号/顿号/空格）；单字母标 type="single"，多字母标 type="multi"；多选题漏选分 partial_score 优先按原卷明确标明分值，未标明则默认取 score 的一半（0.5）。\n'
        '4. 【填空/实验题严格逐空 0/1 结构】：\n'
        '   - 大题号用纯数字字符串（如 "13"、"20"）；无 (1)(2) 子问层时小题号固定为 "无小题号"，有子问层时提取纯编号 "1"、"2"、"4.1"（严禁保留括号或圆圈）。\n'
        '   - 同一小题包含多个独立填空（如原答案用分号、顿号、空格或横线并列多个空）时，必须拆成数组多个槽位（blanks 等于槽位数，且 answers 与 scores 长度严格等于 blanks），绝不可把两个独立空合并成一条 " | "。\n'
        '   - 同一空位存在多种等价写法时（如分数/小数、带或不带单位、同义简写），用 " | " 分隔放入该空位字符串中，例如 "2.5 | 5/2"、"340 | 340m/s"、"匀速直线 | 匀速直线运动"。\n'
        '5. 【去噪提纯（严禁混入解析废话）】：只提取最终得分点答案文本！必须剥离“【解析】”“【详解】”“【答案】”“答：”“(每空1分)”“(2分)”“评分标准：”等过程讲解与标注，保证与学生手写转录纯文本可直接比对。\n'
        '6. 【开放空与作图题特殊标记】：\n'
        '   - 若某空参考答案为“合理即可 / 言之有理即可 / 略 / 答案不唯一 / 酌情给分”等开放主观空，答案必须以 "开放:" 开头（如 "开放:合理即可"），以便系统自动标为待人工核对而非误判 0 分。\n'
        '   - 若某小题或整题为画图/作图/连线/画电路图/画光路图/描点连线等非纯文本题，必须设 "discard_if_figure": true, "blanks": 0, "answers": [], "scores": []。\n'
        '   - 纯大型解答/计算过程题若无明确填空空位，可不强行塞入 fills（若其中含明确填空小问则只提取填空小问）。\n'
        '7. 【公式与纯文本格式对齐】：普通数字、汉字、字母、比值（如 "3:4"、"3.25"、"响度"）直接写纯文本，不要画蛇添足套 $...$；分数、根号、上标下标、希腊字母、物理化学公式使用合法 LaTeX `$...$`，且 JSON 字符串中所有反斜杠必须双写（如 "$\\\\frac{3}{4}$"、"$2\\\\times 10^8$"）。\n'
        '8. 【纯净输出】：只返回一个合法 JSON 对象，严禁输出 Markdown 代码块以外的任何说明文字。'
    )
    if subject or title:
        prompt += f'\n补充上下文：学科={subject or "未知"}，标题={title or "未知"}。'
    if isinstance(manifest, dict):
        txt_file = manifest.get('extracted_text_file')
        if txt_file and Path(txt_file).is_file():
            extracted = Path(txt_file).read_text(encoding='utf-8', errors='ignore')[:18000]
            if extracted.strip():
                prompt += f'\n\n【PDF/文本提取参考（若与图片公式冲突以图片为准）】\n{extracted}'
    return prompt


def parse_schema_via_vlm(
    manifest: dict,
    *,
    root: Path | None = None,
    subject: str = '',
    title: str = '',
    transport=None,
    timeout: float = 120.0,
    profile_id: str | None = None,
    vlm_cfg: dict | None = None,
) -> dict:
    """无本地 CLI Agent 时的兜底方案：直接调用当前配置的视觉大模型将答案 PDF 页图/文本解析为 exam_schema.json。"""
    from engine.vlm_client import load_vlm_config, _strip_json_fences

    cfg = dict(vlm_cfg) if isinstance(vlm_cfg, dict) else load_vlm_config(root, profile_id=profile_id)
    if not cfg.get('api_key') and transport is None:
        raise ValueError('未配置视觉大模型 API Key，无法直连解析答案（请先配置 VLM Key 或改用本地 AI 帮手）')

    prompt = build_answer_schema_parse_prompt(manifest, subject=subject, title=title)

    content_parts: list[dict] = [{'type': 'text', 'text': prompt}]
    for img_path in (manifest.get('rendered_images') or [])[:12]:
        p = Path(img_path)
        if not p.is_file():
            continue
        b64 = base64.b64encode(p.read_bytes()).decode('ascii')
        img_obj: dict[str, Any] = {'url': f'data:image/png;base64,{b64}'}
        if cfg.get('provider') == 'doubao' or 'volces.com' in (cfg.get('endpoint') or ''):
            img_obj['detail'] = 'high'
        content_parts.append({'type': 'image_url', 'image_url': img_obj})

    payload: dict[str, Any] = {
        'model': cfg['model'],
        'stream': False,
        'messages': [{'role': 'user', 'content': content_parts}],
        'response_format': {'type': 'json_object'},
    }
    if cfg.get('provider') == 'doubao' or 'volces.com' in (cfg.get('endpoint') or ''):
        payload['thinking'] = {'type': 'disabled'}
        payload['max_completion_tokens'] = 8192
    else:
        payload['max_tokens'] = 8192

    if transport is not None:
        resp_data = transport(payload)
    else:
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        req = urllib.request.Request(
            cfg['endpoint'],
            body,
            {
                'Authorization': 'Bearer ' + cfg['api_key'],
                'Content-Type': 'application/json',
                'User-Agent': 'AutoGradeWorkbench/2.0',
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp_data = json.loads(resp.read().decode('utf-8', errors='replace'))

    raw_text = str((((resp_data.get('choices') or [{}])[0].get('message') or {}).get('content')) or '').strip()
    if not raw_text:
        raise ValueError('视觉大模型未返回有效答案 JSON')
    parsed = json.loads(_strip_json_fences(raw_text))
    if not isinstance(parsed, dict):
        raise ValueError('视觉大模型返回的答案格式不是 JSON 对象')
    if title and not parsed.get('title'):
        parsed['title'] = title
    if subject and not parsed.get('subject'):
        parsed['subject'] = subject
    parsed['source_file'] = manifest.get('source_name') or ''
    return normalize_schema(parsed)


def _estimate_stream_tokens(text: str) -> int:
    """流式阶段在服务端未回传最终 usage 前的轻量 token 估算（兼容中英文 + JSON 符号）。"""
    if not text:
        return 0
    cjk = sum(1 for ch in text if '\u4e00' <= ch <= '\u9fff')
    other = len(text) - cjk
    return max(1, int(round(cjk * 1.15 + other / 3.2)))


def stream_parse_schema_via_vlm(
    manifest: dict,
    *,
    root: Path | None = None,
    subject: str = '',
    title: str = '',
    on_event=None,
    stream_transport=None,
    timeout: float = 120.0,
    profile_id: str | None = None,
    vlm_cfg: dict | None = None,
) -> dict:
    """流式调用视觉大模型解析试卷标准答案 JSON，实时回调 delta / tok_per_sec / tokens。"""
    import time as _time
    from engine.vlm_client import load_vlm_config, _strip_json_fences

    cfg = dict(vlm_cfg) if isinstance(vlm_cfg, dict) else load_vlm_config(root, profile_id=profile_id)
    if not cfg.get('api_key') and stream_transport is None:
        raise ValueError('未配置视觉大模型 API Key，无法直连解析答案（请先点击右上角「API」配置）')

    prompt = build_answer_schema_parse_prompt(manifest, subject=subject, title=title)

    content_parts: list[dict] = [{'type': 'text', 'text': prompt}]
    for img_path in (manifest.get('rendered_images') or [])[:12]:
        p = Path(img_path)
        if not p.is_file():
            continue
        b64 = base64.b64encode(p.read_bytes()).decode('ascii')
        img_obj: dict[str, Any] = {'url': f'data:image/png;base64,{b64}'}
        if cfg.get('provider') == 'doubao' or 'volces.com' in (cfg.get('endpoint') or ''):
            img_obj['detail'] = 'high'
        content_parts.append({'type': 'image_url', 'image_url': img_obj})

    payload: dict[str, Any] = {
        'model': cfg['model'],
        'stream': True,
        'stream_options': {'include_usage': True},
        'messages': [{'role': 'user', 'content': content_parts}],
        'response_format': {'type': 'json_object'},
    }
    if cfg.get('provider') == 'doubao' or 'volces.com' in (cfg.get('endpoint') or ''):
        payload['thinking'] = {'type': 'disabled'}
        payload['max_completion_tokens'] = 8192
    else:
        payload['max_tokens'] = 8192

    def _emit(evt: dict):
        if on_event:
            try:
                on_event(evt)
            except Exception:
                pass

    t_req = _time.monotonic()
    t_first: float | None = None
    chunks: list[str] = []
    exact_completion_tokens: int | None = None
    last_emit = 0.0

    _emit({
        'event': 'status',
        'stage': 'connecting',
        'model': cfg.get('model') or '',
        'message': f'已连接 {cfg.get("model") or "视觉大模型"}，等待首字流式输出...',
    })

    def _iter_sse_objs():
        if stream_transport is not None:
            for item in stream_transport(payload):
                yield item
            return
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        req = urllib.request.Request(
            cfg['endpoint'],
            body,
            {
                'Authorization': 'Bearer ' + cfg['api_key'],
                'Content-Type': 'application/json',
                'Accept': 'text/event-stream',
                'User-Agent': 'AutoGradeWorkbench/2.0',
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ctype = (resp.headers.get('Content-Type') or '').lower()
            if 'text/event-stream' not in ctype and 'application/json' in ctype:
                obj = json.loads(resp.read().decode('utf-8', errors='replace'))
                yield obj
                return
            for raw_line in resp:
                line = raw_line.decode('utf-8', errors='replace').strip()
                if not line or line.startswith(':'):
                    continue
                if line.startswith('data:'):
                    data_str = line[5:].strip()
                    if not data_str or data_str == '[DONE]':
                        continue
                    try:
                        yield json.loads(data_str)
                    except json.JSONDecodeError:
                        continue

    for obj in _iter_sse_objs():
        if not isinstance(obj, dict):
            continue
        usage = obj.get('usage')
        if isinstance(usage, dict) and usage.get('completion_tokens') is not None:
            try:
                exact_completion_tokens = int(usage['completion_tokens'])
            except (TypeError, ValueError):
                pass
        choices = obj.get('choices') or []
        delta_text = ''
        if choices and isinstance(choices[0], dict):
            c0 = choices[0]
            delta = c0.get('delta')
            if isinstance(delta, dict) and delta.get('content'):
                delta_text = str(delta['content'])
            elif isinstance(c0.get('message'), dict) and c0['message'].get('content'):
                delta_text = str(c0['message']['content'])
        if not delta_text:
            continue
        now_m = _time.monotonic()
        if t_first is None:
            t_first = now_m
        chunks.append(delta_text)
        acc = ''.join(chunks)
        est_tok = exact_completion_tokens if exact_completion_tokens is not None else _estimate_stream_tokens(acc)
        gen_dt = max(0.08, now_m - t_first)
        tps = round(est_tok / gen_dt, 1)
        if (now_m - last_emit) >= 0.06 or len(chunks) <= 3:
            last_emit = now_m
            _emit({
                'event': 'delta',
                'delta': delta_text,
                'tokens': est_tok,
                'tok_per_sec': tps,
                'elapsed_s': round(now_m - t_req, 2),
                'chars': len(acc),
                'tail': acc[-140:],
            })

    raw_text = ''.join(chunks).strip()
    if not raw_text:
        raise ValueError('视觉大模型未返回有效答案 JSON')
    parsed = json.loads(_strip_json_fences(raw_text))
    if not isinstance(parsed, dict):
        raise ValueError('视觉大模型返回的答案格式不是 JSON 对象')
    if title and not parsed.get('title'):
        parsed['title'] = title
    if subject and not parsed.get('subject'):
        parsed['subject'] = subject
    parsed['source_file'] = manifest.get('source_name') or ''
    normalized = normalize_schema(parsed)

    now_end = _time.monotonic()
    total_tokens = exact_completion_tokens if exact_completion_tokens is not None else _estimate_stream_tokens(raw_text)
    gen_elapsed = max(0.08, now_end - (t_first or t_req))
    final_tps = round(total_tokens / gen_elapsed, 1)
    return {
        'schema': normalized,
        'tokens': total_tokens,
        'tok_per_sec': final_tps,
        'elapsed_s': round(now_end - t_req, 2),
        'ttft_s': round((t_first - t_req), 2) if t_first else 0.0,
        'model': cfg.get('model') or '',
    }
