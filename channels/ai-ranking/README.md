# 未来科技 · AI 每日榜

在 main 上与股票工作流独立运行，由 `.github/workflows/publish-all.yml` 在每天 `19:00 America/Toronto` 统一派发（外部定时触发，也可在 Actions → Future Tech AI Shorts → Run workflow 手动运行）。默认关闭真实任务；勾选 demo 可下载 `future-tech-demo` 预览，演示使用虚构名称和分数，绝不上传。

## 启用

1. 在 https://artificialanalysis.ai/data-api/docs 创建 API key。在仓库 Settings → Secrets and variables → Actions → Secrets 设置 AA_API_KEY，Variables 设置 AI_ENABLED=yes。先不设置 AI_MODE，默认 preview。手工运行取消 demo 勾选即可测真实取数、渲染和验片。真实预览不存公开附件，验片后随 runner 清理。密钥勿写入代码、日志或聊天。
2. 在本机运行频道绑定助手，选 Google 桌面客户端 JSON，在浏览器中授权 youtube.readonly 和 youtube.upload。核对未来科技的频道名、ID 后，助手向本仓库写入 AI_OAUTH、AA_LOGO（官方白色 PNG 的 Base64）两项 Actions Secrets 及 AI_CHANNEL_ID、AI_ENABLED、AI_MODE 三项变量。只使用未来科技的授权。禁止提交 JSON、Token 或授权码到仓库。助手不申请或确认数据许可。引用规范和系统性使用条款见 https://artificialanalysis.ai/brand-kit 。
3. AI_MODE=public 开启每日公开发布。AI_ENABLED=no 暂停。AI_MODE=preview 仅预览。AI_MODE=private 仅私密上传。每个多伦多自然日最多传一次，改模式不自动修改旧片。GitHub Actions 任务只在 schedule 或手动取消 demo 时会真正上传。代码推送始终使用模拟数据。若 YouTube 限制为私密或 API 回执异常，请先查 Studio，勿直接重传。

## 统计范围

按 AA model ID，保留不同推理配置。周一 Intelligence Index，周二按平均输出 tokens/s 降序，周三按 boards.py 的中国厂商名单筛选，周四在有正报价的模型中先取智能分达到最高分九成的配置，再按百万 Token 成本升序排列（输入 80%、输出 20%，美元，频道自算）。周五按 open.txt 的开放权重名称和可用的权重链接筛选。两份名单需定期核对，非全市场。周六文生图、周日文生视频按各自 Arena Elo 排序。每期四页各四秒，展示前五配置，末位同分按 ID 截取。与昨天同版本综合榜相比，原唯一冠军仍在前十且被另一唯一冠军超过，或前十中有模型上升至少五名进前三时，插播综合榜。发布模式按日期去重，即使前五不变也发布当天快照。仅预览模式会跳过内容相同的快照。按 AA API 主次版本隔离比较，补丁版本未必可见。

## 状态和恢复

专用 ai-ranking-state 分支存储 ai-history.enc。用 AA_API_KEY 派生的 Fernet 密钥加密快照和回执，换 key 前需用原密钥解密后再用新密钥加密。公开仓库不可提交原始数据或真实成片。上传前先写 pending，出现中断时禁止盲目重试。人工核对 Studio 后，在受信环境设置 GH_TOKEN、GITHUB_REPOSITORY、AA_API_KEY，进入 `channels/ai-ranking` 目录，运行 `python recover.py 已上传的视频ID`，确认没有上传则运行 `python recover.py NO_UPLOAD`。恢复只更新记录，不调用 YouTube 上传。原始公共上传的可信本地 `upload_receipt.json` 和 `pending_snapshot.json` 若仍在，可显式提供 `--receipt 路径 --snapshot 路径`，只有与加密 claim、视频 ID、日期和文件摘要完全匹配才补公共快照；没有回执就只恢复交付记录，旧版或私密恢复绝不猜测快照。PUT 响应异常时只回读并重试同一份加密 payload，绝不覆盖并发更新或重传视频。重新跑当天可用 Actions 手动触发。

本地 Ubuntu 需 Python 3.12、固定版本依赖（`python -m pip install -r requirements.lock`，含 Pillow 与 cryptography）、fonts-noto-cjk、fonts-dejavu-core、g++（C++17）和 FFmpeg。进入 `channels/ai-ranking` 运行 `python -m unittest` 和 `DEMO=true python daily.py`。官方资料 https://artificialanalysis.ai/data-api/docs/reference 及 https://artificialanalysis.ai/brand-kit 。

## 竖屏视觉 V2

首屏的金属环由 orbit.cpp 以三维网格、深度缓冲和虚拟条形灯逐帧渲染。其余页面使用同一组字号、对齐线和颜色，条形从零展开。高分低价榜以价格升序排列，短条代表更低的价格。速度榜的百分比以第二名为基准，末页用平均输出速度估算生成 1,000 个 Token 的时间，未计首字等待时间。存在可比的名次变化时，末页优先展示名次变化。本地输出 `out/short.mp4`，时长 16 秒，1080 × 1920，30 fps。与股票频道共用仓库下的 `shared/assets/audio/a_night_alone_16s.mp3`，原速原音量，AAC 160 kbps、48 kHz、双声道。发布前解码成片检查音轨和时长，缺失或静音则停止上传。
