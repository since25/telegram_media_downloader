# Web Control Console

The Web console shows downloader tasks from the same in-process task store used by bot and downloader workflows.

## Task Submission

After logging in, the Tasks tab can submit Telegram links directly:

- ordinary private message/package links, for example `https://t.me/c/1298283297/126711`
- comment links, for example `https://t.me/channel/422?comment=4978`
- prescan mode for selecting multiple packages after a bounded scan

Submitted links are scheduled on the running downloader event loop. The Web process must be started by `media_downloader.py` so the Web layer has access to the active Pyrogram client; calling the Flask app without the downloader client returns `503`.

Web-submitted package/comment tasks first scan into a preview state. The task row shows the detected type, title, media count, scan count, and preview file rows where available. The downloader does not enqueue media until the user clicks `Start`; clicking `Cancel` marks the waiting task cancelled.

Confirmed tasks use the existing scan and download pipeline and the recommended naming strategy. Task rows move through scan, confirmation, queue, download, upload, and completion states on `/api/task-dashboard`.

Task/file lifecycle changes that describe one queue, download, upload, or terminal event
are committed to `web_tasks.sqlite3` in one transaction. High-frequency download
callbacks are sampled before persistence: the first sample, at least one second of
elapsed time, at least 1 MiB of byte movement, or the final sample is retained. SQLite
progress work runs outside the downloader event-loop thread, and each task/file pair has
at most one progress write in flight. The stall watchdog and Pyrogram callback share one
process-local tracker keyed by task, chat, and message; only increasing byte counts
refresh the stall heartbeat. The live transfer cache uses the same three-part identity
and exposes only synchronized snapshots, so concurrent tasks for the same Telegram
message cannot overwrite or clear each other's display state.

The Tasks tab uses a compact five-column task table. Each row groups the task title,
source, type, and short task ID so status, progress, results, and available actions remain
easy to scan. Selecting a row opens the detail panel below it; ordinary file tasks and
prescan tasks share the same task identity, status, current-file, and action header while
retaining their existing file/package APIs and controls. The selected row is keyboard
focusable and can be opened with Enter or Space.

任务页布局（2026-12-14）：

- 点任务行后，详情固定在屏幕右侧打开，不用滚到页面底部；关闭按钮或 Esc 收起，面板开着时可以直接点下一行。
- 列表每次显示 20 条，进行中的排在最前；“加载更多”再加 20 条，标题旁的数字是真实总数。
  历史最多保留最近 200 个已结束的任务，与重启无关。
  `GET /api/task-dashboard` 新增可选参数 `limit`（默认 100，最多 500）。
- “下载概况”来自 `GET /api/download-overview`，一次返回 `24h` 和 `7d` 两组：下完的资源包、失败的资源包、
  下载量和各频道的包数，每 30 秒刷新。同一个包多次下载按最后一次算，取消的不计；下载量只算
  真正下到的文件，没有逐文件结果的旧记录按整包算。直接贴链接下载的任务不在频道库里，不计入这里。
- 下载速度超过 10 秒没有新数据就显示 0（以前会一直停在最后一次的数值）。
- “文件”页已去掉：文件一结束记录就会清除，它的“已完成”一直是空的；正在传的文件在任务详情里看。
  `/get_download_list`、`/get_upload_list`、`/clear_download_list` 接口保留。

Single-package channel-library tasks use the resource-package title instead of the
generic `1 packages` label. Their detail panel shows the persisted package title,
package status, processed/media progress, result counts, and known size. Ordinary task
details load the first 50 file rows from the paginated file endpoint; channel-library
details load the first 50 package rows from the package-progress endpoint. Background
polling keeps the last successful detail render visible, prevents overlapping task/detail
requests, and no longer replaces the panel with a loading state every second.

任务终态：只要有文件是 `upload_failed`，任务就记为 `completed_with_errors`，不会记成
`completed`（状态取值没有新增）。更早记成 `completed` 的任务不迁移，但仍可调用
`POST /api/tasks/<task_id>/retry` 重传本地保留的文件；状态不允许重试时返回 `409` 和原因。

页面刷新规则（2026-12-13）：

- 定时刷新的内容没有变化时不重写页面，不打断焦点、横向滚动和已展开的内容。
- 任务详情超过 50 行时用“加载更多”翻页；进行中的任务每次只重取已展开页中的一页，
  已结束且没有变化的任务不再重复取明细。
- 资源包页和关键词监控历史记住已翻开的页，定时刷新每次只重取其中一页；资源包页的
  顶部计数与已选汇总隔次交替刷新，单次请求数与之前相同。
- 资源包页只有点“筛选”“清除”、计数标签或跨页跳转时才改变生效的筛选条件，
  输入中的内容不会被定时刷新提交。
- 取消进行中的任务、取消发布排队前需要确认（尚未开始的单链接预览除外）。
- 未配置资源 Bot 时不显示“发布”页签。

`web_tasks.sqlite3` uses additive schema version 1. Existing version-0 databases gain
persisted upload byte/speed fields on startup without rebuilding either table; a database
created by newer code is rejected instead of silently downgrading its schema marker.
Terminal task history and its file rows are pruned together to the configured recent-task
limit, so restart no longer reloads an unbounded completed history. Importing task, Web,
or diagnostic modules does not open, recover, or prune this database; the application
lifecycle initializes it explicitly after configuration is loaded.

Task statuses follow an explicit transition contract. Ordinary updates cannot revive a
terminal task; retained upload failures use the dedicated retry transition, while
startup/final-state repair uses the dedicated reconciliation transition backed by the
durable channel batch. Every public task-store read or write result is an independent
snapshot, so caller mutation cannot change the store or its SQLite state.
Queued, downloading, and uploading are active operational phases rather than monotonic
milestones: concurrent files and serial packages may legitimately move a live task among
those phases, while terminal states remain immutable without an explicit retry or
reconciliation operation.

On restart, non-channel tasks that have no durable command to resume are closed as failed
with `restart_interrupted`; queued/downloading/uploading file rows are closed at the same
time, and the detail panel explains that the service restarted. Channel-library tasks are
preserved until the channel service compares them with their durable batch: resumable
batches return to queued state, cancelled batches remain cancelled, completed batches
close normally, and interrupted upload retries with retained `upload_failed` files return
to `completed_with_errors` so the upload-only retry remains available.

Prescan mode scans a bounded message window, writes package summaries to the Web state, and waits for the user to include packages before `Start`. Selected packages are downloaded serially through the existing prescan download path. The scan window is configurable per submission via `max_messages` (default 2000, capped at 10000).

While a prescan is waiting for confirmation, the candidate package panel can remove the currently selected candidates with `POST /api/prescans/<task_id>/packages/delete-selected`. The operation updates the package and media counts and is rejected after confirmation, when the download snapshot is immutable.

Confirming a prescan keeps its package list in Web state instead of discarding it, so `GET /api/prescans/<task_id>/packages` keeps returning `200` (with each package's `selected` flag as of confirmation time) while the download is in progress, which is what backs the prescan download detail view. Cancelling a prescan, or clearing/clear-completing its task once it reaches a terminal state, drops the retained package list so it does not linger in memory.

Confirmation submits an immutable snapshot of the selected package IDs and package list
to the downloader loop, so later Web selection changes cannot alter already accepted
work. Flask-to-async commands use the application owner loop; a bounded HTTP wait may
return `503`, but it does not cancel work that the owner loop already accepted. A waiting
confirmation reloaded without its process-only Telegram preview is closed with the stable
`restart_interrupted` reason instead of being presented as usable. Cancelling a live Web
task also stops its `TaskNode` on the owner loop; an unavailable or stopped loop returns
`503` instead of reporting a cancellation that cannot execute. If a persisted active
task has lost its process-only runtime handle, cancellation returns
`409 runtime_handle_missing` and leaves the durable status unchanged rather than
claiming that still-unowned work was cancelled. Global download pause/resume mutations
are also applied on the application owner loop.

## Settings Activation

Web settings distinguish the persisted value from the value active in the current
process. Media filters, naming, display flags, per-chat fields, and compatible
upload options apply on the owner loop and affect subsequent work immediately.
`save_path`, download worker count, Telegram transmission concurrency, startup timeout,
Web enablement/bind address/port, and upload-adapter replacement are restart-required.
Saving one of these fields updates `config.yaml` but does not mutate the live dependency;
the response and UI show both `configured_settings` and `active_settings` plus the exact
`restart_fields`. A stopped owner loop returns `503` instead of partially applying the
request.

The complete settings payload is validated before any active object, configured value, or
file is changed. Unsupported date directives, trailing `%`, boolean values supplied for
integer fields, out-of-range integers, unknown list values, and malformed nested
`upload_drive`, `web`, or `chats` objects return `400 invalid_settings` with the rejected
field. A rejected request does not call persistence and leaves both memory and disk
unchanged.

路径类设置的网页限制：`upload_drive.rclone_path`（上传程序路径）在网页上只读，
`GET /api/settings` 仍返回当前生效值；提交的值与当前生效值相同时接受（整表保存不受影响），
不同时返回 `400 invalid_settings`，`field` 为 `upload_drive.rclone_path`，网页也不会写入该值，
需在服务器的 `config.yaml` 中修改并重启。`save_path` 提交值与当前已配置值相同时原样接受；
修改时必须是绝对路径、不含 `..` 路径段且不是文件系统根目录，否则返回 `400 invalid_settings`
（`field` 为 `save_path`）。

`config.yaml` and `data.yaml` are committed as one recoverable generation. Both staged
files and a mode-`0600` journal are made durable before either target is replaced. If the
process stops between replacements, the next configuration load verifies the recorded
SHA-256 values and deterministically completes the remaining replacement before parsing
either YAML file. A missing or mismatched staged/target file fails startup instead of
guessing which generation is authoritative.

## Authentication And Process Lifecycle

`.web_auth.json` stores a Werkzeug password verifier and the session secret. Existing
plaintext auth files migrate on startup without changing the accepted password. A
generated bootstrap password remains readable in that file only until the first
successful login, when it is removed atomically; configured passwords are never written
there in plaintext. The file is maintained with mode `0600`.

Five failed logins within five minutes trigger a 60-second retry delay with a generic
response. Successful login clears the client failure history. Sessions expire after
twelve hours without sliding refresh, request bodies are capped at 1 MiB, cookies are
HTTP-only and SameSite Lax, and `web_secure_cookie` must be enabled for production HTTPS
deployment. Changing that setting requires a restart.

未登录或会话过期时，`/api/*` 与 `/get_*` 返回 `401` 和
`{"error_code": "unauthorized", "message": "登录已过期"}`，页面请求仍跳转登录页；
网页收到后回到登录页。`/api/mcp/*`（Bearer 认证）和 `/healthz` 不受影响。

登录失败限流默认按直连地址（`request.remote_addr`）计数，任何 `X-Forwarded-For` 头都被忽略。
部署在反向代理（如 Cloudflare）之后时，可在 `config.yaml` 设置 `web_trusted_proxy_count: N`
（N 为可信代理层数，默认 `0`），限流键改为 `X-Forwarded-For` 从右数第 N 个地址；头不存在或地址
个数不足 N 时退回直连地址。该配置只影响登录与 MCP 的限流键，不改写请求的其他属性，修改后需重启。
风险：只有在源站只能经由代理访问时才可以打开；否则攻击者可以直连源站并伪造转发头，每次换一个
地址来绕过限流。当前源站 80 端口仍可绕过 Cloudflare 直连（见 `docs/mcp-control.md`），处理之前应保持 `0`。

Credential recovery is a stopped-service operation: set a new `web_login_secret` in
`config.yaml` and restart. Back up the auth file with the databases and configuration.
For rollback to code that predates password verifiers, keep the new auth file as evidence
and configure `web_login_secret`; do not recreate or persist the old plaintext field.

The Web listener is owned by a non-daemon `WebServer` using Werkzeug's server API.
Binding happens synchronously, so a port conflict fails startup visibly. Shutdown stops
the listener and joins its thread before channel/Bot services and owner-loop resources
are released. SIGINT and SIGTERM request the same idempotent shutdown path: reject new
work, stop services, cancel and await worker finalizers, flush configuration, shut down
the executor, and close the event loop exactly once.

## Resources And Channel Indexes

The Resources tab is the primary package interface. It searches, filters, selects, and
downloads packages across all indexed channels. Each package retains its `library_id`,
channel title, and Telegram `chat_id`; channels are optional multi-select filters rather
than the parent navigation required to reach a package.

The Resources toolbar also provides `POST /api/packages/cleanup-invalid`. It removes
packages from the resource list when their own source is marked `channel_unavailable`
(the channel for channel posts, the discussion group for comment packages) or
their latest download attempt is `not_found`; queued or downloading packages are kept.
Packages referenced by download history are retired as `superseded` so historical batch
records remain readable, while unreferenced packages are deleted with their dependent
selection and media-item rows.

### 讨论组能不能访问

频道会换讨论组，旧组之后可能变私有，里面的评论区包就下不了了。定时增量扫描之后（一天扫多次时
只跟一次，距上次检查满 20 小时才查）以及每次手动触发的扫描之后，服务对每个还有包的讨论组各取一条
已知消息，每个之间隔 4-6 秒，Telegram 明确回答进不去的，记到
`channel_source_errors`；能取到的清除记录；超时、断线、限流不改变原来的结论。下载时遇到同样的回答
也会记。资源包列表的 `channel_last_error` 给的是这个包自己来源的状态，所以旧讨论组失效不影响
同一频道里的其他包。

### 资源包的下载结果与去向（2026-11-30）

资源包页以「下载结果」代替笼统的下载状态。`current_download_status` 保持原有 7 个取值不变
（外部集成与 MCP 继续使用）；页面与新筛选使用派生字段 `download_result`：

| `download_result` | 页面标签 | 来源 | 行内动作 |
|---|---|---|---|
| `never` `queued` `downloading` `completed` `outdated` `cancelled` | 同原状态 | `current_download_status` | 未下载 / 已取消：下载；内容已更新：补下新增 |
| `partial` | 缺文件（有记录时显示「缺 N 个」） | 最近一次尝试为 `completed_with_errors` | 重新下载 |
| `download_failed` | 下载失败 | 最近一次尝试为 `failed` | 重试 |
| `disk_full` | 磁盘放不下 | 尝试错误码 `package_exceeds_disk_capacity` | 重试 |
| `upload_failed` | 上传失败 | 最近一次尝试为 `upload_failed` | 重新上传（仅当任务记录还在） |
| `not_found` | 源已删除 | 最近一次尝试为 `not_found` | 无 |

细分结果取自持久的批次记录（`channel_download_batch_packages`），不依赖任务历史，任务被清理后
仍然准确。「需要处理」（`needs_action`）等于 `partial`、`download_failed`、`disk_full`、
`upload_failed` 四类之和，不含 `not_found`。

行内的下载、重试、重新下载都是为这一个包新建一次单包下载（`POST /api/packages/<id>/download-batch`），
不依赖原任务；包以前成功下载过时接口返回 `409 redownload_required`，页面确认后带
`{"redownload": true}` 重发。「重新上传」沿用任务级的 `POST /api/tasks/<task_id>/retry`，
会重传该任务里所有保留在本地的上传失败文件，所以只在任务记录还在时出现。开着云盘上传时，本地已有的
完整文件只有在最近一次记录是「已上传」时才跳过；上次上传失败、被打断或查不到记录的都会交给上传
（云盘上已有同名同大小的文件时只核对、不重传），传不上去就记「上传失败」，不记已完成。开了
「上传后删本地」时，本地还留着的一律直接上传。整包重下、单包重下、重启后继续下载、机器人发起的
下载都一样；没启用云盘上传时照旧跳过。

rclone 上传先用临时名 `.tgmd-<16 位>.part` 传到目标文件夹，传完再改成正式名并核对大小。
上传失败或取消时只删这个临时文件；程序被强行结束时会留下它，下次重传同一文件时覆盖。
云盘上已有同名且大小一致的文件时不重传，大小不一致时不覆盖，算上传失败。
`upload_drive.upload_timeout_sec` 是连续多少秒没有新进度就算卡住，默认 600，不限制总时长。

每次下载结束时，服务把这次尝试的去向写到批次包记录上：`saved_dir`（保存根目录下的相对目录，
网盘上是同一相对路径）、`success_file_count`、`uploaded_file_count`、`failed_file_count`。
这 4 个字段是 `channel_download_batch_packages` 上新增的可空列，启动时幂等补列，不提升
`SCHEMA_VERSION`，旧版本代码可直接读取同一数据库。启动时会为「任务记录还在但尚未记录」的
历史尝试补记一次；任务已被清理的历史尝试保持为空，页面不显示去向。记录失败只写日志，不影响下载。
`saved_dir` 只记录保存根目录之内的相对路径，不包含 `remote_dir`。

资源包页展开一行可看到目录、文件结果和发布次数（`resource_delivery_jobs` 中已完成的交付数；
清空发布历史后归零）。资源包、任务、频道三页互相可点：资源包行的来源频道和任务号、任务详情和
关键词命中记录里的资源包名、频道页的「可用资源包」「需要处理」。任务页只列最近更新的 100 个任务，
点到更早但仍保留的任务时，页面用 `GET /api/task-dashboard?include=<task_id>` 把它带进列表。

Open the Channels tab to submit any accessible message link from a channel or supergroup.
The link identifies the conversation; the initial scan snapshots the latest visible
message ID and indexes the complete visible ID range. Each library has a scan mode:
`messages`, `comments`, or `both`. Existing rows migrate to `messages`. Submitting another
link for the same Telegram `chat_id` and mode opens the existing library; changing the
mode queues a full revisit from message ID 1. Package search, selection, and download
controls live only in Resources. The selected channel workspace shows stable/available,
downloaded, pending, media, known-size, and failure counts; stable-package source and
media-type distributions; the indexed publication range; and enabled monitor keyword
distribution. It also loads a read-only preview of the 20 most recently indexed stable
packages. Expanding a preview row fetches at most the first 10 media items. Opening a
package or choosing View All switches to Resources with the current channel filter
applied; package titles, filters, selections, and downloads continue to use the aggregate
Resources implementation. Resource distributions are cached by channel index revision,
and the preview is refetched only when the selected channel or its revision changes, not
on every three-second scan-progress poll.

The initial full scan requests 50 consecutive message IDs per batch and waits a randomized 4-6 seconds between successful batches. Work is charged by the snapshotted ID range, not by visible-message count; deleted or unavailable gaps do not reduce the number of batches. A 15,000-ID range is exactly 300 batches and 299 inter-batch delays, so delay alone is theoretically 19 minutes 56 seconds to 29 minutes 54 seconds (about 20-30 minutes). This is not a completion promise: Telegram API latency, FloodWait, transient retries, automatic download priority, and user pause all extend elapsed time. Incremental and repair scans also use 50-ID batches with 1-2 second delays. Batch sizes, delays, and retry timing are validated server settings loaded from `config.yaml`; changing them requires a restart.

The scheduler runs one channel scan at a time. A queued or active Telegram media download takes priority: the current scan finishes its API call, moves to `auto_paused_download` at the batch boundary, and returns to the queue when Telegram download activity is idle. Upload-only work does not hold the Telegram activity gate. User pause and stop also take effect at a committed batch boundary, preserving metadata and the next-message checkpoint.

For comment-enabled libraries, every visible source post is retained with its observed
and successfully scanned comment counts. One source post's supported media comments form
one stable package titled from the source post. Incremental scans first batch-refetch
source posts and only rescan reply content when the visible count differs from
the successfully fetched count. If Telegram reports a new count before all replies are
available, the lower fetched count remains the checkpoint so a later incremental retries.
Comment package items retain the discussion-group chat ID and real comment message ID.

重查主帖评论数的范围（2026-12-13 起不再每次查全部主帖）：

- 发布 7 天内的主帖：每次扫描都查。
- 更早的主帖：距上次检查满 7 天才到期，每个频道每次扫描最多查 50 条，先查最久没查的。
  老帖上晚来的评论因此可能晚一周左右才进索引；每天只扫一次时，主帖多的频道一轮会更久。
- 评论数一直对不上的主帖（数到了取不到）按同样的规则重试：7 天内每次扫描一次，之后大约每周一次。
- 扫描被下载打断后接着扫，本次任务已经查过的主帖不再查。
- 每批之后等 4-6 秒（用全量扫描的间隔），不用增量扫描的 1-2 秒。

Pyrogram 遇到限流时会在请求内部自己等，不抛错，日志也被过滤掉。扫描取一批消息超过 10 秒时，日志会写
`Scan request for library N took X s, probably waiting out a Telegram rate limit`，看限流就搜这一句。

The Channels tab manages one optional global five-field cron expression and IANA
timezone for all libraries. The singleton setting is stored in
`channel_library.sqlite3`, is disabled after schema-v8 migration, and is never read from
or written to `config.yaml`. Saving through the Web console wakes the owner-loop watcher
and applies the new schedule without restarting or cancelling an active Telegram
request. The disabled state retains its saved expression.

At each tick the watcher checks libraries in ID order. A library with any recoverable scan
(including an unfinished full rescan) is skipped individually; other channels are still
checked. A latest-message
check that finds no new ID creates no job for `messages` mode; `comments` and `both` still
create a refresh job so old posts can receive late comments. Missed or skipped ticks are not accumulated.

定时时间要避开频道集中发帖和补评论的时段，否则评论要等下一轮才补齐。现有频道多在北京时间
20:00 到次日 5:00 更新，建议 `0 1,7,19 * * *`（Asia/Shanghai）。增量扫描看不到已入库频道消息的编辑、
补媒体和删除，也看不到评论总数没变的替换；没有定期全量扫描。

New tails are persisted into the same single scan scheduler as manual work, so the cron
watcher never starts a parallel Telegram scanner. Incremental and repair jobs run before
full scans, and a running full scan steps aside at the next batch boundary when one is
queued.

### 下载进行中的扫描

下载一直不断时，扫描不停摆，而是定期插进去一小段（`module/channel_library_service.py`
里的 `DOWNLOAD_SCAN_INTERVAL_SEC`、`DOWNLOAD_SCAN_REQUESTS`）：

- 每 5 分钟放行最多 10 个扫描请求，请求之间仍按原有扫描间隔；用完就让回给下载，
  任务显示“因下载暂停”，下一段从断点接着扫。
- 插进去的请求不挡新下载开始，也不取消正在下的文件。没有下载时行为和以前一样
  （扫描请求进行中，新下载等这个请求返回）。
- 遇到 `FLOOD_WAIT`，或单个请求超过 10 秒（Pyrogram 在内部等限流），剩下的额度作废；
  限流期间和之后 5 分钟内不再插队。
- 全量重扫的优先级最低：有增量/补扫排队、或全频道清扫正在检查频道时，它不占额度。
- 评论区发布撞上正在下载的同一个资源包时，该扫描任务先放到一边，做别的频道，5 分钟后再试。
- 来源访问检查和定时取封面在下载进行中不做，留到之后的定时轮次。

The same tab also exposes a manual "scan every channel now" command that runs one sweep
immediately with identical eligibility rules; unfinished full rescans no longer block it.
While downloads are running it shares the inserted-scan quota above, so it can outlive the
HTTP wait. It stays available while the schedule is
disabled, does not update `last_triggered_at`, and does not move the next scheduled tick.
Because the sweep performs one latest-message check per library, the HTTP request waits
at most 30 seconds and then returns `202` with `pending` while the accepted sweep keeps
running on the owner loop.

Scan states shown by the page are:

- `queued`, `running`, and `waiting_rate_limit`: waiting, scanning, or honoring a persisted Telegram deadline
- `auto_paused_download` and `paused_user`: download-priority pause or explicit user pause
- `stopped`: checkpoint retained until the same job is resumed
- `completed` / library `ready`: the snapshot and package index are complete
- `partial`: the snapshot endpoint was reached with one or more recorded failure ranges
- `failed`: the scan stopped on a permission, database, or indexing failure and can be retried after the cause is fixed

Stable packages are selectable. `provisional` is the current unproven tail, `uncertain` intersects a failed boundary closure, and `superseded` is retained history after a split or merge; these are not selectable. Package download summaries use `never`, `queued`, `downloading`, `completed`, `outdated`, `failed`, and `cancelled`.

Aggregate filters cover source channels, normalized title substring, UTC publication
range, inclusive media-count and known-size bounds, unknown-size inclusion, and download
status. Package and item lists use keyset cursors. “Select all filtered” is evaluated by
the server across every matching page and channel. One aggregate download submission is
split by indexed channel and actual Telegram source chat. Channel-message packages refetch
from the channel; comment packages refetch from the discussion group and use the existing
recommended comment-link naming context. This prevents equal message IDs in different
Telegram chats from sharing one task-file identity.

A `partial` library remains browseable. Stable packages outside uncertain closures can be selected and downloaded; use Repair for all open failure ranges or selected failure IDs. A successful repair rebuilds the complete affected closure before publishing stable packages. After the first full scan finishes, Incremental snapshots and scans only the new ID tail.

Duplicate protection applies at three levels: channel links deduplicate by Telegram `chat_id`, selections bind to a package revision, and every download submission requires an `Idempotency-Key`. A package with any successful attempt, or a changed package marked `outdated`, requires explicit `redownload=true`. A later failed redownload does not erase the successful-download history.

## Resource Bot Publishing

The optional resource Bot reads the same cross-channel package index but does not modify
Web selections or download batches. Its search calls the aggregate package query with a
title keyword, removes every non-stable package, and shows five results per private,
user-scoped session. Search sessions expire after 30 minutes. Callback ownership is
checked before pagination or publishing.

The management Bot owns `/create_resource_key` and
`/revoke_resource_user <telegram_user_id>`. The resource Bot owns `/activate`, `/status`,
`/bind`, `/channel`, `/unbind`, and `/search`. Activation keys are one-time values; only a
SHA-256 digest and short prefix are stored. A user can bind one channel, and a channel can
belong to one active resource user. Binding requires a pending private `/bind` request,
the acting user to be the channel owner/administrator, and the resource Bot to be an
administrator with `can_post_messages`.

Publishing does not use Telegram native forward/copy. The main account refetches source
messages under its source permissions, then the resource Bot stages temporary files in a
private staging channel. Delivery processes one compatible media group or single item
at a time: download the group, stage it, delete its local files, then continue. After the
whole package is staged, the Bot copies each group to the bound destination. This
keeps private source access separate from destination-channel access, works when native
forwarding is restricted but downloading remains permitted, and bounds temporary disk
usage to the active group instead of the entire package and prevents download/staging
failures from publishing a partial destination package. Compatible photo/video, audio,
and document albums are preserved in groups of at most 10; unsupported album
combinations are sent sequentially as single items.

`resource_bot.sqlite3` is independent from `channel_library.sqlite3` and
`web_tasks.sqlite3`. It stores hashed activation keys, activated users, one-channel
bindings, and persistent FIFO delivery jobs. Only one delivery job runs at a time.
Queued jobs survive restart. A job interrupted before publishing anything is closed as
`restart_interrupted`; staging message IDs are persisted and cleaned after interruption.
Once any group has been copied to the destination, a later copy or restart interruption
is closed as `partial_upload`. Partial uploads retain their
published count and are not retried automatically, preventing duplicate posts. Each
successfully staged group's local files are removed before the next group starts, and
the job directory is removed again after every terminal outcome as a safety cleanup.

The Web console exposes these jobs on an independent **发布** tab rather than mixing
them into the download Tasks page. It polls once per second and shows package-level
download/upload file counts (`下载中 n/x`, `上传中 y/x`), current transfer speed,
queue position, user, destination channel, timestamps, and safe error summaries. It
does not show per-file percentages or ETA. Only queued jobs can be cancelled. Completed,
failed, and cancelled rows can be cleared individually or as terminal history; active
downloads/uploads cannot be cancelled from this page, and partial uploads are never
retried automatically.

`resource_bot.sqlite3` schema version 3 retains schema-2 speed fields and adds a persisted
staging manifest for restart cleanup. Older databases migrate additively on startup.
Speed persistence is throttled to approximately one update per second. Single uploads
use Pyrogram progress callbacks; compatible albums remain media groups and measure
upload reads without splitting the album. Album tracking exposes a normal string file
name to Pyrogram so its MTProto upload serializer remains compatible with local `Path`
objects.

The resource Bot and its delivery worker share the existing `start_download_bot` and
`stop_download_bot` application entry. Leaving `resource_bot_token` empty preserves the
management-only behavior. Production configuration and acceptance are documented in
[`resource-bot-server-handoff.md`](resource-bot-server-handoff.md).

Resource delivery Web routes use the existing authenticated Web session. Mutating routes
also require the session CSRF token:

- `GET /api/resource-deliveries?page=1&page_size=100`: newest-first jobs and summary.
- `POST /api/resource-deliveries/<public_id>/cancel`: cancel a queued job only.
- `POST /api/resource-deliveries/<public_id>/clear`: clear one terminal job.
- `POST /api/resource-deliveries/clear-terminal`: clear all terminal history.

## Keyword Monitor Groups

Keyword rules are stored in the channel-library database and managed only from the
Keyword Monitor tab. They are not loaded from `config.yaml`. A group contains a name,
enabled state, required keywords, match keywords, and blacklist keywords:

- every required keyword must occur in the normalized package title;
- at least one match keyword must occur;
- any blacklist keyword excludes the package.

Saving an enabled group immediately evaluates the current aggregate index. Full,
incremental, and repair scan completion evaluates all enabled groups again. Matching uses
Unicode NFKC plus case folding. Only stable `never` packages without historical success
are automatic candidates; successful, active, and `outdated` packages are not repeated.

Candidates are merged by package and revision before batch creation. One package matching
multiple groups creates one exact-package batch in chronological FIFO order, while each
group receives a separate history row containing its actual matched keyword subset,
channel, package revision, batch, task, and live download status.

## Channel Library API

The whole Web console uses the existing login session. Call `GET /api/csrf-token` after
login and send its `csrf_token` value in `X-CSRF-Token` on every authenticated `POST`,
`PUT`, `PATCH`, or `DELETE` request, including logout, settings, download-state, task,
prescan, resource-delivery, and channel-library mutations. The token is bound to that
browser session. Only this authenticated GET mints a token; missing, wrong, and
cross-session mutation attempts return `403` without creating or rotating session state.
The bundled frontend obtains the token through one shared mutation helper. Read and write
channel routes return `503 service_unavailable` until Telegram has started and the single
channel-library service is running.

Errors use one JSON envelope: `{"error_code": "<stable_code>", "message": "<safe summary>"}`. Supported status classes are `400 invalid_request` or `invalid_link`, `403 csrf_failed`, `404 not_found`, `409 state_conflict` or `redownload_required`, and `503 service_unavailable` or `service_timeout`. Raw exceptions, Telegram session details, tokens, and configuration secrets are not returned.

Channel and scan routes:

- `GET /api/channel-libraries?cursor=&page_size=50`: keyset page with latest scan/count summary.
- `POST /api/channel-libraries`: `{"link": "https://t.me/..."}`; returns `202` when created and `200` for the existing library.
- `GET /api/channel-libraries/<library_id>`: library, opaque `library_version`, latest scan, package/download/size counts, stable package-source/media-type/publication-range distribution, enabled monitor keyword distribution, and safe failure summaries.
- `DELETE /api/channel-libraries/<library_id>`: `{"confirm_library_id": <id>, "library_version": "<version>"}`; atomically rejects version changes, active scans, and queued/downloading child attempts even if a parent batch summary is terminal.
- `POST /api/channel-libraries/<library_id>/scans`: `{"mode": "incremental"}`, `{"mode": "repair", "failure_ids": [<id>]}`, or `{"mode": "retry", "failed_job_id": <id>}`; returns `202`.
- `POST /api/channel-scans/<job_id>/pause`, `/resume`, or `/stop`: persists control at the next safe scan boundary.
- `GET`/`PUT /api/channel-library-settings/incremental-scan`: read or replace the singleton `{"enabled", "cron", "timezone"}` schedule; the response adds `last_triggered_at` and the computed `next_run_at`.
- `POST /api/channel-library-settings/incremental-scan/run`: run one manual sweep across every eligible library; accepts no fields and returns `{"queued": <count>, "blocked": <bool>, "pending": false}`, or `202 {"queued": null, "blocked": false, "pending": true}` when the sweep outlives the 30-second HTTP wait. `blocked` is kept for compatibility and is always `false`.

Aggregate package, selection, and download routes:

- `GET /api/packages`: cross-channel package search; accepts repeated or comma-separated
  `library_ids` plus package filters, `cursor`, and `page_size`. Package filters also
  accept `download_result` (any value in the table above except `failed`, or
  `needs_action`) and `package_id`. Each item adds `download_result`,
  `last_download_task_alive`, `last_saved_dir`, `last_success_file_count`,
  `last_uploaded_file_count`, `last_failed_file_count`, and `delivered_count`.
- `GET /api/packages/counts`: same `library_ids` and package filters (any status filter
  and `package_id` are ignored); returns `{"total", "needs_action", "by_result"}`.
- `GET /api/packages/<package_id>/items`: keyset-paginated media metadata.
- `PUT /api/packages/<package_id>/selection`: `{"selected": true|false}`.
- `POST /api/packages/<package_id>/download-batch`: create one exact package batch
  without changing the current aggregate selection; accepts optional
  `{"mode": "full"|"incremental", "redownload": true|false}` and requires an
  `Idempotency-Key`.
  `{"mode": "items", "message_ids": [<id>, ...]}` downloads only the listed files
  (1 to 2000 of the `message_id` values returned by the items route; comment items are
  negative) into the same folder as a full download. IDs that left the package return
  `409 items_changed` and nothing is created. A complete local copy left by an earlier
  failed upload is uploaded instead of skipped.
- `GET /api/download-batches/<batch_id>/results`: per-file outcome of one batch:
  `downloaded`, `not_found` (Telegram answered that the message is gone), `failed`, or
  `null` while the package has not finished, was cancelled, or predates this record.
  Each package also carries its `current_download_status`.
- `POST /api/packages/selection/select-filtered`: package filters plus optional
  `library_ids`.
- `POST /api/packages/selection/clear` and `GET /api/packages/selection`: clear or
  summarize aggregate selection.
- `POST /api/packages/download-batches`: optional `{"redownload": true|false}` plus
  required `Idempotency-Key`; returns one batch summary per selected source channel.

Keyword monitor routes:

- `GET /api/packages/<package_id>/cover`: stored Telegram thumbnail of the package's first video (first photo if no video). `200` image bytes (`Content-Type` image/jpeg|png|webp, `ETag`, `Cache-Control: private, max-age=86400`, `X-Cover-Source: rn`, honours `If-None-Match`); otherwise `404 {"error_code":"cover_not_found","reason":...}` with `reason` one of `package_missing`, `not_collected`, `no_thumbnail`, `source_deleted`, `fetch_failed`.
- `GET /api/packages/covers?ids=1,2,3` (1–500 ids): `{"items":{"<id>":{"available":true,"bytes":N,"fetched_at":T}|{"available":false,"reason":...}}}`, no image bytes.
- `GET /api/package-covers/by-folder?folder=<RN folder name>`: cover of the newest stable package whose download folder is `<start_message_id>-<title>` or the bare cleaned title; image like above plus `X-Package-Id`, else the same 404.
- `GET /api/package-covers/stats`: `{"ok","none","gone","error","pending_packages"}`. `POST /api/package-covers/backfill` (CSRF, empty body): starts a background pass fetching every missing cover, `202 {"started":bool}`.
- `GET /api/package-exclusions` / `PUT /api/package-exclusions` (CSRF): the "not wanted" list. PUT body `{"source":"18x","folders":["<RN folder name>",...],"package_ids":[...]}` replaces that source's whole list (empty lists clear it) and answers `{"source","folders","package_ids","matched_package_ids"}`. Packages on the list (matched by id, or by download folder name) never get a download batch: `POST .../download-batch`, `POST /api/packages/download-batches` and `POST /api/channel-libraries/<id>/download-batches` answer `409 package_excluded`; keyword monitors skip them silently. `GET /api/packages` items carry `excluded`. Batches already created are not cancelled.
  「不要」名单的匹配规则（两种写法可以混着发，旧的只发 `folders` 的请求照常有效）：
  - `package_ids`：只挡这个编号的包，同标题的别的包不受影响。
  - 编号作废后（频道包的第一条消息变了、被合并或消失）按同一个频道库里的消息范围找接替它的包，不看 `superseded_by_package_id`：新包的起点落在旧包范围内就算接替，继续挡，拆成几段的各段都挡；旧包被并进起点更靠前的包时，标题相同才挡，标题不同放行；范围不重叠的不算。评论区的包按帖子定编号，没有接替一说。找不到接替包的旧编号等于没对上。
  - `folders` 里带编号前缀的名字（`<起始消息或帖子编号>-<标题>`）：能对上某个包就只挡那个包（同样按上一条找接替包）；对不上任何包，或对上的包已作废又没有接替包时，退回按名字比。
  - `folders` 里的纯标题：认不出是哪个包，所有同标题的包都挡。要避免误挡请发 `package_ids`。
  - 失败批次的重试（手动重试、监控组重试、网络故障自动重试）会跳过名单里的包，包保持失败状态，日志里有一条 `retry skips not-wanted packages`。
  - `matched_package_ids` 是名单实际对上的包（含接替的新包）。发出的编号不在其中，说明这个编号在下载器里已经不存在，或已作废且没有接替包（例如包消失、频道库删掉重加后全部重新编号），调用方应改发文件夹名。
  - 没盖住的：一个包被拆成两个而前半截沿用旧编号时，后半截是全新编号，不会被挡；已经在排队或下载中的批次不取消。
- `GET|POST /api/keyword-monitor-groups`.
- `GET|PUT|DELETE /api/keyword-monitor-groups/<group_id>`.
- `GET /api/keyword-monitor-groups/<group_id>/history`.

监控自动下载的包失败后自动重试 3 次，分别在失败后 5 分钟、30 分钟、2 小时（上一次重试再失败才排下
一次），用完停在失败状态等人处理；次数和到点时间存在数据库里，重启不清零。只重试取消息失败、
文件下载失败和上传失败；源消息已删、磁盘放不下、频道不可访问、超长限流后放弃、已取消、标了
「不要」的包不重试。上传失败且本地文件还在时只重传。监控组停用或删除、关键词不再匹配、或之后又
手动下载过这个包，排着的重试作废。手动下载的批次不在此列，仍是原来的网络故障立即重试一次。
只处理升级后新发生的失败，升级前已经失败的包不会被自动捞起。

Legacy channel-scoped package routes remain available for compatibility:

- `GET /api/channel-libraries/<library_id>/packages`: accepts `q`, UTC `date_from`/`date_to`, message/media/size min/max bounds, `include_unknown_size=true|false`, `download_status`, `cursor`, and `page_size` (1-200). Returns `next_cursor` and `library_revision` unchanged from the store.
  `published_at` 是真正的 UTC：Telegram 客户端给的服务器本地时间在入库时换算，和服务器时区无关。时间参与「内容有更新」的判断，不要单独改库里的时间列。
- `GET /api/channel-libraries/<library_id>/packages/<package_id>/items`: keyset-paginated media metadata; respects `hide_file_name`.
- `PUT /api/channel-libraries/<library_id>/selection/packages/<package_id>`: `{"selected": true|false}`.
- `POST /api/channel-libraries/<library_id>/selection/select-filtered`: a JSON object containing the same package filters.
- `POST /api/channel-libraries/<library_id>/selection/clear` and `GET /api/channel-libraries/<library_id>/selection`: clear or summarize the persistent cross-page selection.
- `POST /api/channel-libraries/<library_id>/download-batches`: optional `{"redownload": true|false}` plus required `Idempotency-Key`. Creation/replay is decided in one SQLite write transaction: the true creator returns `202`, concurrent or later replay returns the same batch with `200`, and replay repairs a still-pending dispatch before returning.

Every route rejects undocumented query keys, JSON fields, and request bodies with `400 invalid_request`; pause/resume/stop and selection-clear accept either no body or an empty JSON object only. Flask performs synchronous validation, store reads, and persisted store commands only. Telegram link resolution, incremental snapshots, scan scheduling, and package downloads are submitted to the existing `Application.loop`; Flask never starts or awaits a second event loop. Link resolution waits at most 30 seconds, and a timeout returns `503` without cancelling persisted or in-flight owner-loop work. The service closes command admission before shutdown, drains every already-accepted owner-loop command, then stops scheduler/download tasks. The application clears its service reference before that drain so new Web requests immediately receive `503`; Telegram client stop occurs only afterward.

## Channel Library Operations

`channel_library.sqlite3` is created in the runtime directory with SQLite WAL, foreign keys, and file mode `0600`; startup tightens an existing file if its permissions are wider. It contains channel metadata, checkpoints, package revisions, selections, failure ranges, and immutable download-batch snapshots. `web_tasks.sqlite3` separately contains the dispatched Web task and file evidence; it also uses WAL, a 5000 ms busy timeout, and mode `0600`. Telegram session files, credentials, downloaded media, and configuration secrets do not belong in either database.

The checked-in Docker Compose contract mounts the host `./state` directory at
`/app/state` and sets `TMD_TASK_DB_PATH`, `TMD_CHANNEL_LIBRARY_DB_PATH`,
`TMD_RESOURCE_BOT_DB_PATH`, `TMD_WEB_AUTH_FILE`, `TMD_CONFIG_PATH`, and
`TMD_DATA_PATH` to files inside that mount. Container replacement therefore preserves
configuration, task history, the channel index, resource-delivery state, and the Web
credential verifier while allowing atomic YAML replacement inside a directory mount.
Existing Docker installations must stop the container, migrate each SQLite database
through the SQLite backup API, verify `PRAGMA integrity_check`, and move configuration,
data, and the Web auth file before starting the new mount.

The Docker runtime image copies Rclone and Python packages only from its local named
compile stage. `.dockerignore` excludes real configuration, sessions, databases,
downloads, logs, temporary files, and Web credentials. The Pyrogram source URL is pinned
to an immutable commit and SHA-256. The Python base image uses the reviewed
multi-architecture digest, Alpine package versions are explicit, and the runtime uses
UID/GID 10001 by default instead of root. Compose can override those IDs through
`TMD_UID`/`TMD_GID`; operators must stop and back up the old container, move config/data
into `state/`, copy Rclone config into the project-local `rclone/` mount, and `chown -R`
every writable mount before starting the new image. Rclone mkdir/copy operations use
argument arrays without a shell; directory cache entries are created only after mkdir
succeeds, and file deletion/upload counters advance only when the copy process exits
with code `0`.

`GET /healthz` is public and returns only `{"status":"ok"}` after Telegram, the channel
service, configured Bots, and worker admission have started. Before readiness, during
shutdown, or after a startup failure it returns `503 {"status":"not_ready"}`. It does
not expose task, system, configuration, or credential data; operational endpoints remain
login-protected. The image and Compose probes instead execute
`python -m module.runtime_health` against the atomic
`/app/state/runtime-health.json` marker. The marker includes the process ID and Linux
process-start token, so a stale file cannot make a restarted process ready; container
health therefore works with either value of `enable_web`.

The optional Aligo adapter is not installed by the base requirements. Install the
reviewed pinned package with `pip install aligo==5.4.0`, select `upload_adapter: aligo`,
and restart; adapter replacement is never hot-applied. Startup fails explicitly if Aligo
is selected while the package is missing. Blocking Aligo uploads run outside the owner
event loop.

The supported production and development interpreter is Python 3.11. Package metadata,
CI, `Makefile`, pre-commit hooks, and development dependencies use that same contract.
`make static_type_check` and the blocking Pylint hook cover the task-state, lifecycle,
progress, admission, Telegram-activity, Rclone, and Web command boundaries stabilized by
the architecture hardening work, including configuration persistence, download runtime
and transfer, transfer progress, Web authentication, owned Web serving, explicit
application bootstrap, and the injected download-operation contract. The Pylint
correctness gate additionally covers the compatibility facade and the repaired Web, Bot,
channel-library, and CLI orchestration modules. Older dynamic application areas remain
outside the blocking mypy boundary until they can be migrated with dedicated tests.

Importing `media_downloader` is a read-only compatibility action with respect to process
resources: it does not construct or install the production event loop, executor, download
queue, databases, Web credential file, or runtime services. `run_cli()` performs explicit
bootstrap, and the runtime passes one `DownloadOperations` object into Web, Bot, and
channel-library startup. Legacy direct imports are served by a distinct facade; it no
longer aliases or replaces the implementation module in the interpreter registry.

The Docker publication workflow owns a `verify` job in the same dependency graph as the
multi-platform push. It runs the complete pytest suite, side-effect-free import probes,
compileall, `pip check`, the blocking static boundary, pre-commit, and Docker Compose
rendering before `build-and-push` becomes reachable. Published images always include a
long commit tag in the form `sha-<40-character-git-sha>`; release tags are additive, and
`latest` is generated only for a verified default-branch event. The setuptools wheel
contains the CLI facade, all `module` and `utils` Python packages, and the Flask
templates/static assets required by the Web console.

Before an upgrade or rollback that could affect these stores:

1. Stop the service so no scan, dispatch, or task update is in flight.
2. Create consistent backups of all three SQLite databases with the SQLite backup API or `sqlite3 <db> ".backup '<backup>'"`. Do not copy only the main database file while WAL is active.
3. Verify each backup opens and returns `ok` from `PRAGMA integrity_check`; back up `config.yaml` and the Telegram session separately with restricted permissions.
4. Upgrade and restart, then verify service status, Web login, the channel list/detail APIs, one scheduler instance, and existing task APIs. Do not submit an uncontrolled channel merely as a smoke test.

For code rollback, revert the relevant commit and restart the service. Preserve `channel_library.sqlite3` and `web_tasks.sqlite3`; code rollback must not delete indexed channels, checkpoints, selections, or task history. Restore a database backup only for confirmed data corruption or an incompatible schema rollback, with the service stopped and the current database retained as an additional rollback point.

## Resource Boundaries

The Web console persists task and file snapshots to schema-v1 `web_tasks.sqlite3` using
SQLite WAL mode. The channel library persists its index in the separate
`channel_library.sqlite3` described above, and the resource Bot persists delivery state
in `resource_bot.sqlite3`. Runtime Telegram sessions and downloaded media are not stored
in these databases; the Web credential verifier is the separate `.web_auth.json` file
and must be backed up with them.

The process-local active-task registry is protected by a re-entrant lock. Callers receive
a shallow dictionary snapshot and cannot add or remove registry entries by mutating the
returned container. `TaskNode` values remain live compatibility projections; durable
task/file status must be read from and written through `TaskStateStore`.

To keep small 1 vCPU / 1 GiB servers responsive:

- dashboard polling returns only recent task summaries
- large file lists are loaded through paginated APIs
- Web prescan defaults to 2000 messages and 30 packages
- Web prescan is capped at 10000 messages, 100 packages, and batch size 100
- only one Web prescan scan may run at a time

## APIs

- `GET /api/task-dashboard`: task summary plus current download speed. Optional `include=<task_id>` appends that retained task when it falls outside the listed 100. Each task row and file row now also carries `upload_progress` and `upload_speed` (task rows aggregate upload progress across their files).
- `GET /api/tasks`: task summaries.
- `GET /get_download_list?already_down=true|false`: `false` 只返回未下完的行，`true` 只返回已下完的行。Live transfer rows keyed by
  `task_id`, `chat`, and message `id`; existing filename, size, progress, speed, and
  save-path fields remain available.
- `GET /get_upload_list`: rows for files currently uploading (chat, id, filename, total_size, upload_progress, upload_speed).
- `GET /api/tasks/<task_id>`: one task with file rows.
- `GET /api/tasks/<task_id>/files?page=1&page_size=50`: paginated file rows.
- `GET /api/tasks/<task_id>/packages?page=1&page_size=50`: paginated package
  progress for a persisted channel-library task.
- `POST /api/tasks`: submit JSON `{"link": "https://t.me/..."}`.
- `POST /api/tasks` with `{"mode": "prescan", "max_messages": 2000}`: start a bounded Web prescan (max_messages optional, clamped to 10000).
- `POST /api/tasks/<task_id>/confirm`: confirm a preview and queue the download.
- `POST /api/tasks/<task_id>/cancel`: cancel a preview or a persisted
  channel-library batch. Persisted channel tasks remain visible as cancelled history;
  a non-channel active task without a live runtime handle returns
  `409 runtime_handle_missing` without changing its persisted status.
- `GET /api/prescans/<task_id>/packages?page=1&page_size=50`: paginated prescan packages.
- `POST /api/prescans/<task_id>/packages/<package_id>/select`: include or exclude a package.
- `POST /api/prescans/<task_id>/packages/select-all`: include or exclude all packages at once with `{"selected": true|false}`.
- `POST /api/tasks/<task_id>/clear`: clear one terminal task from Web history.
- `POST /api/tasks/clear-completed`: clear completed task history.
- `GET /api/tasks/<task_id>/upload-retries`: returns only files whose retained local copy has an `upload_failed` state.
- `POST /api/tasks/<task_id>/retry`: channel-library tasks retry retained cloud uploads first. When no retained upload failure exists, the same endpoint requeues only failed/not-found package attempts from the immutable batch snapshot; already completed packages remain terminal, and complete local files inside a partially failed package are skipped rather than downloaded again. It returns `202` after scheduling. Missing retained upload sources remain `upload_source_missing`; other task types continue to return `409` because their original command metadata is not persisted.
- `POST /api/tasks/<task_id>/upload-retries/cleanup`: explicitly deletes retained channel-library upload-failure source files under `save_path`; each row remains visible as `upload_source_removed` and is never re-downloaded automatically.
- `GET /api/system`: CPU / memory / disk(save_path 卷)/ throughput 快照。

All APIs require the existing Web login session.
