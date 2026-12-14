# 频道库发布时间早 4 到 5 小时（ISSUE-008）

## What was done

- 根因：Pyrogram 用 `datetime.fromtimestamp` 生成消息时间，不带时区，是服务器本地（美东）时间；入库时被直接当成 UTC。
- `module/channel_library_workflow.py` 新增 `telegram_date_to_utc`，只用在消息和主帖入库的两处；按进程所在时区换回 UTC，换时那一小时靠 `fold` 区分。`parse_utc_datetime` 没改，仍用于从库里读出来的值。
- 新增一次性脚本 `scripts/fix_published_time.py`：默认预演，`--apply` 才写；一个事务；改三个时间列和由时间算出的 `raw_fingerprint`；用 `PRAGMA user_version = 20261214` 防重复，没有改表结构。
- `docs/deployment-rn.md` 写了停机步骤：代码和数据必须同时换。
- 只在本机副本上试过，没有连生产、没有部署。

## Testing

- 先写测试：改代码前 15 条失败、脚本测试 11 条报错；改完全部通过。
- 全量测试（Spark）：1142 通过、1 跳过。
- 副本（493 MB，WAL 模式）：42.8 万条消息、2327 条主帖、26168 个资源包，5.8 秒，内存峰值 32 MB，写入日志峰值 109 MB，库大小不变；22 张表行数不变，238 列里只有预期的 4 列变化；完整性检查 ok；第二遍文件逐字节不变；写一半强杀后全库和改前一致。
- 换时那一小时 71 条，全部由消息编号定下来，0 条靠猜。
- 用真实扫描代码加假客户端在副本上跑三轮：新代码配新数据的结果和旧代码配旧数据完全一样，下载批次新增 0；只换一边，最多 693 个下载过的包被误标「内容有更新」。

## Notes

- Changed files：`module/channel_library_workflow.py`、`scripts/fix_published_time.py`、`tests/test_fix_published_time.py`、`tests/module/test_channel_library_workflow.py`、`docs/deployment-rn.md`、`docs/web-control-console.md`。
- 下载目录里的日期文件夹和 `message_date` 下载过滤仍用服务器本地时间，没有动，避免改变已有路径。
- Rollback：代码和频道库必须一起退，步骤见 `docs/deployment-rn.md`。
