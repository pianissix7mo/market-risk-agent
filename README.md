# Market Risk Agent

每日生成一条 9:16 的“美股风险温度”Short，并上传到 finance YouTube channel（默认 public，上传后直接公开）。

## 当前数据

- VIX / VXN：最新值与过去 1 / 3 / 5 年分位
- QQQ 收盘价与 200 日均线
- Equity Put/Call Ratio（Cboe）
- CNN Fear & Greed
- AAII Sentiment Survey
- Gold / Copper Ratio
- 10Y Treasury Yield
- QQQ Trailing PE / Forward PE，以及 6 只 ETF 的 Forward PE（来自 `weekly-etf-report` 的 `ETF_PE_history.xlsx`）

QQQ PE 会先通过带鉴权的 GitHub API 解析上游最新的文件 commit SHA，再按 immutable SHA 下载；如果当天上游还没更新，会有限重试，最终仍未就绪则 fail closed。

Yahoo Finance 日线会按美东交易时段过滤未收盘/盘前/未来日期 bar（工作日 16:00 ET 前排除当日未收盘数据），确保次日早间补跑或延迟触发时 `market_date` 始终指向最近一个已收盘交易日。NYSE 休市日的 bar 也会被丢弃（Yahoo 在感恩节、劳动节等仍会给出 ^VIX 数据），因此休市日不会重复发布。

Yahoo 偶尔在收盘后仍留空 QQQ 当日 bar；此时改用同一交易日 16:00 ET 之后的官方报价，仍没有则 fail closed。

## 双信号：风险与机会

`daily_risk.py` 是信号逻辑的唯一事实来源；媒体层只负责措辞和显示。

**风险**（短期会不会大跌）= 命中项数，0 / 1 / 2 对应 低 / 中 / 高：

1. QQQ 收盘低于 200 日均线
2. VIX 处于过去 3 年 P75 以上

按 2002–2026 年回算，之后 60 个交易日内 QQQ 跌超 10% 的概率约为 13% / 21% / 35%。样本窗口高度重叠，2015 年后“中”和“高”的差别不明显，只作参考。

**机会**（恐慌和估值是否给出好价格）= 反向投票，净分 ≥ 2 为高，≤ -2 为低，其余为中：

- VIX 与 VXN 合并为一票（两者约 85% 的日子信号相同）
- Equity Put/Call、Fear & Greed、AAII、Gold/Copper、10Y Treasury 各一票
- QQQ Forward PE 按自身历史分位判断，积累满 252 个交易日后才计分；偏离近 5 日中位数 12% 以上视为数据异常，不计分并标“待核实”

风险和机会可以同时偏高：恐慌时短期更危险，但往往也更便宜。

发布前有质量闸门：

- VIX、VXN、10Y Treasury、QQQ Forward PE、QQQ 200 日均线必须存在，且均线必须是当日数据
- 至少 6 / 9 个指标有效
- 数据日期必须与 market date 一致或在允许滞后范围内
- QQQ Trailing / Forward PE coverage 必须达到最低覆盖率

质量闸门失败时不会生成并上传当天视频。

## 自动流程与定时调度

GitHub Actions：`Daily Market Risk Short`（`.github/workflows/daily-risk.yml`）与 `Next Morning Recovery`（`.github/workflows/daily-risk-morning-recovery.yml`）

- **精准主触发（推荐）**：通过外部定时服务（如 `cron-job.org`）在周一至周五 `17:00 America/Toronto` 调用 `workflow_dispatch`，传入 `{"ref":"main","inputs":{"skip_if_delivered":true}}`
- **内置兜底备份**：`23 17 * * 1-5 America/Toronto`（错开整点拥堵）；`preflight-dedup` 会检查本交易日（多伦多 `15:55` 切分）是否已成功交付，已交付则直接跳过，不重复发布
- **次日早间自动补跑**：`43 7 * * 2-6 America/Toronto`（比上游 `weekly-etf-report` 早间补跑晚 30 分钟，且在 09:30 开盘前完成），若前一交易日未交付则自动补跑
- **流程步骤**：
  - 生成 `output/latest_data.json` 并通过质量闸门
  - 预检查 `upload-state` 账本（自动模式下若 `market_date` 已确认，如美股休市日，直接跳过渲染与覆盖发布）
  - 用 Chrome（Playwright）渲染 `templates/short.html` 的 480 帧动画和 4 张 1080×1920 卡片，生成 `title_description.txt`，单次 ffmpeg 编码为 16 秒 H.264/AAC Short
  - 上传 YouTube（带分片重试与状态账本重试）
  - 将最新生产 artifact 发布到 `latest-media` branch

## 画面

| 时间 | 内容 |
|---|---|
| 0–3.5 秒 | 风险等级（底色随等级变：高橙 / 中黄 / 低绿）、机会等级、今日看点 |
| 3.5–8 秒 | 8 个指标及与前一交易日的对比 |
| 8–12 秒 | QQQ 与 200 日均线 |
| 12–16 秒 | ETF 远期 PE 排名；每周最后一个交易日改为“风险灯准不准”回算 |

渲染前会检查文字是否溢出、重叠或缺字体，不通过则不发布。字体为得意黑 Smiley Sans（SIL OFL 1.1，见 `assets/fonts/`）。

每次上传会把当天的风险、机会和 QQQ 收盘价写入 `upload-state` 账本，供日后核对战绩。

`main` 不再保存运行时 `output/`；最新生产结果请看 `latest-media` branch。

## 依赖

- `requirements.txt`：开发/最低版本说明
- `requirements.lock`：production 直接依赖固定版本
- Actions cache 以 `requirements.lock` hash 为 key，且缓存目录在工作树外，不会被发布步骤的 `git clean` 删除。

## 手动运行与测试

```bash
python -m pip install -r requirements.lock
python -m unittest discover -s tests -v
python daily_risk.py
python generate_daily_short.py --input output/latest_data.json --output-dir output/media
```

需要 ffmpeg / ffprobe 和 Chrome；找不到时可用 `CHROME_PATH` 指定，或运行 `python -m playwright install chromium`。
