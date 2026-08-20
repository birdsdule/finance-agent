# 新电脑初始化指南

本指南用于在一台新的 Windows 电脑上恢复完整流程：

```text
自动下载视频 → 转写 → 蒸馏 → 日报 → 网络核验 → dashboard
```

## 1. 需要准备的账号和服务

### 必需

1. **GitHub**
   - 用于克隆项目。

2. **LLM 网关**
   - 当前推荐本地 Agent Maestro。
   - 必须提供 OpenAI-compatible `chat.completions` 接口。
   - 当前模型：`gpt-5.6-sol`。
   - 默认地址：`http://localhost:23333/api/openai/v1`。

3. **Azure OpenAI Whisper**
   - Azure endpoint。
   - API key。
   - 一个 Whisper deployment，默认名称 `whisper`。

4. **Tavily**
   - 用于日报后的网络事实交叉验证。
   - 申请 `TAVILY_API_KEY`。

5. **Microsoft Edge**
   - 用于 YouTube 自动下载。
   - 自动化会创建独立 profile，不使用日常 Default profile。

### 可选

- TwitterAPI.io：抓取 X 内容。
- Node.js：仅在重新尝试 yt-dlp 的 JavaScript challenge 路径时需要；目前主自动下载流程不依赖它。

## 2. 安装系统工具

推荐安装：

```powershell
winget install --id Git.Git -e
winget install --id Python.Python.3.11 -e
winget install --id Microsoft.Edge -e
```

验证：

```powershell
git --version
python --version
```

Python 应为 3.11 或更高版本。

## 3. 克隆和安装项目

```powershell
git clone https://github.com/birdsdule/finance-agent.git
cd finance-agent

python -m venv .venv
.\.venv\Scripts\Activate.ps1

python -m pip install --upgrade pip
pip install -e ".[automation,ingest,viz,dev]"
```

说明：

- `automation`：Playwright Python driver；实际运行系统 Microsoft Edge。
- `ingest`：视频、字幕、Whisper 和 ffmpeg 支持。
- `viz`：Streamlit、Plotly、pandas 和 yfinance。
- `dev`：pytest 和 ruff。
- `imageio-ffmpeg` 会提供静态 ffmpeg，一般不需要单独安装系统 ffmpeg。

## 4. 创建 `.env`

```powershell
Copy-Item .env.example .env
notepad .env
```

最小可用配置：

```dotenv
# LLM：本地 Agent Maestro / OpenAI-compatible gateway
DKOL_LLM_PROVIDER=maestro
DKOL_MAESTRO_BASE_URL=http://localhost:23333/api/openai/v1
DKOL_MAESTRO_API_KEY=agent-maestro-local
DKOL_LLM_MODEL=gpt-5.6-sol

# Azure Whisper
DKOL_TRANSCRIBE_BACKEND=azure
AZURE_OPENAI_ENDPOINT=https://YOUR-RESOURCE.openai.azure.com
AZURE_OPENAI_API_KEY=REPLACE_ME
AZURE_WHISPER_DEPLOYMENT=whisper
AZURE_OPENAI_API_VERSION=2024-06-01

# 网络事实核验
TAVILY_API_KEY=REPLACE_ME
```

### LLM 网关验证

在启动项目之前，确保 Maestro 正在运行：

```powershell
Invoke-WebRequest http://localhost:23333/api/openai/v1
```

根路径不一定返回 200，但不能是连接失败。实际模型验证可在初始化后运行一次日报或蒸馏。

### 安全要求

- 不要提交 `.env`。
- 不要把 Azure/Tavily key 写进源码或 README。
- 使用密码管理器或安全文件传输将 key 迁移到新电脑。

## 5. 初始化数据库和 KOL

```powershell
dkol init
notepad data\kols.toml
```

RhinoFinance 示例：

```toml
[kol.yt_blogger]
name = "RhinoFinance"
source = "youtube"
channel_url = "https://www.youtube.com/playlist?list=PLWlvs-IMtETjc_nxOd602B-k7kxfIDz-M"
poll_days = 1
```

如果不使用 X KOL，可以保留占位配置，但不要运行对应 ingest。

验证：

```powershell
dkol status
```

## 6. 创建下载目录

默认目录：

```powershell
New-Item -ItemType Directory -Force "$HOME\Downloads\rhino"
```

如需使用其他目录，在 `.env` 中设置：

```dotenv
DKOL_IMPORT_DIR=D:\Videos\rhino
```

## 7. 配置独立 Edge 自动化 profile

运行：

```powershell
dkol automate setup-browser
```

程序会用独立 profile 打开正常 Microsoft Edge，并打开：

- Video downloader 插件商店页面；
- RhinoFinance 播放列表。

在该 Edge 窗口中完成：

1. 安装 **Video downloader** 扩展；
2. 扩展 ID 应为 `kdchaffofkjcknmfgaimnahkifbcipdf`；
3. 登录 YouTube；
4. 打开一个视频并确认页面出现 `DOWNLOAD AS`；
5. 完全关闭该独立 Edge 的全部窗口。

然后验证：

```powershell
dkol automate setup-browser --verify
```

不要把旧电脑的 `edge-profile` 复制到新电脑。浏览器 Cookie 可能受到 Windows 加密保护，应在新电脑重新登录。

## 8. 手动验收自动流程

### 只检查，不下载

```powershell
dkol automate youtube-daily --dry-run
```

应看到：

- 最新 video ID；
- `outcome=dry_run`；
- 没有 configuration error。

### 完整执行一次

```powershell
dkol automate youtube-daily
```

检查：

```powershell
dkol automate status
```

完整流程包括：

1. 下载 MP4；
2. Azure Whisper 转写；
3. 口播日期校正；
4. LLM 蒸馏观点；
5. 生成基础日报；
6. Tavily 网络事实核验。

## 9. 安装 Windows 定时任务

```powershell
dkol automate install-task
dkol automate status
```

默认计划：

- 10:00 首次检查；
- 每 30 分钟重试；
- 14:00 后停止；
- 电脑睡眠时允许唤醒；
- 错过触发时间时尽快补跑；
- 禁止同一任务并发。

要求：

- Windows 用户处于已登录会话；
- 独立自动化 Edge profile 不应被手动打开；
- 普通 Edge Default profile 可以照常使用；
- 电脑不能完全关机。

手动触发验证：

```powershell
Start-ScheduledTask -TaskName "DistillationKOL-YouTubeDaily"
```

## 10. 启动 dashboard

```powershell
dkol dashboard --kol yt_blogger
```

默认地址：

`http://localhost:8501`

dashboard 包含：

- 导入中心；
- 自动化状态和操作；
- 每日简报；
- 网络交叉验证；
- 大盘与个股 K 线。

dashboard 本身不是 Windows 服务。关闭终端或电脑重启后，需要重新启动；Windows daily job 不依赖 dashboard 运行。

## 11. 从旧电脑迁移历史数据

Git 仓库只包含源码。以下运行时数据需要单独迁移。

### 建议备份

```text
data\dkol.db
data\kols.toml
data\briefings\
data\briefing_verifications\
data\automation\youtube_playlist_state.json
consults\
```

### 可选备份

```text
Downloads\rhino\
data\automation\runs\
data\automation\logs\
data\import_jobs\
```

### 不建议迁移

```text
data\automation\edge-profile\
```

应在新电脑重新执行浏览器设置和 YouTube 登录。

### 迁移顺序

1. 在新电脑 clone 和安装项目；
2. 关闭 dashboard 和所有自动任务；
3. 复制 `data\dkol.db`、`data\kols.toml` 和缓存；
4. 重新创建 `.env`；
5. 重新配置 Edge profile；
6. 运行 `dkol automate youtube-daily --dry-run`；
7. 重新安装 Windows 定时任务。

如果不复制 `youtube_playlist_state.json`，自动化首次运行只会处理播放列表最新视频，不会回溯全部历史。

## 12. 故障排查

### LLM 连接失败

```powershell
Test-NetConnection localhost -Port 23333
```

确认 Maestro 已启动且配置的模型存在。

### Azure Whisper 失败

- 检查 endpoint/key/deployment。
- 确认 Whisper deployment 名称。
- 确认 Azure 资源支持音频转写。

### Tavily 核验失败

- 检查 `TAVILY_API_KEY`；
- 基础日报仍会正常生成；
- 可在 dashboard 点击“重新核验”。

### YouTube 要求登录或没有下载格式

```powershell
dkol automate setup-browser
dkol automate setup-browser --verify
```

确认独立 Edge profile 已登录，且插件显示 `DOWNLOAD AS`。

### 定时任务没有运行

```powershell
Get-ScheduledTaskInfo -TaskName "DistillationKOL-YouTubeDaily"
dkol automate status
```

确认下一次时间带本地时区，例如 `10:00:00+08:00`。

### 查看日志

```text
data\automation\logs\
data\automation\runs\
data\automation\diagnostics\
data\import_jobs\
```

## 13. 最终验收清单

- [ ] `python -m pytest -q` 通过
- [ ] `python -m ruff check src tests` 通过
- [ ] `dkol status` 可读取数据库
- [ ] Maestro 端口可连接
- [ ] Azure Whisper 成功转写测试视频
- [ ] `dkol automate setup-browser --verify` 成功
- [ ] `dkol automate youtube-daily --dry-run` 成功
- [ ] 完整自动流程生成日报和事实核验
- [ ] Windows 定时任务下一次运行时间正确
- [ ] dashboard health 正常
