# Finance Agent / Distillation KOL

将投资类 KOL 的视频和社交媒体内容转化为可持续更新的结构化观点库、每日专业简报和可视化行情面板。

当前默认工作流围绕 RhinoFinance：

```text
Windows 定时任务
  → 检查 YouTube 播放列表
  → Edge + Video downloader 下载最新视频
  → Azure Whisper 转写
  → 口播日期校正
  → GPT-5.6 Sol 蒸馏观点
  → 生成专业日报
  → Tavily 网络事实交叉验证
  → Streamlit dashboard 展示
```

## 主要功能

- **自动下载**：每天 10:00 检查指定 YouTube 播放列表，每 30 分钟重试至 14:00。
- **手动导入中心**：扫描本地目录、数据库去重、一键后台导入。
- **语音转写**：大文件自动压缩后提交 Azure Whisper。
- **口播日期校正**：从“今天是 X 月 X 号”提取真实市场日期。
- **观点蒸馏**：提取标的、方向、逻辑、支撑/压力区间和来源。
- **专业日报**：生成 1200–1800 字的市场、板块和逐股作战地图。
- **事实核验**：最多 8 条客观事实逐条通过 Tavily 搜索并给出来源。
- **行情可视化**：Plotly K 线、支撑/压力色带、历史态度和原视频来源。
- **持久化缓存**：日报和核验结果生成一次后从本地读取，可手动强制刷新。

## 系统要求

- Windows 10/11
- Python 3.11+
- Git
- Microsoft Edge
- 一个可用的 OpenAI-compatible LLM 网关（当前使用本地 Agent Maestro）
- Azure OpenAI Whisper 部署
- Tavily API Key（网络事实核验）

## 快速开始

```powershell
git clone https://github.com/birdsdule/finance-agent.git
cd finance-agent

python -m venv .venv
.\.venv\Scripts\Activate.ps1

python -m pip install --upgrade pip
pip install -e ".[automation,ingest,viz,dev]"

Copy-Item .env.example .env
# 编辑 .env，填入 LLM、Azure Whisper 和 Tavily 配置

dkol init
# 编辑 data\kols.toml
```

完整的新电脑初始化步骤、配置项和迁移说明见：

**[`docs/new-machine-setup.md`](docs/new-machine-setup.md)**

## 常用命令

```powershell
# 查看数据库状态
dkol status

# 手动导入视频目录
dkol ingest --kol yt_blogger --dir "$HOME\Downloads\rhino"

# 生成/重新生成日报
dkol brief --kol yt_blogger --date 2026-08-18 --force

# 单独重新执行事实核验
dkol verify-brief --kol yt_blogger --date 2026-08-18 --force

# 启动 dashboard
dkol dashboard --kol yt_blogger

# 自动化状态
dkol automate status

# 只检查播放列表，不下载
dkol automate youtube-daily --dry-run
```

## 自动化浏览器与定时任务

```powershell
# 打开独立 Edge profile：安装插件并登录 YouTube
dkol automate setup-browser

# 完全关闭该 Edge 窗口后验证
dkol automate setup-browser --verify

# 测试一次完整自动流程
dkol automate youtube-daily

# 安装每天 10:00–14:00 的 Windows 定时任务
dkol automate install-task
```

自动化使用独立 profile：`data\automation\edge-profile`，不会读取或修改日常使用的 Edge Default profile。

## 运行测试

```powershell
python -m pytest -q
python -m ruff check src tests
```

## 本地数据

以下内容默认被 Git 忽略：

- `.env`：API Key 和本机配置
- `data\`：数据库、缓存、自动化状态和独立 Edge profile
- `consults\`：生成的 Markdown 报告
- 下载的视频文件

迁移电脑时需要单独备份；不要把这些文件直接提交到公开仓库。

## 免责声明

该项目用于整理和核验公开财经内容，不构成投资建议。事实核验只能反映检索时可获得的来源，不保证覆盖全部信息。
