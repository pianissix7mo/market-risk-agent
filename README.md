# YouTube Shorts Multi-Channel Monorepo

本仓库是面向多频道每日 YouTube Shorts 自动生产的 Monorepo（当前运行 2 个频道，底座已加固支持平滑扩展至 9 个频道）。

## 仓库结构

```text
shared/
  state_sync.py                  # upload-state 分支并发安全同步（单路径提交 + 5 次 fetch/rebase/push 重试）
  youtube_upload.py              # 公共 YouTube 上传、EXPECTED_YOUTUBE_CHANNEL_ID 安全锁与隔离账本（state/<channel>.json）
  http_utils.py                  # 轻量 HTTP 工具（polite User-Agent、超时、仅对 429/5xx/网络异常指数退避重试）
  history_store.py               # 跨天去重历史存储（upload-state 分支 history/<channel>.json，支持 TTL 清理与永久记录）
  video_utils.py                 # 公共 FFmpeg 封装、BT.709 色彩转换、faststart 与成片规格校验
  tests/                         # shared 公共底座离线单元测试
  assets/
    audio/a_night_alone_16s.mp3  # 共享 16 秒 BGM
    fonts/SmileySans-Oblique.woff2
channels/
  market-risk/                   # 频道 1：美股风险温度（每日 16 秒 Short）
    daily_risk.py
    generate_media.py
    generate_daily_short.py
    templates/short.html
    tests/
    requirements.txt
    requirements.lock
  ai-ranking/                    # 频道 2：未来科技 · AI 每日榜（详见 channels/ai-ranking/README.md）
    boards.py
    daily.py
    delivery.py
    demo.py
    orbit.cpp
    recover.py
    render.py
    open.txt
    requirements.txt
    test_daily.py
    README.md
.github/workflows/
  publish-all.yml                # 统一总控入口（外部 cron 每天 19:00 America/Toronto 一次触发全部频道）
  daily-risk.yml                 # 美股频道主工作流（外部/总控触发，文件名禁止改动）
  daily-risk-morning-recovery.yml # 美股频道次日早间补跑（外部触发，文件名禁止改动）
  ai-ranking.yml                 # AI 频道工作流（由 publish-all.yml 触发 + push demo）
  validate.yml                   # shared 与 market-risk 的 PR/push 离线校验与契约测试
```

---

## 统一外部定时触发（每天晚上 19:00 America/Toronto）

所有频道统一由外部定时服务（如 `cron-job.org`）**1 条每日任务**触发 `.github/workflows/publish-all.yml`：

- **时间**：每天 `19:00 America/Toronto`（周一至周日）
- **URL**：`POST https://api.github.com/repos/pianissix7mo/market-risk-agent/actions/workflows/publish-all.yml/dispatches`
- **Body**：`{"ref":"main"}`（也兼容 `{"ref":"main","inputs":{"skip_if_delivered":true}}`）
- **鉴权**：沿用已有的 `Actions: Read and write` GitHub Token，无需额外 `Contents: write` 权限
- **分发行为**：
  - 周一至周五并行派发 `daily-risk.yml`（美股休市日由账本自动跳过）与 `ai-ranking.yml`（`demo=false`）；
  - 周六、周日自动跳过 `daily-risk.yml`，仅派发 `ai-ranking.yml`；
  - 各频道独立运行、互不影响；未来接入第 3 / 4 个频道只需在 `publish-all.yml` 追加一行派发即可。
- **可选补跑**：如需为美股保留次日早间补跑，可在外部定时服务单独加一条周二至周六 `07:43 America/Toronto` 触发 `.github/workflows/daily-risk-morning-recovery.yml`（**禁止重命名** `daily-risk.yml` 与 `daily-risk-morning-recovery.yml`）。

---

## 频道 1：Market Risk（美股风险温度）

每日生成一条 9:16 的“美股风险温度”Short，并上传到 finance YouTube channel（默认 public，上传后直接公开）。

### 数据与信号

- **数据来源**：VIX / VXN、QQQ 收盘价与 200 日均线、Cboe Equity Put/Call、CNN Fear & Greed、AAII Sentiment Survey、Gold/Copper Ratio、10Y Treasury Yield，以及来自 `weekly-etf-report` (`ETF_PE_history.xlsx`) 的 QQQ Trailing/Forward PE 和 6 只 ETF 远期 PE。
- **双信号唯一事实来源**：`channels/market-risk/daily_risk.py`；媒体层 `generate_media.py` 只负责措辞与渲染。
  - **风险（低 / 中 / 高）**：命中项数（QQQ 低于 200 日均线 + VIX 处于过去 3 年 P75 以上）。
  - **机会（低 / 中 / 高）**：反向情绪与估值投票（VIX/VXN 合并为一票；QQQ Forward PE 满 252 个交易日历史且未触发 12% 异常跳变熔断时计分）。
- **质量闸门（fail-closed）**：
  - 5 个必选指标（VIX、VXN、10Y Treasury、QQQ Forward PE、QQQ 200 日均线）必须存在且日期在允许滞后内；
  - 4 个非必选指标（Equity Put/Call、Fear & Greed、AAII、Gold/Copper）若抓取失败或超过允许滞后天数，会优雅降级为 `None` 并记录在 `errors` 中，不阻断发布；
  - 最终有效指标数必须 ≥ 6 / 9，且 QQQ Trailing/Forward PE coverage 达标。
- **交易日与收盘过滤**：工作日 16:00 ET 前自动过滤盘前/盘中未收盘 bar；丢弃 NYSE 法定假日及 `_NyseCalendar.AD_HOC_CLOSURES` 突发休市日；当 Yahoo 当日日线留空时，结合 `marketState` / `currentTradingPeriod` 兼容提前收盘日（13:00 ET）与 `15:59:59` 官方收盘价，并拒绝盘中未收盘报价。

### 防重账本与产物

- 上传状态保存在 `upload-state` 分支的 `state/market-risk.json`（若新路径尚不存在，会自动回退读取历史根目录 `upload_state.json` 保留已确认记录，防重复上传）。
- 上传前写 `pending` 锁；若捕获到确定未创建视频的客户端/配额拒绝（`HttpError` 400 / 401 / 403 `quotaExceeded`），会自动回滚 `pending` 允许当天重试；网络超时或 5xx 等结果不确定异常严格保留 `pending`（fail-closed）。
- 最新生产成片与卡片同步发布到 `latest-media` 分支；`main` 不提交运行时 `output/`。

---

## 频道 2：Future Tech AI Shorts（未来科技 · AI 每日榜）

位于 `channels/ai-ranking/`，使用独立工作流 `.github/workflows/ai-ranking.yml`（由 `publish-all.yml` 每天 `19:00 America/Toronto` 统一派发）、独立依赖文件 `channels/ai-ranking/requirements.txt` 与独立加密状态分支 `ai-ranking-state`（`ai-history.enc`），复用 `shared/assets/audio/a_night_alone_16s.mp3`。详细配置见 [channels/ai-ranking/README.md](channels/ai-ranking/README.md)。

---

## 如何新增第 3 / 4 个频道

1. **新建频道目录**：在 `channels/<new-channel>/` 下放置数据抓取、渲染脚本、模板、`requirements.txt`（或 `requirements.lock`）和 `tests/`。
2. **复用公共底座**：
   - 媒体编码与校验：`from shared import video_utils`（共享 BT.709 编码、`assert_faststart`、`shared/assets/audio/` 与 `shared/assets/fonts/`）。
   - YouTube 上传与防重：调用 `python -u shared/youtube_upload.py --channel <new-channel> --data-path ... --media-dir ...`，账本自动隔离在 `upload-state` 分支的 `state/<new-channel>.json`，互不冲突。
3. **新增独立 Workflow 并接入总控**：在 `.github/workflows/<new-channel>.yml` 中配置独立的 `concurrency.group`、`paths`（包含 `channels/<new-channel>/**` 与 `shared/**`）及 `workflow_dispatch`，再把该文件名加入 `.github/workflows/publish-all.yml` 即可由同一条外部 cron 一起触发。
4. **凭据隔离（推荐）**：当扩展到 3–4 个频道时，建议在 GitHub 仓库 Settings → Environments 为每个频道创建独立 Environment（如 `market-risk`、`ai-ranking`、`channel-3`），把各频道的 `YOUTUBE_CLIENT_ID` / `YOUTUBE_CLIENT_SECRET` / `YOUTUBE_REFRESH_TOKEN` 等 Secrets 放入对应 Environment，避免同名 Secret 混用或跨频道误传。

---

## 本地运行与离线测试

### Market Risk 频道

```bash
python -m pip install -r channels/market-risk/requirements.lock
PYTHONPATH=".:channels/market-risk" python -m unittest discover -s channels/market-risk/tests -v

# 本地生成与渲染（需 ffmpeg/ffprobe 与 Chrome，或设置 CHROME_PATH / 安装 playwright chromium）
PYTHONPATH=".:channels/market-risk" python channels/market-risk/daily_risk.py
PYTHONPATH=".:channels/market-risk" python channels/market-risk/generate_daily_short.py \
  --input channels/market-risk/output/latest_data.json \
  --output-dir channels/market-risk/output/media
```

### AI Ranking 频道（离线 Demo）

```bash
cd channels/ai-ranking
python -m pip install -r requirements.txt
python -m unittest -v
DEMO=true python daily.py
```
