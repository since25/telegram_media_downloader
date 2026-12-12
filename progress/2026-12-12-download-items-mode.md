# 资源包可以只下指定的几个文件

## What was done

- `POST /api/packages/<id>/download-batch` 增加 `mode: "items"` 和 `message_ids`，只下列出的文件，保存位置和整包下载一致。
- 每个文件记下结果，`GET /api/download-batches/<id>/results` 可以查。
- 只下几个文件时，失败不会把原来下全的包改成失败；全部补齐才变成已完成。
- 原有的 `full`、`incremental` 行为不变。

## Testing

- 新增 `tests/test_channel_library_items_mode.py` 和网页接口测试，先失败后通过。
- Spark 全量测试通过。

## Notes

- 尚未部署。启动时自动补三列：`item_scoped`、`previous_status`、`outcome`，旧数据不改。
- Changed files：`module/channel_library_store.py`、`module/channel_library_service.py`、`module/web.py`、两份文档和测试。
- Rollback：还原本次提交；多出的三列旧代码不读，不用删。
