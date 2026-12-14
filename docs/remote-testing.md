# 远程跑测试

测试统一用 `scripts/remote-test.sh`，不在本机跑。

```bash
scripts/remote-test.sh                                   # 全量
scripts/remote-test.sh tests/module/test_web.py -q       # 参数原样传给 pytest
```

本机只显示失败用例、汇总行、pytest 退出码和远端日志路径；脚本退出码就是 pytest 的退出码。

## 测试机

由 `pick-test-host` 决定：优先 ubuntu-wg，不可用时回退 Spark；本机没有这个工具时用 ubuntu-wg。
`REMOTE_TEST_HOST` 指定主机，`TEST_HOST_CANDIDATES` 改候选顺序。

| 退出码 | 含义（都表示没有开跑） |
| --- | --- |
| 3 | 两台都不可用，或指定的主机连不上 |
| 6 | 别的测试一直占着 Spark |
| 7 | Spark 内存余量一直不够 |

- **ubuntu-wg**：临时文件放内存盘 `/dev/shm` 下的独立子目录，跑完、失败、中断、断线都会删掉。
- **Spark**：开跑前用 `pick-test-host --lock` 占用整机（默认最多排队 1800 秒，`REMOTE_TEST_WAIT` 可改）。
  整趟（含装依赖）放进 systemd scope，内存上限 4 GiB、不用 swap（实测串行全量加装依赖峰值约 0.8 GiB）；脚本退出时先停掉 scope，确认停了才放锁。

## 远端环境

- 目录：`~/ci/telegram_media_downloader/<工作区目录名>/{src,venv,logs}`。同一工作区一次只跑一趟。
- Python 3.11 由 `~/.local/bin/micromamba` 装在 `~/ci/telegram_media_downloader/.python-3.11`。
  不用系统自带的：ubuntu-wg 的 SQLite 是 3.37，缺 `unixepoch()`。
- 依赖装 `requirements.txt`、`dev-requirements.txt`、`mcp-requirements.txt`，文件变化时重装。
- **与项目依赖的差异**：`PyTgCrypto==1.2.6` 没有 ARM 安装包，Spark 上换成 `1.2.12`。
  只改远端的临时副本，仓库里的依赖文件不变。
- 只同步 git 跟踪和未忽略的文件（含未提交改动），密钥、session、本地配置、数据和下载目录不传。

## 为什么默认串行

`tests/test_media_downloader.py` 和 `tests/module/test_app.py` 在当前目录删写同名的 `config_test.yaml`，
并行时偶发失败。远端装了 `pytest-xdist`（不进项目依赖），只跑不相关的部分用例时可以自己加 `-n 16`。
