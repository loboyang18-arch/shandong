# -*- coding: utf-8 -*-
"""
山东电力现货市场日报 PDF 小时电价抽取 v2
---------------------------------------
增强点：
1) 先找锚点，再裁剪目标表区域
2) 优先 extract_tables，失败后用 words 坐标对齐修复
3) 支持断裂数字合并（如 1500.0 / 0 -> 1500.00）
4) 输出 detail / qa / log
"""

from __future__ import annotations

import re
import math
import argparse
from pathlib import Path
from typing import List, Dict, Tuple, Optional, Any

import pandas as pd
import pdfplumber

try:
    from pdf2image import convert_from_path
    HAS_PDF2IMAGE = True
except ImportError:
    HAS_PDF2IMAGE = False

try:
    import fitz  # PyMuPDF，不依赖 poppler
    HAS_PYMUPDF = True
except ImportError:
    HAS_PYMUPDF = False


# =========================
# 路径配置（与 sdpx_sync 工程一致）
# =========================
ROOT = Path(__file__).resolve().parent
PDF_DIR = ROOT / "reports"
DATA_DIR = ROOT / "data"
DEBUG_PAGES_DIR = ROOT / "debug_bad_pages"

OUT_DETAIL_CSV = DATA_DIR / "sd_spot_price_extract_detail.csv"
OUT_QA_CSV = DATA_DIR / "sd_spot_price_extract_qa.csv"
OUT_LOG_CSV = DATA_DIR / "sd_spot_price_extract_log.csv"


# =========================
# 锚点配置
# =========================
TARGETS = [
    {"market": "DA", "side": "gen",  "anchor": "日前市场发电侧小时级电价"},
    {"market": "DA", "side": "load", "anchor": "日前市场用电侧小时级电价"},
    {"market": "RT", "side": "gen",  "anchor": "实时市场发电侧小时级电价"},
    {"market": "RT", "side": "load", "anchor": "实时市场用电侧小时级电价"},
]

STOP_PATTERNS = [
    r"图\s*[123456789]\s*",
    r"注\s*[:：]",
    r"（[一二三四五六七八九十]+）",
    r"\([一二三四五六七八九十]+\)",
]

REPORT_DATE_PAT = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
FILE_DATE_PAT = re.compile(r"(\d{4}-\d{2}-\d{2})")


# =========================
# 基础工具
# =========================
def clean_text(s: Any) -> str:
    if s is None:
        return ""
    s = str(s)
    s = s.replace("\u3000", " ").replace("\xa0", " ")
    s = re.sub(r"[ \t]+", " ", s)
    return s.strip()


def normalize_filename_date(pdf_path: Path) -> Optional[str]:
    m = FILE_DATE_PAT.search(pdf_path.name)
    return m.group(1) if m else None


def parse_report_date(text: str) -> Optional[str]:
    m = REPORT_DATE_PAT.search(text)
    if not m:
        return None
    y, mo, d = m.groups()
    return f"{int(y):04d}-{int(mo):02d}-{int(d):02d}"


def safe_float(s: str) -> Optional[float]:
    s = clean_text(s)
    if not s:
        return None
    s = s.replace(",", "")
    m = re.search(r"[-+]?\d+(?:\.\d+)?", s)
    if not m:
        return None
    try:
        return float(m.group(0))
    except Exception:
        return None


def numeric_tokens(s: str) -> List[str]:
    s = clean_text(s).replace(",", "")
    return re.findall(r"[-+]?\d+(?:\.\d+)?", s)


def dedup_keep_order(seq):
    out = []
    seen = set()
    for x in seq:
        if x not in seen:
            out.append(x)
            seen.add(x)
    return out


# =========================
# words -> lines
# =========================
def group_words_to_lines(words: List[dict], y_tol: float = 3.0) -> List[dict]:
    """
    将 extract_words() 结果按 top 聚类为行
    返回：
    [
      {
        "top": ...,
        "bottom": ...,
        "text": "...",
        "words": [...]
      },
      ...
    ]
    """
    if not words:
        return []

    words_sorted = sorted(words, key=lambda w: (round(w["top"], 1), w["x0"]))
    lines = []

    for w in words_sorted:
        placed = False
        for line in lines:
            if abs(w["top"] - line["top"]) <= y_tol:
                line["words"].append(w)
                line["top"] = min(line["top"], w["top"])
                line["bottom"] = max(line["bottom"], w["bottom"])
                placed = True
                break
        if not placed:
            lines.append({
                "top": w["top"],
                "bottom": w["bottom"],
                "words": [w]
            })

    for line in lines:
        line["words"] = sorted(line["words"], key=lambda x: x["x0"])
        line["text"] = " ".join(clean_text(w["text"]) for w in line["words"]).strip()

    lines = sorted(lines, key=lambda x: x["top"])
    return lines


def find_line_by_pattern(lines: List[dict], pattern: str) -> Optional[dict]:
    reg = re.compile(pattern)
    for line in lines:
        if reg.search(line["text"]):
            return line
    return None


def find_anchor_line(lines: List[dict], anchor_text: str) -> Optional[dict]:
    for line in lines:
        if anchor_text in line["text"]:
            return line
    return None


def find_stop_line(lines: List[dict], anchor_bottom: float) -> Optional[dict]:
    for line in lines:
        if line["top"] <= anchor_bottom:
            continue
        txt = line["text"]
        for pat in STOP_PATTERNS:
            if re.search(pat, txt):
                return line
    return None


# =========================
# 裁剪 bbox
# =========================
def make_crop_bbox(page, anchor_line: dict, stop_line: Optional[dict]) -> Tuple[float, float, float, float]:
    """
    基于 anchor_line 与 stop_line 构造裁剪区域
    """
    x0 = 0
    x1 = page.width

    # anchor 往下一点，避免标题干扰
    top = max(anchor_line["bottom"] - 2, 0)

    if stop_line is not None:
        bottom = max(stop_line["top"] - 4, top + 20)
    else:
        bottom = min(page.height - 20, top + 320)

    return (x0, top, x1, bottom)


# =========================
# table 提取
# =========================
def flatten_table(table: List[List[Any]]) -> List[List[str]]:
    out = []
    for row in table:
        out.append([clean_text(x) for x in row])
    return out


def try_extract_tables(crop_page) -> List[List[List[str]]]:
    tables_out = []

    settings_list = [
        {
            "vertical_strategy": "lines",
            "horizontal_strategy": "lines",
            "intersection_tolerance": 5,
            "snap_tolerance": 3,
            "join_tolerance": 3,
        },
        {
            "vertical_strategy": "text",
            "horizontal_strategy": "text",
            "intersection_tolerance": 5,
            "snap_tolerance": 3,
            "join_tolerance": 3,
            "text_x_tolerance": 2,
            "text_y_tolerance": 2,
        },
        {
            "vertical_strategy": "lines",
            "horizontal_strategy": "text",
            "intersection_tolerance": 5,
            "snap_tolerance": 3,
            "join_tolerance": 3,
        },
    ]

    for settings in settings_list:
        try:
            tables = crop_page.extract_tables(table_settings=settings)
            if tables:
                for tb in tables:
                    tb2 = flatten_table(tb)
                    if any(any(cell for cell in row) for row in tb2):
                        tables_out.append(tb2)
        except Exception:
            continue

    return tables_out


def score_table(table: List[List[str]], market: str, side: str) -> int:
    joined = "\n".join(" ".join(row) for row in table)
    score = 0

    if "时刻" in joined:
        score += 5
    if "电价" in joined:
        score += 5
    if "最高价" in joined:
        score += 4
    if "最低价" in joined:
        score += 4

    for h in range(1, 25):
        if re.search(rf"\b{h}\b", joined):
            score += 1

    if market == "DA" and "日前" in joined:
        score += 3
    if market == "RT" and "实时" in joined:
        score += 3
    if side == "gen" and "发电侧" in joined:
        score += 3
    if side == "load" and "用电侧" in joined:
        score += 3

    return score


def pick_best_table(tables: List[List[List[str]]], market: str, side: str) -> Optional[List[List[str]]]:
    if not tables:
        return None
    scored = sorted([(score_table(tb, market, side), tb) for tb in tables], key=lambda x: x[0], reverse=True)
    best_score, best_tb = scored[0]
    return best_tb if best_score >= 8 else None


# =========================
# 解析 table
# =========================
def is_hour_row(row: List[str]) -> bool:
    joined = " ".join([x for x in row if x])
    return "时刻" in joined


def extract_hours_from_row(row: List[str]) -> List[int]:
    nums = []
    for cell in row:
        nums.extend([int(x) for x in re.findall(r"\b([1-9]|1\d|2[0-4])\b", cell)])
    return dedup_keep_order(nums)


def detect_metric_label(s: str) -> Optional[str]:
    s = clean_text(s)
    if "电价" in s:
        return "price"
    if "最高价" in s:
        return "max_price"
    if "最低价" in s:
        return "min_price"
    return None


def parse_hourly_from_table(
    table: List[List[str]],
    report_date: str,
    pdf_file: str,
    page_num: int,
    market: str,
    side: str,
    source: str,
) -> List[Dict]:
    records = []
    current_hours = []

    for row in table:
        row = [clean_text(x) for x in row]
        row_nonempty = [x for x in row if x]
        if not row_nonempty:
            continue

        if is_hour_row(row):
            hrs = extract_hours_from_row(row)
            if len(hrs) >= 6:
                current_hours = hrs
            continue

        metric = detect_metric_label(row[0] if row else "")
        if metric is None:
            joined = " ".join(row_nonempty)
            if "最高价" in joined:
                metric = "max_price"
            elif "最低价" in joined:
                metric = "min_price"
            elif "电价" in joined:
                metric = "price"

        if metric is None or not current_hours:
            continue

        vals = []
        # 优先读 row[1:]
        for c in row[1:]:
            v = safe_float(c)
            if v is not None:
                vals.append(v)

        # 如果不够，再从整行中读
        if len(vals) < len(current_hours):
            nums = [float(x) for x in numeric_tokens(" ".join(row_nonempty))]
            # 去掉小时号本身
            filtered = []
            hour_set = set(current_hours)
            for x in nums:
                if x.is_integer() and int(x) in hour_set:
                    continue
                filtered.append(x)
            if len(filtered) > len(vals):
                vals = filtered

        vals = vals[:len(current_hours)]

        for h, v in zip(current_hours, vals):
            records.append({
                "report_date": report_date,
                "pdf_file": pdf_file,
                "page": page_num,
                "market": market,
                "side": side,
                "metric": metric,
                "hour": h,
                "value": v,
                "source": source,
            })

    # 去重
    ded = {}
    for r in records:
        key = (r["report_date"], r["pdf_file"], r["page"], r["market"], r["side"], r["metric"], r["hour"])
        if key not in ded:
            ded[key] = r
    return list(ded.values())


# =========================
# words 坐标修复
# =========================
def line_contains_hours(line_text: str) -> bool:
    return "时刻" in line_text and len(re.findall(r"\b([1-9]|1\d|2[0-4])\b", line_text)) >= 6


def metric_from_line_text(line_text: str) -> Optional[str]:
    if "电价" in line_text:
        return "price"
    if "最高价" in line_text:
        return "max_price"
    if "最低价" in line_text:
        return "min_price"
    return None


def extract_hour_positions(line: dict) -> List[Tuple[int, float]]:
    """
    从“时刻 1 2 3 ...”行抽取 [(hour, x_center), ...]
    """
    out = []
    for w in line["words"]:
        txt = clean_text(w["text"])
        if re.fullmatch(r"([1-9]|1\d|2[0-4])", txt):
            h = int(txt)
            x = (w["x0"] + w["x1"]) / 2
            out.append((h, x))
    out = sorted(out, key=lambda x: x[1])

    # 去重
    seen = set()
    ded = []
    for h, x in out:
        if h not in seen:
            ded.append((h, x))
            seen.add(h)
    return ded


def is_plausible_price_token(txt: str) -> bool:
    """
    候选数字过滤：排除时间戳、日期、图表坐标等，只接受像电价的数字。
    """
    txt = clean_text(txt).replace(",", "")
    if not txt:
        return False
    # 排除明显的时间戳/日期
    if re.search(r"\d{4}年|\d{1,2}:\d{2}:\d{2}", txt):
        return False
    # 只接受纯数字/带符号浮点
    if re.fullmatch(r"[-+]?\d+(?:\.\d+)?", txt):
        return True
    # 允许 1500.0 + 0 这种拆分前 token
    if re.fullmatch(r"[-+]?\d+\.\d", txt):
        return True
    return False


def assign_words_to_hour_columns(words: List[dict], hour_positions: List[Tuple[int, float]]) -> Dict[int, List[dict]]:
    """
    将数字词按 x 中心映射到最近的小时列（仅接受 is_plausible_price_token 的 token）
    """
    if not hour_positions:
        return {}

    col_map = {h: [] for h, _ in hour_positions}
    xs = [x for _, x in hour_positions]

    for w in words:
        txt = clean_text(w["text"])
        if not is_plausible_price_token(txt):
            continue
        xc = (w["x0"] + w["x1"]) / 2
        idx = min(range(len(xs)), key=lambda i: abs(xs[i] - xc))
        h = hour_positions[idx][0]
        col_map[h].append(w)

    return col_map


def merge_tokens_in_column(words: List[dict]) -> Optional[str]:
    """
    处理同列中被拆开的数字（仅用 is_plausible 的 token，按 y 再 x 排序后合并）。
    例如 1422.9 + 9 -> 1422.99，1500.0 + 0 -> 1500.00
    """
    if not words:
        return None

    words = sorted(words, key=lambda w: (round(w["top"], 1), w["x0"]))
    toks = []
    for w in words:
        t = clean_text(w["text"]).replace(",", "")
        if is_plausible_price_token(t):
            toks.append(t)

    if not toks:
        return None

    # 优先寻找“整数部分+小数部分补位”
    for i in range(len(toks) - 1):
        if re.fullmatch(r"[-+]?\d+\.\d", toks[i]) and re.fullmatch(r"\d", toks[i + 1]):
            return toks[i] + toks[i + 1]

    # 再尝试直接拼接前两个
    if len(toks) >= 2:
        merged = toks[0] + toks[1]
        if re.fullmatch(r"[-+]?\d+(?:\.\d+)?", merged):
            return merged

    # 最后返回第一个完整浮点
    for t in toks:
        if re.fullmatch(r"[-+]?\d+(?:\.\d+)?", t):
            return t

    return toks[0]


def parse_hourly_from_words(
    crop_page,
    report_date: str,
    pdf_file: str,
    page_num: int,
    market: str,
    side: str,
    source: str = "words_align",
) -> List[Dict]:
    """
    对裁剪后的区域做 words 坐标解析
    """
    records = []

    try:
        words = crop_page.extract_words(
            x_tolerance=2,
            y_tolerance=2,
            keep_blank_chars=False,
            use_text_flow=False,
        )
    except Exception:
        return []

    if not words:
        return []

    lines = group_words_to_lines(words, y_tol=3.2)

    current_hours = []
    i = 0
    while i < len(lines):
        line = lines[i]
        txt = line["text"]

        # 识别小时行
        if line_contains_hours(txt):
            hour_positions = extract_hour_positions(line)
            current_hours = hour_positions
            i += 1
            continue

        metric = metric_from_line_text(txt)
        if metric is not None and current_hours:
            # 取当前行及其后面 1~2 行作为候选数值行
            candidate_words = []
            candidate_words.extend(line["words"])

            # 下一行如果不含新时刻、但看起来是数字延续，则也并入
            for j in [i + 1, i + 2]:
                if j >= len(lines):
                    continue
                nxt = lines[j]["text"]
                if line_contains_hours(nxt):
                    break
                if metric_from_line_text(nxt) is not None:
                    break
                # 含数字则视作延续
                if re.search(r"\d", nxt):
                    candidate_words.extend(lines[j]["words"])

            col_map = assign_words_to_hour_columns(candidate_words, current_hours)

            for h, _x in current_hours:
                token = merge_tokens_in_column(col_map.get(h, []))
                v = safe_float(token) if token else None
                if v is not None:
                    records.append({
                        "report_date": report_date,
                        "pdf_file": pdf_file,
                        "page": page_num,
                        "market": market,
                        "side": side,
                        "metric": metric,
                        "hour": h,
                        "value": v,
                        "source": source,
                    })

        i += 1

    # 去重
    ded = {}
    for r in records:
        key = (r["report_date"], r["pdf_file"], r["page"], r["market"], r["side"], r["metric"], r["hour"])
        if key not in ded:
            ded[key] = r

    return list(ded.values())


def count_price_hours(recs: List[Dict]) -> int:
    """recs 中 metric=price 的不重复 hour 数"""
    return len(set(r["hour"] for r in recs if r.get("metric") == "price"))


def recs_quality_score(recs: List[Dict], method_name: str) -> Tuple[int, int, int, int]:
    """
    评分：(n_price_hours, 小时连续, 值域合理, method_rank)。
    用于在多个候选中优先选更可信的一组。
    """
    price_recs = [r for r in recs if r.get("metric") == "price"]
    hours = sorted(set(r["hour"] for r in price_recs))
    n_hours = len(hours)

    contiguous = 1 if hours == list(range(1, 25)) else 0

    plausible = 0
    if price_recs:
        vals = [r["value"] for r in price_recs]
        if min(vals) >= -200 and max(vals) <= 2000:
            plausible = 1

    method_rank = {
        "crop_table": 3,
        "words_align": 2,
        "words_align_expand": 1,
    }.get(method_name, 0)

    return (n_hours, contiguous, plausible, method_rank)


def pick_best_recs(
    candidates: List[Tuple[List[Dict], str]],
) -> Tuple[List[Dict], str]:
    """
    candidates: [(recs, method_name), ...]
    按 recs_quality_score 选最优：小时数、连续性、值域、方法优先级。
    """
    if not candidates:
        return [], "failed"
    best = max(candidates, key=lambda x: recs_quality_score(x[0], x[1]))
    return best[0], best[1]


# =========================
# 页面解析主流程
# =========================
def find_target_pages(pdf_path: Path) -> List[Dict]:
    """找包含锚点的页码；用 extract_text + words 行拼接双路兜底，避免文本顺序乱时漏检。"""
    targets = []

    with pdfplumber.open(str(pdf_path)) as pdf:
        for i, page in enumerate(pdf.pages, start=1):
            text = clean_text(page.extract_text() or "")
            page_words = page.extract_words(
                x_tolerance=2, y_tolerance=2, keep_blank_chars=False, use_text_flow=False
            )
            lines = group_words_to_lines(page_words, y_tol=3.2)
            line_text = "\n".join(line["text"] for line in lines)

            for t in TARGETS:
                if t["anchor"] in text or t["anchor"] in line_text:
                    targets.append({
                        "page": i,
                        "market": t["market"],
                        "side": t["side"],
                        "anchor": t["anchor"],
                    })
    return targets


def extract_from_target_page(
    pdf_path: Path,
    report_date: str,
    page_num: int,
    market: str,
    side: str,
    anchor_text: str,
) -> Tuple[List[Dict], Dict]:
    """
    单个目标页：
    1) 锚点裁剪
    2) extract_tables
    3) words 坐标修复
    """
    page_log = {
        "pdf_file": pdf_path.name,
        "report_date": report_date,
        "page": page_num,
        "market": market,
        "side": side,
        "method": None,
        "n_records": 0,
        "error": None,
        "crop_top": None,
        "crop_bottom": None,
        "crop_left": None,
        "crop_right": None,
    }

    try:
        with pdfplumber.open(str(pdf_path)) as pdf:
            page = pdf.pages[page_num - 1]
            words = page.extract_words(
                x_tolerance=2,
                y_tolerance=2,
                keep_blank_chars=False,
                use_text_flow=False,
            )
            lines = group_words_to_lines(words, y_tol=3.2)

            anchor_line = find_anchor_line(lines, anchor_text)
            if anchor_line is None:
                page_log["method"] = "anchor_not_found"
                return [], page_log

            stop_line = find_stop_line(lines, anchor_line["bottom"])
            bbox = make_crop_bbox(page, anchor_line, stop_line)
            crop_page = page.crop(bbox)

            page_log["crop_top"] = round(bbox[1], 2)
            page_log["crop_bottom"] = round(bbox[3], 2)
            page_log["crop_left"] = round(bbox[0], 2)
            page_log["crop_right"] = round(bbox[2], 2)

            # 多候选：表格 + 裁剪区 words，选最优
            candidates: List[Tuple[List[Dict], str]] = []
            tables = try_extract_tables(crop_page)
            best_tb = pick_best_table(tables, market, side)
            if best_tb is not None:
                recs_table = parse_hourly_from_table(
                    best_tb, report_date, pdf_path.name, page_num, market, side, source="crop_table"
                )
                if recs_table:
                    candidates.append((recs_table, "crop_table"))
            recs_crop_words = parse_hourly_from_words(
                crop_page, report_date, pdf_path.name, page_num, market, side, source="words_align"
            )
            if recs_crop_words:
                candidates.append((recs_crop_words, "words_align"))

            best_recs, method = pick_best_recs(candidates)

            # 扩大 bbox 兜底：仍无数据或 price 不足 24 小时时，仅在扩大后的局部区域做 words
            if not best_recs or count_price_hours(best_recs) < 24:
                expand_top = max(0, bbox[1] - 25)
                expand_bottom = min(page.height, bbox[3] + 40)
                expand_bbox = (bbox[0], expand_top, bbox[2], expand_bottom)
                expand_page = page.crop(expand_bbox)
                recs_expand = parse_hourly_from_words(
                    expand_page,
                    report_date,
                    pdf_path.name,
                    page_num,
                    market,
                    side,
                    source="words_align_expand",
                )
                if recs_expand:
                    candidates.append((recs_expand, "words_align_expand"))
                    best_recs, method = pick_best_recs(candidates)

            if best_recs:
                page_log["method"] = method
                page_log["n_records"] = len(best_recs)
                return best_recs, page_log

            page_log["method"] = "failed"
            return [], page_log

    except Exception as e:
        page_log["method"] = "error"
        page_log["error"] = f"{type(e).__name__}: {e}"
        return [], page_log


# =========================
# QA
# =========================
def build_qa(detail_df: pd.DataFrame) -> pd.DataFrame:
    if detail_df.empty:
        return pd.DataFrame(columns=[
            "report_date", "pdf_file", "market", "side", "metric",
            "n_hours", "hours", "min_value", "max_value", "status"
        ])

    qa = (
        detail_df.groupby(["report_date", "pdf_file", "market", "side", "metric"], as_index=False)
        .agg(
            n_hours=("hour", "nunique"),
            hours=("hour", lambda x: ",".join(map(str, sorted(set(x))))),
            min_value=("value", "min"),
            max_value=("value", "max"),
        )
    )

    def judge(row):
        n = int(row["n_hours"])
        metric = row["metric"]

        if metric == "price":
            if n == 24:
                return "OK"
            elif n == 0:
                return "EMPTY"
            else:
                return "BAD_HOURS"
        else:
            if n in [3, 12, 24]:
                return "OK"
            elif n == 0:
                return "EMPTY"
            else:
                return "CHECK"

    qa["status"] = qa.apply(judge, axis=1)
    return qa


# =========================
# 单文件处理
# =========================
def process_one_pdf(pdf_path: Path) -> Tuple[List[Dict], List[Dict]]:
    detail_records = []
    page_logs = []

    try:
        with pdfplumber.open(str(pdf_path)) as pdf:
            first_text = pdf.pages[0].extract_text() or ""

        report_date = parse_report_date(first_text) or normalize_filename_date(pdf_path)
        targets = find_target_pages(pdf_path)

        if not targets:
            page_logs.append({
                "pdf_file": pdf_path.name,
                "report_date": report_date,
                "page": None,
                "market": None,
                "side": None,
                "method": "no_target_page",
                "n_records": 0,
                "error": None,
                "crop_top": None,
                "crop_bottom": None,
                "crop_left": None,
                "crop_right": None,
            })
            return detail_records, page_logs

        for t in targets:
            recs, log = extract_from_target_page(
                pdf_path=pdf_path,
                report_date=report_date,
                page_num=t["page"],
                market=t["market"],
                side=t["side"],
                anchor_text=t["anchor"],
            )
            detail_records.extend(recs)
            page_logs.append(log)

    except Exception as e:
        page_logs.append({
            "pdf_file": pdf_path.name,
            "report_date": normalize_filename_date(pdf_path),
            "page": None,
            "market": None,
            "side": None,
            "method": "error",
            "n_records": 0,
            "error": f"{type(e).__name__}: {e}",
            "crop_top": None,
            "crop_bottom": None,
            "crop_left": None,
            "crop_right": None,
        })

    return detail_records, page_logs


def _render_page_crop_pdf2image(pdf_path: Path, page_num: int, bbox: Tuple[float, float, float, float], dpi: int) -> Optional[Any]:
    """用 pdf2image 渲染一页并裁剪，返回 PIL Image 或 None。需要系统安装 poppler。"""
    if not HAS_PDF2IMAGE:
        return None
    try:
        images = convert_from_path(str(pdf_path), first_page=page_num, last_page=page_num, dpi=dpi)
        if not images:
            return None
        pil = images[0]
        scale = dpi / 72.0
        x0 = max(0, int(bbox[0] * scale))
        y0 = max(0, int(bbox[1] * scale))
        x1 = min(pil.width, int(bbox[2] * scale))
        y1 = min(pil.height, int(bbox[3] * scale))
        if x1 <= x0 or y1 <= y0:
            return None
        return pil.crop((x0, y0, x1, y1))
    except Exception:
        return None


def _render_page_crop_pymupdf(pdf_path: Path, page_num: int, bbox: Tuple[float, float, float, float], dpi: int) -> Optional[Any]:
    """用 PyMuPDF 渲染一页并裁剪，返回 PIL Image 或 None。不依赖 poppler。"""
    if not HAS_PYMUPDF:
        return None
    try:
        doc = fitz.open(str(pdf_path))
        page = doc[page_num - 1]
        # PyMuPDF 矩阵：scale = dpi/72，clip 用 bbox（点）
        mat = fitz.Matrix(dpi / 72.0, dpi / 72.0)
        pix = page.get_pixmap(matrix=mat, clip=bbox, alpha=False)
        doc.close()
        # pix.pil_tensor() 或转成 PIL
        try:
            from PIL import Image
            import io
            img = Image.open(io.BytesIO(pix.tobytes("png")))
            return img
        except Exception:
            pix.save(str(DEBUG_PAGES_DIR / "_tmp_crop.png"))
            from PIL import Image
            img = Image.open(DEBUG_PAGES_DIR / "_tmp_crop.png")
            (DEBUG_PAGES_DIR / "_tmp_crop.png").unlink(missing_ok=True)
            return img
    except Exception:
        return None


def export_bad_pages(log_df: pd.DataFrame, qa_df: pd.DataFrame, dpi: int = 150) -> None:
    """
    对 failed 或 QA 为 BAD_HOURS/CHECK 的 (pdf, page, market, side) 导出裁剪区 PNG 到 debug_bad_pages/。
    优先用 pdf2image（需系统 poppler），否则用 PyMuPDF（pip install pymupdf，无需 poppler）。
    """
    if not HAS_PDF2IMAGE and not HAS_PYMUPDF:
        print("[WARN] --export-bad-pages 需要 pdf2image 或 pymupdf，跳过导出。建议: pip install pymupdf（无需 poppler）")
        return
    if log_df.empty or "crop_left" not in log_df.columns:
        return

    bad_set = set()
    if not qa_df.empty and "status" in qa_df.columns:
        bad = qa_df[qa_df["status"].isin(("BAD_HOURS", "CHECK"))]
        for _, r in bad.iterrows():
            bad_set.add((r["pdf_file"], str(r["report_date"]), r["market"], r["side"]))

    DEBUG_PAGES_DIR.mkdir(parents=True, exist_ok=True)
    bbox_scale = dpi / 72.0

    for _, row in log_df.iterrows():
        if pd.isna(row.get("page")) or pd.isna(row.get("crop_left")):
            continue
        if row.get("method") != "failed" and (row["pdf_file"], str(row["report_date"]), row["market"], row["side"]) not in bad_set:
            continue

        pdf_path = PDF_DIR / row["pdf_file"]
        if not pdf_path.exists():
            continue
        page_num = int(row["page"])
        bbox = (float(row["crop_left"]), float(row["crop_top"]), float(row["crop_right"]), float(row["crop_bottom"]))

        pil_img = None
        if HAS_PDF2IMAGE:
            pil_img = _render_page_crop_pdf2image(pdf_path, page_num, bbox, dpi)
        if pil_img is None and HAS_PYMUPDF:
            pil_img = _render_page_crop_pymupdf(pdf_path, page_num, bbox, dpi)

        if pil_img is None:
            if HAS_PDF2IMAGE:
                print(f"[WARN] 导出 {row['pdf_file']} p{page_num} {row['market']}_{row['side']}: 若报 poppler 相关错误，可安装 pymupdf 替代: pip install pymupdf")
            continue

        try:
            safe = re.sub(r'[^\w\-_.\s]', "_", row["pdf_file"])
            name = f"{Path(safe).stem}_p{page_num}_{row['market']}_{row['side']}.png"
            pil_img.save(DEBUG_PAGES_DIR / name)
        except Exception as e:
            print(f"[WARN] 导出 {row['pdf_file']} p{page_num} {row['market']}_{row['side']}: {e}")


# =========================
# 主程序
# =========================
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--sample", type=int, default=None, help="只处理前 N 个 PDF")
    parser.add_argument("--export-bad-pages", action="store_true", help="对 BAD_HOURS/CHECK/failed 导出裁剪区 PNG 到 debug_bad_pages/")
    args = parser.parse_args()

    DATA_DIR.mkdir(parents=True, exist_ok=True)

    pdf_files = sorted(PDF_DIR.glob("*.pdf"))
    if args.sample is not None:
        pdf_files = pdf_files[:args.sample]

    if not pdf_files:
        print(f"[WARN] 未发现 PDF: {PDF_DIR}")
        return

    print(f"[INFO] 发现 PDF 数量: {len(pdf_files)}")

    all_detail = []
    all_logs = []

    for idx, pdf_path in enumerate(pdf_files, start=1):
        print(f"[{idx}/{len(pdf_files)}] 处理: {pdf_path.name}")
        detail, logs = process_one_pdf(pdf_path)
        all_detail.extend(detail)
        all_logs.extend(logs)

    detail_df = pd.DataFrame(all_detail)
    log_df = pd.DataFrame(all_logs)

    if not detail_df.empty:
        detail_df = (
            detail_df
            .sort_values(by=["report_date", "pdf_file", "market", "side", "metric", "hour"])
            .reset_index(drop=True)
        )

    qa_df = build_qa(detail_df)

    detail_df.to_csv(OUT_DETAIL_CSV, index=False, encoding="utf-8-sig")
    qa_df.to_csv(OUT_QA_CSV, index=False, encoding="utf-8-sig")
    log_df.to_csv(OUT_LOG_CSV, index=False, encoding="utf-8-sig")

    if getattr(args, "export_bad_pages", False):
        export_bad_pages(log_df, qa_df)

    print(f"[DONE] 明细输出: {OUT_DETAIL_CSV}")
    print(f"[DONE] QA输出:  {OUT_QA_CSV}")
    print(f"[DONE] 日志输出: {OUT_LOG_CSV}")

    if not qa_df.empty:
        print("\n[QA 状态统计]")
        print(qa_df["status"].value_counts(dropna=False))

        print("\n[方法统计]")
        if not log_df.empty and "method" in log_df.columns:
            print(log_df["method"].value_counts(dropna=False))


if __name__ == "__main__":
    main()