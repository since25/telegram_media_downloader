## What was done

用户确认「部署到 RN」后，把关键词监控自动补下新增（`4a6c2ee`）部署到 RackNerd。

- 推送：`6453d59..4a6c2ee` → `origin/master`。
- 部署前只读检查：生产目录 `/root/telegram_media_downloader`，已跟踪文件无改动，停在 `60920f4`（分离 HEAD）；
  下载器进程 1 个；网页任务全部为已完成（200 条），频道库下载批次和扫描任务均无进行中的记录；
  `.bak` 备份 2 个；磁盘剩余 14G。当时「内容已更新」状态的包共 3 个。
- 更新代码：`git fetch origin master` 后 `git merge --ff-only FETCH_HEAD`，快进到 `4a6c2ee`，保持分离 HEAD。
  依赖没有变化，未执行 pip 安装；服务器 `config.yaml` 未修改。
- 运行 `TMD_CONFIRM_DEPLOY=YES ./scripts/deploy_rn.sh`：2026-11-30 19:51:51 EST 开始，19:51:59 EST 脚本结束，
  19:52:09 EST 日志出现「成功启动」。

## Testing

部署脚本输出：

- `channel_library.sqlite3: integrity_check=ok`
- `web_tasks.sqlite3: integrity_check=ok`
- `resource_bot.sqlite3: integrity_check=ok`
- `Deployment checks passed; retained backups: 2`

发布后检查：

- 服务：`active`，MainPID 1706321，`NRestarts=0`，下载器进程 1 个。
- 运行代码：`4a6c2ee`。
- 本机 `http://127.0.0.1/healthz` → 200；公网 `https://tgdn.wyichuan.cc/login` → 200。
- 启动日志（journald，自 19:51:50 起）：traceback / exception / error 0 行。
- 磁盘：24G，已用 8.7G（39%）。

保留的备份（`.bak`，共 2 个）：

- `backups/deploy-20261201T005151Z-4a6c2ee.bak`（本次，约 198M）
- `backups/deploy-20261130T144108Z-60920f4.bak`（上一次，约 198M）

`backups/deploy-20261117T130828Z-d45a076.bak` 已由脚本轮换删除。

未验证：

- 自动补下要等下一轮增量扫描完成后才会触发，线上还没看到实际的补下批次。

## Notes

- 部署前 `temp/` 下留有一个空目录（无文件，12K），创建于 09:46，不是本次部署产生的，未处理。

Changed files:

- `progress/2026-11-30-deploy-keyword-monitor-incremental.md`

Rollback:

- 代码回滚点：`60920f4`（本次部署前服务器所在提交；`pre-deploy-commit.txt` 里记的是部署后的 `4a6c2ee`）。
- 本次没有改数据库结构，回退代码后旧代码可直接使用当前数据库。
- 如需恢复运行时文件：停服务后从 `backups/deploy-20261201T005151Z-4a6c2ee.bak` 恢复，按 `docs/deployment-rn.md` 执行；
  不得在服务运行时覆盖。
