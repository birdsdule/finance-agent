# YouTube 每日自动化实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development
> (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use
> checkbox (`- [ ]`) syntax for tracking.

**Goal:** 使用已安装的 Edge Video downloader 扩展源码，通过 Playwright 管理的 Chromium
稳定下载播放列表中的 MP4，并接入后续每日自动化。

**Architecture:** 扩展源码始终从 Edge Default profile 的只读 Extensions 目录解析，但浏览器
运行时使用 Playwright bundled Chromium、独立 persistent profile 和可见窗口。下载器在访问
播放列表或视频页前验证配置 ID 对应的 MV3 service worker 已加载，并用单一 monotonic deadline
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
5. 安装 Playwright Python 包，并只执行 `python -m playwright install chromium` 安装
   Playwright 管理的 Chromium；不安装 Firefox 或 WebKit。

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

## 任务 3：Chromium 扩展下载器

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

- [x] 将公开实现命名为 `ChromiumExtensionDownloader`；保留
  `EdgeDownloader = ChromiumExtensionDownloader` 兼容别名，但新代码和文档不再要求
  `msedge.exe`。
- [x] 从 Edge Default Extensions 目录定位最高版本扩展，校验 Manifest V3、`key`、
  background service worker、downloads permission 和 YouTube content script，且不复制或修改
  扩展文件。
- [x] 调用 `playwright.chromium.launch_persistent_context()`，传入独立
  `user_data_dir`、`headless=False`、`--disable-extensions-except` 和 `--load-extension`，
  不传 `channel` 或 `executable_path`。
- [x] 启动后检查 `context.service_workers`，必要时
  `context.wait_for_event("serviceworker", predicate=..., timeout=selector_timeout)`；若 URL
  不是 `chrome-extension://<configured-id>/...`，关闭 context 并抛出不可重试
  `extension_not_loaded`。
- [x] 诊断信息记录 `context.browser.version` 的 Chromium 版本和 manifest 扩展版本。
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
- [x] 单元测试覆盖 Chromium launch options、service-worker 成功/超时关闭、真实 0.9.1
  文件名/uniquify、只在 `page.wait_for_timeout()` 到达的 late event、未完成 event
  deadline/cancel，以及无关文件拒绝。
- [x] 本机真实页面出现 `Sign in to confirm you’re not a bot` 后，格式判定优先返回不可重试
  `youtube_auth_required`；新增 `dkol automate setup-browser --timeout-minutes N`，使用同一
  可见独立 Chromium profile 完成一次性登录并验证最新 watch page 的扩展格式链接。setup 命令
  不下载、不复制 Cookie、不写日志，且成功、转换、超时路径都关闭 page/context。

验证：

```powershell
python -m pytest tests/test_automation_downloader.py -q
python -m pytest -q
python -m ruff check src tests
python -m playwright install chromium
python -c "from pathlib import Path; from playwright.sync_api import sync_playwright; p=sync_playwright().start(); e=Path(p.chromium.executable_path); b=p.chromium.launch(headless=True); print(f'{e}|exists={e.is_file()}|version={b.version}'); b.close(); p.stop()"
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
2. 增加 `setup-browser --timeout-minutes N`、install-task、uninstall-task、status。
3. 在导入中心展示调度、最近运行、最新视频、下载/导入状态和错误。
4. “立即检查”启动独立后台进程，不阻塞页面。
5. dashboard 中所有自动化异常只显示错误，不使页面崩溃。

验证：

```powershell
python -m pytest tests/test_dashboard.py -q
```

## 任务 7：本机真实验收与定时任务安装

步骤：

1. 首次运行 `dkol automate setup-browser --timeout-minutes 10`，在真实 bot gate 中完成一次性
   登录并等待扩展格式链接出现。
2. 运行 `dkol automate youtube-daily --dry-run`。
3. 验证播放列表最新视频 ID 和标题。
4. 运行一次真实自动下载。
5. 验证 MP4 文件名、大小和扩展名。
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

1. `feat(automation): add playlist discovery and Chromium extension downloader`
2. `feat(automation): orchestrate daily download and import`
3. `feat(automation): add scheduler, CLI and dashboard controls`

不提交：

- `.env`
- `data/automation/`
- 下载的视频
- Chromium 自动化 profile
- 自动化日志、截图和页面摘要
