# 本地已有文件没有上传成功记录时不再当成已完成（ISSUE-005）

## What was done

- 复现：开着云盘上传、没开「上传后删本地」时，上次上传失败的文件在整包重下时被跳过、记成完成；
  开着时，机器人和命令行发起的下载同样会跳过（它们没有「遗留文件要上传」标记）。
- 修复：`module/download_transfer.py` 在本地已有完整文件时判断是否还要上传；
  `module/task_state.py` 增加按路径查最近一次文件状态。
- 只有最近一次记录是「已上传」才跳过；没有记录的交给上传，rclone 先核对远端，同名同大小不重传。

## Testing

- `scripts/remote-test.sh tests/module/test_existing_file_upload.py`：修复前 5 败 3 过。
- 修复后连同下载、批次、生命周期相关用例 185 个全过。

## Notes

- 剩下的风险：任务记录只保留最近 200 条。记录已清掉、云盘上的文件又被移走时，重下会重新上传。
  aligo 适配器按同名判断，不比大小（原有行为）。
- Changed files：`module/download_transfer.py`、`module/task_state.py`、
  `tests/module/test_existing_file_upload.py`、`docs/web-control-console.md`。
- Rollback：`git revert` 本次提交。
