# -*- coding: utf-8 -*-
"""
山东电力现货市场日报 PDF 小时电价抽取
------------------------------------
功能：
1) 扫描目录下所有 PDF
2) 优先用 Camelot 抽表，失败后回退 pdfplumber
3) 提取：
   - market: DA / RT
   - side: gen / load
   - metric: price / max_price / min_price
   - hour: 1~24
   - value
4) 输出明细 CSV + QA 汇总 CSV

适配对象：
- 山东电力现货市场 / 电力市场运行工作日报
- 典型页中包含：
    （一）日前市场发电侧小时级电价
    （二）日前市场用电侧小时级电价
    （一）实时市场发电侧小时级电价
    （二）实时市场用电侧小时级电价
"""

import re
import os
import json
import argparse
import traceback
from pathlib import Path
from typing import List, Dict, Optional, Tuple

import pandas as pd

# 可选依赖
try:
    import camelot
    HAS_CAMELOT = True
except Exception:
    HAS_CAMELOT = False

import pdfplumber


# =========================
# 配置（与 sdpx_sync 工程一致：reports 存 PDF，data 存抽取结果）
# =========================
ROOT = Path(__file__).resolve().parent
PDF_DIR = ROOT / "reports"
DATA_DIR = ROOT / "data"
OUT_DETAIL_CSV = DATA_DIR / "sd_spot_price_extract_detail.csv"
OUT_QA_CSV = DATA_DIR / "sd_spot_price_extract_qa.csv"

TARGET_SECTION_PATTERNS = [
    ("DA", "gen",  r"日前市场发电侧小时级电价"),
    ("DA", "load", r"日前市场用电侧小时级电价"),
    ("RT", "gen",  r"实时市场发电侧小时级电价"),
    ("RT", "load", r"实时市场用电侧小时级电价"),
]

REPORT_DATE_PAT = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
FILE_DATE_PAT = re.compile(r"(\d{4}-\d{2}-\d{2})")


# =========================
# 通用工具
# =========================
def clean_text(s: str) -> str:
    if s is None:
        return ""
    s = str(s)
    s = s.replace("\u3000", " ")
    s = s.replace("\xa0", " ")
    s = re.sub(r"[ \t]+", " ", s)
    return s.strip()


def parse_report_date_from_filename(pdf_path: Path) -> Optional[str]:
    m = FILE_DATE_PAT.search(pdf_path.name)
    return m.group(1) if m else None


def parse_report_date_from_text(text: str) -> Optional[str]:
    m = REPORT_DATE_PAT.search(text)
    if not m:
        return None
    y, mo, d = m.groups()
    return f"{int(y):04d}-{int(mo):02d}-{int(d):02d}"


def normalize_num_str(x: str) -> Optional[float]:
    """
    尽量把单元格里的数字解析出来。
    允许:
      462.18
      -80.00
      1500.0
      1500.0 0   -> 1500.00 （常见被拆行）
      -100.00-100.00 -> 取前一个时不适合，这类由表格结构处理避免
    """
    if x is None:
        return None

    s = clean_text(x)
    if s == "":
        return None

    # 去掉逗号
    s = s.replace(",", "")

    # 常见断裂：1500.0 \n 0
    s = re.sub(r"(?<=\d)\s+(?=\d$)", "", s)

    # 提取第一个合法浮点数
    m = re.search(r"[-+]?\d+(?:\.\d+)?", s)
    if not m:
        return None

    try:
        return float(m.group(0))
    except Exception:
        return None


def is_hour_row(row: List[str]) -> bool:
    vals = [clean_text(x) for x in row if clean_text(x) != ""]
    if not vals:
        return False
    joined = " ".join(vals)
    return "时刻" in joined


def extract_hours_from_row(row: List[str]) -> List[int]:
    hours = []
    for cell in row:
        s = clean_text(cell)
        if not s:
            continue
        nums = re.findall(r"\b([1-9]|1\d|2[0-4])\b", s)
        for n in nums:
            hours.append(int(n))
    # 去重保序
    out = []
    seen = set()
    for h in hours:
        if h not in seen:
            out.append(h)
            seen.add(h)
    return out


def detect_metric_from_row_label(cell_text: str, market: str, side: str) -> Optional[str]:
    """
    返回:
      price / max_price / min_price
    """
    s = clean_text(cell_text)

    if "电价" in s:
        return "price"
    if "最高价" in s:
        return "max_price"
    if "最低价" in s:
        return "min_price"

    # 发电侧常见先给“最高价/最低价”
    # 用电侧常见直接给“电价”
    return None


def flatten_table(table: List[List[str]]) -> List[List[str]]:
    """
    清洗表格:
    - None -> ""
    - 每个cell做基础清洗
    """
    out = []
    for row in table:
        out.append([clean_text(c) for c in row])
    return out


# =========================
# 页面定位
# =========================
def find_target_pages(pdf_path: Path) -> List[Dict]:
    """
    返回形如:
    [
      {"page": 3, "market":"DA", "side":"gen", "anchor":"日前市场发电侧小时级电价"},
      ...
    ]
    """
    targets = []

    with pdfplumber.open(str(pdf_path)) as pdf:
        for i, page in enumerate(pdf.pages, start=1):
            text = page.extract_text() or ""
            text = clean_text(text)

            for market, side, pat in TARGET_SECTION_PATTERNS:
                if re.search(pat, text):
                    targets.append({
                        "page": i,
                        "market": market,
                        "side": side,
                        "anchor": pat
                    })

    return targets


# =========================
# Camelot 抽表
# =========================
def try_camelot_tables(pdf_path: Path, page_num: int) -> List[List[List[str]]]:
    """
    返回 tables: List[table], table=List[row], row=List[cell]
    """
    if not HAS_CAMELOT:
        return []

    tables_out = []

    try:
        # 先 lattice
        tables = camelot.read_pdf(
            str(pdf_path),
            pages=str(page_num),
            flavor="lattice",
            line_scale=40
        )
        for tb in tables:
            df = tb.df.fillna("")
            table = df.values.tolist()
            tables_out.append(table)
    except Exception:
        pass

    if tables_out:
        return tables_out

    try:
        # 再 stream
        tables = camelot.read_pdf(
            str(pdf_path),
            pages=str(page_num),
            flavor="stream",
            row_tol=10
        )
        for tb in tables:
            df = tb.df.fillna("")
            table = df.values.tolist()
            tables_out.append(table)
    except Exception:
        pass

    return tables_out


# =========================
# pdfplumber 抽表
# =========================
def try_pdfplumber_tables(pdf_path: Path, page_num: int) -> List[List[List[str]]]:
    tables_out = []

    with pdfplumber.open(str(pdf_path)) as pdf:
        page = pdf.pages[page_num - 1]

        settings_list = [
            {
                "vertical_strategy": "lines",
                "horizontal_strategy": "lines",
                "intersection_tolerance": 5,
            },
            {
                "vertical_strategy": "text",
                "horizontal_strategy": "text",
                "snap_tolerance": 3,
                "join_tolerance": 3,
                "intersection_tolerance": 5,
            }
        ]

        for settings in settings_list:
            try:
                tables = page.extract_tables(table_settings=settings)
                if tables:
                    for tb in tables:
                        tables_out.append(flatten_table(tb))
            except Exception:
                continue

    return tables_out


# =========================
# 识别目标表
# =========================
def score_table_for_target(table: List[List[str]], market: str, side: str) -> int:
    """
    简单打分，选最像目标表的表
    """
    score = 0
    joined_rows = [" ".join([clean_text(c) for c in row]) for row in table]
    joined = "\n".join(joined_rows)

    if market == "DA" and "日前" in joined:
        score += 3
    if market == "RT" and "实时" in joined:
        score += 3

    if side == "gen" and "发电侧" in joined:
        score += 3
    if side == "load" and "用电侧" in joined:
        score += 3

    if "时刻" in joined:
        score += 2
    if "电价" in joined or "最高价" in joined or "最低价" in joined:
        score += 2

    # 包含 1~24 的部分数字
    hits = 0
    for h in range(1, 25):
        if re.search(rf"\b{h}\b", joined):
            hits += 1
    score += min(hits, 24)

    return score


def pick_best_table(tables: List[List[List[str]]], market: str, side: str) -> Optional[List[List[str]]]:
    if not tables:
        return None

    scored = [(score_table_for_target(tb, market, side), tb) for tb in tables]
    scored.sort(key=lambda x: x[0], reverse=True)
    best_score, best_tb = scored[0]
    if best_score < 6:
        return None
    return best_tb


# =========================
# 从表中解析小时数据
# =========================
def parse_hourly_from_table(
    table: List[List[str]],
    pdf_path: Path,
    page_num: int,
    report_date: str,
    market: str,
    side: str
) -> List[Dict]:
    """
    输出结构：
    [
      {
        report_date, pdf_file, page, market, side, metric,
        hour, value, source="table"
      },
      ...
    ]
    """
    rows = flatten_table(table)
    results = []

    current_hours = []
    current_metric = None

    for row in rows:
        row_clean = [clean_text(x) for x in row]
        non_empty = [x for x in row_clean if x != ""]
        if not non_empty:
            continue

        joined = " ".join(non_empty)

        # 更新小时行
        if is_hour_row(row_clean):
            hrs = extract_hours_from_row(row_clean)
            if len(hrs) >= 6:
                current_hours = hrs
            continue

        # 找 metric
        first_cell = row_clean[0] if row_clean else ""
        metric = detect_metric_from_row_label(first_cell, market, side)

        if metric is None:
            # 有些表第一格为空，但行里包含“最高价/最低价/电价”
            if "最高价" in joined:
                metric = "max_price"
            elif "最低价" in joined:
                metric = "min_price"
            elif "电价" in joined:
                metric = "price"

        if metric is None:
            continue

        current_metric = metric

        # 尝试解析本行数字
        values = []
        for cell in row_clean[1:]:
            v = normalize_num_str(cell)
            if v is not None:
                values.append(v)

        # 若第一格之外不够，尝试从整行文本中提取
        if len(values) < max(1, min(12, len(current_hours))):
            nums = re.findall(r"[-+]?\d+(?:\.\d+)?", joined)
            nums = [float(x) for x in nums]

            # 去掉小时号本身的干扰：
            # 若当前 hours 是 1~12 / 13~24，行里可能会混入这些时刻数字
            if current_hours:
                tmp = nums[:]
                filtered = []
                hour_set = set(current_hours)
                dropped_hours = 0
                for x in tmp:
                    if x.is_integer() and int(x) in hour_set and dropped_hours < len(hour_set):
                        dropped_hours += 1
                        continue
                    filtered.append(x)
                nums = filtered

            if len(nums) > len(values):
                values = nums

        if not current_hours:
            continue

        # 只取前 len(current_hours) 个
        values = values[:len(current_hours)]

        # 一一映射
        for h, v in zip(current_hours, values):
            results.append({
                "report_date": report_date,
                "pdf_file": pdf_path.name,
                "page": page_num,
                "market": market,
                "side": side,
                "metric": current_metric,
                "hour": h,
                "value": v,
                "source": "table"
            })

    # 去重：同一 metric/hour 保留首次出现
    if results:
        dedup = {}
        for r in results:
            key = (r["report_date"], r["pdf_file"], r["page"], r["market"], r["side"], r["metric"], r["hour"])
            if key not in dedup:
                dedup[key] = r
        results = list(dedup.values())

    return results


# =========================
# 页面级抽取
# =========================
def extract_one_target_page(
    pdf_path: Path,
    report_date: str,
    page_num: int,
    market: str,
    side: str
) -> Tuple[List[Dict], str]:
    """
    返回: (records, method)
    """
    # 1) Camelot
    tables = try_camelot_tables(pdf_path, page_num)
    best = pick_best_table(tables, market, side)
    if best is not None:
        recs = parse_hourly_from_table(best, pdf_path, page_num, report_date, market, side)
        if recs:
            return recs, "camelot"

    # 2) pdfplumber
    tables = try_pdfplumber_tables(pdf_path, page_num)
    best = pick_best_table(tables, market, side)
    if best is not None:
        recs = parse_hourly_from_table(best, pdf_path, page_num, report_date, market, side)
        if recs:
            return recs, "pdfplumber"

    return [], "failed"


# =========================
# QA
# =========================
def build_qa(detail_df: pd.DataFrame) -> pd.DataFrame:
    if detail_df.empty:
        return pd.DataFrame(columns=[
            "report_date", "pdf_file", "market", "side", "metric",
            "n_hours", "hours", "min_value", "max_value", "status"
        ])

    grp = (
        detail_df.groupby(["report_date", "pdf_file", "market", "side", "metric"], as_index=False)
        .agg(
            n_hours=("hour", "nunique"),
            hours=("hour", lambda x: ",".join(map(str, sorted(set(x))))),
            min_value=("value", "min"),
            max_value=("value", "max"),
        )
    )

    def judge(row):
        if row["metric"] == "price":
            return "OK" if row["n_hours"] == 24 else "BAD_HOURS"
        # 发电侧 max/min 有些早期日报可能不完整，可放宽
        return "OK" if row["n_hours"] in [3, 12, 24] else "CHECK"

    grp["status"] = grp.apply(judge, axis=1)
    return grp


# =========================
# 主流程
# =========================
def process_one_pdf(pdf_path: Path) -> Tuple[List[Dict], List[Dict]]:
    detail_records = []
    page_logs = []

    try:
        # 先读首页拿日期
        with pdfplumber.open(str(pdf_path)) as pdf:
            first_page_text = pdf.pages[0].extract_text() or ""

        report_date = parse_report_date_from_text(first_page_text)
        if report_date is None:
            report_date = parse_report_date_from_filename(pdf_path)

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
                "error": None
            })
            return detail_records, page_logs

        for t in targets:
            page_num = t["page"]
            market = t["market"]
            side = t["side"]

            recs, method = extract_one_target_page(
                pdf_path=pdf_path,
                report_date=report_date,
                page_num=page_num,
                market=market,
                side=side
            )

            detail_records.extend(recs)
            page_logs.append({
                "pdf_file": pdf_path.name,
                "report_date": report_date,
                "page": page_num,
                "market": market,
                "side": side,
                "method": method,
                "n_records": len(recs),
                "error": None
            })

    except Exception as e:
        page_logs.append({
            "pdf_file": pdf_path.name,
            "report_date": parse_report_date_from_filename(pdf_path),
            "page": None,
            "market": None,
            "side": None,
            "method": "error",
            "n_records": 0,
            "error": f"{type(e).__name__}: {e}"
        })

    return detail_records, page_logs


def main():
    ap = argparse.ArgumentParser(description="山东日报小时电价抽取（Camelot+pdfplumber）")
    ap.add_argument("--sample", type=int, default=None, help="仅处理前 N 个 PDF（用于快速试跑）")
    args = ap.parse_args()

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    pdf_dir = Path(PDF_DIR)
    pdf_files = sorted(pdf_dir.glob("*.pdf"))
    if args.sample is not None and args.sample < len(pdf_files):
        pdf_files = pdf_files[: args.sample]
        print(f"[INFO] 抽样模式：仅处理前 {len(pdf_files)} 个 PDF")

    if not pdf_files:
        print(f"[WARN] 目录下没有 PDF: {pdf_dir.resolve()}")
        return

    all_detail = []
    all_logs = []

    print(f"[INFO] 共发现 {len(pdf_files)} 个 PDF")

    for i, pdf_path in enumerate(pdf_files, start=1):
        print(f"[{i}/{len(pdf_files)}] 处理: {pdf_path.name}")
        detail_records, page_logs = process_one_pdf(pdf_path)
        all_detail.extend(detail_records)
        all_logs.extend(page_logs)

    detail_df = pd.DataFrame(all_detail)
    log_df = pd.DataFrame(all_logs)

    if not detail_df.empty:
        detail_df = detail_df.sort_values(
            by=["report_date", "pdf_file", "market", "side", "metric", "hour"]
        ).reset_index(drop=True)

    qa_df = build_qa(detail_df)

    detail_df.to_csv(OUT_DETAIL_CSV, index=False, encoding="utf-8-sig")
    qa_df.to_csv(OUT_QA_CSV, index=False, encoding="utf-8-sig")

    log_path = DATA_DIR / "sd_spot_price_extract_log.csv"
    log_df.to_csv(log_path, index=False, encoding="utf-8-sig")

    print(f"[DONE] 明细输出: {OUT_DETAIL_CSV}")
    print(f"[DONE] QA输出:  {OUT_QA_CSV}")
    print(f"[DONE] 日志输出: {log_path}")

    if not qa_df.empty:
        print("\n[QA汇总]")
        print(qa_df["status"].value_counts(dropna=False))


if __name__ == "__main__":
    main()