# 每天检查讨论组还能不能访问

## What was done

- 每天的增量扫描之后，对每个讨论组取一条已知消息，进不去的只标记那个组里的包；恢复后自动清除。
- 以前下载时发现讨论组进不去，会把整个频道记成失效：同频道其他包会被外部系统当成失效，「清理失效资源包」也会一起删。现在按来源判断。
- 超时、断线、限流不改变原来的结论。

## Testing

- 新增 `tests/module/test_source_access.py`，13 个用例先失败后通过；Spark 全量 1022 passed, 1 skipped。

## Notes

- 尚未部署。启动时自动建表 `channel_source_errors`。
- Changed files：`module/channel_library_store.py`、`module/channel_library_service.py`、`docs/web-control-console.md`、测试。
- Rollback：还原本次提交；多出的表旧代码不读。
