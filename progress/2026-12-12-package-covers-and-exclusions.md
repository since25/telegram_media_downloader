# 资源包封面 + 「不要下载」名单（给 18x 关键词文件夹卡片用）

需求：`/Users/wangyichuan/.orca/bots/bot-8/requirements/18x-关键词文件夹卡片.md`（封面 1 + 标记「不要」）。

## What was done

- 新表 `package_covers`（封面图以 BLOB 存库，按「封面所在消息」为键）、`package_exclusions`（不要下载名单）；代码在新文件 `module/package_covers.py`，混入 `ChannelLibraryStore`。
- 封面采集 `ChannelLibraryService.collect_package_covers`：每个稳定包取第一条视频（没有视频取第一张图片）的最大缩略图；同来源的消息合并成一次请求，遇限流停、下一轮续；原因分开记（无缩略图 / 来源已删 / 暂时失败最多重试 3 次，隔 24 小时）。每天增量清扫后、手动清扫后各跑一轮（每轮最多 300 个）。
- 存量补封面：`POST /api/package-covers/backfill` 起后台任务补完所有缺封面的包（同时扫新旧包，因为采集是「缺啥补啥」）。
- 接口见 `docs/web-control-console.md`；不要下载：名单里的包创建下载批次时直接拒绝（`409 package_excluded`），关键词监控静默跳过，`GET /api/packages` 带 `excluded`。

## Testing

- 新增 `tests/module/test_package_covers.py` 42 个用例。Spark 全量：1075 passed, 1 skipped。

## Notes

- 基于未上线分支 since25/fix-18x-issues（含 8b84465、e36a8b6，均未合 master）；上线时一起带上。
- 启动时自动建 2 张新表，不升 `SCHEMA_VERSION`；旧代码不读，回退无需恢复数据库。
- 封面进数据库：每张约 10–30 KB，几千个包约几十 MB；备份已覆盖数据库。
- 上线后需要一次 `POST /api/package-covers/backfill` 补存量；需要 Telegram 会话在线。
- 已创建的批次不因加入名单而取消。
