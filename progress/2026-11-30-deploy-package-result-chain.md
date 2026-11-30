## What was done

把 2026-11-30 的资源包链路改造（`60920f4`）部署到 RackNerd，用户明确确认「提交到主分支、推送并部署」后执行。

- 推送：`d4be532..60920f4` → `origin/master`（含此前未推送的 `de59696` 目录迁移提交，只改 `.omx/state` 下两个文件）。
- 部署前只读检查：生产目录 `/root/telegram_media_downloader`，工作区无已跟踪文件改动，停在 `d45a076`（分离 HEAD）；
  网页任务、频道库下载批次、扫描任务均无进行中的记录；`.bak` 备份 2 个；磁盘剩余 14G。
- 更新代码：`git fetch origin master` 后 `git merge --ff-only FETCH_HEAD`，快进到 `60920f4`，保持分离 HEAD。
- 运行 `TMD_CONFIRM_DEPLOY=YES ./scripts/deploy_rn.sh`：2026-11-30 09:41:08 EST 开始，09:41:19 EST 服务重新进入 active，
  中断约 11 秒。
- 依赖没有变化，未执行 pip 安装；服务器 `config.yaml` 未修改。

## Testing

部署脚本输出：

- `channel_library.sqlite3: integrity_check=ok`
- `web_tasks.sqlite3: integrity_check=ok`
- `resource_bot.sqlite3: integrity_check=ok`
- `Deployment checks passed; retained backups: 2`

发布后检查：

- 服务：`systemctl is-active tg-downloader.service` → `active`；MainPID 1681369，`NRestarts=0`，
  下载器进程 1 个（`ps` 确认，无第二实例）。
- 运行代码：`60920f4`。
- 本机访问：`/healthz` 200；未登录访问 `/api/packages/counts` → 302（新路由已注册且需登录）；
  `/static/css/index.css` 已包含新样式规则。
- 公网访问：`https://tgdn.wyichuan.cc/` → 302，`/login` → 200。
- 启动日志（journald，自 09:41:00 起）：traceback / exception / error 0 行；包含启动文件对账完成、
  `Creating 4 download workers`、`成功启动`，以及本次新增的 `Backfilled file outcomes` 一行。
- 数据库（只读核对）：`channel_download_batch_packages` 已有 4 个新列；`schema_meta` 最大版本仍为 9；
  启动补记写入 200 条尝试记录（全部带保存目录），其余 2288 条因任务历史已清理保持为空；`quick_check=ok`。
- 磁盘：24G，已用 8.7G（39%）；`temp/` 文件 0 个。

保留的备份（`.bak`，共 2 个）：

- `backups/deploy-20261130T144108Z-60920f4.bak`（本次，约 198M，含 `config.yaml`、`sessions/`、三个 SQLite 库、`pre-deploy-commit.txt`）
- `backups/deploy-20261117T130828Z-d45a076.bak`（上一次，约 197M）

`backups/deploy-20261101T141810Z-4122bf0.bak` 已由脚本轮换删除。

未验证：

- 没有用口令实际登录网页看新页面（需用户自己登录确认）；页面交互只在模拟接口的离线预览里验证过。
- 新代码上线后还没有跑过真实的下载任务，「下载结束时记录去向」这条路径只有测试覆盖，线上只验证了启动补记。
- 行内的重试 / 重新下载 / 重新上传按钮没有在线上点过。

## Notes

Changed files:

- `progress/2026-11-30-deploy-package-result-chain.md`

Rollback:

- 代码回滚点：`d45a076`（本次部署前服务器所在提交；注意 `pre-deploy-commit.txt` 里记的是部署后的 `60920f4`）。
- 本次新增的 4 个数据库列可空且不提升版本号，回退代码后旧代码可直接使用当前数据库，不需要恢复数据库。
- 如需恢复运行时文件：停服务后从 `backups/deploy-20261130T144108Z-60920f4.bak` 恢复，按 `docs/deployment-rn.md` 执行；
  不得在服务运行时覆盖。
