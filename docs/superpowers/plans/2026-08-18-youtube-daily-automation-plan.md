# YouTube 每日自动化实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development
> (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use
> checkbox (`- [ ]`) syntax for tracking.

**Goal:** 使用系统 Microsoft Edge、专用 Edge profile 中从 Edge Add-ons 安装的 Video
downloader 扩展稳定下载播放列表中的 MP4，并接入后续每日自动化。

**Architecture:** 用户只在普通 Edge 窗口中设置 `data/automation/edge-profile`，不会读取、
复制或修改用户的 Default profile。每日任务由 Playwright Python 驱动系统 `msedge.exe` 的同一
persistent profile，启动后验证配置 ID 对应的 MV3 service worker，再用单一 monotonic deadline
协调 download event 与 `chrome.downloads` 文件系统回退。

**Tech Stack:** Python 3.11、Playwright sync API、Manifest V3、pytest、Ruff。

---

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
5. 安装 Playwright Python 包；浏览器运行时使用系统 Microsoft Edge，不要求 bundled Chromium。
   已有 Playwright Chromium 可以保留，不自动卸载。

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

## 任务 3：Edge profile 扩展下载器

文件：

- 修改 `src/distillation_kol/config.py`
- 修改 `src/distillation_kol/automation/__init__.py`
- 修改 `src/distillation_kol/automation/downloader.py`
- 修改 `src/distillation_kol/automation/state.py`
- 修改 `tests/test_automation_config.py`
- 修改 `tests/test_automation_downloader.py`
- 修改 `pyproject.toml`
- 修改 `docs/superpowers/specs/2026-08-18-youtube-daily-automation-design.md`

步骤：

- [x] 将公开实现命名为 `EdgeProfileDownloader`；保留
  `ChromiumExtensionDownloader` 和 `EdgeDownloader` 兼容别名。
- [x] 从专用 profile 的 `Default/Extensions/<id>` 定位最高版本扩展，校验 Manifest V3、
  background service worker、downloads permission 和 YouTube content script，且不读取用户
  Default profile、不复制或修改扩展文件。
- [x] 从标准 Program Files 和 Windows App Paths 定位、校验 `msedge.exe`，调用
  `playwright.chromium.launch_persistent_context()`，传入专用 `user_data_dir`、
  `executable_path`、`headless=False`，忽略 Playwright 默认 `--disable-extensions`，且不传
  `--load-extension` 或 `--disable-extensions-except`。
- [x] 启动后检查 `context.service_workers`；store-installed MV3 worker 未激活时，从
  `edge://extensions` 读取已注册的 `EXTENSION_SERVICE_WORKER_BACKGROUND` URL，必要时再等待
  `serviceworker` event。若 URL 不是 `chrome-extension://<configured-id>/...`，关闭 context
  并抛出不可重试 `extension_not_installed`，提示运行 setup-browser。
- [x] 诊断信息记录 `context.browser.version` 的 Edge 版本和专用 profile manifest 扩展版本。
- [x] 实现 `extension_download_filename(raw_title)`，逐步复现 0.9.1 content/background
  filename 变换；匹配只允许精确文件名或 Chrome `conflictAction: uniquify` 产生的
  `name (N).mp4`。
- [x] 在格式点击前拍目录快照并创建唯一 monotonic deadline；通过
  `page.wait_for_timeout()` 驱动同步 Playwright 事件分发，不在 live 路径调用
  `time.sleep()`。
- [x] download event 到达后先读取非阻塞 `suggested_filename` 缩小候选范围；只有唯一
  新建/变更候选稳定、超过最小大小且无 `.crdownload` 后，才调用 `failure()`/`path()`。
- [x] deadline 到期时，在 page/context 仍活动时 best-effort 调用 `download.cancel()`，
  然后抛出 `download_timeout`；没有 event 时继续使用 `chrome.downloads` 文件轮询回退。
- [x] 将完成的 MP4 原子重命名为 `<video-id>_<sanitized-title>.mp4`，拒绝无关并发 MP4 和
  非 MP4。
- [x] 单元测试覆盖系统 Edge launch options、无 side-load 参数、service-worker
  成功/超时关闭、真实 0.9.1
  文件名/uniquify、只在 `page.wait_for_timeout()` 到达的 late event、未完成 event
  deadline/cancel，以及无关文件拒绝。
- [x] 本机真实页面出现 `Sign in to confirm you’re not a bot` 后，格式判定优先返回不可重试
  `youtube_auth_required`；`dkol automate setup-browser` 使用普通 `msedge.exe` 打开 Edge
  Add-ons 和播放列表，用户安装扩展、登录、确认 DOWNLOAD AS 后关闭 Edge。
  `dkol automate setup-browser --verify` 再短暂使用 Playwright Edge 验证 worker、认证和格式
  链接；setup/verify 都不下载、不复制 Cookie、不写日志。

验证：

```powershell
python -m pytest tests/test_automation_downloader.py -q
python -m pytest -q
python -m ruff check src tests
dkol automate setup-browser --verify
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
2. 增加 `setup-browser [--verify] [--timeout-minutes N]`、install-task、uninstall-task、status。
3. 在导入中心展示调度、最近运行、最新视频、下载/导入状态和错误。
4. “立即检查”启动独立后台进程，不阻塞页面。
5. dashboard 中所有自动化异常只显示错误，不使页面崩溃。

验证：

```powershell
python -m pytest tests/test_dashboard.py -q
```

## 任务 7：本机真实验收与定时任务安装

步骤：

1. 运行 `dkol automate setup-browser`，在普通 Edge 的专用 profile 安装 Edge Add-ons 扩展、
   登录 YouTube、确认 DOWNLOAD AS 和格式链接出现，然后关闭该 Edge。
2. 运行 `dkol automate setup-browser --verify`，确认 worker、认证和格式链接均 ready。
3. 运行 `dkol automate youtube-daily --dry-run`。
4. 验证播放列表最新视频 ID 和标题。
5. 在单独授权的验收任务中运行一次真实自动下载并验证产物。
6. 验证导入任务启动并生成观点/日报。
7. 运行 `dkol automate install-task`。
8. 查询任务状态和下一次运行时间。
9. 手工触发一次任务，确认同 video ID 不重复下载。
10. 重启 dashboard 并检查自动化状态区域。

最终验证：

```powershell
python -m pytest -q
python -m ruff check src tests
```

## 提交策略

1. `feat(automation): add playlist discovery and Edge profile downloader`
2. `feat(automation): orchestrate daily download and import`
3. `feat(automation): add scheduler, CLI and dashboard controls`

不提交：

- `.env`
- `data/automation/`
- 下载的视频
- Edge 自动化 profile
- 自动化日志、截图和页面摘要
