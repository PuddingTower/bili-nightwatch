# BiliNightWatch · B站云端夜巡看片分析流水线

睡前把待看的 B 站视频 / 合集 / UP 主链接丢进投递箱，关机睡觉；云端自动完成全模态视频压制、**Gemini Task (Carbon)** 逐集视听精读、结构化笔记沉淀与清晨 PWA 阅览室发布。

## 全自动三段解耦架构（0 安全确认弹窗）

1. **睡前投递（手机 / iPad / 电脑）**
   - 在私有 Google 文档 `BiliNightWatch_Inbox` 的 `=== 待看投递区 ===` 粘贴链接（支持 `BV...`、`b23.tv` 短链、`?p=N`、`BV...#all` 全分P、合集列表、`uid:<MID>:latest=5`）与可选 `分析要求：...`；
   - 或在 GitHub Actions `Pack Bilibili Videos` 手动触发 `Run workflow`。
2. **GitHub Actions 无感压片投喂（隔离一切 Cookie/Token）**
   - `scripts/bili_packer.py` 将完整视频压制为 `1.5 FPS @ 原生高清分辨率 + 16kHz 语音 AAC`（单文件 `< 85 MB`，完美适配 Carbon 原生全模态直读上限），并抽取 12 张高对比度关键帧与弹幕/热评/字幕 `meta.json`；
   - 未配凭证时默认走免登录 `try_look=1`（720P 音画直出）；需要真 1080P 时本地运行 `python scripts/bili_qr_to_github_secret.py` 用 B 站小号扫一次码即可开启 1080P + 自动续期。
3. **Gemini Task 每小时巡检逐集观看 + Apps Script 自动回收归档**
   - Gemini Task 每轮最多领 3 个待看视频，派出独立子 Agent 逐集原生看视频 + 听音轨，将单集结构化 JSON 报告写入私有 Google Docs（`BiliNightWatch_Item_<job_id>`）；
   - Google Apps Script 每 5 分钟自动回收新报告、标记队列 `done`、清理临时 `.mp4` Release 资产，并更新清晨阅览室：`https://puddingtower.github.io/bili-nightwatch/`。
