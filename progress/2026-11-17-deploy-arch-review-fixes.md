## What was done

把 2026-11-17 架构审核的 13 项修复部署到 RackNerd（用户明确批准“推送并部署”后执行）。

- 推送：`49109cf..d45a076` → `origin/master`（`37aaa00` 修复提交 + `d45a076` 部署前核对记录）。
- 部署前只读检查：生产目录 `/root/telegram_media_downloader`，工作区无已跟踪文件改动，
  停在上次部署的 `49109cf`（分离 HEAD 状态，与上次部署后的状态一致）；`temp/` 无文件，
  网页/机器人任务、频道库下载批次、扫描任务、资源发布任务全部为终态，没有会被重启打断的工作。
- 更新代码：`git fetch origin master` 后 `git merge --ff-only FETCH_HEAD`，快进到 `d45a076`
  （36 个文件，+2560 / -80），保持分离 HEAD 状态不变。
- 运行 `TMD_CONFIRM_DEPLOY=YES ./scripts/deploy_rn.sh`：2026-11-17 08:08:28 EST 开始，08:08:37 EST 结束，
  服务中断约 9 秒。
- 依赖没有变化，未执行 pip 安装；服务器 `config.yaml` 未修改，`web_trusted_proxy_count` 未配置（默认 0）。

## Testing

部署脚本输出：

- `channel_library.sqlite3: integrity_check=ok`
- `web_tasks.sqlite3: integrity_check=ok`
- `resource_bot.sqlite3: integrity_check=ok`
- `Deployment checks passed; retained backups: 2`

发布后检查：

- 服务：`systemctl is-active tg-downloader.service` → `active`；MainPID 1096335，
  `ActiveEnterTimestamp=2026-11-17 08:08:37 EST`，`NRestarts=0`，下载器进程 1 个。
- 运行代码：`d45a076`。
- 本机访问：`/healthz` 200（首次检查即就绪），`/login` 200，`/` 302；新样式规则已由服务返回。
- 公网访问：`https://tgdn.wyichuan.cc/` → 302 到 `/login?next=%2F`；`/login` → 200。
- 启动日志（journald，自启动起 20 行）：错误/异常 0 行；包含
  `启动文件对账完成: temp_files=0, temp_dirs=0`、`Creating 4 download workers`、`成功启动`。
- 磁盘：24G，已用 6.5G（30%）；`temp/` 文件 0 个。

保留的备份（`.bak`，共 2 个，均约 197M）：

- `backups/deploy-20261117T130828Z-d45a076.bak`（本次，含 `config.yaml`、`sessions/`、三个 SQLite 库、`pre-deploy-commit.txt`）
- `backups/deploy-20261101T141810Z-4122bf0.bak`（上一次）

另有两个部署脚本出现之前的旧目录未处理：`backups/deploy-20261101-073547-466713f`、
`backups/deploy-20261101-080833-9125f81`（各约 197M，不以 `.bak` 结尾，脚本不轮换）。

未验证：

- 没有用口令实际登录网页（需用户自己登录确认）。
- 新代码上线后还没有跑过真实的下载 + 上传任务；GB 级大文件传完后的远端核对没有实测。
- 机器人收发命令没有测。

## Notes

Changed files:

- `progress/2026-11-17-deploy-arch-review-fixes.md`

Rollback:

- 代码回滚点：`49109cf87…`（本次部署前服务器所在提交；注意 `pre-deploy-commit.txt` 里记的是部署后的 `d45a076`）。
- 运行时文件：停服务后从 `backups/deploy-20261117T130828Z-d45a076.bak` 恢复需要回滚的配置、会话或数据库，
  按 `docs/deployment-rn.md` 的回滚步骤执行；不得在服务运行时覆盖。
- 本次没有数据库结构变更和配置迁移。
