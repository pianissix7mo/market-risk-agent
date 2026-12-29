# 未来科技 · AI 每日榜

在 main 上与股票工作流独立运行。多伦多每天 08:00 触发，GitHub 可能延迟。默认关闭真实任务。先在 Actions → Future Tech AI Shorts → Run workflow 勾选 demo，下载 future-tech-demo。演示使用虚构名称和分数，绝不上传。

## 启用

1. 在 https://artificialanalysis.ai/data-api/docs 创建 API key。在仓库 Settings → Secrets and variables → Actions → Secrets 设置 AA_API_KEY，Variables 设置 AI_ENABLED=yes。先不设置 AI_MODE，默认 preview。手工运行取消 demo 勾选即可测真实取数、渲染和验片。真实预览不存公开附件，验片后随 runner 清理。密钥勿写入代码、日志或聊天。
2. 确认 AA 允许本频道按日自动分发后设置变量 AI_RIGHTS=confirmed。在 Secrets 中填 AA_LOGO（官方透明底浅色 PNG 的 Base64，不带 data 前缀），AI_OAUTH（仅未来科技频道的 Google OAuth 授权 JSON，包含 client_id、client_secret、refresh_token，须有 youtube.readonly 和 youtube.upload 权限）。变量 AI_CHANNEL_ID 填目标 UC 开头的完整频道 ID。不要复用股票授权。
3. AI_MODE=private 后跑一次，确认 Studio 的频道、画面和可见性。AI_MODE=public 用于后续公开发布。当天已有上传则不再传，切换模式不改变旧片可见性。AI_ENABLED=no 停止日更。不得把 Google 登录密码填入仓库。

## 统计范围

按 AA model ID，保留不同推理配置。周一 Intelligence Index，周二按平均输出 tokens/s 降序，周三按 boards.py 的中国厂商名单筛选，周四在有正报价的模型中先取智能分达到最高分九成的配置，再按百万 Token 成本升序排列（输入 80%、输出 20%，美元，频道自算）。周五按 open.txt 的开放权重名称和可用的权重链接筛选。两份名单需定期核对，非全市场。周六文生图、周日文生视频按各自 Arena Elo 排序。每期四页各五秒，展示前五配置，末位同分按 ID 截取。与昨天同版本综合榜相比，原唯一冠军仍在前十且被另一唯一冠军超过，或前十中有模型上升至少五名进前三时，插播综合榜。上次同主题同模式前五及数值完全相同则跳过。按 AA API 主次版本隔离比较，补丁版本未必可见。

## 状态和恢复

专用 ai-ranking-state 分支存储 ai-history.enc。用 AA_API_KEY 派生的 Fernet 密钥加密快照和回执，换 key 前需用原密钥解密后再用新密钥加密。公开仓库不可提交原始数据或真实成片。上传前先写 pending，出现中断时禁止盲目重试。人工核对 Studio 后，在受信环境设置 GH_TOKEN、GITHUB_REPOSITORY、AA_API_KEY，进入 ai-ranking-agent 目录，运行 python recover.py 已上传的视频ID，确认没有上传则运行 python recover.py NO_UPLOAD。恢复只更新记录。重新跑当天可用 Actions 手动触发。

本地 Ubuntu 需 Python 3.12、Pillow、cryptography、fonts-noto-cjk、fonts-dejavu-core、g++（C++17）和 FFmpeg。运行 python -m unittest 和 python demo.py。官方资料 https://artificialanalysis.ai/data-api/docs/reference 及 https://artificialanalysis.ai/brand-kit 。

## 竖屏视觉 V2

首屏的金属环由 orbit.cpp 以三维网格、深度缓冲和虚拟条形灯逐帧渲染。其余页面使用同一组字号、对齐线和颜色，条形从零展开。高分低价榜以价格升序排列，短条代表更低的价格。速度榜的百分比以第二名为基准，末页用平均输出速度估算生成 1,000 个 Token 的时间，未计首字等待时间。存在可比的名次变化时，末页优先展示名次变化。本地输出 out/short.mp4，时长 20 秒，1080 × 1920，30 fps，无音轨。
