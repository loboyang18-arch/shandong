# sdpx_api_sync.py
# -*- coding: utf-8 -*-
"""
PMOS（山东电力交易中心）登录态 API 采集器（raw + 长表）

已接入（你抓到的）：
- /etrade-non/queryDayPowerOutputPrediction          (出力预测/实时出力)
- /etrade-non/queryActualMarketTradePriceNew        (实时市场出清/成交电价 - 推测 15min)
- /etrade-non/queryOnceDayTradeResult               (某日交易结果/出清结果 - 可能含电量等)

用法：
1) 增量：
   python sdpx_api_sync.py sync --days 3
2) 全量回补：
   python sdpx_api_sync.py sync --start 2024-07-01 --end 2026-02-20
3) 指定接口：
   python sdpx_api_sync.py sync --days 1 --apis power_output_prediction,rt_price,day_trade_result

输出：
- raw_api/{api_key}_{pdate}.json
- data_api/sdpx_long.csv  (统一长表；如果某接口解析器还未命中，会先只落 raw)
"""

import argparse
import json
import os
import time
from pathlib import Path
from datetime import datetime, timedelta
from typing import Dict, Any, List, Optional, Tuple

import requests
import pandas as pd


BASE = "https://pmos.sd.sgcc.com.cn"
REFERER = BASE + "/pxf-phbsd-settlement-infpubdisclosure/"
CURRENT_ROUTE = "/pxf-phbsd-settlement-infpubdisclosure/homePage/index"

ROOT = Path(__file__).resolve().parent
RAW_DIR = ROOT / "raw_api"
DATA_DIR = ROOT / "data_api"
RAW_DIR.mkdir(parents=True, exist_ok=True)
DATA_DIR.mkdir(parents=True, exist_ok=True)

COOKIE_PATH = ROOT / "cookie.txt"


# ------------------ helpers ------------------

def read_cookie() -> str:
    # 云端/CI：优先从环境变量读取（如 GitHub Actions Secrets）
    ck = os.environ.get("PMOS_COOKIE", "").strip()
    if ck:
        return ck
    if not COOKIE_PATH.exists():
        raise FileNotFoundError("未找到 cookie.txt（同目录放一行 Cookie），或设置环境变量 PMOS_COOKIE")
    ck = COOKIE_PATH.read_text(encoding="utf-8").strip()
    if not ck:
        raise RuntimeError("cookie.txt 为空")
    return ck


def build_session(cookie: str) -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json;charset=UTF-8",
        "Origin": BASE,
        "Referer": REFERER,
        "User-Agent": "Mozilla/5.0",
        "ClientTag": "OUTNET_BROWSE",
        "CurrentRoute": CURRENT_ROUTE,
        "Cookie": cookie,
    })
    return s


def post_json(session: requests.Session, url: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    r = session.post(url, json=payload, timeout=60)
    if r.status_code in (401, 403):
        raise RuntimeError(f"HTTP {r.status_code}：cookie/票据过期或无权限（刷新网页更新 cookie.txt）")
    r.raise_for_status()
    return r.json()


def daterange(start: str, end: str) -> List[str]:
    d0 = datetime.strptime(start, "%Y-%m-%d").date()
    d1 = datetime.strptime(end, "%Y-%m-%d").date()
    out = []
    d = d0
    while d <= d1:
        out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def to_dt(pdate: str, hhmm: str) -> Optional[pd.Timestamp]:
    # 支持 24:00 -> 次日 00:00
    try:
        hh, mm = hhmm.split(":")
        hh_i = int(hh)
        mm_i = int(mm)
    except Exception:
        return None
    base = datetime.strptime(pdate, "%Y-%m-%d")
    if hh_i == 24 and mm_i == 0:
        return pd.Timestamp(base + timedelta(days=1))
    if 0 <= hh_i <= 23 and 0 <= mm_i <= 59:
        return pd.Timestamp(base.replace(hour=hh_i, minute=mm_i, second=0))
    return None


def _pick_list_from_data(data: Any) -> Optional[List[Dict[str, Any]]]:
    """
    常见响应：
    - data: [...]
    - data: { list: [...] } / { rows: [...] } / { records: [...] }
    """
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in ["list", "rows", "records", "result", "data", "items"]:
            v = data.get(k)
            if isinstance(v, list):
                return v
    return None


# ------------------ parsers ------------------

def parse_time_record_recound(resp: Dict[str, Any], pdate: str, api_conf: Dict[str, Any]) -> pd.DataFrame:
    """
    解析结构：data=[{dataTime, record, recound}, ...]
    """
    data = resp.get("data")
    arr = _pick_list_from_data(data)
    if not arr:
        return pd.DataFrame()

    unit = api_conf.get("unit", "")
    series_map = api_conf.get("series_map", {})

    rows = []
    for item in arr:
        if not isinstance(item, dict):
            continue
        t = item.get("dataTime")
        if not isinstance(t, str):
            continue
        dt = to_dt(pdate, t)
        if dt is None:
            continue

        for field, (metric, metric_cn) in series_map.items():
            v = item.get(field)
            if v is None:
                continue
            try:
                v_float = float(v)
            except Exception:
                continue
            rows.append({
                "datetime": dt,
                "pdate": pdate,
                "metric": metric,
                "metric_cn": metric_cn,
                "series": field,
                "value": v_float,
                "unit": unit,
            })

    df = pd.DataFrame(rows)
    if not df.empty:
        df = df.sort_values(["datetime", "metric"]).reset_index(drop=True)
    return df


def parse_market_price_generic(resp: Dict[str, Any], pdate: str, api_conf: Dict[str, Any]) -> pd.DataFrame:
    """
    先给一个“通用电价曲线解析器”（不依赖你给的结构细节）：
    - 在 data 里找 list
    - 时间字段候选：dataTime/time/pointTime
    - 价格字段候选：price/clearingPrice/record/value
    - 可能还有两条曲线：da/rt 或 预测/实际

    解析不到也没关系：raw 已保存，你把 raw 的 data 结构贴我，我再写死解析器。
    """
    data = resp.get("data")
    arr = _pick_list_from_data(data)
    if not arr:
        return pd.DataFrame()

    unit = api_conf.get("unit", "")
    metric = api_conf.get("metric", "rt_price")
    metric_cn = api_conf.get("metric_cn", "电价")

    time_keys = ["dataTime", "time", "pointTime", "hhmm", "sj"]
    value_keys = ["price", "clearingPrice", "tradePrice", "record", "value", "val"]

    rows = []
    for item in arr:
        if not isinstance(item, dict):
            continue

        t = None
        for k in time_keys:
            if isinstance(item.get(k), str):
                t = item.get(k)
                break
        if not t:
            continue
        dt = to_dt(pdate, t) or pd.to_datetime(f"{pdate} {t}", errors="coerce")
        if pd.isna(dt):
            continue

        v = None
        for k in value_keys:
            if item.get(k) is not None:
                v = item.get(k)
                break
        if v is None:
            continue
        try:
            v_float = float(v)
        except Exception:
            continue

        rows.append({
            "datetime": pd.Timestamp(dt),
            "pdate": pdate,
            "metric": metric,
            "metric_cn": metric_cn,
            "series": api_conf.get("series", "default"),
            "value": v_float,
            "unit": unit,
        })

    df = pd.DataFrame(rows)
    if not df.empty:
        df = df.sort_values(["datetime"]).reset_index(drop=True)
    return df


def parse_day_trade_result_stub(resp: Dict[str, Any], pdate: str, api_conf: Dict[str, Any]) -> pd.DataFrame:
    """
    交易结果接口结构未知：先不强行解析，避免误解析。
    策略：只落 raw；如果 data 里有明确 15min 序列也会被 generic 捕捉（可选）。
    """
    # 先尝试通用 list 解析（有些“交易结果”也是按时段 list）
    df = parse_market_price_generic(resp, pdate, {
        **api_conf,
        "metric": api_conf.get("metric", "day_trade_metric"),
        "metric_cn": api_conf.get("metric_cn", "交易结果指标"),
        "series": api_conf.get("series", "default"),
    })
    return df


PARSERS = {
    "parse_time_record_recound": parse_time_record_recound,
    "parse_market_price_generic": parse_market_price_generic,
    "parse_day_trade_result_stub": parse_day_trade_result_stub,
}


# ------------------ API registry ------------------

APIS = {
    # 你已经验证返回是 dataTime/record/recound（15min）
    "power_output_prediction": {
        "path": "/px-phbsd-settlement-infpubdisclosure/etrade-non/queryDayPowerOutputPrediction",
        "method": "POST",
        "payload": lambda pdate: {"pdate": pdate},
        "parser": "parse_time_record_recound",
        "unit": "MW",
        "series_map": {
            "record": ("power_output_pred", "预测出力"),
            "recound": ("power_output_real", "实时出力"),
        },
    },

    # 你截图抓到：queryActualMarketTradePriceNew
    # payload 你截图里 content-length=22，极可能也是 {"pdate":"YYYY-MM-DD"}
    "rt_price": {
        "path": "/px-phbsd-settlement-infpubdisclosure/etrade-non/queryActualMarketTradePriceNew",
        "method": "POST",
        "payload": lambda pdate: {"pdate": pdate},
        "parser": "parse_market_price_generic",   # 先用通用解析，raw 落地后再精确化
        "unit": "元/MWh",
        "metric": "rt_clearing_price",
        "metric_cn": "实时出清电价",
        "series": "rt",
    },

    # 你截图抓到：queryOnceDayTradeResult
    "day_trade_result": {
        "path": "/px-phbsd-settlement-infpubdisclosure/etrade-non/queryOnceDayTradeResult",
        "method": "POST",
        "payload": lambda pdate: {"pdate": pdate},
        "parser": "parse_day_trade_result_stub",
        "unit": "",
        "metric": "day_trade_result",
        "metric_cn": "交易结果",
        "series": "summary",
    },
}


def fetch_one_day(session: requests.Session, api_key: str, pdate: str, sleep_sec: float = 0.2) -> Tuple[Path, pd.DataFrame]:
    conf = APIS[api_key]
    url = BASE + conf["path"]
    payload = conf["payload"](pdate)

    resp = post_json(session, url, payload)

    raw_path = RAW_DIR / f"{api_key}_{pdate}.json"
    raw_path.write_text(json.dumps(resp, ensure_ascii=False, indent=2), encoding="utf-8")

    parser_name = conf["parser"]
    df = PARSERS[parser_name](resp, pdate, conf)
    if not df.empty:
        df["api_key"] = api_key
        df["api_path"] = conf["path"]

    time.sleep(sleep_sec)
    return raw_path, df


def cmd_sync(args):
    cookie = read_cookie()
    sess = build_session(cookie)

    api_keys = [x.strip() for x in args.apis.split(",") if x.strip()]
    for k in api_keys:
        if k not in APIS:
            raise RuntimeError(f"未知 api_key={k}，当前可用：{list(APIS.keys())}")

    if args.days is not None:
        end = datetime.now().date()
        start = end - timedelta(days=args.days - 1)
        dates = daterange(start.isoformat(), end.isoformat())
    else:
        if not args.start or not args.end:
            raise RuntimeError("需要 --days N 或者 --start/--end")
        dates = daterange(args.start, args.end)

    all_long = []

    for pdate in dates:
        for api_key in api_keys:
            raw_path, df = fetch_one_day(sess, api_key, pdate, sleep_sec=args.sleep)
            print(f"[OK] api={api_key} pdate={pdate} raw={raw_path.name} points={len(df)}")
            if not df.empty:
                all_long.append(df)

    if all_long:
        out = pd.concat(all_long, ignore_index=True)

        # 统一字段顺序（更“工程”）
        cols = ["datetime", "pdate", "metric", "metric_cn", "series", "value", "unit", "api_key", "api_path"]
        out = out[[c for c in cols if c in out.columns]]

        out_path = DATA_DIR / "sdpx_long.csv"
        out.to_csv(out_path, index=False, encoding="utf-8-sig")
        print("[DONE] long table ->", out_path)
    else:
        print("[DONE] no points parsed; raw 已落地，下一步按 raw 精确写解析器")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("sync")
    sp.add_argument("--days", type=int, default=None, help="最近N天（增量）")
    sp.add_argument("--start", type=str, default=None, help="YYYY-MM-DD")
    sp.add_argument("--end", type=str, default=None, help="YYYY-MM-DD")
    sp.add_argument("--sleep", type=float, default=0.2)
    sp.add_argument("--apis", type=str, default="power_output_prediction,rt_price,day_trade_result",
                    help="逗号分隔 api_key")
    sp.set_defaults(func=cmd_sync)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
