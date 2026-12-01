## What was done

2026-11-30 用户确认：资源包内容更新后（尤其是评论区新增了媒体），只要包还被关键词监控命中，就自动补下新增文件。
已下载过但没被任何监控组命中的包不自动补。

1. 关键词监控的候选包从「从没下载过」扩大到「下载过且内容已更新（`outdated`）」的包。
2. 对内容已更新的包，自动建 `incremental` 单包批次，只下载上次成功批次之后新增的媒体，不整包重下；
   幂等键为 `keyword-monitor-incremental:<package_id>:r<revision>`，和首次下载的键分开。
3. 命中记录按「监控组 + 包 + 版本」唯一，所以同一版本只自动补一次，重启后也不会重复。
4. 没有新增媒体（只删了文件或改了文字）时不建批次，只记 debug 日志，包保持「内容已更新」，可以手动处理。
5. `docs/channel-library-download-outbox.md` 补了这段规则。

## Testing

- 新增测试：内容已更新的包只补新增消息、第二次触发不重复；没有新增媒体时不建批次、不写命中记录。
- 两个旧测试原本断言「内容已更新的包不会被监控选中」，规则改了，排除对象改成状态为已完成的包，原测试意图不变。
- Spark 全量：`956 passed, 1 skipped`（exit=0，日志 `spark:~/ci/tgmd/full.log`）。
- 未部署到 RN，没有线上验证。

## Notes

- 部署后，RN 上已经是「内容已更新」且命中监控的老包会在下一轮扫描完成后一起被补下，补的只是新增部分。
- Changed files：`module/channel_library_store.py`、`module/channel_library_service.py`、
  `tests/test_channel_library_download.py`、`docs/channel-library-download-outbox.md`、本日志。
- Rollback：回退本次提交即可，没有改库结构，已写入的命中记录和批次保持兼容。
