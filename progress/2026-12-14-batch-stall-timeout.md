# 一批下载超过总时限后无法继续（ISSUE-018）

## What was done

复现结论：超过 `channel_library_batch_timeout_sec` 后批次并不是「放回队列」，而是走了取消分支：
批次记为已取消、任务页显示已完成、重启和手动重试都带不起来，正在下的文件没停、继续占着下载 worker。

- 总时限改为「连续这么久没有任何推进」才停；排队、暂停、等别的批次腾磁盘不计时。
- 停掉时中止这批手上的文件，没做完的包记为失败（`batch_stalled`），可手动重试，不自动重试。
- 本任务里已传上云盘的文件，续跑和重试时不再重下。
- `worker` 把单个文件放进独立任务，停批次时只中止文件、不结束 worker。

## Testing

- 改动前用探测用例在远程测试机复现（批次 cancelled、任务 completed、后续批次被卡住的文件挡住）。
- 新增 `tests/test_channel_library_batch_timeout.py`（脚手架 `tests/batch_run_harness.py`）。
- 首次全量 4 条失败：进度检查在第一个包回查完之前读到不存在的属性而抛错（机器忙时偶发，线上回查慢
  也会触发，已修并加用例）；另一处是绕过批次执行层的调用缺少跳过集合（已修）。
- 定位时另跑过若干次带临时打印的全量，打印代码已还原。修复后相关用例 113 passed，全量 1220 passed、1 skipped。

## Notes

- Changed files: `module/channel_library_service.py`、`module/download_queue.py`、
  `module/transfer_progress.py`、`module/channel_library_store.py`、`module/templates/index.html`、
  `docs/download-throughput-recovery.md`、上述两个测试文件。
- 不改数据库结构。`aligo` 上传方式没有进度回报，单个文件上传超过时限会被当作卡死。
- Rollback: `git revert` 本次提交后重新部署。已记为 `batch_stalled` 的批次回退后仍是失败状态，可重试。
