# Brainstorm / Runbook: 拿到 YouTube 视频音频的方式

> 背景：RhinoFinance（yt_blogger）的中文财经视频**没有字幕**，管线必须拿到**音频**再用
> Azure Whisper 转写。当前 `yt-dlp` 抓取被 YouTube 的 **bot-gate 拦截**（`Sign in to
> confirm you're not a bot`）。本文枚举所有拿音频的方式、取证结果、权衡与推荐。

## 关键取证（2026-07-29，本机实测）
- **本机 IP 被硬封**：带 4 周前 cookie、匿名、以及 `tv/ios/mweb/web_safari/android` 全部
  player_client —— **无一例外被 gate**。→ 说明是 **IP 级封锁**，任何 yt-dlp 参数技巧都无效。
- **yt-dlp 已是最新**（2026.06.09），无更新可救。
- **第三方提取器也在被封**：`Piped` 实例 `pipedapi.private.coffee` 直接回
  `SignInConfirmNotBotException`；其余实例 502/301/DNS 失败。→ YouTube 是**全网收紧**，
  不只针对我们。
- **cobalt** 公共实例现需 JWT 鉴权（`error.api.auth.jwt.missing`）或已下线（Cloudflare 1033）。
- `youtube-transcript-api` 走字幕接口，但这些视频**无字幕**，对本例无用。

结论：**所有"自动、免维护、从本机直连"的路子当前都不可用。** 可行方案要么换出口 IP，
要么绕开 yt-dlp（手动导入）。

---

## 方案清单（按可靠性排序）

### A.（已实现，最稳、完全在我们掌控）手动导入音频/字幕
把音频或字幕文件丢进 `data/manual/yt_blogger/`，`dkol ingest` 自动处理：
- 音频（`.m4a/.mp3/.opus/.webm/.wav/.aac/.flac/.ogg/.mp4`）→ 走已验证的 Azure Whisper 转写；
- 字幕/文本（`.txt/.vtt/.srt`）→ 直接用（`.vtt/.srt` 自动去时间轴）。
- 文件名带日期（如 `2026-06-30_title.m4a`）会被解析成 `published_at`。
- 已入库的文件**跳过（不重复转写、不重复计费）**；在线列表被 gate 时**自动降级**到手动导入，不再崩。

#### 怎么拿到音频文件？（YouTube 官方"下载"是 DRM 加密、拿不到文件，需另辟蹊径）
**关键前提**：你的**浏览器能正常播放**这些视频（你是会员，浏览器原生跑验证 JS，不像 yt-dlp
被封）。所以从"浏览器能播"这点出发，按省事程度：
1. **浏览器插件下载音频**（最省事）：装一个 YouTube 音频下载扩展，播放页一键存 `.m4a`，
   丢进 `data/manual/yt_blogger/`。文件名前面加日期，如 `2026-07-28_标题.m4a`。
2. **播放 + 录制系统声音**（最保险、零依赖）：用 Audacity / OBS 录"系统音频"，边播边录，
   导出 `.mp3`。100% 可行（因为浏览器能播），代价是实时时长。
3. **手机 App 下载**：手机切**蜂窝网络**（不同 IP）用下载类 App 存音频，再把文件传到
   `data/manual/yt_blogger/`。
4. **在干净网络的电脑上跑 yt-dlp**：家里网络/别的机器上 `yt-dlp -f worstaudio <url>`，
   把文件拷过来。

拿到文件后：
```bash
python -m distillation_kol.cli ingest --kol yt_blogger   # 读取 manual/ 并转写
python -m distillation_kol.cli distill --kol yt_blogger   # 或直接 update
```
权衡：需人工拿文件；但零封锁风险、可控、可增量。**推荐作为兜底常备。**

#### 每日工作流（推荐）：浏览器开视频 → 一键下音频 → 一条命令转文字
你的角色（约 10 秒）：在 Edge 打开当天最新视频，用**音频下载扩展**一键存 `.m4a`（文件名带日期，
如 `2026-07-28_标题.m4a`）。我的角色（自动）：一条命令转写+蒸馏。**不用把文件搬进项目目录**——
用 `--file` 直接指向下载位置即可（可重复给多个）：
```bash
python -m distillation_kol.cli ingest  --kol yt_blogger --file "C:\Users\zhixuandu\Downloads\2026-07-28_标题.m4a"
python -m distillation_kol.cli distill --kol yt_blogger
```
- `--file` 会转写音频（`.m4a/.mp3/…`）或直接读字幕/文本（`.txt/.vtt/.srt`），并从文件名解析日期；
  已导入的文件自动跳过、不重复计费。
- 说明：我（命令行 agent）**无法直接从你的浏览器标签页抓正在播放的音频**——中间必须有个文件或
  URL 作桥。所以最稳的日常是「你一键存文件 → 我 `--file` 转」。

### B.（最省事，若你能换网络）换出口 IP 直接跑现有在线管线
在**住宅网络 / 手机热点 / 干净 VPN / 住宅代理**上跑现成命令即可（我们此前就靠家用登录
cookie 成功抓了 8 期）。
```bash
# 建议放慢节奏，降低再次触发限流：
$env:DKOL_YT_REQUEST_DELAY=10
python -m distillation_kol.cli ingest --kol yt_blogger --limit 20
```
注意：**机房/数据中心代理也会被封**，必须住宅 IP；cookie 最好重新导出（旧的会话已过期）。
权衡：不改代码、全自动；但依赖你有干净网络，且大批量仍可能触发限流。

### C.（自动但需搭建）自建 cobalt 实例
在一台住宅 IP 的机器上跑 [cobalt](https://github.com/imputnet/cobalt) 服务，它服务端解 challenge
并**隧道音频字节**（用它的 IP，不是我们的）。可给 `dkol ingest` 加 `--audio-url`/适配器对接。
权衡：一次搭建后可自动化、绕开本机 IP；但要维护一台住宅出口的服务，成本较高。仅在需要**大量、
反复**抓取时才值得。

### D.（不推荐）公共第三方前端 API（Piped / Invidious / 公共 cobalt）
理论上服务端提取，但实测**同样在被 YouTube 收紧 + 实例普遍不稳/需鉴权**（见取证）。像 nitter
一样不可靠，不建议作为主力。

### E.（对本例无效）youtube-transcript-api
仅当视频**有字幕**时有用；RhinoFinance 无字幕，跳过。

## 大文件 / 完整视频自动处理（已实现）
录屏或完整视频下载常是几十~几百 MB 的 `.mp4/.webm`，远超 Azure Whisper 的 **25MB/次**上限。
管线现在会在转写前**自动用 ffmpeg 抽音频并压到 16kHz 单声道 32kbps MP3**（`transcribe.shrink_audio_for_whisper`），
所以**任何格式/大小**丢进来都能转，无需你手动转码。
- 依赖：`imageio-ffmpeg`（`[ingest]` extra 自带静态 ffmpeg，无需系统安装）。
- 实测：一个 40 分钟、**82.8MB** 的 `.mp4` → 自动压到 **9.8MB** 再转写。
- 若压缩后仍 >25MB（约 >100 分钟音频），会提示把录音分段。

## 转写后端与故障恢复
- 默认 **Azure Whisper**（`DKOL_TRANSCRIBE_BACKEND=azure`）：40 分钟约 1–2 分钟转完、约 $0.15，
  质量好。**注意**：Whisper 部署闲置可能被 Azure 清理，报 `DeploymentNotFound(404)`；按
  `docs/azure-whisper-runbook.md` 重建部署（区域选 North Central US / West Europe），并更新 `.env`
  的 `AZURE_OPENAI_ENDPOINT`/`AZURE_OPENAI_API_KEY`（**新资源 endpoint 和 key 都会变**）。
- 兜底 **本地 faster-whisper**（`DKOL_TRANSCRIBE_BACKEND=local`）：免云免费、离线；但无 GPU 的机器上
  40 分钟音频较慢（30–90 分钟）。

### F.（进阶，本机已部分打通，暂不稳）PO Token 让 yt-dlp 自动过 gate
`Sign in to confirm you're not a bot` 本质是缺 **PO Token**（浏览器原生生成的"真人证明"）。
已在本机搭好 `bgutil-ytdlp-pot-provider`（`C:\Users\zhixuandu\bgutil-ytdlp-pot-provider\server`，
`npm install` + `npx tsc` 已 build）。实测：
- **PO Token 生成本身在本机 IP 可用**（`node build/generate_once.js` 能产出有效 token）；
- 接入 yt-dlp 后**间歇性能越过 gate**，但 Windows 上 script-node 子进程调用不稳、http provider
  未稳定触发，尚未跑出一次干净成功。
后续可尝试：跑 HTTP 服务 `node build/main.js`（:4416）+ yt-dlp `web` client + **重新导出的
新 cookie**（旧会话已过期，可能是它在拖后腿）。若调通，automated ingest 可直接恢复，优于手动。

---

## 推荐
1. **立刻可用**：用 **A（手动导入）**——已实现并测试通过，把音频丢进 `data/manual/yt_blogger/`
   即可，永不受 bot-gate 影响。
2. **若你能换网络**：优先 **B**，最省事、全自动；配 `DKOL_YT_REQUEST_DELAY=10` 温和抓取，并
   重新导出登录 cookie。
3. 需要**大规模长期**自动化再考虑 **C（自建 cobalt）**。
4. **D / E** 当前不作为方案。

## 已落地的改动（配合方案 A）
- `src/distillation_kol/ingest/youtube_source.py`：新增手动导入（音频转写 / 字幕文本直用 /
  文件名日期解析 / 已知文件跳过不重复计费），并让在线列表失败时**优雅降级**到手动导入。
- `tests/test_youtube_source.py`：覆盖 txt/vtt 直用、音频经后端转写、已知文件跳过、无关文件忽略、
  文件名日期解析。
- 全套测试 41 passed，ruff 通过；隔离环境 e2e 验证 `.txt` 手动导入可端到端入库。
