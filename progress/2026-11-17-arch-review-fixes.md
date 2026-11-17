## What was done

2026-11-17 对 `master @ 49109cf` 做了一轮前后端架构与代码逻辑审核，发现 13 个问题（高 3、中 5、低 5）。
用户要求全部修复：由 5 个 Opus 5.5 子代理分两批实现（第一批 4 组并行、文件互不重叠；第二批 Web 接口层），
主会话负责出计划、逐行审核、退回返工和最终验证。本日志随修复一并提交到本地 `master`，**未推送、未部署**。

### 高

1. **全局暂停被看门狗误判为卡死**：暂停超过 10 分钟，正在下载的文件被取消重下，约 30 分钟后判失败。
   修复：暂停等待期间每秒刷新进度心跳（`TransferProgressTracker.touch`），暂停多久都不算卡死；
   非暂停时的真实卡死检测不变。
2. **预扫描任务的“开始”可重复提交**：同一任务被重复排入下载。
   修复：`confirm_task` 在同一临界区内完成“检查已确认 + 置标记”，重复确认返回 409；前端请求期间禁用按钮。
3. **文件完成路径的状态回写随任务规模平方放大**：每完成一个文件就把整任务所有文件重写一遍。
   修复：`snapshot_node` 全量模式只回写库里状态与内存不一致的文件，最后按文件状态重算一次任务计数
   （新增 `TaskStateStore.refresh_task_counts`）。入口层只记在节点上的失败/跳过仍会落库。

### 中

4. **链接在解析阶段失败时错误丢失**：接口已回 202，任务却不出现。
   修复：三条扫描入口和预扫描抢槽失败分支在任务不存在时补建一条失败记录（`_mark_web_task_failed`）。
5. **频道进度按列表位置写回配置**：频道有增删或重复时会写到别的频道上，或 IndexError。
   修复：`_update_config_locked` 按 `chat_id` 匹配 `config["chat"]` 与 `app_data["chat"]`，找不到时追加；
   遍历前对活字典取快照。
6. **进度只在正常退出时保存**：修复为每个配置频道本轮完成时在主循环里立即落盘一次（不新增定时器）。
7. **登录/MCP 限流按连接地址计数**：新增默认关闭的 `web_trusted_proxy_count`（默认 0，行为不变）；
   大于 0 时取 `X-Forwarded-For` 从右数第 N 个地址。文档写明：源站可被直连时必须保持 0。
8. **网页设置可改 rclone 程序路径和保存目录**：`upload_drive.rclone_path` 改为网页只读（只接受与生效值相同的回传）；
   `save_path` 修改时必须是非根目录、不含 `..` 的绝对路径，原值可原样保存。

### 低

9. **“上传前压缩”覆盖文件**：源文件本身是 .zip 时不再二次压缩；压缩目标已存在时拒绝覆盖（独占创建）；
   临时压缩包在任何退出路径上清理。
10. **频道名为 `..` / `.` 时文件落到保存目录外**：`validate_title` 把只由点和空格组成的名字整体替换为下划线。
11. **网盘已有同名文件时跳过上传却算成功**：`rclone copy` 成功后用 `rclone lsjson <远端文件>` 核对远端同名文件大小
    （不依赖 `--stat`，文件名按 NFC 归一化比较），不一致或无法确认时按上传失败处理，本地保留；不覆盖远端。
12. **上传被取消时 rclone 子进程不回收**：取消或异常退出时 kill 并等待回收后原样抛出；顺带修正超时日志占位符。
13. **机器人待确认会话不过期**：四类待确认字典的条目超过 60 分钟由既有 3 秒周期循环清扫。

### 用户可感知的行为变化

- 机器人里等待确认的任务超过 1 小时自动作废，旧按钮提示“任务已过期”。
- 任务列表里未开始的文件保持“排队中”（以前会在第一个文件完成后被错标成“下载中”）。
- 上传成功判定变严：每个文件多一次远端核对；核对不上算上传失败并保留本地文件。
- 设置页 rclone 路径只读，需在服务器 `config.yaml` 修改。
- 已确认的预扫描任务再次确认返回“已确认”；解析失败的链接在任务列表里显示为失败并带原因。

## Testing

- 修复前基线：`.venv/bin/python -m pytest tests/ -q -p no:cacheprovider` → 858 passed, 1 skipped。
- 第一批检查点：909 passed, 1 skipped。
- 最终全量：**938 passed, 1 skipped, 0 failed**（新增 80 个回归测试）。
- 审核阶段的复现脚本（临时文件，不入库）修复前后对比：
  - 暂停 + 看门狗：修复前 3 次重试后 `FailedDownload`；修复后一直等待，不再判失败。
  - 预扫描连续确认 3 次：修复前 `[200, 200, 200]` 排 3 次；修复后 `[200, 409, 409]` 排 1 次。
  - 解析阶段失败：修复前任务库无记录；修复后有失败记录。
  - 单次完成回写（N=1000）：修复前 1.82 秒、1000 次文件级写入；修复后 0.01 秒、0 次。
  - 压缩 .zip 源文件：修复前 100116 字节变 246 字节；修复后字节不变。
  - 频道名 `..`：修复前路径越出保存根目录；修复后清洗为 `__`，留在根目录内。
- `rclone lsjson` 输出格式在本机 rclone v1.74.0 的本地目录上核实：路径是文件时返回单项数组，
  同名目录返回 `[]`，不存在时退出码非 0。
- `mypy`（11 个改动的运行时模块）：HEAD 与工作区各 1 条既有错误，无新增。
- `git diff --check` 通过。
- 设置页只读输入框用真实样式表静态渲染看过显示效果；未在真实浏览器里操作。

未验证：

- 没有在真实 Telegram 上做长时间暂停实测；没有对真实网盘执行过上传或远端核对。
- **生产服务器的 rclone 版本未知**。部署前需在服务器上只读执行一次
  `rclone lsjson <远端目录>/<一个已存在的文件>`，确认返回单项数组；否则所有上传都会被判失败。
- 前端两处改动（按钮禁用、只读输入框）只有静态断言，没有浏览器交互测试。

## Notes

Changed files:

- `module/download_stat.py`、`module/transfer_progress.py`、`module/task_state.py`
- `module/app.py`、`module/download_entry.py`、`utils/format.py`
- `module/cloud_drive.py`
- `module/bot.py`
- `module/web.py`、`module/web_auth.py`、`module/mcp_control.py`
- `module/templates/index.html`、`module/static/css/index.css`
- `config.example.yaml`
- `docs/download-throughput-recovery.md`、`docs/web-control-console.md`、`docs/mcp-control.md`、
  `docs/arch-review-followup-2026-08-31.md`
- 测试（修改）：`tests/module/test_app.py`、`tests/module/test_cloud_drive.py`、`tests/module/test_task_page_ui.py`、
  `tests/module/test_transfer_progress.py`、`tests/module/test_upload_deletion_boundary.py`、`tests/module/test_web.py`、
  `tests/test_media_downloader.py`、`tests/test_web_prescan_retention.py`、`tests/test_web_upload_progress.py`、
  `tests/utils/test_format.py`
- 测试（新增）：`tests/module/test_bot_pending_expiry.py`、`tests/module/test_download_completion_cost.py`、
  `tests/module/test_download_pause_watchdog.py`、`tests/module/test_progress_checkpoint.py`、
  `tests/test_web_rate_limit_proxy.py`、`tests/test_web_scan_failure.py`
- `progress/2026-11-17-arch-review-fixes.md`

实现过程中发现、本轮未处理的相邻问题：

- 机器人：评论/资源包回调的“已过期、取消、无效”分支编辑消息时没有 try；周期循环里 `remove_task_node`
  用不带默认值的 `pop`，抛 KeyError 会让循环退出。
- 配置：`ids_to_retry` 含重复 id 时 `unfinished_ids.remove` 会抛 KeyError；`config["chat"]` 显式为 `None` 时追加失败；
  机器人运行中追加的任务不走频道进度落盘。
- 上传：压缩在事件循环线程上同步执行；压缩包内部存的是完整绝对路径；取消后的回收等待没有 shield。
- 任务状态：`remove_active_task_node` 仍在事件循环线程上同步执行（写入已降到常数，内存克隆仍是 O(N)）。
- Web：预扫描提交的抢槽/释放存在竞态（现在会留下失败记录）；`get_chat` 完成前点取消不生效；
  MCP 同一幂等键在批次完成后重复提交会再调度一次，效果未核实。
- `validate_title` 不处理 `\r`、`\t` 等控制字符。

Rollback:

- 回退包含本日志的这次提交即可回到 `49109cf` 的状态（提交前的上一个版本）。
- 无数据库结构变更，无配置迁移；新增配置项 `web_trusted_proxy_count` 缺省为 0。
