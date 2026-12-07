# -*- coding: utf-8 -*-
"""训练数据母页总表（data/catalog.csv）与批次登记表（data/batches_meta.json）统一读写模块。

架构原则：
- 元数据唯一事实源：学科、批次、采集时间、入库时间、来源方式、重复标记等统一从
  `data/catalog.csv` 与 `data/batches_meta.json` 读取，全库代码不再硬依赖文件名猜测字段。
- 职责解耦：
  - `catalog.csv` 管母页静态身份与溯源元数据（中文表头，UTF-8-SIG，Excel 直接可读）；
  - `data/<m>/log/*.log` 与 `progress.csv` 管实时标框与审核进度；
  - `data/<m>/splits.csv` 与 `validation_baseline.*` 管固定训练/验证划分。
- 平滑兼容：对尚未建立 `catalog.csv` 的临时测试库或旧目录，自动提供无破坏的兜底解析。
"""
from __future__ import annotations

import csv
import json
import os
import re
import threading
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from engine.paths import resolve_training_db_dir

CATALOG_FILENAME = "catalog.csv"
BATCHES_META_FILENAME = "batches_meta.json"

CATALOG_FIELDS: tuple[str, ...] = (
    "图名",
    "批次",
    "学科",
    "采集时间",
    "入库时间",
    "来源方式",
    "扫描小节",
    "正反面",
    "宽",
    "高",
    "文件指纹",
    "重复于",
    "含M1原图",
    "原始来源",
    "原图名",
    "备注",
)

STANDARD_SUBJECTS: tuple[str, ...] = (
    "物理",
    "化学",
    "数学",
    "语文",
    "英语",
    "政治",
    "历史",
    "地理",
    "生物",
)

SUBJECT_ORDER: dict[str, int] = {s: idx for idx, s in enumerate(STANDARD_SUBJECTS)}

SUBJECT_ALIASES: dict[str, str] = {
    "道德与法治": "政治",
    "道法": "政治",
    "思想政治": "政治",
    "思想品德": "政治",
    "思政": "政治",
    "生物学": "生物",
}

_KNOWN_SUBJECT_SET: set[str] = set(STANDARD_SUBJECTS) | {"政史", "地生", "政史合卷", "地生合卷"}

_CROP_MARKER_RE = re.compile(r"\.(?:选择题区|填空题区|非选答题区|单题).*$")
_STANDARD_STEM_RE = re.compile(r"^(B\d{3,6})_(\d{8})_([^_./\\]+)_(\d{3,6}|m4_\d{1,6})$")
_BATCH_ID_RE = re.compile(r"^B(\d{3,6})$")
_YM_DOT_BATCH_RE = re.compile(r"^(\d{4}\.\d{1,2})\.")
_PREFIX_SEQ_BATCH_RE = re.compile(r"^(.+?)_\d{1,6}$")
_PURE_DATE_RE = re.compile(r"^\d{8}$")
_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_WXID_RE = re.compile(r"wxid_[A-Za-z0-9_]+", re.IGNORECASE)
_WIN_ABS_RE = re.compile(r"[A-Za-z]:\\[^\s\"']*")

_CACHE_LOCK = threading.RLock()
# key: resolved data_root str -> (mtime_ns, size, ordered_rows, by_stem)
_CATALOG_CACHE: dict[str, tuple[int, int, list[dict[str, str]], dict[str, dict[str, str]]]] = {}
# key: resolved data_root str -> (mtime_ns, size, ordered_list, by_id)
_BATCHES_CACHE: dict[str, tuple[int, int, list[dict[str, Any]], dict[str, dict[str, Any]]]] = {}


def _resolve_root(data_root: Path | str | None = None) -> Path:
    if data_root is not None:
        return Path(data_root).resolve()
    return resolve_training_db_dir().resolve()


def catalog_path(data_root: Path | str | None = None) -> Path:
    return _resolve_root(data_root) / CATALOG_FILENAME


def batches_meta_path(data_root: Path | str | None = None) -> Path:
    return _resolve_root(data_root) / BATCHES_META_FILENAME


def invalidate_cache(data_root: Path | str | None = None) -> None:
    with _CACHE_LOCK:
        if data_root is None:
            _CATALOG_CACHE.clear()
            _BATCHES_CACHE.clear()
        else:
            key = str(_resolve_root(data_root))
            _CATALOG_CACHE.pop(key, None)
            _BATCHES_CACHE.pop(key, None)


def normalize_subject(raw: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    return SUBJECT_ALIASES.get(s, s)


def sanitize_source_text(text: str) -> str:
    """脱敏原始来源字段：移除手机号、微信 ID 及宿主机绝对路径前缀。"""
    s = str(text or "").strip()
    if not s:
        return ""
    s = _PHONE_RE.sub("", s)
    s = _WXID_RE.sub("", s)
    s = re.sub(r"__+", "_", s)
    if _WIN_ABS_RE.match(s):
        s = Path(s).name
    return s.strip()


def parent_page_stem(stem: str) -> str:
    """将 M2/M3/M4/choice 裁图文件名还原为对应的 M1 母页图名。"""
    s = str(stem or "").strip()
    if not s:
        return ""
    return _CROP_MARKER_RE.sub("", s)


def parse_standard_stem(stem: str) -> tuple[str, str, str, str]:
    """解析标准命名 `B003_20261021_政治_0001` -> `(批次, 日期, 学科, 序号)`。"""
    parent = parent_page_stem(stem)
    m = _STANDARD_STEM_RE.match(parent)
    if not m:
        return "", "", "", ""
    return m.group(1), m.group(2), normalize_subject(m.group(3)), m.group(4)


def _load_catalog_internal(data_root: Path | str | None = None) -> tuple[list[dict[str, str]], dict[str, dict[str, str]]]:
    root = _resolve_root(data_root)
    key = str(root)
    p = root / CATALOG_FILENAME
    if not p.is_file():
        with _CACHE_LOCK:
            _CATALOG_CACHE.pop(key, None)
        return [], {}
    try:
        st = p.stat()
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return [], {}
    with _CACHE_LOCK:
        hit = _CATALOG_CACHE.get(key)
        if hit is not None and hit[0] == sig[0] and hit[1] == sig[1]:
            return hit[2], hit[3]
    rows: list[dict[str, str]] = []
    by_stem: dict[str, dict[str, str]] = {}
    try:
        with p.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            for raw_row in csv.DictReader(fh):
                name = str(raw_row.get("图名") or raw_row.get("stem") or raw_row.get("new_name") or "").strip()
                if not name:
                    continue
                clean_row = {col: str(raw_row.get(col) or "").strip() for col in CATALOG_FIELDS}
                clean_row["图名"] = name
                clean_row["学科"] = normalize_subject(clean_row["学科"])
                rows.append(clean_row)
                by_stem[name] = clean_row
    except OSError:
        return [], {}
    with _CACHE_LOCK:
        _CATALOG_CACHE[key] = (sig[0], sig[1], rows, by_stem)
    return rows, by_stem


def load_catalog(data_root: Path | str | None = None) -> dict[str, dict[str, str]]:
    """读取 `data/catalog.csv` 并返回 `{母页图名: 中文记录}`（带 mtime 缓存）。"""
    _, by_stem = _load_catalog_internal(data_root)
    return by_stem


def load_catalog_rows(data_root: Path | str | None = None) -> list[dict[str, str]]:
    """按文件顺序返回 `data/catalog.csv` 全部记录列表。"""
    rows, _ = _load_catalog_internal(data_root)
    return rows


def _load_batches_internal(data_root: Path | str | None = None) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    root = _resolve_root(data_root)
    key = str(root)
    p = root / BATCHES_META_FILENAME
    if not p.is_file():
        with _CACHE_LOCK:
            _BATCHES_CACHE.pop(key, None)
        return [], {}
    try:
        st = p.stat()
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return [], {}
    with _CACHE_LOCK:
        hit = _BATCHES_CACHE.get(key)
        if hit is not None and hit[0] == sig[0] and hit[1] == sig[1]:
            return hit[2], hit[3]
    ordered: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
        items = obj.get("批次列表") if isinstance(obj, dict) else (obj if isinstance(obj, list) else [])
        for it in items or []:
            if not isinstance(it, dict):
                continue
            bid = str(it.get("批次编号") or it.get("batch_id") or "").strip()
            if not bid:
                continue
            rec = dict(it)
            rec["批次编号"] = bid
            ordered.append(rec)
            by_id[bid] = rec
    except Exception:
        return [], {}
    with _CACHE_LOCK:
        _BATCHES_CACHE[key] = (sig[0], sig[1], ordered, by_id)
    return ordered, by_id


def load_batches_meta(data_root: Path | str | None = None) -> dict[str, dict[str, Any]]:
    """读取 `data/batches_meta.json` 并返回 `{批次编号: 批次元数据}`。"""
    _, by_id = _load_batches_internal(data_root)
    return by_id


def load_batches_list(data_root: Path | str | None = None) -> list[dict[str, Any]]:
    """按登记顺序返回批次元数据列表。"""
    ordered, _ = _load_batches_internal(data_root)
    return ordered


def catalog_entry(stem: str, data_root: Path | str | None = None) -> dict[str, str] | None:
    """按母页图名（自动剥离 M2/M3/M4/choice 子后缀）查询总表记录。"""
    by_stem = load_catalog(data_root)
    if not by_stem:
        return None
    s = str(stem or "").strip()
    if s in by_stem:
        return by_stem[s]
    parent = parent_page_stem(s)
    return by_stem.get(parent)


def normalize_legacy_batch(raw_batch: str, stem: str) -> str:
    """仅用于无 catalog.csv 的临时/历史目录的批次名归一化兜底。"""
    parent = parent_page_stem(stem)
    bid, _, _, _ = parse_standard_stem(parent)
    if bid:
        return bid
    b = str(raw_batch or "").strip()
    if b == "2026.7_rebuild_v1":
        return "2026.7"
    if b == "duplicate":
        b = ""
    if b and _PURE_DATE_RE.match(b) and parent.startswith(b + "_"):
        m = _PREFIX_SEQ_BATCH_RE.match(parent)
        if m:
            return m.group(1)
    if b:
        return b
    m_ym = _YM_DOT_BATCH_RE.match(parent)
    if m_ym:
        return m_ym.group(1)
    m_pref = _PREFIX_SEQ_BATCH_RE.match(parent)
    if m_pref:
        return m_pref.group(1)
    return "未分组"


def batch_of(stem: str, data_root: Path | str | None = None, *, fallback_manifest_batch: str = "") -> str:
    """读取图片所属批次编号：优先查 `data/catalog.csv`，无总表时优雅兜底。"""
    entry = catalog_entry(stem, data_root)
    if entry and entry.get("批次"):
        return entry["批次"]
    bid, _, _, _ = parse_standard_stem(stem)
    if bid:
        return bid
    return normalize_legacy_batch(fallback_manifest_batch, stem)


def subject_of(stem: str, data_root: Path | str | None = None, *, fallback_subject: str = "") -> str:
    """读取图片所属单科学科：优先查 `data/catalog.csv`，彻底解耦文件名猜测。"""
    entry = catalog_entry(stem, data_root)
    if entry and entry.get("学科"):
        return normalize_subject(entry["学科"])
    fb = normalize_subject(fallback_subject)
    if fb and fb not in ("legacy", "未知学科"):
        return fb
    _, _, std_sub, _ = parse_standard_stem(stem)
    if std_sub:
        return std_sub
    parent = parent_page_stem(stem)
    parts = [p for p in parent.split(".") if p]
    if parts:
        last = normalize_subject(parts[-1])
        if last in _KNOWN_SUBJECT_SET:
            return last
    for tok in reversed(parent.split("_")):
        norm = normalize_subject(tok)
        if norm in _KNOWN_SUBJECT_SET:
            return norm
    return "未知学科"


def duplicate_of(stem: str, data_root: Path | str | None = None) -> str:
    """若该母页在总表中标记为重复图，返回主图名；否则返回空串。"""
    entry = catalog_entry(stem, data_root)
    if entry:
        return str(entry.get("重复于") or "").strip()
    return ""


def is_duplicate(stem: str, data_root: Path | str | None = None) -> bool:
    return bool(duplicate_of(stem, data_root))


def batch_display_name(batch_id: str, data_root: Path | str | None = None) -> str:
    bid = str(batch_id or "").strip()
    meta = load_batches_meta(data_root).get(bid)
    if meta:
        name = str(meta.get("显示名称") or "").strip()
        if name:
            return name
    return bid


def batch_sort_number(batch_id: str) -> int:
    m = _BATCH_ID_RE.match(str(batch_id or "").strip())
    return int(m.group(1)) if m else 0


def next_batch_id(data_root: Path | str | None = None) -> str:
    """根据已有批次元数据与总表，返回下一个顺延批次编号（如 `B005`）。"""
    max_num = 0
    for bid in load_batches_meta(data_root).keys():
        max_num = max(max_num, batch_sort_number(bid))
    for row in load_catalog_rows(data_root):
        max_num = max(max_num, batch_sort_number(row.get("批次", "")))
    return f"B{max_num + 1:03d}"


def write_catalog(rows: list[dict[str, Any]], data_root: Path | str | None = None) -> Path:
    """原子写出 `data/catalog.csv`（UTF-8-SIG 中文表头，自动脱敏原始来源）。"""
    p = catalog_path(data_root)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(f".csv.tmp.{os.getpid()}.{threading.get_ident()}")
    with tmp.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(CATALOG_FIELDS))
        w.writeheader()
        for row in rows:
            out_row = {col: str(row.get(col) or "").strip() for col in CATALOG_FIELDS}
            out_row["学科"] = normalize_subject(out_row["学科"])
            out_row["原始来源"] = sanitize_source_text(out_row["原始来源"])
            w.writerow(out_row)
    os.replace(tmp, p)
    invalidate_cache(data_root)
    return p


def write_batches_meta(batches_list: list[dict[str, Any]], data_root: Path | str | None = None) -> Path:
    """原子写出 `data/batches_meta.json`（中文键名）。"""
    p = batches_meta_path(data_root)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "版本": 1,
        "更新时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "批次列表": list(batches_list),
    }
    tmp = p.with_suffix(f".json.tmp.{os.getpid()}.{threading.get_ident()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    invalidate_cache(data_root)
    return p


def export_full_report_csv(output_path: Path | str, data_root: Path | str | None = None) -> dict[str, Any]:
    """导出只读全景中文汇总表（拼合总表元数据 + M1~M4 审核进度 + 训练划分），供 Excel 直接筛选统计。"""
    root = _resolve_root(data_root)
    rows = load_catalog_rows(root)
    batches_meta = load_batches_meta(root)

    # 读取 M1~M4 progress.csv 与 m1/splits.csv
    stage_status: dict[str, dict[str, str]] = {}
    stage_counts: dict[str, dict[str, Counter]] = {s: defaultdict(Counter) for s in ("m2", "m3", "m4")}
    for stg in ("m1", "m2", "m3", "m4"):
        prog_p = root / stg / "progress.csv"
        if not prog_p.is_file():
            continue
        with prog_p.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            for r in csv.DictReader(fh):
                nm = str(r.get("new_name") or r.get("stem") or "").strip()
                st = str(r.get("status") or "未标").strip()
                if not nm:
                    continue
                if stg == "m1":
                    stage_status[nm] = {"status": st, "updated": str(r.get("updated") or "").strip()}
                else:
                    par = parent_page_stem(nm)
                    stage_counts[stg][par]["total"] += 1
                    if st.startswith("已审"):
                        stage_counts[stg][par]["reviewed"] += 1
                    elif st == "特殊":
                        stage_counts[stg][par]["special"] += 1

    m1_splits: dict[str, dict[str, str]] = {}
    sp_p = root / "m1" / "splits.csv"
    if sp_p.is_file():
        with sp_p.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            for r in csv.DictReader(fh):
                nm = str(r.get("new_name") or "").strip()
                if nm:
                    m1_splits[nm] = r

    out_cols = [
        "图名", "批次", "批次名称", "学科", "采集时间", "入库时间", "来源方式",
        "扫描小节", "正反面", "宽", "高", "重复于", "含M1原图",
        "M1审核状态", "M1训练划分", "M1分期",
        "M2子图数", "M2已审", "M3子图数", "M3已审", "M4子图数", "M4已审",
        "原始来源", "原图名", "备注",
    ]
    out_p = Path(output_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    with out_p.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=out_cols)
        w.writeheader()
        for r in rows:
            nm = r["图名"]
            bid = r["批次"]
            bmeta = batches_meta.get(bid, {})
            sp = m1_splits.get(nm, {})
            st1 = stage_status.get(nm, {})
            w.writerow({
                "图名": nm,
                "批次": bid,
                "批次名称": str(bmeta.get("显示名称") or bid),
                "学科": r["学科"],
                "采集时间": r["采集时间"],
                "入库时间": r["入库时间"],
                "来源方式": r["来源方式"],
                "扫描小节": r["扫描小节"],
                "正反面": r["正反面"],
                "宽": r["宽"],
                "高": r["高"],
                "重复于": r["重复于"],
                "含M1原图": r["含M1原图"],
                "M1审核状态": st1.get("status", "无M1原图" if r["含M1原图"] == "否" else "未标"),
                "M1训练划分": sp.get("split", ""),
                "M1分期": sp.get("stage", ""),
                "M2子图数": stage_counts["m2"][nm]["total"],
                "M2已审": stage_counts["m2"][nm]["reviewed"],
                "M3子图数": stage_counts["m3"][nm]["total"],
                "M3已审": stage_counts["m3"][nm]["reviewed"],
                "M4子图数": stage_counts["m4"][nm]["total"],
                "M4已审": stage_counts["m4"][nm]["reviewed"],
                "原始来源": r["原始来源"],
                "原图名": r["原图名"],
                "备注": r["备注"],
            })
    return {"output": str(out_p), "rows": len(rows)}
