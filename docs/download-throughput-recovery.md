# 下载吞吐与媒体会话自愈

面向运维和排障：说明 2026-09-08 这轮修复解决了什么、怎么验证、出问题时看哪里。

## 背景：两个会互相引爆的故障

### 1. 入队开销随任务规模平方级增长

`enqueue_download` 每往下载队列里加一个文件，都会调用 `snapshot_node(node)`；
而 `snapshot_node` 会遍历该任务下**所有**已知文件，逐个调用 `upsert_file` 落库。
于是往一个已有 N 个文件的任务里再加一个文件，成本是 O(N)；整批入队就是 O(N²)。

这段工作跑在线程池里但持有 GIL，实测在 1 核服务器上：

- 队列里约 190 个文件时，单条入队耗时约 19 秒；
- 一次 200 条的入队阶段占满 48 分钟，期间下载线程一个文件都没处理。

### 2. 媒体会话假死后永不恢复

Pyrogram 的 `Client.get_file` 对内部异常是 `except Exception: log.exception(e)`，
吞掉之后返回一个**空文件**。而 `client.media_sessions[dc_id]` 里的会话是永久缓存的，
一旦某个会话坏掉，后续每个文件都会下成 0 字节，重试三次全失败，进程不重启就好不了。

两个故障是有因果关系的：故障 1 长时间霸占事件循环，会饿死 pyrogram 自己的网络协程，
把媒体会话拖进假死状态，进而引爆故障 2。

## 修复内容

| 位置 | 改动 |
| --- | --- |
| `module/task_state.py` | `snapshot_node(..., sync_files=False)`：只写任务本身，不再全量回写文件 |
| `module/task_state.py` | `TaskSnapshot.clone()` 取代 `copy.deepcopy`，去掉快照复制的通用递归开销 |
| `module/task_state.py` | 新增 `terminal_safe_task_updates()`：终态任务不会被文件级进度重新拉回运行态 |
| `module/download_queue.py` | 入队改用 `sync_files=False` + 终态保护 |
| `module/download_lifecycle.py` | 下载阶段的三处状态转换补上终态保护（此前只有上传阶段有） |
| `module/progress_persistence.py` | 进度落盘补上终态保护 |
| `module/download_transfer.py` | 新增 `EmptyDownloadError` 与媒体会话自愈 |

### 媒体会话自愈的触发条件

定义在 `module/download_transfer.py`：

- `EMPTY_DOWNLOAD_RESET_THRESHOLD = 6` — 连续 6 次下载返回空文件就重建媒体会话。
  任意一次成功下载都会把计数清零，所以健康状态下不可能误触发。
- `MEDIA_SESSION_RESET_COOLDOWN = 60.0` — 两次重建之间至少间隔 60 秒。
- `MEDIA_SESSION_STOP_TIMEOUT = 10.0` — 停止单个旧会话的超时，防止被卡死的会话拖住。

重建时不去抢 pyrogram 的 `media_sessions_lock`（会话卡死时抢锁会把自己也挂住），
直接清空 `client.media_sessions` 字典，`get_session` 之后会按需重建。

## 怎么验证

```bash
python3 -m pytest tests/module/test_task_state.py \
                  tests/module/test_download_queue_enqueue.py \
                  tests/module/test_download_lifecycle.py \
                  tests/module/test_progress_persistence.py \
                  tests/module/test_media_session_recovery.py -q
```

关键用例：

- `test_enqueue_cost_does_not_grow_with_task_size` — 一次入队只做 1 次文件级写入，
  与任务里已有多少文件无关。这是防止故障 1 复发的硬契约。
- `test_download_phase_does_not_reopen_a_terminal_task` /
  `test_failed_download_on_a_terminal_task_is_still_recorded` /
  `test_enqueue_into_terminal_task_does_not_raise` /
  `test_progress_writes_do_not_reopen_a_terminal_task` — 复现并挡住
  `invalid_task_transition: 'completed_with_errors' -> 'downloading'`。
  这四条覆盖四条独立的写入路径：入队、下载阶段、异常记录、进度落盘。
  任何新增的 `transition_file` 调用都必须走 `terminal_safe_task_updates`，
  用 `grep -rn 'task_updates={"status"' module/` 可以查是否有漏网的硬写法。
- `test_repeated_empty_downloads_rebuild_media_sessions` — 端到端验证连续空文件
  会真的把媒体会话清掉。

## 排障入口

**下载变慢时**，先看入队是不是又在霸占进程：

```bash
grep "add_download_task: enqueued" log/tdl.log | cut -c1-16 | uniq -c | tail -20
```

正常应该是每分钟几十到上百条。如果掉到每分钟个位数，说明入队又退化了。

**下载全失败时**，看是不是空文件：

```bash
grep -c "size mismatch: 0 !=" log/tdl.log
grep "媒体会话" log/tdl.log | tail
```

出现 `连续 N 次下载返回空文件，判定媒体会话假死，正在重建...` 说明自愈生效了。
如果重建之后仍然持续空文件，那就不是会话问题，需要查账号或网络。

**视频 0 字节、别的文件正常时**，先查限流，见文末「限流等待被误判成卡死」。

**看进程到底卡在哪**（服务器上已装 py-spy）：

```bash
py-spy dump --pid $(pgrep -f media_downloader.py)
```

如果多个 `asyncio_*` 线程都停在 `task_state.py` 里，说明状态存储又成了瓶颈。


---

# 磁盘配额闸门的三个死锁（2026-09-09）

上面那轮修复上线后，线上又出现两次「整个进程静默、日志一行不写」的停滞：

| 时段（服务器时间） | 时长 | 结束方式 |
| --- | --- | --- |
| 09-08 12:38 → 18:38 | 正好 6 小时 | 批次超时兜底，自行恢复 |
| 09-08 19:09 → 09-09 00:54 | 5 小时 45 分 | 人工重启 |

停滞期间磁盘还有 10 GB 空闲，跟真实磁盘占用无关。`web_tasks.sqlite3` 里
有 6 个任务停在 `error='waiting_for_disk_space'`，说明它们卡在
`DiskSpaceAdmission.acquire()` 里没出来。

## 三个缺陷

### 1. 严格 FIFO 会自锁

`acquire()` 原本要求 `self._waiting[0] == key` 才放行。队首一旦放不下，
后面所有包（哪怕只要 100 MB）都得跟着等。而磁盘空间只有靠下载完成才会释放
—— 没有人能下载，空间就永远不会出现。这是个自己解不开的死循环。

现在改成：**自己放得下，且（是队首 或 队首此刻放不下）** 就放行。
队首仍然享有优先权，只有在它确实排不上时才允许小包先走。
并发等待者数量由批次调度信号量限制（默认 4 个），队首不会被长期饿死。

### 2. 无限等待，没有逃生口

`on_package_started` 里有个事前检查，本意就是拦住「永远放不下」的包
（代码注释写着 "would otherwise hold a download slot forever"），
但它比的是**单文件窗口**，而 `acquire()` 实际申请的是**整包窗口**
（`worker 数 × 最大单文件`）。两个数不是一回事，所以检查放行的包
仍然可能永远排不上队。

现在 `acquire()` 自己兜底：请求量持续超过「所有预留都释放后的空间上限」
达到 `DEFAULT_CAPACITY_TIMEOUT_SEC`（默认 600 秒）就抛
`DiskCapacityExceededError`。给宽限期是因为空间可能被外部清理释放，
不能一发现放不下就判死。调用方接住这个异常，只让该包失败，队列继续走。

### 3. 等待者杀不掉（最致命的一个）

原实现用 `asyncio.wait_for(self._condition.wait(), timeout=...)` 做轮询。
这个组合是坏的：

- `wait_for` 会把 `Condition.wait()` 包进另一个 Task，而 `asyncio.Lock`
  不记录持有者，锁的归属会错乱；
- `Condition.wait()` 在 `finally` 里循环重抢锁并**吞掉** `CancelledError`；
- `wait_for` 超时到期时，会把外部传进来的取消**转成 `TimeoutError`**，
  调用方一旦吞掉这个超时，取消就永远丢了。

结果就是等待者既拿不到空间也杀不掉，批次 6 小时超时发出的取消根本不起作用，
只能重启进程。关停时留下的
`RuntimeError: cannot notify on un-acquired lock` 就是锁状态已经错乱的证据。

现在改成 `asyncio.Lock` + 裸 future：等待期间**不持任何锁**，
超时由 `loop.call_later` 直接兑现 future，**不使用 `asyncio.wait_for`**。

> 硬约束：这个模块里不要再引入 `asyncio.wait_for(cond.wait())`，
> 也不要在等待时持锁。两条都踩过，代价是线上两次 6 小时静默。

### 附带修好的预留泄漏

`acquire()` 的异常清理分支原本不退还 `_reserved_bytes`。一旦异常发生在
登记预留之后，这笔额度就永久占着直到进程重启，让后续每个包都更难排上队。
现在的不变量是：**acquire 要么返回一个 DiskReservation，要么什么都不留下。**

## 怎么验证

```bash
python3 -m pytest tests/module/test_download_admission.py -q
```

九条用例，每条都验证过「改回旧写法就会失败」：

- `test_a_blocked_head_does_not_stall_smaller_packages` — 缺陷 1
- `test_head_still_wins_when_it_fits` — 插队不能破坏先来后到
- `test_request_beyond_disk_capacity_fails_after_grace_period` — 缺陷 2
- `test_capacity_grace_period_resets_when_space_appears` — 宽限期内空间回来就正常放行
- `test_a_waiting_acquire_can_actually_be_cancelled` — 缺陷 3
- `test_cancelled_acquire_leaves_no_reservation_behind` /
  `test_failure_after_registration_releases_the_reservation` — 预留泄漏

用例里凡是可能卡住的等待者都注入了可控时钟，失败时走容量超时干净退出，
不会把测试进程挂死。

## 排障入口

**又出现「日志一行不写」的静默时**，先看是不是卡在配额闸门：

```bash
./.venv/bin/python - <<'EOF'
import sqlite3
db = sqlite3.connect("web_tasks.sqlite3")
for r in db.execute("select task_id,status,error from tasks where error!='' order by updated_at desc limit 10"):
    print(r)
EOF
```

出现 `waiting_for_disk_space` 就是卡在 `acquire()`。再用
`py-spy dump --pid $(pgrep -f media_downloader.py)` 确认调用栈里有
`download_admission`。正常情况下这个等待最多 600 秒就会自行了断。

---

# Telegram 连接闪断成片废掉下载包（2026-09-12）

## 背景

磁盘配额闸门修好之后连续跑了三天，整机静默没有再复发。但两天里仍然丢了
36 个下载包（约 87 GB），全部集中在两个时间窗口：

- 2026-09-10 15:40 EDT，10 个包同时失败；
- 2026-09-11 12:20–12:40 EDT，16 个包同时失败。

日志证据是 `journalctl` 里成片的
`Telegram refetch timed out` 与 `OSError: Connection lost`。
`log/tdl.log` 看不到原因——pyrogram 自己的异常只走 stdout。

失败的包在 `channel_download_batch_packages` 里都是
`status='failed'`、`last_error='download_failed'`，
库里对应的 `channel_packages.has_successful_attempt` 仍是 0，
也就是这些内容一个字节都没落地。

## 两个缺陷

### 1. 刷新超时太短，且一次不成就判死

`prepare_package()` 在下载每个包之前会向 Telegram 重新拉一遍消息对象。
这一步的超时是 120 秒，**只试一次**，超时就直接 `raise`。

异常一路抛到 `_run_download_batch_owned()` 最外层的 `except Exception`，
那里会把整批里所有 `queued`/`downloading` 的包一次性判成
`failed / download_failed`。线上一个批次就是一个包，所以表现为
「连接抖动 20 分钟 → 那 20 分钟里开始的包全废」。

现在：
- 默认超时 120 秒 → **300 秒**（`channel_library_refetch_timeout_sec`）；
- 失败后重试，默认 3 次（`channel_library_refetch_attempts`），
  退避 5 秒、10 秒（`REFETCH_RETRY_BACKOFF_SEC` 的 1 倍、2 倍）；
- 重试全部耗尽后**不再抛异常**，改为返回 `None`，由调用方转成
  `fetch_error='telegram_refetch_failed'`——失败被限制在这一个包，
  同批其它包照常下载。

三次 300 秒加退避，覆盖约 15 分钟的连接中断，比线上观测到的窗口略长。

### 2. 瞬时故障没有自动重试

包被判失败后就永久停在那里，只能人工重新发起。

现在 `_auto_retry_transient_batch()` 会在批次任务结束时自动重来一次（关键词监控批次不走这条，改为
延时 3 次，见 `web-control-console.md`）：

- 只认 `TRANSIENT_DOWNLOAD_ERROR_CODES`
  （`telegram_refetch_failed`、`download_failed`）这两种网络类原因；
  批次里只要掺了别的原因（磁盘容量、内容缺失）就不重试；
- 每个批次**每进程只重试一次**，记在 `_auto_retried_batch_ids` 里，
  坏批次不会无限循环占用下载槽位；
- 关停中（`self._stopping`）不触发；
- 复用已有的 `store.retry_download_batch()`，它只把
  `completed_with_errors / failed / not_found` 的包放回队列，
  已经下好的包保持 `completed`，不会重复下载。

重试挂在 `_schedule_download_batch_owned()` 的 done 回调里执行，
不能提前——任务还没从 `_download_batch_tasks` 摘掉时，
`_schedule_download_batch_owned()` 会认为该批次已在运行而直接返回 False。

## 批次卡死的处理

`channel_library_batch_timeout_sec` 按「多久没有推进」算，不是总时长：拿到并发名额后开始计，
下载字节、上传进度、文件收尾、换包任何一项有变化就重新计。只是在等（文件排在别的任务后面、
用户暂停、等磁盘额度且另有批次能腾出空间）时不计。所以文件多、跑得久的大批次不会因此被停。

连续这么久没有推进时：

- 中止这批手上的文件（下载中断、rclone 进程杀掉），排队的丢弃，并发名额和磁盘额度释放；
- 没做完的包记为失败，错误码 `batch_stalled`（任务页显示「长时间没有进展」），任务状态为失败；
- **不自动重试**（网络瞬时重试和监控批次的 3 次重试都不认这个错误码），在任务页手动点重试；
- 已下完没传上的本地文件保留，重试时直接上传；本任务里已传上云盘的文件不再重下
  （重启续跑、其他重试同样适用）。

用户取消仍记为已取消；服务停止时批次放回队列，下次启动续跑。

## 可调参数

| 配置项 | 默认 | 作用 |
| --- | --- | --- |
| `channel_library_refetch_timeout_sec` | 300 | 单次刷新超时 |
| `channel_library_refetch_attempts` | 3 | 刷新总尝试次数（含首次） |
| `channel_library_batch_timeout_sec` | 21600 | 单批次连续多久没有任何推进才算卡死（总时长不限），见下节 |

## 怎么验证

`tests/module/test_channel_library_service.py` 新增 7 条：

- 刷新在第 3 次成功 → 返回消息，退避序列为 `[5.0, 10.0]`；
- 刷新全部失败 → 返回 `None` 而不是抛异常（失败被限制在单个包）；
- `OSError`（连接中断）同样走重试；
- `refetch_attempts` 可配置，设成 1 就只试一次；
- 瞬时失败的批次自动重排一次，第二次不再重排；
- 非瞬时原因（如磁盘容量）不重排；
- 关停中不重排。

`tests/test_channel_library_download.py` 里原有的
`test_run_download_batch_contains_refetch_error_to_affected_package`
改成让第一个包耗尽全部重试，继续守住两条不变量：
失败只影响该包、异常详情不落库。

逐条做过变异验证：改回旧写法（去掉错误白名单、去掉只重试一次的限制、
刷新只试一次）对应的用例都会失败。

## 排障入口

**又出现成片包失败时**，先确认是不是网络原因：

```bash
journalctl -u tg-downloader.service --since '-2 days' \
  | grep -E 'Telegram refetch|Connection lost|Auto-retrying'
```

看到 `Auto-retrying channel download batch ... after transient errors`
说明自动重试已经生效。如果同一批次反复出现却始终失败，那就是重试也救不回来，
需要人工介入。

统计近期失败的包和体积：

```bash
./.venv/bin/python - <<'EOF'
import sqlite3
db = sqlite3.connect("file:channel_library.sqlite3?mode=ro", uri=True)
for r in db.execute("""
    select status, last_error, count(*), round(sum(known_total_size)/1e9, 2)
    from channel_download_batch_packages
    where status not in ('completed','queued','downloading')
    group by 1, 2 order by 3 desc
"""):
    print(r)
EOF
```

# 文件完成路径不再全量回写（2026-11-17）

## 背景

入队路径的平方级回写修好后，完成路径还留着同一个问题：每个文件跑完生命周期后
都会调用 `snapshot_node(node)`，而它会把 `node.download_status` 里的**全部**文件
逐个 `upsert_file` 一遍（每次都克隆整个任务并写一次 SQLite）。单个文件完成的
开销随任务规模线性增长，整个任务退化成 O(N²)；实测 N=1000 时单次完成要 1.8 秒。
任务结束时 `remove_active_task_node` 还会在事件循环线程上再同步全量回写一次。

## 修复内容

| 位置 | 改动 |
| --- | --- |
| `module/task_state.py` | `snapshot_node(..., sync_files=True)` 只回写库里状态与 node 不一致的文件；node 上的 `Downloading` 与库里的 `QUEUED` 视为一致 |
| `module/task_state.py` | 新增 `TaskStateStore.refresh_task_counts()`：按文件状态重算计数，只写任务行；全量模式最后调用一次，保证计数与逐个回写时一致 |

为什么不直接改成 `sync_files=False`：入口层（`download_entry.py`）有几条路径
只把终态记在 node 上、不走文件级转换（取消息失败、入队失败、过滤跳过），
以及 `run_file_lifecycle` 里 message 为空时写的 `download_status[0]`。
这些文件只能靠快照里的同步落库，保留"只补差异"的同步既不丢终态，
又让已经由自己生命周期写过的文件不再重复写。

## 契约与测试

`tests/module/test_download_completion_cost.py`：

- `test_file_completion_cost_does_not_grow_with_task_size` — 一个文件完成只产生
  它自己的 2 次文件级写入（DOWNLOADING、DOWNLOADED），任务里有 5 个还是 500 个
  文件都一样。这是防止完成路径退化回平方级的硬契约。
- `test_file_completion_does_not_rewrite_queued_files` — 整批入队后完成一个文件，
  不会把 500 个排队文件改写成"下载中"。
- `test_task_end_does_not_rewrite_already_persisted_files` — 任务结束时
  `remove_active_task_node` 对已一致的 300 个文件零写入，终态与计数正确。
- `test_status_only_recorded_on_node_is_still_persisted` — 只记在 node 上的失败仍会落库。
- `test_counts_still_follow_file_statuses_after_completion_snapshot` — 上传失败的文件
  仍按文件状态计入失败数。

# 全局暂停不再被看门狗当成卡死（2026-11-17）

暂停下载时，进度回调在 `update_download_status` 里循环等待恢复，期间没有字节进度；
卡死看门狗（`STALL_TIMEOUT`=600 秒）因此会在暂停超过 10 分钟后取消并重下，
重试 3 次后把文件判为失败。现在暂停等待的每一轮都调用
`TransferProgressTracker.touch()` 只刷新心跳、不改字节数，暂停多久都不算卡死，
恢复后同一次下载继续；未暂停时真正的无进度卡死仍按原逻辑取消重试。
对应测试见 `tests/module/test_download_pause_watchdog.py`。


---

# 限流等待被误判成卡死（2026-12-14）

## 现象与原因

视频一个字节都下不来，每 600 秒记一次 `stalled >600s`，3 次后判失败；图片正常。
重启后会话是全新的，仍然一样。

- **连接是活的。** 生产上看到每 6～9 秒发 153 字节、约 0.2 秒收到 105 字节。用真实 Pyrogram
  2.1.22 打包核对：取文件请求正好 153 字节；`FLOOD_WAIT_7` 这样的错误回复正好 105 字节，
  `FLOOD_PREMIUM_WAIT_7` 至少 121 字节，对不上。所以最可能是普通的 `FLOOD_WAIT_X`。
  这是按长度和间隔推出来的，错误名要等上线后看日志确认。
- **Pyrogram 会一直等。** `Session.invoke` 遇到不超过 30 秒的限流就睡完再发，没有次数上限。
- **日志看不到。** 它只打一条 warning，又被 `utils/log.py` 的 `LogFilter` 和超时重连噪音一起屏蔽了。
  所以「没有限流日志」在这次修复之前不能当证据。
- **看门狗误杀。** 限流期间没有新字节，600 秒后就被当成卡死取消。

## 现在的行为

| 情况 | 处理 |
| --- | --- |
| Pyrogram 内部的短限流（≤30 秒） | 每次限流都算「对方有回应」，不算卡死，原地继续等 |
| 抛到外面的长限流（>30 秒） | 按要求等完再试，不消耗 3 次重试；`FloodPremiumWait` 也走这里 |
| 限流后连续 1 小时没有新字节，或长限流累计超过 1 小时 | 放弃，判失败，不再重试 |
| 限流期间任务被停止 | 约 5 秒内放弃（长限流要等当次等待结束） |
| 没有任何回应满 600 秒 | 和以前一样：取消，最多 3 次 |

上限是 `module/download_transfer.py` 的 `FLOOD_WAIT_GIVE_UP_SEC = 3600`。只要来了新字节，
短限流的计时就清零。等待期间文件仍占着一个下载位。

限流日志由 `module/flood_wait.py` 写进 `log/tdl.log`：错误名、秒数、请求名、数据中心。
同一种每 60 秒最多一条，并注明中间省略了几次。`LogFilter` 没有改，超时重连噪音照旧屏蔽。

```bash
grep -E "限流|FlowWait" log/tdl.log | tail -20
```

## 没启动完的媒体会话

Pyrogram 的 `get_session` 先把会话写进缓存再启动。用真实代码加「连得上但不回话」的假连接验证：
启动会无限重连并一直持锁；被看门狗取消后，没启动完的会话留在缓存里，下一次重试拿到的就是它，
空等约 338 秒后变成空文件。

所以文件真卡死时，会在取消之前丢掉该数据中心**没启动完**的会话，重试时重新连接。
已启动的会话不动，不会误伤正在下载的文件。这不是上面生产现象的原因，只是同一条重试路径上的缺陷。

## 一批只等自己的文件

`download_prepared_messages` 以前在自己的文件结束后还要 `queue.join()`，等的是全局队列，
所以别的批次卡一个文件，这一批也结束不了，一直占着批次位置。

它当初是为了等上传收尾：文件的下载状态落定时，上传还没做完。现在改成
`wait_for_node_files()`，只数本任务自己排队的和正在处理的文件，上传收尾照样等。
任务停止后，还在排队的文件会被 worker 直接丢弃，所以只等已经开始处理的。

下载位（worker）仍是所有批次共用的：4 个都在等限流时，其他批次还是要排队。

## 怎么验证

```bash
python3 -m pytest tests/module/test_stalled_transfer_recovery.py -q
```
