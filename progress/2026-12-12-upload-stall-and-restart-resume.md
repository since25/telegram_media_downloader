# 上传不再按总时长中断，重启后没传完的文件接着传

## What was done

- 上传只在连续 10 分钟没有新进度时才中断，不再满 1 小时就掐断（18x ISSUE-165）。
- 先用临时名 `.tgmd-*.part` 上传，传完再改成正式名并核对大小；失败或取消只删自己的临时文件。云盘上不会再出现顶着正式名的半个文件。
- 开了「上传后删本地」时，整包下载遇到本地已有的完整文件直接上传，不再跳过并记成已完成（18x ISSUE-156、本项目 ISSUE-005）。
- 合入主分支的讨论组检查 `e36a8b6`。

## Testing

- Spark 全量：1033 passed, 1 skipped。
- 用 rclone 1.60.1（和 RN 同版本）接测试 WebDAV 实测：慢速上传不中断；服务器卡住时中断并清掉临时文件；上传中强行结束后重传成功；不同内容的同名文件不覆盖。
- 没有在 RN 的真实云盘上试过改名。

## Notes

- 尚未部署。上线后先传一个小文件，确认云盘支持改名，再放开任务。
- 配置 `upload_drive.upload_timeout_sec` 的含义改为「多久没进度算卡住」，默认 600；RN 没有设置这一项，会直接用默认值。
- 每个文件多两次云盘请求（传前检查、传后改名），小文件很多的包会慢一些。
- 以前已经留在云盘上的半个文件不会自动处理：大小不一致时不覆盖，仍算上传失败。
- Changed files：`module/cloud_drive.py`、`module/channel_library_service.py`、`config.example.yaml`、`docs/web-control-console.md`、测试、本记录。
- Rollback：还原本次提交并重启；没有数据库变更。残留的 `.tgmd-*.part` 可以直接删。
