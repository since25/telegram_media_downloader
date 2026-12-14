# 大批量下载期间定时扫描不再整轮停掉（ISSUE-016）

## What was done

- 定时和手动的全频道清扫不再因为有没跑完的全量重扫而整轮跳过；只跳过正在扫的那个频道。
  接口的 `blocked` 字段保留，恒为 `false`；页面去掉对应提示。
- 下载在跑时，扫描每 5 分钟放行最多 10 个请求，这些请求不挡新下载开始、不取消在下的文件。
  没有下载时仍走原来的独占路径。
- `FLOOD_WAIT` 或请求超过 10 秒时作废剩余额度，限流期间和之后 5 分钟不插队。
- 增量、补扫排在全量重扫前面；全量在批次边界让位。
- 发布撞上正在下载的资源包时，下载队列不空就把任务放一边 5 分钟，不再原地等堵住其他频道。
- 同一任务内取过评论的主帖不重复取（否则评论数对不上的帖子会把每段额度耗光，任务永远做不完）。
- 定时的来源访问检查和取封面在下载进行中直接跳过，避免卡住定时循环。
- 不改数据库结构。

## Testing

- 相关用例 7 个文件（ubuntu-wg，`-n 16`）：402 passed。
- 新增：下载不断且有未完成重扫时增量扫完、额度用完让回且不挡下载、限流期间不插队、
  全量给增量让位、停机重启后续扫、发布推迟不堵其他频道、评论分多段仍能完成。
- 原“整轮跳过”“手动被挡住”的三条断言按新行为改写。
- 合并前全量（ubuntu-wg，并行）：1186 passed, 1 skipped，pytest 26.44 秒，总耗时 28 秒。

## Notes

- Changed files: `module/channel_library_service.py`、`module/channel_library_store.py`、
  `module/telegram_activity.py`、`module/templates/index.html`、`tests/module/test_channel_library_service.py`、
  `docs/web-control-console.md`、`README.md`、`README_CN.md`。
- 间隔和每段的量是 `channel_library_service.py` 里的两个常量，不是配置项。
- Rollback: 回退本次提交即可，没有数据迁移。
