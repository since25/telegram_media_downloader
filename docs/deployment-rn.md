# RN 部署约束流程

RN 磁盘空间较小，生产部署只允许使用仓库中的 `scripts/deploy_rn.sh`，或逐项执行与它相同的步骤。脚本运行在 RN 的生产 checkout 中，不负责拉取代码；执行前应先完成代码审查、测试和 fast-forward 更新。

## 发布前

1. 确认目录、分支、提交和服务名：

   ```bash
   cd /root/telegram_media_downloader
   pwd
   git status --short --branch
   git log -1 --oneline
   systemctl status tg-downloader.service --no-pager
   ```

2. 确认当前工作树没有无关修改，确认配置、会话和三个 SQLite 数据库的路径。
3. 确认备份目录中最多有两个 `.bak` 文件或目录；超过两个时先停止发布并轮换。

## 执行部署

停止服务、创建带提交号的备份、使用 SQLite backup API 复制数据库、验证每个数据库的 `PRAGMA integrity_check`、轮换旧备份、重启服务和检查服务状态：

```bash
TMD_CONFIRM_DEPLOY=YES ./scripts/deploy_rn.sh
```

脚本只打印提交、数据库完整性和服务检查结果，不打印配置内容、Token 或会话内容。备份目录命名为 `*.bak`，始终保留最新两个；新备份未完成校验时不会删除旧备份。脚本失败时会尝试恢复启动服务，但仍需人工检查 `systemctl status`。

## 一次性：修正已有的发布时间

适用于带有 `telegram_date_to_utc` 的那次发布，只做一次。频道库里原来存的是服务器美东本地时间却标成 UTC，早 4 小时（夏令时）或 5 小时（冬令时）。

**新代码和改数据必须在同一次停机里完成。** 只换其中一个，下次重扫评论时时间对不上，下载过的资源包会被标成「内容有更新」。这次不能直接跑 `scripts/deploy_rn.sh`，它备份完就会启动服务。

1. 服务照常运行时先预演（只读，不写任何东西）。要求打印「以上是预演」，并且没有「没有修改任何数据」的报错；磁盘可用空间至少是频道库的 1.5 倍（一份备份，加约四分之一的写入日志）：

   ```bash
   cd /root/telegram_media_downloader
   git status --short --branch && git fetch origin
   git show origin/master:scripts/fix_published_time.py > /tmp/fix_published_time.py
   .venv/bin/python /tmp/fix_published_time.py channel_library.sqlite3
   df -h .
   ```

2. 确认没有正在下载的任务，停服务，用部署脚本里的同一段代码备份并校验：

   ```bash
   systemctl stop tg-downloader.service
   systemctl is-active tg-downloader.service   # 必须是 inactive
   export ROOT_DIR="$PWD" BACKUP_DIR="$PWD/backups/deploy-$(date -u +%Y%m%dT%H%M%SZ)-$(git rev-parse --short HEAD).bak"
   install -d -m 700 "$BACKUP_DIR"
   cp -a config.yaml "$BACKUP_DIR/"; [ ! -d sessions ] || cp -a sessions "$BACKUP_DIR/"
   git rev-parse HEAD > "$BACKUP_DIR/pre-deploy-commit.txt"
   sed -n "/<<'PY'\$/,/^PY\$/p" scripts/deploy_rn.sh | sed '1d;$d' | .venv/bin/python -
   ```

   每个库都打印 `integrity_check=ok` 才能继续；然后按「最多两个备份」的约定删掉最旧的。

3. 改数据并校验。脚本在一个事务里完成，报错或中断都会整体退回；改过的库再跑一遍什么都不改：

   ```bash
   .venv/bin/python /tmp/fix_published_time.py channel_library.sqlite3 --apply
   .venv/bin/python -c "import sqlite3; print(sqlite3.connect('channel_library.sqlite3').execute('PRAGMA integrity_check').fetchone()[0])"
   ```

   第一条没有打印「已写入」就不要换代码，直接启动服务，旧代码配旧数据照常能用。

4. 换代码并启动，再做「发布后」的检查：

   ```bash
   git merge --ff-only origin/master
   systemctl start tg-downloader.service
   ```

改过的库把 `PRAGMA user_version` 记成 `20261214`。回滚时数据和代码也要一起退：停服务后，代码回到 `pre-deploy-commit.txt`，`channel_library.sqlite3` 从同一个备份恢复（先删掉旧的 `-wal` 和 `-shm`）；备份之后新增的扫描和下载记录会丢，所以只适合刚上线时用。以后要退别的功能，保留这次的时间改动。

## 发布后

```bash
systemctl is-active tg-downloader.service
journalctl -u tg-downloader.service --since "10 minutes ago" --no-pager
find backups -mindepth 1 -maxdepth 1 -name '*.bak' -print
```

检查启动日志没有认证、数据库、依赖或 traceback 错误；确认 Web 登录和一个小型下载任务。检查 `temp/`、`save_path` 磁盘占用和启动文件对账日志。发现备份超过两个、服务未 active、数据库校验失败或文件清理异常时，停止继续发布并保留现场。

## 回滚

停止服务后选择一个已校验的 `.bak` 目录，恢复代码到其 `pre-deploy-commit.txt` 记录的提交，并只恢复需要回滚的配置、会话或数据库。恢复后重新启动服务并执行发布后检查；不得在服务运行时覆盖 SQLite、配置或会话。
