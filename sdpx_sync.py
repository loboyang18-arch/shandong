# sdpx_sync.py
# -*- coding: utf-8 -*-
"""
工程级：山东电力市场运行日报（PMOS）自动采集 + 增量更新 + 分类长表解析（tidy long tables）

你当前已验证：cookie.txt 可用，PDF 下载正常。本版本以 cookie.txt 为主（最稳）。

功能
1) sync
   - 调用 getData 分页获取日报列表
   - 按 fileId 去重，避免 index.jsonl 重复追加
   - 下载 PDF 到 reports/
   - 写 state/index.jsonl（元数据索引）与 state/state.json（游标）
   - --full 全量；默认增量（只更新最新）

2) parse
   - 读取 index.jsonl（按 fileId 去重）
   - 对每个 PDF 抽取文本（pdfplumber）
   - 按“类别”输出长表（tidy）到 data/：
       meta_reports.csv
       mtc_trade_long.csv
       spot_prices_hourly_long.csv
       peak_daily_long.csv

依赖
pip install requests pdfplumber pandas

运行
# 全量下载
python sdpx_sync.py sync --full

# 日常增量（只更新最新）
python sdpx_sync.py sync

# 解析为长表（按类别）
python sdpx_sync.py parse

cookie.txt
同目录放一行 Cookie（从浏览器 DevTools 复制 Cookie: 后整段）
"""

import os
import re
import json
import time
import argparse
from pathlib import Path
from typing import Dict, Any, List, Optional, Set, Tuple

import requests
import pdfplumber
import pandas as pd


# =========================
# 站点常量
# =========================
BASE = "https://pmos.sd.sgcc.com.cn"
LIST_URL = BASE + "/px-phbsd-settlement-infpubdisclosure/unstructuredcommon/getData"
PDF_URL_TMPL = BASE + "/px-settlement-infpubmeex/fileService/preview?fileId={file_id}"

MARKET_ID = "PHBSD"
INFORMATION_ID = "1607d409-652e-4948-85be-2d77d7556016"
REFERER = BASE + "/pxf-phbsd-settlement-infpubdisclosure/"
CURRENT_ROUTE = "/pxf-phbsd-settlement-infpubdisclosure/homePage/index"


# =========================
# 路径
# =========================
ROOT = Path(__file__).resolve().parent
STATE_DIR = ROOT / "state"
REPORT_DIR = ROOT / "reports"
DATA_DIR = ROOT / "data"

STATE_DIR.mkdir(parents=True, exist_ok=True)
REPORT_DIR.mkdir(parents=True, exist_ok=True)
DATA_DIR.mkdir(parents=True, exist_ok=True)

STATE_PATH = STATE_DIR / "state.json"
INDEX_PATH = STATE_DIR / "index.jsonl"
COOKIE_PATH = ROOT / "cookie.txt"


# =========================
# 工具函数
# =========================
def safe_filename(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "_", s).strip()


def parse_attachment_field(attachment_str: str) -> List[Dict[str, Any]]:
    if not attachment_str:
        return []
    try:
        return json.loads(attachment_str)
    except Exception:
        attachment_str = attachment_str.replace('\\"', '"')
        return json.loads(attachment_str)


def load_state() -> Dict[str, Any]:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {
        "cursor": {
            "max_validDate": None,
            "max_report_date": None,
        },
        "last_run_ts": None
    }


def save_state(state: Dict[str, Any]) -> None:
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def report_date_from_item(it: Dict[str, Any]) -> Optional[str]:
    y, m, d = it.get("fyear"), it.get("fmonth"), it.get("fday")
    if y and m and d:
        return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
    return it.get("report_date")


def is_newer(a: Optional[str], b: Optional[str]) -> bool:
    if a is None:
        return False
    if b is None:
        return True
    return a > b


def build_session(cookie_header: str) -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json;charset=UTF-8",
        "Origin": BASE,
        "Referer": REFERER,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/144.0.0.0 Safari/537.36",
        "ClientTag": "OUTNET_BROWSE",
        "CurrentRoute": CURRENT_ROUTE,
        "Cookie": cookie_header,
    })
    return s


def read_cookie_txt() -> str:
    # 云端/CI：优先从环境变量读取（如 GitHub Actions Secrets）
    ck = os.environ.get("PMOS_COOKIE", "").strip()
    if ck:
        return ck
    if not COOKIE_PATH.exists():
        raise FileNotFoundError("未找到 cookie.txt。请把浏览器抓到的 Cookie（一行）保存为 cookie.txt，或设置环境变量 PMOS_COOKIE")
    ck = COOKIE_PATH.read_text(encoding="utf-8").strip()
    if not ck:
        raise RuntimeError("cookie.txt 为空。请粘贴 Cookie（一行）。")
    return ck


def fetch_page(session: requests.Session, page_num: int, page_size: int) -> Dict[str, Any]:
    payload = {
        "data": {
            "operateTimeArr": [],
            "customInfoName": "",
            "sourceName": "",
            "marketId": MARKET_ID,
            "informationIds": [INFORMATION_ID],
        },
        "pageInfo": {
            "pageSizes": [10, 20, 50, 100],
            "pageSize": page_size,
            "pageNum": page_num
        }
    }
    r = session.post(LIST_URL, json=payload, timeout=30)
    r.raise_for_status()
    return r.json()


def download_pdf_with_retry(session: requests.Session, file_id: str, out_path: Path,
                           max_retry: int = 3, sleep_sec: float = 1.0) -> Tuple[bool, Optional[str]]:
    """
    返回 (downloaded, err_msg). 如果文件已存在且足够大，视为跳过（downloaded=False, err=None）
    """
    if out_path.exists() and out_path.stat().st_size > 10_000:
        return False, None

    url = PDF_URL_TMPL.format(file_id=file_id)
    last_err = None
    for k in range(1, max_retry + 1):
        try:
            with session.get(url, stream=True, timeout=60) as r:
                if r.status_code in (401, 403):
                    return False, f"HTTP {r.status_code} (cookie可能过期/被拦)"
                r.raise_for_status()
                with open(out_path, "wb") as f:
                    for chunk in r.iter_content(chunk_size=1024 * 128):
                        if chunk:
                            f.write(chunk)
            return True, None
        except Exception as e:
            last_err = str(e)
            time.sleep(sleep_sec * k)
    return False, last_err


def load_existing_fileids() -> Set[str]:
    s: Set[str] = set()
    if not INDEX_PATH.exists():
        return s
    with open(INDEX_PATH, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                fid = obj.get("fileId")
                if fid:
                    s.add(fid)
            except Exception:
                continue
    return s


def dedup_index_records(index_path: Path) -> List[Dict[str, Any]]:
    """按 fileId 去重，保留最后出现的一条。"""
    mp: Dict[str, Dict[str, Any]] = {}
    if not index_path.exists():
        return []
    with open(index_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            fid = obj.get("fileId") or obj.get("guid") or line
            mp[fid] = obj
    return list(mp.values())


def _index_sort_key(r: Dict[str, Any]) -> str:
    """用于按日期倒序：report_date 优先，否则 validDate，缺的排最后。"""
    return (r.get("report_date") or r.get("validDate") or "")[:10] or "0000-00-00"


def write_index_sorted(index_path: Path, records: List[Dict[str, Any]]) -> None:
    """将索引按 report_date 倒序重写（最新在前）。"""
    sorted_records = sorted(records, key=_index_sort_key, reverse=True)
    with open(index_path, "w", encoding="utf-8") as f:
        for r in sorted_records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


# =========================
# 同步：全量/增量
# =========================
def sync_reports(full: bool, page_size: int, sleep_sec: float, max_pages: Optional[int]) -> None:
    state = load_state()
    max_valid = state.get("cursor", {}).get("max_validDate")
    max_rdate = state.get("cursor", {}).get("max_report_date")

    cookie_header = read_cookie_txt()
    print(f"[COOKIE] using {'PMOS_COOKIE' if os.environ.get('PMOS_COOKIE') else 'cookie.txt'}, len={len(cookie_header)}")

    session = build_session(cookie_header)

    known_fileids = load_existing_fileids()
    if known_fileids:
        print(f"[DEDUP] existing fileIds={len(known_fileids)} from {INDEX_PATH.name}")

    page_num = 1
    total = None
    appended = 0
    downloaded = 0

    idx_fp = open(INDEX_PATH, "a", encoding="utf-8")

    while True:
        if max_pages is not None and page_num > max_pages:
            break

        try:
            data = fetch_page(session, page_num, page_size)
        except requests.HTTPError as e:
            raise RuntimeError(
                f"getData HTTPError: {e}\n"
                f"建议：刷新网页后更新 cookie.txt，再重跑（脚本会断点续跑）。"
            )

        if data.get("status") != 0:
            raise RuntimeError(
                f"getData status!=0: message={data.get('message')}\n"
                f"建议：刷新网页后更新 cookie.txt，再重跑（脚本会断点续跑）。"
            )

        payload = data.get("data") or {}
        if total is None:
            total = payload.get("total")
            print(f"[INFO] total={total}")

        items = payload.get("list") or []
        if not items:
            break

        any_new_in_page = False

        for it in items:
            atts = parse_attachment_field(it.get("attachment", ""))
            if not atts:
                continue
            file_id = atts[0].get("id")
            file_name = atts[0].get("name") or (it.get("title", "") + ".pdf")
            if not file_id:
                continue

            # 去重：已存在则跳过（避免 index.jsonl 重复追加）
            if file_id in known_fileids:
                continue

            validDate = it.get("validDate")
            rdate = report_date_from_item(it)

            if full:
                is_new = True
            else:
                is_new = is_newer(validDate, max_valid) or is_newer(rdate, max_rdate)

            if not is_new and not full:
                continue

            any_new_in_page = True

            date_prefix = (rdate + "_") if rdate else ""
            out_pdf_name = date_prefix + safe_filename(file_name)
            out_pdf_path = REPORT_DIR / out_pdf_name

            record = {
                "title": it.get("title"),
                "fyear": it.get("fyear"),
                "fmonth": it.get("fmonth"),
                "fday": it.get("fday"),
                "report_date": rdate,
                "validDate": validDate,
                "operateDate": it.get("operateDate"),
                "publishType": it.get("publishType"),
                "infoCode": it.get("infoCode"),
                "informationId": it.get("informationId"),
                "guid": it.get("guid"),
                "marketId": it.get("marketId"),
                "fileId": file_id,
                "fileName": file_name,
                "pdfPath": str(out_pdf_path),
            }
            idx_fp.write(json.dumps(record, ensure_ascii=False) + "\n")
            appended += 1
            known_fileids.add(file_id)

            ok, err = download_pdf_with_retry(session, file_id, out_pdf_path, max_retry=3, sleep_sec=1.0)
            if err:
                raise RuntimeError(
                    f"下载失败：{it.get('title')} fileId={file_id} err={err}\n"
                    f"若为 401/403：cookie 过期。刷新网页后更新 cookie.txt，重跑即可断点续跑。"
                )
            if ok:
                downloaded += 1
                print(f"[DL] {downloaded:04d} {out_pdf_path.name}")

            # 更新游标
            if is_newer(validDate, max_valid):
                max_valid = validDate
            if is_newer(rdate, max_rdate):
                max_rdate = rdate

            time.sleep(sleep_sec)

        page_num += 1

        # 增量：这一页都没有新数据（且 dedup 后无新增） -> 停止
        if not full and not any_new_in_page:
            break

        # 全量：按 total 计算最大页数
        if full and total is not None:
            max_pages_calc = (total + page_size - 1) // page_size
            if page_num > max_pages_calc:
                break

    idx_fp.close()

    # 去重并按 report_date 倒序重写 index.jsonl（最新日报在前）
    records = dedup_index_records(INDEX_PATH)
    write_index_sorted(INDEX_PATH, records)
    print(f"[SORT] index.jsonl 已按 report_date 倒序重写，共 {len(records)} 条")

    state["cursor"]["max_validDate"] = max_valid
    state["cursor"]["max_report_date"] = max_rdate
    state["last_run_ts"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    save_state(state)

    print(f"[DONE] appended_index={appended} pdf_downloaded={downloaded}")
    print(f"[STATE] max_validDate={max_valid} max_report_date={max_rdate}")
    print(f"[OUT] index={INDEX_PATH}")
    print(f"[OUT] pdf_dir={REPORT_DIR}")


# =========================
# 解析：按“类别”输出长表（tidy）
# =========================
TRADE_TYPES = [
    ("双边协商交易", "bilateral"),
    ("集中竞价交易", "centralized"),
    ("月内集中竞价", "intra_month"),
    ("滚动撮合", "rolling"),
    ("挂牌交易", "listing"),
    ("合计", "total"),
]


def infer_report_date_from_meta(meta: Dict[str, Any], full_text: str) -> str:
    rd = meta.get("report_date")
    if rd:
        return rd
    y, m, d = meta.get("fyear"), meta.get("fmonth"), meta.get("fday")
    if y and m and d:
        return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
    mm = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", full_text)
    if mm:
        return f"{int(mm.group(1)):04d}-{int(mm.group(2)):02d}-{int(mm.group(3)):02d}"
    return "UNKNOWN"


def parse_table1_to_long(text: str, report_date: str) -> List[Dict[str, Any]]:
    """
    表1 中长期交易 -> 长表
    report_date, date, trade_type, trade_type_cn, metric, value
    """
    rows: List[Dict[str, Any]] = []
    m = re.search(r"表\s*1.*?中长期交易(.*?)(?:\n\s*（二）|\n\s*二、|\Z)", text, flags=re.S)
    if not m or report_date == "UNKNOWN":
        return rows
    block = m.group(1)

    line_pat = re.compile(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日\s+(.*)")
    for raw in block.splitlines():
        raw = raw.strip()
        mm = line_pat.match(raw)
        if not mm:
            continue
        month = int(mm.group(1))
        day = int(mm.group(2))
        rest = mm.group(3)

        nums = re.findall(r"-?\d+(?:\.\d+)?", rest)
        # 当前版本：只吃 12 个数字齐全的行（后续可扩展支持 '-' 缺失对齐）
        if len(nums) != 12:
            continue

        pairs = [(nums[i], nums[i + 1]) for i in range(0, 12, 2)]
        date = f"{report_date[:4]}-{month:02d}-{day:02d}"

        for (cn, key), (vol, price) in zip(TRADE_TYPES, pairs):
            rows.append({
                "report_date": report_date,
                "date": date,
                "trade_type": key,
                "trade_type_cn": cn,
                "metric": "volume_100m_kwh",
                "value": float(vol),
            })
            rows.append({
                "report_date": report_date,
                "date": date,
                "trade_type": key,
                "trade_type_cn": cn,
                "metric": "wavg_price_yuan_mwh",
                "value": float(price),
            })
    return rows


def parse_spot_prices_to_long(text: str, report_date: str) -> List[Dict[str, Any]]:
    """
    表2/表3 现货小时电价 -> 长表
    report_date, date, stage(DA/RT), side(gen/load), hour(1-24), metric(price/price_max/price_min), value
    """
    out: List[Dict[str, Any]] = []

    def emit(stage_date: str, stage: str, side: str, hour: int, metric: str, value: float):
        if stage_date == "UNKNOWN":
            return
        out.append({
            "report_date": report_date,
            "date": stage_date,
            "stage": stage,
            "side": side,
            "hour": hour,
            "metric": metric,
            "value": value,
        })

    def parse_block(block: str, stage: str, stage_date: str):
        gen_pat = re.search(r"（一）.*?发电侧.*?(?:小时级电价|电价)(.*?)(?:（二）|\Z)", block, flags=re.S)
        if gen_pat:
            gb = gen_pat.group(1)
            # 可能被拆成多行/多段：用 findall 收集所有片段，再拼接
            max_nums: List[float] = []
            for m in re.findall(r"最高价\s+([-\d\.\s]+)", gb):
                max_nums.extend([float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", m)])

            min_nums: List[float] = []
            for m in re.findall(r"最低价\s+([-\d\.\s]+)", gb):
                min_nums.extend([float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", m)])

            if max_nums and min_nums:
                n = min(len(max_nums), len(min_nums), 24)
                for h in range(1, n + 1):
                    emit(stage_date, stage, "gen", h, "price_max", max_nums[h - 1])
                    emit(stage_date, stage, "gen", h, "price_min", min_nums[h - 1])
            else:
                # 兜底：只有一条“电价 ...”的情况，同样考虑多段
                price_nums: List[float] = []
                for m in re.findall(r"电价\s+([-\d\.\s]+)", gb):
                    price_nums.extend([float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", m)])
                if price_nums:
                    n = min(len(price_nums), 24)
                    for h in range(1, n + 1):
                        emit(stage_date, stage, "gen", h, "price", price_nums[h - 1])

        load_pat = re.search(r"（二）.*?用电侧.*?小时级电价(.*?)(?:图|\Z)", block, flags=re.S)
        if load_pat:
            lb = load_pat.group(1)
            price_nums: List[float] = []
            for m in re.findall(r"电价\s+([-\d\.\s]+)", lb):
                price_nums.extend([float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", m)])
            if price_nums:
                n = min(len(price_nums), 24)
                for h in range(1, n + 1):
                    emit(stage_date, stage, "load", h, "price", price_nums[h - 1])

    if report_date == "UNKNOWN":
        return out

    # 表2（DA）
    m2 = re.search(r"表\s*2\s+.*?日前.*?现货交易(.*?)(?:表\s*3|\Z)", text, flags=re.S)
    if m2:
        parse_block(m2.group(1), stage="DA", stage_date=report_date)

    # 表3（RT）：尽量从正文抓前一日日期，抓不到就先用 report_date（后续可升级为 report_date-1）
    m3 = re.search(r"表\s*3\s+.*?实时.*?现货交易(.*?)(?:注：|\Z)", text, flags=re.S)
    if m3:
        prev_date = None
        mm = re.search(r"（三）\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日.*?日前、实时现货交易", text)
        if mm:
            prev_date = f"{report_date[:4]}-{int(mm.group(1)):02d}-{int(mm.group(2)):02d}"
        parse_block(m3.group(1), stage="RT", stage_date=prev_date or report_date)

    return out


def parse_peak_to_long(text: str, report_date: str) -> List[Dict[str, Any]]:
    """
    预测峰值负荷及构成 -> 长表
    report_date, metric, value
    """
    rows: List[Dict[str, Any]] = []
    if report_date == "UNKNOWN":
        return rows

    pat = re.search(
        r"(预测日调度最高用电负荷|预测日调度最高负荷)\s*([0-9]+(?:\.[0-9]+)?)\s*万千瓦（([0-9:]+)）.*?其中，"
        r"\s*跨省区送电\s*([-\d\.]+)\s*万千瓦，风电\s*([-\d\.]+)\s*万千瓦，光伏\s*([-\d\.]+)\s*万千瓦，"
        r"\s*核电.*?出力\s*([-\d\.]+)\s*万千瓦，自备电厂.*?出力\s*([-\d\.]+)\s*万千瓦(?:，调试.*?出力\s*([-\d\.]+)\s*万千瓦)?",
        text, flags=re.S
    )
    if not pat:
        return rows

    kv = {
        "peak_load_wankw": float(pat.group(2)),
        "peak_time": pat.group(3),  # 字符串
        "tie_line_wankw": float(pat.group(4)),
        "wind_wankw": float(pat.group(5)),
        "pv_wankw": float(pat.group(6)),
        "nuclear_wankw": float(pat.group(7)),
        "captive_wankw": float(pat.group(8)),
        "test_wankw": float(pat.group(9)) if pat.group(9) else None,
    }
    for k, v in kv.items():
        if v is None:
            continue
        rows.append({"report_date": report_date, "metric": k, "value": v})
    return rows


def parse_reports_to_long_tables(index_path: Path, data_dir: Path) -> None:
    records = dedup_index_records(index_path)
    if not records:
        raise FileNotFoundError("缺少 state/index.jsonl 或为空，请先运行 sync")

    meta_rows: List[Dict[str, Any]] = []
    mtc_rows: List[Dict[str, Any]] = []
    spot_rows: List[Dict[str, Any]] = []
    peak_rows: List[Dict[str, Any]] = []

    for meta in records:
        pdf_path = Path(meta.get("pdfPath", ""))
        if not pdf_path.exists():
            continue

        try:
            with pdfplumber.open(pdf_path) as pdf:
                full_text = "\n".join([(p.extract_text() or "") for p in pdf.pages])
        except Exception as e:
            meta_rows.append({
                "report_date": meta.get("report_date") or "UNKNOWN",
                "title": meta.get("title"),
                "validDate": meta.get("validDate"),
                "operateDate": meta.get("operateDate"),
                "fileId": meta.get("fileId"),
                "fileName": meta.get("fileName"),
                "pdfPath": meta.get("pdfPath"),
                "parse_error": str(e),
            })
            continue

        report_date = infer_report_date_from_meta(meta, full_text)

        # A) meta（本身就是“近似宽表”：每日报一行）
        meta_rows.append({
            "report_date": report_date,
            "title": meta.get("title"),
            "validDate": meta.get("validDate"),
            "operateDate": meta.get("operateDate"),
            "fileId": meta.get("fileId"),
            "fileName": meta.get("fileName"),
            "pdfPath": meta.get("pdfPath"),
        })

        # B) 中长期表1 -> 长表行
        mtc_rows.extend(parse_table1_to_long(full_text, report_date))

        # C) 现货小时电价（表2/3）-> 长表行
        spot_rows.extend(parse_spot_prices_to_long(full_text, report_date))

        # D) 峰值负荷预测（正文）-> 长表行
        peak_rows.extend(parse_peak_to_long(full_text, report_date))

    # ===== 输出：直接生成“宽表” =====
    # meta：每日报一行，基本已是宽表
    df_meta = pd.DataFrame(meta_rows)
    df_meta.to_csv(data_dir / "meta_reports.csv", index=False, encoding="utf-8-sig")

    # 中长期：日报 + 对应自然日 一行；列 = 交易类型 + 指标
    if mtc_rows:
        df_mtc_long = pd.DataFrame(mtc_rows)
        df_mtc_long["col"] = df_mtc_long["trade_type"] + "_" + df_mtc_long["metric"]
        mtc_idx = ["report_date", "date"]
        df_mtc_wide = df_mtc_long.pivot_table(
            index=mtc_idx, columns="col", values="value", aggfunc="first"
        ).reset_index()
        df_mtc_wide.columns.name = None
        df_mtc_wide.to_csv(data_dir / "mtc_trade_daily_wide.csv", index=False, encoding="utf-8-sig")

    # 分时电价：每个 (report_date, date, stage, side, hour) 一行；列 = 各 metric
    if spot_rows:
        df_spot_long = pd.DataFrame(spot_rows)
        spot_idx = ["report_date", "date", "stage", "side", "hour"]
        df_spot_wide = df_spot_long.pivot_table(
            index=spot_idx, columns="metric", values="value", aggfunc="first"
        ).reset_index()
        df_spot_wide.columns.name = None
        df_spot_wide.to_csv(data_dir / "spot_prices_hourly_wide.csv", index=False, encoding="utf-8-sig")

    # 峰值等：每个 report_date 一行；列 = 各 metric
    if peak_rows:
        df_peak_long = pd.DataFrame(peak_rows)
        peak_idx = ["report_date"]
        df_peak_wide = df_peak_long.pivot_table(
            index=peak_idx, columns="metric", values="value", aggfunc="first"
        ).reset_index()
        df_peak_wide.columns.name = None
        df_peak_wide.to_csv(data_dir / "peak_daily_wide.csv", index=False, encoding="utf-8-sig")

    print("[DONE] wrote wide tables:")
    print(" -", data_dir / "meta_reports.csv")
    print(" -", data_dir / "mtc_trade_daily_wide.csv")
    print(" -", data_dir / "spot_prices_hourly_wide.csv")
    print(" -", data_dir / "peak_daily_wide.csv")
    print("[NOTE] 已改为直接输出宽表；原长表生成逻辑仅作为内部中间结构使用。")


# =========================
# CLI
# =========================
def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    sp_sync = sub.add_parser("sync", help="下载日报 PDF + 更新 index/state")
    sp_sync.add_argument("--full", action="store_true", help="全量扫描并下载（首次建库用）")
    sp_sync.add_argument("--page_size", type=int, default=100, help="分页大小(10/20/50/100)，建议100")
    sp_sync.add_argument("--sleep", type=float, default=0.25, help="每份PDF下载间隔秒")
    sp_sync.add_argument("--max_pages", type=int, default=None, help="限制最多扫多少页（测试用）")

    sub.add_parser("parse", help="解析 PDF 直接输出按类别的宽表（data/*.csv）")

    args = ap.parse_args()

    if args.cmd == "sync":
        sync_reports(full=args.full, page_size=args.page_size, sleep_sec=args.sleep, max_pages=args.max_pages)
    elif args.cmd == "parse":
        parse_reports_to_long_tables(INDEX_PATH, DATA_DIR)
    else:
        raise RuntimeError("Unknown cmd")

if __name__ == "__main__":
    main()
