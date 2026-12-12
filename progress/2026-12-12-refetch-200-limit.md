## What was done

修复超过 200 个文件的资源包只能下到前 200 个的问题。

Telegram 单次按编号取消息最多返回 200 条，多出的编号被直接忽略。下载前 `_refetch_package_messages`
把整包编号一次发出去，第 200 个之后的文件因此全部被记成「不存在」，整包落为失败。
线上下载过的 24 个超过 200 个文件的包，全部是失败状态。

- 取整包消息改为每批最多 200 条，依次取；每批各自重试，只重发失败的那一批。
- 任何一批最终取不到，整包按原有的「取消息失败」处理，不会把没取到的当成消息不存在。
- `download_chat_task` 的失败重试列表有同样的写法，一并分批。

## Testing

- 新增 4 个测试，改代码前均失败，改后通过：428 个编号分三批取全；只重试失败的那一批；
  一批始终取不到时整包失败；重试列表分批。
- Spark 全量测试：961 passed, 1 skipped。
- 线上效果的验证见部署记录。

## Notes

- 不会自动补下以前失败的包，需要另外提交；重新提交会整包重下。
- Changed files: `module/channel_library_service.py`、`module/download_entry.py`、
  `tests/module/test_channel_library_service.py`、`tests/module/test_download_chat_task.py`、本记录。
- Rollback: 回退本提交并重启服务；没有数据库或配置变更。
