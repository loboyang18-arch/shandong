# 山东电力市场（PMOS）数据采集

从山东电力交易中心 PMOS 网站自动采集运行日报（PDF）与 API 数据，支持增量更新与长表解析。

## 目录结构

```
shandong/
├── cookie.txt          # 登录态 Cookie（浏览器复制一整行，必填）
├── requirements.txt    # Python 依赖
├── sdpx_sync.py        # 日报 PDF 采集 + 解析
├── sdpx_api_sync.py    # API 接口采集（出力预测、实时电价、交易结果等）
├── state/              # 同步状态与元数据
│   ├── state.json      # 游标（增量 sync 用）
│   └── index.jsonl     # 日报元数据索引
├── reports/            # 下载的日报 PDF
├── data/               # 日报解析后的长表（meta、交易、电价、峰谷等）
├── raw_api/            # API 原始 JSON 响应
└── data_api/           # API 解析后的长表（如 sdpx_long.csv）
```

## 环境与依赖

```bash
pip install -r requirements.txt
```

主要依赖：`requests`、`playwright`、`pdfplumber`、`pandas`。

## Cookie 配置

1. 浏览器登录 [PMOS](https://pmos.sd.sgcc.com.cn)，打开开发者工具 → Network，刷新页面。
2. 任选一条请求，复制请求头里的 **Cookie** 整段。
3. 在项目根目录新建 `cookie.txt`，粘贴为**一行**保存。

Cookie 过期后需重新抓取并更新 `cookie.txt`。

**云端 / CI**：可不放文件，改为设置环境变量 `PMOS_COOKIE`（值为整段 Cookie 字符串）。脚本会优先使用该变量。

---

## 发布到 GitHub / 云端运行

### 必须做的

1. **不要提交敏感信息**  
   已通过 `.gitignore` 排除 `cookie.txt`、`state/`、`reports/`、`data/`、`raw_api/`、`data_api/` 等。首次 `git add` 前确认没有 `git add cookie.txt`。

2. **在云端提供 Cookie**  
   - **GitHub Actions**：在仓库 Settings → Secrets and variables → Actions 里新增 Secret，名称填 `PMOS_COOKIE`，值为浏览器复制的整段 Cookie。  
   - **其他云主机/容器**：在环境变量中设置 `PMOS_COOKIE` 即可，脚本会优先读该变量。

3. **Cookie 会过期**  
   云端定时任务跑失败（如 401/403）时，多半是 Cookie 过期，需要重新在浏览器登录 PMOS、复制新 Cookie，更新 Secret 或环境变量后再跑。

### 可选：GitHub Actions 定时同步

仓库里可放 `.github/workflows/sync.yml`（见下方示例），用 cron 每天跑一次增量同步；运行结果可通过 **Artifacts** 下载，或自行改成上传到 OSS/另一仓库。

- 日报增量：`python sdpx_sync.py sync && python sdpx_sync.py parse`  
- API 增量：`python sdpx_api_sync.py sync --days 3`  
- 若需在多次运行间保留 `state/` 做断点续跑，可在 workflow 里用 [actions/cache](https://github.com/actions/cache) 缓存 `state` 目录。

### 数据与体积

- `reports/`、`data/`、`raw_api/`、`data_api/` 已在 `.gitignore` 中，不会推送到 GitHub。  
- 若希望「代码在 GitHub、数据在别处」，可只在 Actions 里把生成的文件打成 Artifacts 供下载，或增加步骤上传到你的对象存储 / 其他仓库。

---

## 一、日报采集与解析（sdpx_sync.py）

### 同步日报列表并下载 PDF

```bash
# 全量下载
python sdpx_sync.py sync --full

# 日常增量（只更新最新）
python sdpx_sync.py sync
```

- 按 `fileId` 去重，避免重复写入 `state/index.jsonl`。
- PDF 保存到 `reports/`，游标写入 `state/state.json`。

### 解析 PDF 为长表

```bash
python sdpx_sync.py parse
```

读取 `state/index.jsonl`，对每个 PDF 用 pdfplumber 抽文本，按类别输出到 `data/`：

- `meta_reports.csv`
- `mtc_trade_long.csv`
- `spot_prices_hourly_long.csv`
- `peak_daily_long.csv`

---

## 二、API 采集（sdpx_api_sync.py）

已接入接口示例：出力预测、实时市场出清/成交电价、某日交易结果等。

### 增量拉取（最近 N 天）

```bash
python sdpx_api_sync.py sync --days 3
```

### 全量回补（指定日期范围）

```bash
python sdpx_api_sync.py sync --start 2024-07-01 --end 2026-02-20
```

### 指定接口

```bash
python sdpx_api_sync.py sync --days 1 --apis power_output_prediction,rt_price,day_trade_result
```

### 输出

- 原始响应：`raw_api/{api_key}_{日期}.json`
- 统一长表：`data_api/sdpx_long.csv`（部分接口若未实现解析器，会先只落 raw）

---

## 注意事项

- 运行前确保 **Cookie 可用**：本地用 `cookie.txt` 或设置 `PMOS_COOKIE`；云端用 Secrets/环境变量。
- 日报与 API 为两套脚本，可单独或配合使用；数据目录 `data/` 与 `data_api/` 分开，便于区分来源。
