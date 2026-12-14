# 限流等待不再当成卡死，一批不再被别的批次拖住

## What was done

- 查明视频 0 字节的原因：最可能是 Telegram 对取文件限流（`FLOOD_WAIT_X`），不是会话坏了。Pyrogram 在内部一直等，我们的 600 秒卡死判定把它误杀。错误名是按报文长度和间隔推断的，上线后看日志确认。
- 限流写进 `log/tdl.log`：错误名、秒数、请求、数据中心，同一种每 60 秒最多一条。原来屏蔽的超时重连噪音照旧屏蔽。
- 按要求等待的文件不算卡死、不消耗 3 次重试。连续 1 小时没有新字节，或长限流累计超过 1 小时，才放弃。
- `FloodPremiumWait` 以前会落到普通异常里，3 次就失败，现在和 `FloodWait` 一样处理。
- 一批只等自己的文件（含上传收尾），不再等全局队列。
- 真卡死时，丢掉该数据中心没启动完的媒体会话；已启动的不动。

## Testing

- 新增 `tests/module/test_stalled_transfer_recovery.py` 16 个用例，限流用例走真实的 Pyrogram `Session.invoke`，只把网络换成假的。
- 反向验证：分别撤掉「通知限流」「丢弃半成品会话」「只等本批」，对应用例分别失败 5、1、2 个。
- Spark 全量：1158 passed, 1 skipped。中途有一次 1 个失败，是本次改了限流日志的措辞、旧用例断言原句，已恢复原句后整套重跑。

## Notes

- 尚未部署，没有连接生产机或 Telegram。
- 本次不解除限流本身。限流持续时视频仍下不来，只是会继续等，并且日志里看得到。
- 等待中的文件占着下载位，最长 1 小时（以前约 30 分钟）；4 个下载位都在等时，其他批次要排队。
- 表结构、配置、接口和依赖都没有变。
- Changed files：`module/flood_wait.py`（新增）、`module/download_transfer.py`、`module/transfer_progress.py`、`module/download_queue.py`、`module/download_entry.py`、`module/app.py`、`docs/download-throughput-recovery.md`、测试。
- Rollback：`git revert` 本次提交后重新部署，没有数据要还原。
