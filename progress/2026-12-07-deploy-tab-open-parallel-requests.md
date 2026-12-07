## What was done

2026-12-07 06:21 UTC 把 `33c3828`（资源包页、频道库页进页请求并行）部署到 RN，按 `docs/deployment-rn.md`
使用 `scripts/deploy_rn.sh`。RN 检出由 `4a6c2ee` 快进到 `33c3828`，其间只多带了一个纯文档提交 `ace8b32`。

发布前只读检查：服务 active，工作树无无关修改，备份 2 个，`temp/` 下无文件，最近一次下载活动在 12-04，
磁盘可用 14G。

## Testing

- 发布前在 Spark 跑全量测试：956 passed, 1 skipped。
- 部署脚本输出：`channel_library.sqlite3`、`web_tasks.sqlite3`、`resource_bot.sqlite3` 的
  `integrity_check` 均为 ok；`Deployment checks passed; retained backups: 2`。
- 服务状态：`tg-downloader.service` active，01:21:21 EST 日志出现「成功启动」；启动后 5 分钟内日志无
  traceback / error / exception。`/healthz` 启动瞬间返回过一次 503（尚未就绪），随后为 200。
- 启动文件对账：`temp_files=0, temp_dirs=51`，对账后 `temp/` 为空。
- 线上页面复测（经域名入口，浏览器内计时）：

  | 页面 | 部署前 | 部署后 |
  |---|---|---|
  | 资源包：包列表到达 | 约 0.89 秒 | 首次约 0.51 秒，再次进入约 0.36 秒 |
  | 频道库首次进入：全部内容到达 | 约 1.41 秒 | 约 0.74 秒 |
  | 频道库再次进入 | 未单独测 | 约 0.34 秒 |

  资源包 50 行、频道 10 行、包预览 20 行正常显示，无错误提示。
- 未做：发布后的小型下载任务验证（本次只改页面脚本，未触发下载）。

## Notes

- 保留的两个备份（`/root/telegram_media_downloader/backups/`）：
  - `deploy-20261201T005151Z-4a6c2ee.bak`
  - `deploy-20261207T062059Z-33c3828.bak`（本次，三个数据库校验通过）
  - 轮换删除了 `deploy-20261130T144108Z-60920f4.bak`。
- Rollback: 停止服务后把 RN 检出恢复到 `4a6c2ee`，再启动服务；本次没有数据库、配置或会话变更，
  无需恢复备份中的数据。
- Changed files: 无代码改动（仅本记录）。
