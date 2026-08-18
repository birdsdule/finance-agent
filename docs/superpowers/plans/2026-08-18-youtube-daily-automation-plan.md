# YouTube 每日自动化实施计划

对应设计：
`docs/superpowers/specs/2026-08-18-youtube-daily-automation-design.md`

## 任务 1：自动化配置与依赖

文件：

- 修改 `pyproject.toml`
- 修改 `src/distillation_kol/config.py`
- 新增 `src/distillation_kol/automation/__init__.py`

步骤：

1. 新增 `[automation]` 可选依赖 `playwright>=1.50`。
2. 通过 `load_automation_settings()` 延迟读取并校验播放列表 URL、自动化状态目录、Edge
   扩展 ID、重试时间窗和单次补跑上限；配置模块导入时不得解析自动化整数或时间。
3. 所有路径展开 `~` 并规范为绝对路径：根目录覆盖相对项目根解析，其余自动化路径相对已解析的
   自动化根目录解析，不能依赖 Task Scheduler 的工作目录。
4. 增加自动化包公共类型和状态常量；后续自动化组件只消费 `AutomationSettings`，不直接读取
   自动化环境变量或模块级配置值。
5. 安装 Playwright Python 包；使用系统 Edge，不下载 Chromium。

验证：

```powershell
python -m pytest tests/test_automation_config.py -q
python -c "import playwright; print('ok')"
python -m ruff check src tests
```

## 任务 2：播放列表发现与状态持久化

文件：

- 新增 `src/distillation_kol/automation/state.py`
- 新增 `src/distillation_kol/automation/playlist.py`
- 新增 `tests/test_automation_state.py`
- 新增 `tests/test_automation_playlist.py`

步骤：

1. 实现自动化状态、运行记录和诊断目录。
2. 使用临时文件 + 原子替换写 JSON。
3. 实现 YouTube watch URL 的 video ID 解析与去重。
4. 实现首次只选最新一个；后续找出 last-known 后的未处理视频，按旧到新、最多 3 个。
5. 实现本地 HTML fixture 的 playlist 提取测试。

验证：

```powershell
python -m pytest tests/test_automation_state.py tests/test_automation_playlist.py -q
```

## 任务 3：Edge 扩展下载器

文件：

- 新增 `src/distillation_kol/automation/downloader.py`
- 新增 `tests/test_automation_downloader.py`

步骤：

1. 定位 `msedge.exe`。
2. 定位扩展 ID 下最高版本目录并校验 manifest。
3. 使用 Playwright persistent context 启动可见 Edge，加载独立 profile 和扩展。
4. 打开 watch URL，等待 `#ytdl_btn`。
5. 点击 itag 18，回退 itag 22。
6. 同时监听 Playwright download event并轮询目录。
7. 校验 `.crdownload` 消失、文件大于 1 MB、大小稳定 10 秒。
8. 将文件原子重命名为 `<video-id>_<sanitized-title>.mp4`。
9. 失败时保存截图、HTML 摘要和版本信息。

验证：

```powershell
python -m pytest tests/test_automation_downloader.py -q
```

## 任务 4：协调器与导入中心接入

文件：

- 新增 `src/distillation_kol/automation/youtube_daily.py`
- 新增 `tests/test_youtube_daily_automation.py`

步骤：

1. 实现单次幂等运行和进程锁。
2. 恢复已有下载/导入状态。
3. 发现并下载待处理视频。
4. 调用 `start_import_job("yt_blogger", paths)`。
5. 关联 import job ID，并在后续运行同步最终状态。
6. 区分 no-new-video、可重试失败和配置错误。
7. 写每次 run JSON 和日志。

验证：

```powershell
python -m pytest tests/test_youtube_daily_automation.py tests/test_import_center.py -q
```

## 任务 5：Windows Task Scheduler

文件：

- 新增 `src/distillation_kol/automation/scheduler.py`
- 新增 `tests/test_automation_scheduler.py`

步骤：

1. 生成当前 Python 和项目绝对路径的任务定义。
2. 注册每日 10:00、每 30 分钟重复、14:00 后结束的当前用户交互式任务。
3. 开启 StartWhenAvailable 和 WakeToRun。
4. 禁止并行实例。
5. 实现查询、更新和删除。
6. 测试命令/定义生成；真实注册在本机验收阶段执行。

验证：

```powershell
python -m pytest tests/test_automation_scheduler.py -q
```

## 任务 6：CLI 与 dashboard

文件：

- 修改 `src/distillation_kol/cli.py`
- 修改 `src/distillation_kol/analytics/dashboard.py`
- 修改 `tests/test_dashboard.py`

步骤：

1. 增加 `dkol automate youtube-daily [--dry-run]`。
2. 增加 install-task、uninstall-task、status。
3. 在导入中心展示调度、最近运行、最新视频、下载/导入状态和错误。
4. “立即检查”启动独立后台进程，不阻塞页面。
5. dashboard 中所有自动化异常只显示错误，不使页面崩溃。

验证：

```powershell
python -m pytest tests/test_dashboard.py -q
```

## 任务 7：本机真实验收与定时任务安装

步骤：

1. 运行 `dkol automate youtube-daily --dry-run`。
2. 验证播放列表最新视频 ID 和标题。
3. 运行一次真实自动下载。
4. 验证 MP4 文件名、大小和扩展名。
5. 验证导入任务启动并生成观点/日报。
6. 运行 `dkol automate install-task`。
7. 查询任务状态和下一次运行时间。
8. 手工触发一次任务，确认同 video ID 不重复下载。
9. 重启 dashboard 并检查自动化状态区域。

最终验证：

```powershell
python -m pytest -q
python -m ruff check src tests
```

## 提交策略

1. `feat(automation): add playlist discovery and Edge downloader`
2. `feat(automation): orchestrate daily download and import`
3. `feat(automation): add scheduler, CLI and dashboard controls`

不提交：

- `.env`
- `data/automation/`
- 下载的视频
- Edge 自动化 profile
- 自动化日志、截图和页面摘要
