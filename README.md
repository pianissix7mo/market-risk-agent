# YouTube Shorts Multi-Channel Monorepo

本仓库是面向多频道每日 YouTube Shorts 自动生产的 Monorepo（当前运行 9 个频道，底座已加固支持平滑扩展）。

## 仓库结构

```text
shared/
  state_sync.py                  # upload-state 分支并发安全同步（单路径提交 + 5 次 fetch/rebase/push 重试）
  youtube_upload.py              # 公共 YouTube 上传、EXPECTED_YOUTUBE_CHANNEL_ID 安全锁与隔离账本（state/<channel>.json）
  bind_youtube_channel.py        # 本地一键 YouTube OAuth 频道绑定脚本（核对频道名/ID 后自动写入 gh secret/variable）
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
  tech-pol-odds/                 # 频道 3：科技政经吐槽局 · 每日政经/科技真金白银概率榜（每日 16 秒 Short）
    fetch_data.py
    generate_short.py
    templates/short.html
    tests/
    requirements.txt
  anime-atlas/                   # 频道 4：Anime Lore Atlas Studio · Today's Top 5 Trending Anime（全英文每日 16 秒 Short）
    fetch_data.py
    generate_short.py
    templates/short.html
    tests/
    requirements.txt
  space-archive/                 # 频道 5：宇宙档案 · 今日宇宙态势雷达（深空星图/轨道雷达 HUD 每日 16 秒 Short）
    fetch_data.py
    generate_short.py
    templates/short.html
    tests/
    requirements.txt
  world-anomalies/               # 频道 6：世界异常档案 · 24 小时地球异常监控雷达（USGS 强震 + NASA EONET 告警屏 16 秒 Short）
    fetch_data.py
    generate_short.py
    templates/short.html
    tests/
    requirements.txt
  global-cities/                 # 频道 7：全球城市档案 · 今日全球城市极温 & 空气质量红黑榜（500 城 POST JSON 分批限流 16 秒 Short）
    build_cities.py
    cities.json
    fetch_data.py
    generate_short.py
    templates/short.html
    tests/
    requirements.txt
  daily-book/                    # 频道 8：一日一书 · 双源 Trending Books 温暖复古书房风（周一~周六 1 本新书 + 周日 Top 5，180 天去重）
    fetch_data.py
    generate_short.py
    templates/short.html
    tests/
    requirements.txt
  health-planet/                 # 频道 9：健康星球 · 循证健康数据科普（每周 4 更：周一 WHO / 周三 USDA / 周五 Europe PMC / 周日 ODPHP，永久去重 + 医疗合规闸门）
    data/usda_foods_catalog.json
    data/usda_topics.json
    fetch_data.py
    generate_short.py
    templates/short.html
    tests/
    requirements.txt
.github/workflows/
  publish-all.yml                # 统一总控入口（外部 cron 每天 19:00 America/Toronto 一次触发全部频道）
  daily-risk.yml                 # 美股频道主工作流（外部/总控触发，文件名禁止改动）
  daily-risk-morning-recovery.yml # 美股频道次日早间补跑（外部触发，文件名禁止改动）
  ai-ranking.yml                 # AI 频道工作流（由 publish-all.yml 触发 + push demo）
  tech-pol-odds.yml              # 科技政经概率榜工作流（仓库级前缀 Secrets/Variables，由 publish-all.yml 每日触发）
  anime-atlas.yml                # Anime Lore Atlas Studio 工作流（独立 Environment anime-atlas，由 publish-all.yml 每日触发）
  space-archive.yml              # 宇宙档案工作流（独立 Environment space-archive，由 publish-all.yml 每日触发）
  world-anomalies.yml            # 世界异常档案工作流（独立 Environment world-anomalies，由 publish-all.yml 每日触发）
  global-cities.yml              # 全球城市档案工作流（独立 Environment global-cities，由 publish-all.yml 每日触发）
  daily-book.yml                 # 一日一书工作流（独立 Environment daily-book，由 publish-all.yml 每日触发）
  health-planet.yml              # 健康星球工作流（独立 Environment health-planet，由 publish-all.yml 于周一/三/五/日派发）
  validate.yml                   # shared 与各频道的 PR/push 离线校验与契约测试
```

---

## 统一外部定时触发（每天晚上 19:00 America/Toronto）

所有频道统一由外部定时服务（如 `cron-job.org`）**1 条每日任务**触发 `.github/workflows/publish-all.yml`：

- **时间**：每天 `19:00 America/Toronto`（周一至周日）
- **URL**：`POST https://api.github.com/repos/pianissix7mo/market-risk-agent/actions/workflows/publish-all.yml/dispatches`
- **Body**：`{"ref":"main"}`（也兼容 `{"ref":"main","inputs":{"skip_if_delivered":true}}`）
- **鉴权**：沿用已有的 `Actions: Read and write` GitHub Token，无需额外 `Contents: write` 权限
- **分发行为**：
  - 周一至周五派发 `daily-risk.yml`（美股休市日由账本自动跳过），周六、周日自动跳过；
  - 每天派发 `ai-ranking.yml`、`tech-pol-odds.yml`、`anime-atlas.yml`、`space-archive.yml`、`world-anomalies.yml`、`global-cities.yml` 与 `daily-book.yml`；
  - 仅在 America/Toronto **周一(1)、周三(3)、周五(5)、周日(7)** 派发 `health-planet.yml`，周二/四/六自动跳过；
  - 各频道独立运行、互不影响；每个派发之间自动错峰 10 秒以平滑 `upload-state` 并发写入。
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

## 频道 3：Tech & Politics Odds（科技政经吐槽局 · 每日政经/科技真金白银概率榜）

位于 `channels/tech-pol-odds/`，每日拉取 Polymarket Gamma API 公开盘口，自动过滤体育赌球、娱乐选秀、社媒发帖计数与纯短期币价赌盘，仅保留宏观利率、关税贸易、地缘政治与 AI/科技巨头事件，综合 24h 成交量与 24h 概率异动选出 Top 5，生成 16 秒新闻量化快讯风 9:16 Short。

- **独立工作流与仓库级前缀凭据**：`.github/workflows/tech-pol-odds.yml` 复用全仓库共用的 `secrets.YOUTUBE_CLIENT_ID` / `secrets.YOUTUBE_CLIENT_SECRET`，仅需配置本频道前缀 `secrets.TECH_POL_ODDS_REFRESH_TOKEN` 与 `vars.TECH_POL_ODDS_CHANNEL_ID`，调用 `shared/youtube_upload.py --channel tech-pol-odds` 写入 `upload-state` 分支的 `state/tech-pol-odds.json`。
- **音频回退**：优先使用 `shared/assets/audio/tech_pol_odds_16s.mp3`，若尚未配置则自动回退到 `shared/assets/audio/a_night_alone_16s.mp3` 并输出提示。
- **零 LLM Key 即可运行**：内置规则引擎完成中文短标题清洗，若配置了 `LLM_API_KEY` / `OPENAI_API_KEY` 则可选润色并自动失败回退。

---

## 频道 4：Anime Lore Atlas Studio（Today's Top 5 Trending Anime · 全英文每日动漫热度榜）

位于 `channels/anime-atlas/`，每日通过 AniList 官方公开 GraphQL API（免 API Key）拉取当前在播热门新番（`RELEASING` / `TRENDING_DESC` / `isAdult: false`），过滤成人内容并与 `upload-state` 分支 `history/anime-atlas.json` 中的昨日快照对比，自动计算 24h 排名变化（`▲ +3` / `▼ -2` / `—` / `NEW`），生成全英文 16 秒深夜霓虹紫/靛蓝风格 9:16 Short。

- **独立 Environment 与工作流**：`.github/workflows/anime-atlas.yml` 绑定独立 GitHub Environment `anime-atlas` 与独立 `concurrency.group`（`anime-atlas-short`），支持 `demo` 离线模式，并在 `publish-all.yml` 中配置周一至周日每日派发；上传前强校验 `EXPECTED_YOUTUBE_CHANNEL_ID`，调用 `shared/youtube_upload.py --channel anime-atlas` 写入 `state/anime-atlas.json`。
- **历史快照对比**：通过 `shared/history_store.py` 读写 `upload-state` 分支的 `history/anime-atlas.json`（保留 30 天 TTL 快照），确保当天重跑仍严格与前一日快照对比。
- **音频回退**：优先加载 `shared/assets/audio/anime_atlas_16s.mp3`，缺失时回退 `shared/assets/audio/a_night_alone_16s.mp3` 并打印 warning。

---

## 频道 5：宇宙档案（Space Archive · 今日宇宙态势雷达）

位于 `channels/space-archive/`，每日聚合三大官方免费免 Key 数据源，生成 16 秒深空星图 + 轨道雷达扫描 + 冰蓝/青色科幻 HUD 仪表盘风格 9:16 中文 Short：

- **三大官方数据源（全免 Key）**：
  - **NOAA SWPC**：实时行星 Kp 指数与太阳风速（支持尾部 `null` 向前回溯最近有效值），自动映射 `G0 平静` 至 `G5 极强` 地磁暴等级及极光活跃度中文评语；
  - **Launch Library 2 v2.3.0**：带礼貌自定义 `User-Agent` 拉取全球近期轨道发射窗口，筛选最近 1–2 次任务与倒计时（如 `T-14h 20m`）；
  - **NASA/JPL SBDB Close Approach API**：直连 `ssd-api.jpl.nasa.gov/cad.api`（完全免 Key，不使用 `api.nasa.gov` `DEMO_KEY`），将 AU 换算为月球距离（`1 AU ≈ 389.17 LD`），提取最近飞掠近地小行星编号、距离与相对速度。
- **质量闸门（fail-closed）**：3 大模块中至少 2 个有效且 NOAA Kp 必选成功；缺失的非必选模块优雅降级并记录 `errors`。
- **独立 Environment 与音频回退**：`.github/workflows/space-archive.yml` 绑定 GitHub Environment `space-archive` 与独立 `concurrency.group`（`space-archive-short`），由 `publish-all.yml` 每日派发；音频优先加载 `shared/assets/audio/space_archive_16s.mp3`，缺失时回退 `shared/assets/audio/a_night_alone_16s.mp3`。

---

## 频道 6：世界异常档案（World Anomalies · 24 小时地球异常监控雷达）

位于 `channels/world-anomalies/`，每日聚合两大官方免费免 Key 科研数据源，生成 16 秒黑底 + 警示黄/熔岩红 + 等高线/经纬网格雷达动效的 9:16 中文告警屏 Short：

- **两大官方数据源（全免 Key）**：
  - **USGS Earthquake Hazards Program GeoJSON**：拉取 `all_day.geojson`，统计过去 24 小时全球 M4.5+ 地震总数，提取震级最大 Top 3（震级 M、中文/双语震中地点、震源深度 km、经纬度坐标），并计算当日地震活跃等级（`平稳` / `活跃` / `强震预警`）；
  - **NASA EONET v3 Open Events**：拉取近 30 日活跃自然异常事件，按 4 大类别实时统计（活跃火山 `Volcanoes`、特大野火 `Wildfires`、极端风暴 `Severe Storms`、海冰/冰山异常 `Sea and Lake Ice`），并挑选最近更新的 2–3 条典型事件标题与经纬度坐标。
- **质量闸门（fail-closed）**：USGS 与 EONET 至少成功 1 个且 USGS 为必选主信号（理想为 2/2 均成功）；EONET 异常时优雅降级并记录 `errors`。
- **独立 Environment 与音频回退**：`.github/workflows/world-anomalies.yml` 绑定 GitHub Environment `world-anomalies` 与独立 `concurrency.group`（`world-anomalies-short`），由 `publish-all.yml` 每日派发；音频优先加载 `shared/assets/audio/world_anomalies_16s.mp3`，缺失时回退 `shared/assets/audio/a_night_alone_16s.mp3`。

---

## 频道 7：全球城市档案（Global Cities · 今日全球城市极温 & 空气质量红黑榜）

位于 `channels/global-cities/`，通过可复现脚本 `build_cities.py` 从开源 **GeoNames (`cities15000`) + Wikidata (`zh-CN`)** 筛选生成覆盖全球 **186 个国家/地区、7 大区域（亚洲/欧洲/北美/非洲/南美/中东/大洋洲）的 500 座代表城市**（`cities.json`，空间去重 ≥ 45km），每日通过 **Open-Meteo POST JSON 分批限流查询**，生成 16 秒现代杂志地理图鉴风（昼夜深蓝渐变 + 冰蓝/烈焰橙极温条 + 翠绿/警报紫 AQI 指示灯）9:16 中文 Short：

- **POST JSON 分批 + 限流防超配额（彻底规避 HTTP 414 与 600/min 限流）**：
  - 默认每批 `125` 城（500 城共 4 批气象 + 4 批空气质量 = 8 次 `POST` JSON 请求），请求体传入数组型 `latitude` / `longitude` / `current` / `timezone: ["UTC"]`；
  - 批次之间自动间隔 `16s` 休眠，保证任意 60 秒滑动窗口内不超过 `500` 个坐标点调用（严格低于 Open-Meteo 免费版 `600 calls/min` 上限）。
- **双分区榜单 + Top 3 同国防霸榜**：
  - **极温两极榜**：今日最热 Top 3 城市 vs 今日最冷 Top 3 城市（°C 与全球最大温差）；
  - **呼吸红黑榜**：今日空气最纯净 Top 3（US AQI 最低）vs 空气最差 Top 3（US AQI 最高 + PM2.5）；
  - **防霸榜规则**：每个 Top 3 榜单中同一国家最多上榜 1 座城市，最大化「全球感」。
- **质量闸门（fail-closed）**：至少 80% 城市（≥ 400/500）同时返回有效温度与有效 US AQI 数据才允许发布；部分城市缺失时自动跳过并记录 `errors`。
- **CC BY 4.0 合规与音频回退**：画面底部与视频简介均明确标注 `Data: Open-Meteo (CC BY 4.0)`；`.github/workflows/global-cities.yml` 绑定 GitHub Environment `global-cities` 与独立 `concurrency.group`（`global-cities-short`），由 `publish-all.yml` 每日派发；音频优先加载 `shared/assets/audio/global_cities_16s.mp3`，缺失时回退 `shared/assets/audio/a_night_alone_16s.mp3`。

---

## 频道 8：一日一书（Daily Book · 双源热门好书每日精选 & 周日书单 Top 5）

位于 `channels/daily-book/`，每日聚合免费免 Key 双源图书榜单，生成 16 秒温暖复古书房风（深胡桃木/墨绿底 + 暖金描边 + 居中高清立体书封投影缓慢缩放动效 + 顶部榜单数据徽章）9:16 中文 Short：

- **双源免 Key 抓取与高清封面**：
  - **Apple Books 官方畅销/热读 RSS + iTunes Lookup**（台湾/香港中文书主力，美国付费榜补充）：抓取实时榜单并调用 `itunes.apple.com/lookup` 补齐简介、评分、分类与高清封面（`100x100bb` 升级至 `600x600bb`）；
  - **Open Library 官方全球飙升榜**：抓取 `trending/daily.json?limit=25`（可选 `search.json` 获取 `trending_z_score`），封面强制带 `?default=false` 杜绝 1×1 透明占位图。
- **周一~周六 vs 周日双模式 + 180 天去重**：
  - **周一~周六（「今日飙升 1 本书」）**：跳过 `upload-state` 分支 `history/daily-book.json` 近 180 天已推荐书 ID，综合中文榜单排名与昨日快照飙升幅度选出 1 本未推新书；
  - **周日（「本周热门书单 Top 5」）**：综合本周快照与中文/全球实时榜生成 5 本热门书单卡（带缩略立体封面与排名升降）。
- **质量闸门（fail-closed）与音频回退**：强制校验书名、作者、来源榜单及高清封面可访问性（遇到 404 或坏图自动顺延下一本候选）；`.github/workflows/daily-book.yml` 绑定 GitHub Environment `daily-book` 与独立 `concurrency.group`（`daily-book-short`），由 `publish-all.yml` 每日派发；音频优先加载 `shared/assets/audio/daily_book_16s.mp3`，缺失时回退 `shared/assets/audio/a_night_alone_16s.mp3`。

---

## 频道 9：健康星球（Health Planet · 循证健康数据科普，每周 4 更）

位于 `channels/health-planet/`，采用清新医疗科普风（浅白/奶油底 + 治愈薄荷绿/森林绿数据条 + 清晰来源角标），与深色系频道形成鲜明视觉反差；专注纯数据/循证权威健康榜单，**每周 4 更（周一 / 周三 / 周五 / 周日）**：

- **四大权威子栏目（按星期自动路由，支持 `--slot mon|wed|fri|sun`）**：
  - **周一（全球健康数据榜 — WHO GHO OData API，免 Key）**：内置 **85 个唯一出题键**（51 个精选 WHO 官方指标 × `top5_high` / `top5_low` / `asia_top5` / `10yr_change_top5` 多维切片，支持 1.6 年+ 不重复，去重键 `who:<INDICATOR_CODE>:<slice>`；空气质量已并入 `global-cities`），耗尽时明确报错提示补充指标；
  - **周三（食物营养成分 Top 5 / PK — USDA FoodData Central）**：拆分为 `data/usda_foods_catalog.json`（**165 种**日常食材，严格限定 `SR Legacy` / `Foundation` / `Survey (FNDDS)`，排除 `Branded` 商业包装噪声）与 `data/usda_topics.json`（**58 组**不重复选题，轮换细分品类 Top 5 / 营养刺客榜 / 反常识 PK 与每 100 kcal 营养密度榜），选题器自动避开上周同营养素或同食材大类；在线模式优先 `USDA_FDC_API_KEY`、回退 `DEMO_KEY`，统一用单次批量 `POST /fdc/v1/foods` 实时重算 Top 5 并在 `source_ref` 精确记录 FDC IDs，限流或离线时无缝回退本地核验数值；
  - **周五（顶刊健康新研究速递 — Europe PMC API，完全免 Key）**：强制 `HAS_ABSTRACT:Y` 并过滤 `Letter`/`Comment`/`Editorial`/`Erratum`/`Correction` 等非原创短评，优先保留顶刊（Lancet / BMJ / JAMA / NEJM / Nature Medicine）`Journal Article` 临床/队列/荟萃研究；支持可选 `LLM_API_KEY`/`OPENAI_API_KEY` 中文化提炼，无 Key 时输出结构化中文主题框 + 精炼双语数据，译后文案强制再过医疗违禁词 fail-closed 闸门；
  - **周日（循证体检与预防清单 — 美国卫生部 MyHealthfinder API v4，免 Key）**：规范调用 `itemlist.json?Type=topic` 与 `topicsearch.json?TopicId=<id>`，内置黑名单/白名单过滤强美式医保与求助热线等不适配主题（过滤后仍保留 ≥ 55 个普适预防/体检/生活方式主题），并接入与周五一致的中文呈现与译后违禁词复检机制。
- **永久去重与医疗合规 Fail-Closed 闸门**：
  - 通过 `shared/history_store.py` 永久写入 `history/health-planet.json`，绝不重复发布同一指标/题库/PMID/主题；
  - 严格强制非空 `source_name` 与 `source_ref`、内置医疗违禁词（“根治”“包治百病”“替代药物”“停药”“抗癌神药”等）全字段递归拦截、画面底栏与视频简介固定附带 `仅供健康科普参考，不构成医疗诊断或治疗建议`。
- **独立 Environment 与周更 4 次排期**：`.github/workflows/health-planet.yml` 绑定 GitHub Environment `health-planet` 与独立 `concurrency.group`（`health-planet-short`），由 `publish-all.yml` 仅在 America/Toronto 周一(1)/周三(3)/周五(5)/周日(7) 派发；音频优先加载 `shared/assets/audio/health_planet_16s.mp3`，缺失时回退 `shared/assets/audio/a_night_alone_16s.mp3`。

---

## 如何新增频道与一键绑定 YouTube

1. **新建频道目录**：在 `channels/<new-channel>/` 下放置数据抓取、渲染脚本、模板、`requirements.txt`（或 `requirements.lock`）和 `tests/`。
2. **复用公共底座**：
   - 媒体编码与校验：`from shared import video_utils`（共享 BT.709 编码、`assert_faststart`、`shared/assets/audio/` 与 `shared/assets/fonts/`）。
   - YouTube 上传与防重：调用 `python -u shared/youtube_upload.py --channel <new-channel> --data-path ... --media-dir ...`，账本自动隔离在 `upload-state` 分支的 `state/<new-channel>.json`，互不冲突。
3. **新增独立 Workflow 并接入总控**：在 `.github/workflows/<new-channel>.yml` 中配置独立的 `concurrency.group` 与 `workflow_dispatch`，复用仓库级 `secrets.YOUTUBE_CLIENT_ID` / `secrets.YOUTUBE_CLIENT_SECRET`，并引用频道专属凭据（独立 Environment 或前缀 `secrets.<PREFIX>_REFRESH_TOKEN` / `vars.<PREFIX>_CHANNEL_ID`），再把文件名加入 `.github/workflows/publish-all.yml` 即可由同一条外部 cron 一起触发。
4. **本地一键授权写入 GitHub（零额外依赖）**：
   ```bash
   # 在本机（已执行 gh auth login）一键完成浏览器授权、核对频道名与 Channel ID，并自动写入 GitHub
   python3 shared/bind_youtube_channel.py tech-pol-odds --client-secrets ~/Downloads/client_secret.json
   ```
   - 自动弹出 Google 账号/品牌账号选择器（`prompt=consent select_account`），授权后调用 `channels.list(mine=True)` 展示频道名与 `UC...` ID，人工确认 `y` 后通过 stdin 安全调用 `gh secret set <PREFIX>_REFRESH_TOKEN` 和 `gh variable set <PREFIX>_CHANNEL_ID`；
   - 如尚未初始化全仓库共用的客户端凭据，可追加 `--set-shared-client` 一并写入 `YOUTUBE_CLIENT_ID` / `YOUTUBE_CLIENT_SECRET`。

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

### Tech Pol Odds 频道（离线单测 / Demo / 真实抓取）

```bash
python -m pip install -r channels/tech-pol-odds/requirements.txt
PYTHONPATH=".:channels/tech-pol-odds" python -m unittest discover -s channels/tech-pol-odds/tests -v

# 离线 Demo 或真实 Polymarket 抓取并渲染 16 秒 Short
PYTHONPATH=".:channels/tech-pol-odds" python channels/tech-pol-odds/fetch_data.py --demo
PYTHONPATH=".:channels/tech-pol-odds" python channels/tech-pol-odds/generate_short.py \
  --input channels/tech-pol-odds/output/latest_data.json \
  --output-dir channels/tech-pol-odds/output/media
```

### Anime Lore Atlas Studio 频道（离线单测 / Demo / 真实抓取）

```bash
python -m pip install -r channels/anime-atlas/requirements.txt
PYTHONPATH=".:channels/anime-atlas" python -m unittest discover -s channels/anime-atlas/tests -v

# 离线 Demo 或真实 AniList 抓取并渲染全英文 16 秒 Short
PYTHONPATH=".:channels/anime-atlas" python channels/anime-atlas/fetch_data.py --demo
PYTHONPATH=".:channels/anime-atlas" python channels/anime-atlas/generate_short.py \
  --input channels/anime-atlas/output/latest_data.json \
  --output-dir channels/anime-atlas/output/media
```

### 宇宙档案（Space Archive）频道（离线单测 / Demo / 真实抓取）

```bash
python -m pip install -r channels/space-archive/requirements.txt
PYTHONPATH=".:channels/space-archive" python -m unittest discover -s channels/space-archive/tests -v

# 离线 Demo 或真实三大数据源抓取并渲染 16 秒 Short
PYTHONPATH=".:channels/space-archive" python channels/space-archive/fetch_data.py --demo
PYTHONPATH=".:channels/space-archive" python channels/space-archive/generate_short.py \
  --input channels/space-archive/output/latest_data.json \
  --output-dir channels/space-archive/output/media
```

### 世界异常档案（World Anomalies）频道（离线单测 / Demo / 真实抓取）

```bash
python -m pip install -r channels/world-anomalies/requirements.txt
PYTHONPATH=".:channels/world-anomalies" python -m unittest discover -s channels/world-anomalies/tests -v

# 离线 Demo 或真实 USGS + NASA EONET 抓取并渲染 16 秒 Short
PYTHONPATH=".:channels/world-anomalies" python channels/world-anomalies/fetch_data.py --demo
PYTHONPATH=".:channels/world-anomalies" python channels/world-anomalies/generate_short.py \
  --input channels/world-anomalies/output/latest_data.json \
  --output-dir channels/world-anomalies/output/media
```

### 全球城市档案（Global Cities）频道（离线单测 / Demo / 真实抓取）

```bash
python -m pip install -r channels/global-cities/requirements.txt
PYTHONPATH=".:channels/global-cities" python -m unittest discover -s channels/global-cities/tests -v

# （可选）从开源 GeoNames cities15000 + Wikidata 重新生成 500 城 cities.json
PYTHONPATH=".:channels/global-cities" python channels/global-cities/build_cities.py

# 离线 Demo 或真实 Open-Meteo 500 城 POST JSON 分批限流抓取并渲染 16 秒 Short
PYTHONPATH=".:channels/global-cities" python channels/global-cities/fetch_data.py --demo
PYTHONPATH=".:channels/global-cities" python channels/global-cities/generate_short.py \
  --input channels/global-cities/output/latest_data.json \
  --output-dir channels/global-cities/output/media
```

### 一日一书（Daily Book）频道（离线单测 / Demo / 真实抓取）

```bash
python -m pip install -r channels/daily-book/requirements.txt
PYTHONPATH=".:channels/daily-book" python -m unittest discover -s channels/daily-book/tests -v

# 离线 Demo（支持 --mode daily 或 --mode sunday）或真实 Apple Books + Open Library 抓取并渲染 16 秒 Short
PYTHONPATH=".:channels/daily-book" python channels/daily-book/fetch_data.py --demo
PYTHONPATH=".:channels/daily-book" python channels/daily-book/generate_short.py \
  --input channels/daily-book/output/latest_data.json \
  --output-dir channels/daily-book/output/media
```

### 健康星球（Health Planet）频道（离线单测 / Demo / 4 栏目测试）

```bash
python -m pip install -r channels/health-planet/requirements.txt
PYTHONPATH=".:channels/health-planet" python -m unittest discover -s channels/health-planet/tests -v

# 离线 Demo（支持 --slot mon|wed|fri|sun 测试任意星期栏目）并渲染 16 秒 Short
PYTHONPATH=".:channels/health-planet" python channels/health-planet/fetch_data.py --demo --slot wed
PYTHONPATH=".:channels/health-planet" python channels/health-planet/generate_short.py \
  --input channels/health-planet/output/latest_data.json \
  --output-dir channels/health-planet/output/media
```
