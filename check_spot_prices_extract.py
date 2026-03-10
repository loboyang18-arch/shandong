"""QA 脚本：检查现货小时电价提取是否完整（是否 24 小时）.

用法（示例）:
  python check_spot_prices_extract.py           # 全量检查
  python check_spot_prices_extract.py --sample 50  # 随机抽样 50 份日报检查
"""

import argparse
from pathlib import Path
import random
from collections import Counter

import pandas as pd
import pdfplumber

import sdpx_sync as mod


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", type=int, default=None, help="随机抽样 N 份日报进行检查（默认全量）")
    return ap.parse_args()


def main() -> None:
    args = parse_args()
    index_path = mod.INDEX_PATH
    records = mod.dedup_index_records(index_path)
    records = [r for r in records if Path(r.get("pdfPath", "")).exists()]
    total_reports = len(records)

    if args.sample is not None and args.sample < total_reports:
        records = random.sample(records, args.sample)
    print(f"将检查 {len(records)} 份日报（总共有 {total_reports} 份有 PDF）")

    rows = []
    for r in records:
        pdf_path = Path(r["pdfPath"])
        try:
            with pdfplumber.open(pdf_path) as pdf:
                full_text = "\n".join([(p.extract_text() or "") for p in pdf.pages])
        except Exception as e:
            print(f"[WARN] 打开 PDF 失败: {pdf_path}: {e}")
            continue

        report_date = mod.infer_report_date_from_meta(r, full_text)
        spot_rows = mod.parse_spot_prices_to_long(full_text, report_date)
        for row in spot_rows:
            rows.append(row)

    if not rows:
        print("未解析出任何 spot 行，请检查 parse_spot_prices_to_long。")
        return

    df = pd.DataFrame(rows)
    key_cols = ["report_date", "date", "stage", "side"]
    cnt = df.groupby(key_cols)["hour"].nunique().reset_index(name="n_hours")

    print("\n按 (report_date,date,stage,side) 统计小时数，前 20 行:")
    print(cnt.head(20))

    bad = cnt[cnt["n_hours"] != 24]
    print("\n小时数 != 24 的组合数量:", len(bad))
    if not bad.empty:
        # 按 n_hours 统计分布
        dist = Counter(bad["n_hours"])
        print("不同小时数分布:")
        for k in sorted(dist):
            print(f"  n_hours={k}: {dist[k]} 组")

        print("\n示例有问题的 10 组:")
        print(bad.head(10))

        # 展示一个具体组合的明细，方便人工对照原 PDF
        r0 = bad.head(1).iloc[0]
        print("\n示例问题组合明细:")
        print(r0)
        m = (df["report_date"] == r0["report_date"]) & \
            (df["date"] == r0["date"]) & \
            (df["stage"] == r0["stage"]) & \
            (df["side"] == r0["side"])
        print(df[m].sort_values("hour"))


if __name__ == "__main__":
    main()
