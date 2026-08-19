# YouTube 每日视频自动下载与日报设计

日期：2026-08-18

## 目标

每天上午 10:00 自动检查 RhinoFinance 的 YouTube 播放列表：

`https://www.youtube.com/playlist?list=PLWlvs-IMtETjc_nxOd602B-k7kxfIDz-M`

发现未处理的新视频后，自动完成：

1. 使用 Playwright Python 驱动系统 Microsoft Edge，并使用专用 profile 中从 Edge Add-ons
   安装的 Video downloader 扩展下载 MP4；
2. 将视频放入现有 Rhino 导入目录；
3. 启动现有导入中心后台任务；
4. 转写、校正口播日期、蒸馏结构化观点；
5. 生成并持久化每日简报；
6. 在 dashboard 中展示自动化状态和错误。

文件发现和视频去重不调用 LLM。LLM 仅用于现有的观点蒸馏和日报生成。

## 已确认的运行环境

- 浏览器运行时：Playwright 驱动系统 `msedge.exe`（可见窗口）；
- profile：`data/automation/edge-profile`，与用户日常 Edge `Default` profile 完全隔离；
- 扩展来源：用户在该专用 profile 中通过 Microsoft Edge Add-ons 安装；
- 扩展名称：Video downloader；
- 扩展版本：0.9.1；
- 扩展 ID：`kdchaffofkjcknmfgaimnahkifbcipdf`；
- 扩展安装目录：
  `data\automation\edge-profile\Default\Extensions\<extension-id>\<version>`；
- 扩展是 Manifest V3 内容脚本，不依赖工具栏弹窗；
- 扩展在 YouTube 视频页注入下载按钮 `#ytdl_btn`；
- 可下载格式链接使用 `#ytdl_link_<itag>`；
- 首选 itag 18（带音频的 360p MP4），回退 itag 22（带音频的 720p MP4）。

扩展选择器或版本发生变化时，自动化应明确失败并保存诊断信息，不使用屏幕坐标兜底。

## 总体架构

新增四个边界清晰的组件：

1. **播放列表检查器**
   - 使用 Playwright 打开播放列表；
   - 读取前若干个视频的 ID、标题和链接；
   - 与本地自动化状态比较，计算未处理视频。

2. **Edge profile 扩展下载器**
   - 使用 Playwright persistent context 启动系统 `msedge.exe`；
   - 使用独立自动化 Edge user-data-dir，不读取、复制或修改用户的 Default 配置；
   - 使用已经通过 Edge Add-ons 安装在该 profile 中的 Video downloader 扩展；
   - 打开视频页并点击扩展注入的 DOM 元素；
   - 下载到现有 Rhino 导入目录。

3. **自动化协调器**
   - 对新视频执行下载和状态记录；
   - 下载成功后调用现有 `start_import_job()`；
   - 观察关联导入任务的最终结果；
   - 保证同一视频、同一 KOL 不会并发或重复处理。

4. **Windows 定时任务安装器**
   - 创建或更新当前用户的 Windows Task Scheduler 任务；
   - 每天 10:00 开始，每 30 分钟重复一次，到 14:00 结束；
   - 用户登录时运行，以允许可见 Edge 窗口；
   - 设置 `StartWhenAvailable`，错过触发时间后尽快补跑；
   - 设置 `WakeToRun`，允许系统唤醒；
   - 禁止并发实例。

## 调度策略

Windows Task Scheduler 负责重试，不在 Python 进程中长时间 sleep：

- 首次触发：10:00；
- 重试间隔：30 分钟；
- 最后一次：14:00；
- 同一任务已有实例运行时，不启动第二个实例；
- 每次执行是幂等的；
- 当日视频尚未发布时，记录 `no_new_video` 并正常退出；
- 下载或页面加载发生暂时性错误时，记录可重试失败并退出，等待下一次调度；
- 视频已下载或正在导入时，直接恢复/观察已有状态，不重复下载。

这种设计允许电脑重启、浏览器崩溃或网络短暂失败后在下一次调度自然恢复。

## 首次运行与跨天补跑

自动化状态首次为空时：

- 只处理播放列表中最新的一个视频；
- 不回溯下载整个历史播放列表；
- 成功后建立基线。

建立基线后：

- 每次读取播放列表最新 10 个视频；
- 找到上次已知视频之后出现的所有未处理视频；
- 按发布时间从旧到新排队；
- 单次执行最多下载 3 个，避免电脑离线很久后一次产生过大负载；
- 剩余视频由下一个 30 分钟任务继续处理。

视频 ID 是自动化层的主去重键。下载文件名包含视频 ID，因此即使标题变化也不会重复下载。

## 系统 Edge 与专用 profile 扩展加载

新增自动化浏览器配置目录：

`data/automation/edge-profile/`

主配置名为 `edge_profile_dir` / `DKOL_AUTOMATION_EDGE_PROFILE_DIR`。旧的
`chromium_profile_dir` 属性和 `DKOL_AUTOMATION_CHROMIUM_PROFILE_DIR` 环境变量保留为弃用兼容
入口，继续指向调用方显式配置的原目录，不移动、删除或复制已有 profile 数据；同时提供新
`edge_profile_dir` 属性供新代码使用。两个环境变量同时存在时以新的 Edge 名称为准。

用户必须先运行 `dkol automate setup-browser`。该命令直接启动普通 `msedge.exe`，只传
`--user-data-dir=<专用 profile>`，并同时打开 Edge Add-ons 扩展页和配置的播放列表。它不使用
remote debugging、automation、`--load-extension` 或 `--disable-extensions-except` 参数。用户在
此窗口中：

1. 从 Edge Add-ons 安装配置 ID 的 Video downloader；
2. 登录 YouTube；
3. 打开视频并确认 DOWNLOAD AS 与至少一个格式链接出现；
4. 关闭所有使用该专用 profile 的 Edge 窗口。

随后 `dkol automate setup-browser --verify` 或默认 setup 的启动前检查会短暂运行 Playwright
verification。verification 从标准 Program Files 和 Windows App Paths 定位并校验 `msedge.exe`，
调用 `playwright.chromium.launch_persistent_context()`：

- `executable_path=<system msedge.exe>`；
- `user_data_dir=data/automation/edge-profile`；
- `headless=False`；
- 通过 `ignore_default_args=["--disable-extensions"]` 移除 Playwright 默认的禁用扩展参数；
- 不传 `--load-extension` 或 `--disable-extensions-except`；
- 下载目录为当前导入中心配置的目录，默认
  `C:\Users\zhixuandu\Downloads\rhino`；
- verification 或自动化完成后关闭 Edge context。

运行时只从专用 profile 的 `Default/Extensions/<extension-id>` 动态解析版本号最高的目录，不从
用户日常 Edge Default profile 读取扩展或 Cookie，也不将扩展代码复制进项目。若扩展不存在、
被禁用或 manifest 无法读取，任务返回不可重试 `extension_not_installed` 并提示运行
setup-browser。manifest 必须是 MV3，并具有 background service worker、downloads permission 和
YouTube content script；store-installed manifest 不要求用于 side-load ID 固定的 `key`。

context 启动后、任何播放列表或视频页导航前，下载器先检查 `context.service_workers`。Edge 对
store-installed MV3 worker 可能只公开注册信息而不立即激活 worker，因此还会读取
`edge://extensions` 中该扩展的 `EXTENSION_SERVICE_WORKER_BACKGROUND` view，最后才等待
`serviceworker` event。只有任一路径返回的 URL 为
`chrome-extension://<configured-extension-id>/...` 才视为加载成功；在 selector timeout 内未出现
时，必须先关闭 context，再抛出不可重试 `extension_not_installed`。

本机真实验收已观察到 YouTube 可见 bot gate：
`Sign in to confirm you’re not a bot`。普通 Edge setup 负责人工登录；verification 发现播放列表
最新视频并打开 watch page，要求 gate 不存在且扩展出现至少一个带 `href`/`download` 的
`a[id^="ytdl_link_"]`。它不点击下载、不复制 Cookie，也不写自动化日志。登录状态仅由专用 Edge
profile 保留。若 profile 的 `lockfile`/singleton lock 正被 Edge 持有，verification 不启动
Playwright，只报告 setup 窗口仍活动并提示关闭。

## 播放列表发现

播放列表检查器等待页面主内容加载，然后提取：

- `video_id`；
- 标题；
- 视频 URL；
- 列表顺序。

实现使用稳定的 YouTube 链接结构（`a[href*="/watch?v="]`）并从 URL 参数解析 video ID，
不依赖中文按钮文字。

发现阶段最多等待 60 秒。失败时保存：

- 当前 URL；
- 页面截图；
- 页面 HTML 摘要；
- Playwright 错误；
- 专用 profile 的扩展 manifest 版本和实际 Microsoft Edge browser 版本。

## 下载流程

对每个待处理视频：

1. 打开标准 watch URL；
2. 等待 `#ytdl_btn` 最多 90 秒；
3. 点击 `#ytdl_btn` 展开格式列表；
4. 优先选择 `#ytdl_link_18`；
5. 不存在时选择 `#ytdl_link_22`；
6. 两者均不存在时先检查可见 bot gate；命中时返回不可重试
   `youtube_auth_required` 并提示运行 `dkol automate setup-browser`，否则记录
   `format_unavailable`；
7. 点击格式链接并等待下载。

扩展可能通过 `chrome.downloads` 发起下载，而不一定产生 Playwright 的 page download event。
因此完成判定采用两级策略：

1. 格式点击前记录目录快照，并从点击时建立一个覆盖事件等待、文件稳定和完成确认的 monotonic
   deadline；
2. 监听 Playwright download event，但事件刚到达时只读取非阻塞的 `suggested_filename`，不立即
   调用可能等待完成的 `failure()`、`path()` 或 `save_as()`；
3. 使用 `page.wait_for_timeout()` 驱动轮询，使同步 Playwright 在等待期间仍能派发 late download
   event，不在 live 路径使用 `time.sleep()`；
4. 同时轮询下载目录：
   - 出现本次点击后创建的新文件；
   - 不再存在对应 `.crdownload`；
   - 文件大小连续 10 秒保持不变；
   - 文件大小大于 1 MB。
5. event 存在时以其 suggested filename 缩小候选；若 Playwright 使用 GUID 临时名，只允许关联
   唯一的新建/变更文件。文件已有稳定完成证据后才调用 `failure()` 和 `path()`，并要求返回路径与
   唯一候选一致；
6. 没有 event 时优先按扩展预期文件名执行 `chrome.downloads` 文件系统回退；也可接受唯一稳定的
   bare UUID 文件，但必须是本次点击后新建/变更、直接位于下载目录、普通非 symlink 文件、超过
   最小大小、没有 `.crdownload`，且前 32 bytes 含可识别 MP4 brand 的 ISO BMFF `ftyp` box。
   多个稳定 UUID MP4 立即返回可重试 `download_ambiguous`，非 MP4 或无关 UUID 被忽略；
7. 页面导航完成后、点击扩展前及点击格式链接前，必须从 `page.url` 解析并精确匹配请求的 video
   ID；同 ID 的额外参数允许，redirect/SPA mismatch 返回可重试 `video_id_mismatch` 且不下载；
8. deadline 到期时，在 page/context dispatcher 仍活动时 best-effort 调用 `download.cancel()`，
   然后返回可重试 `download_timeout`。

单个视频下载超时 30 分钟。超时文件和 `.crdownload` 保留用于诊断，但不会传给导入中心。

## 文件命名

下载完成后重命名为：

`<video-id>_<sanitized-title>.mp4`

规则：

- video ID 位于最前，作为稳定身份；
- 下载候选名按已安装扩展 0.9.1 的两阶段规则从原始标题计算：
  - content：trim，移除结尾 ` - YouTube` 和 trailing periods，删除
    `[\\/:"*?<>|]`，Windows 下删除 `#` 并将 `&` 替换为 `_`；
  - background：将 ``[`~!@#$%^&*()_|+\-=?;:'",<>{}[]\\/]`` 替换为 `-`，再处理
    Windows 非法字符，截断到 240 字符并折叠空白；
- 只接受精确候选名或 Chrome `conflictAction: uniquify` 生成的 `name (1).mp4`、
  `name (2).mp4` 等受控变体；候选必须在点击前快照后新建或发生变化；
- 无关并发 `.mp4` 和所有非 MP4 文件均不得被认领；
- 标题移除 Windows 非法字符；
- 标题最多保留 100 个字符；
- 已存在同 video ID 的完整 MP4 时视为已下载；
- 临时文件不覆盖成功文件；
- 重命名使用同一磁盘内的原子移动。

现有导入层仍以 `manual://<kol>/<filename>` 去重；自动化状态额外以 video ID 去重，形成双层保护。

## 与导入中心集成

下载成功后调用现有：

`start_import_job("yt_blogger", [downloaded_path])`

不另写一套转写或日报流程。现有后台任务继续负责：

- Whisper 转写；
- 口播日期校正；
- 数据库存储；
- 观点蒸馏；
- 每日简报生成；
- 文件级错误隔离。

自动化状态记录关联的 import job ID。后续调度运行时：

- import job 仍在运行：显示 `import_running`，不重复启动；
- import job 完成：视频标记 `completed`；
- import job 部分失败：视频标记 `completed_with_errors`；
- import job 失败：记录错误，并允许用户在导入中心手动重试。

下载成功但导入启动失败时，下次调度直接复用已有 MP4，不重新下载。

## 状态持久化

根目录：

`data/automation/`

主要文件：

- `youtube_playlist_state.json`：播放列表和视频处理状态；
- `runs/<timestamp>.json`：每次调度运行结果；
- `logs/<timestamp>.log`：文本日志；
- `diagnostics/<timestamp>/`：失败截图和页面摘要；
- `edge-profile/`：普通 Edge setup 与 Playwright verification/下载共享的专用 persistent
  profile。

每个视频记录：

- video ID、标题、URL；
- 首次发现时间；
- 下载状态与文件路径；
- 下载尝试次数和最近错误；
- import job ID；
- 最终处理状态；
- 完成时间。

JSON 状态采用现有导入中心相同的“临时文件 + 原子替换”写法。

## CLI

新增命令：

```text
dkol automate youtube-daily
dkol automate youtube-daily --dry-run
dkol automate setup-browser
dkol automate setup-browser --verify
dkol automate recover-download --path PATH --video-id VIDEO_ID --title TITLE
dkol automate install-task
dkol automate uninstall-task
dkol automate status
```

- `youtube-daily`：执行一次幂等检查/下载/导入；
- `--dry-run`：只检查播放列表并报告将处理的视频，不点击下载；
- `setup-browser`：若 profile 已关闭则先自动验证；未 ready 时用普通 Edge 打开 Edge Add-ons 和
  播放列表，提示安装扩展、登录、确认 DOWNLOAD AS 后关闭；
- `setup-browser --verify`：仅短暂运行 Playwright Edge verification，不打开交互 setup 窗口；
- `recover-download`：只接收明确给定的 bare UUID path、video ID 和 state 中核对过的 title；复用
  下载目录、大小、symlink、`.crdownload` 和 MP4 `ftyp` 校验后原子重命名，不扫描或猜测文件；
- `install-task`：创建或更新 10:00–14:00 的 Windows 定时任务；
- `uninstall-task`：删除定时任务，不删除下载或处理状态；
- `status`：显示最近运行、视频状态和关联导入任务。

定时任务直接调用当前 Python 环境的绝对解释器路径和项目绝对路径，不依赖用户的 PATH 或当前
工作目录。

## Dashboard

在现有「📥 导入中心」增加“每日自动抓取”区域，显示：

- 调度是否已安装；
- 下次运行时间；
- 最近一次检查时间和结果；
- 播放列表最新视频；
- 下载/导入/日报状态；
- 最近错误；
- “立即检查”按钮；
- “安装/更新定时任务”和“停用定时任务”按钮。

“立即检查”启动独立后台进程，不阻塞 Streamlit。dashboard 不直接运行 Playwright。

## 错误分类

### 可重试

- 网络超时；
- YouTube 页面暂时加载失败；
- 当天无新视频；
- 插件按钮在超时内未注入；
- 下载中断；
- 导入中心暂时已有活动任务；
- LLM 或 Whisper 上游暂时失败。

### 需要用户处理

- 系统 Microsoft Edge 未安装或 `msedge.exe` 无法从 Program Files/App Paths 定位；
- Video downloader 扩展不存在；
- 专用 Edge profile 未在 selector timeout 内加载配置 ID 的 MV3 service worker；
- YouTube 独立 profile 尚未完成一次性登录（`youtube_auth_required`）；
- 扩展选择器/格式 ID 已变化；
- 下载目录无权限；
- Task Scheduler 注册失败；
- Playwright 驱动系统 Edge 的 persistent-context 参数不再兼容。

配置错误不会无限重试下载；状态页必须展示明确修复建议。

## 安全与隐私

- 不读取或复制用户 Default Edge 配置中的 Cookies、密码和浏览历史；
- YouTube 登录状态只保存在专用 Edge profile，不复制、导出或记录 Cookie/凭据；
- 不把本地视频、转写或日志发送给新的第三方系统；
- 继续使用现有 Maestro、Azure Whisper 和本地数据库；
- 日志不记录 API key、Cookies 或下载签名 URL；
- 扩展只通过专用 Edge profile 的正常 Add-ons 安装维护，自动化不修改扩展文件；
- setup 与自动化均拒绝使用位于用户 Edge User Data/Default 树中的 profile 路径。

## 依赖

新增可选依赖组：

```toml
automation = [
    "playwright>=1.50",
]
```

- Python Playwright 可导入；
- 系统 `msedge.exe` 存在并可从标准 Program Files 或 App Paths 定位；
- 专用 profile 扩展目录存在；
- Playwright 启动系统 Edge 后能观察到配置 ID 的 service worker；
- 播放列表可打开；
- `--dry-run` 可提取最新视频。

Playwright bundled Chromium 不再是运行依赖；若此前已经安装则保留，不自动卸载。

## 测试

### 单元测试

- 播放列表 URL 提取和 video ID 去重；
- 首次运行只选最新一个；
- 跨天补跑按旧到新、单次最多 3 个；
- 文件名清理；
- 扩展版本目录解析；
- 系统 Edge executable/profile persistent-context 参数、无 side-load flags 和 service-worker
  身份验证；
- bot gate 优先于 `format_unavailable`，以及 setup-browser 普通 Edge argv、verify ready、
  auth gate 和 profile lock；
- 0.9.1 精确文件名转换和 Chrome uniquify 变体；
- 仅在 `page.wait_for_timeout()` 期间派发的 late download event；
- incomplete/hanging event 到达统一 deadline 后 cancel；
- 无关并发 MP4 和非 MP4 拒绝；
- bare UUID MP4 signature/size/incomplete/symlink/多候选，以及 navigation/late video ID mismatch；
- 下载完成判定；
- 状态原子写入和恢复；
- import job 关联与状态转换；
- Task Scheduler XML/配置生成。

### 集成测试

- 使用本地 HTML fixture 模拟 playlist 和 watch 页面；
- 使用本地测试扩展 fixture 验证 Edge MV3 service worker 加载，并注入 `#ytdl_btn` 和格式
  链接；
- 下载小型测试文件后启动 mock import job；
- dashboard AppTest 验证自动化状态区域渲染；
- 所有网络、扩展、下载和导入失败均不会导致未捕获异常。

### 本机验收

1. 运行 `dkol automate setup-browser`，在普通 Edge 专用 profile 安装扩展并登录；
2. 关闭 Edge 后运行 `dkol automate setup-browser --verify`；
3. 运行 `dkol automate youtube-daily --dry-run`，确认识别播放列表最新视频；
4. 在单独授权后运行一次真实下载；
5. 验证 MP4、导入任务、观点和日报；
6. 安装 Windows 定时任务并检查任务历史/dashboard；
7. 手工触发任务，验证幂等且不重复下载。

## 验收标准

- 每天 10:00–14:00 自动发现当天新视频；
- 用户不需要打开 dashboard、终端或手动点击插件；
- 没有新视频时不产生错误或重复任务；
- 下载成功后自动完成转写、蒸馏和日报；
- 同一 video ID 永不重复下载；
- 电脑重启、网络中断或页面失败后可从持久化状态恢复；
- dashboard 能看到最新运行状态和明确错误；
- 手工导入中心继续可用，不受自动化影响。

## 非目标

第一版不包含：

- 自动登录 YouTube；
- 绕过 YouTube 付费、会员或访问控制；
- 无界面 headless 扩展运行；
- 同时自动化多个播放列表；
- 自动升级或修改 Video downloader 扩展；
- 邮件、短信或移动端推送；
- 下载历史播放列表全部视频。
