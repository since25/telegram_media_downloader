# 统一远程测试脚本

## What was done

- 新增 `scripts/remote-test.sh`：同步当前工作区到测试机跑 pytest，选机听 `pick-test-host`，
  Spark 上先占锁、整趟限内存 4 GiB；说明见 `docs/remote-testing.md`，`AGENTS.md` 加一行指向。
- 默认串行。并行会偶发失败：`tests/test_media_downloader.py` 和 `tests/module/test_app.py`
  在同一目录删写同名的 `config_test.yaml`。未改测试。
- Python 用 micromamba 的 3.11（ubuntu-wg 系统 Python 的 SQLite 3.37 缺 `unixepoch()`）。
- Spark（ARM）远端临时副本里把 `PyTgCrypto==1.2.6` 换成 `1.2.12`，仓库依赖文件不变。

## Testing

全量 `pytest tests -q`。ubuntu-wg 上同时有别的测试在跑（1 分钟负载 13–45），Spark 上模型在跑，数字偏粗。
日志在对应机器的 `~/ci/telegram_media_downloader/test-host-downloader/logs/`。

| 机器 | 方式 | 结果 | pytest 耗时 | 退出码 | 日志 |
| --- | --- | --- | --- | --- | --- |
| ubuntu-wg | 串行，临时文件在 `/dev/shm` | 1179 过 1 跳过 | 81.9s（脚本全程 86s） | 0 | `20261214-233433.log` |
| ubuntu-wg | 串行，临时文件在硬盘（手工对照） | 1179 过 1 跳过 | 117.5s | 0 | `20261214-233556-disk.log` |
| ubuntu-wg | `-n 16`，内存盘 | 1179 过 1 跳过 | 20.5s | 0 | `20261214-232651.log` |
| ubuntu-wg | `-n 16`，内存盘 | 2 失败 1177 过 | 21.6s | 1 | `20261214-233758.log` |
| Spark | `-n 16`（接锁之前） | 1 失败 1178 过 | 40.1s | 1 | `20261214-232950.log` |
| Spark | 串行，拿锁，内存上限 10 GiB，重装依赖 | 1179 过 1 跳过 | 209.7s | 0 | `20261214-235608.log` |

- Spark 那趟由 `TEST_HOST_CANDIDATES=spark` 让工具自己选中；拿锁输出
  `已占用 spark：可用内存 23G，模型在跑，本趟 10G 加余量 12G 共需 22G`；内存峰值 799 MiB，`oom_kill=0`，跑完锁已不在。
- 原手写命令在 Spark 上的耗时：`spark:~/ci/tgmd/full.log` 207.0s（1163 过）、`full-b4b5.log` 204.4s（1174 过）。
- **没跑成**：定为 4 GiB 之后的全量。排队 1800 秒锁一直被其他项目占着（脚本按原样报出并放弃），没有重试。
- ubuntu-wg 中断（SIGINT）：脚本退出码 130，远端无残留进程，`/dev/shm` 无本项目目录。
- **没跑成**：Spark 上的中断验证。工具判定 Spark 太忙（负载 16.8/20），没有强行指定。
- 替代验证停 scope 和放锁的逻辑（假的锁工具，在 ubuntu-wg 上跑，发 SIGTERM）：脚本退出码 143，
  放锁时远端 scope 和 pytest 进程都已是 0，`/dev/shm` 无残留。用的是去掉 `-p OOMPolicy=continue` 的脚本临时副本：
  ubuntu-wg 的 systemd 不认这个参数；真实流程只有 Spark 会限内存，Spark 认（见上表 10 GiB 那趟）。
- 不跑测试的验证：锁被占退出码 6（真实占用，`REMOTE_TEST_WAIT=0`）；假工具返回 6、7 原样传出；
  两台都不可用退出码 3；`REMOTE_TEST_HOST` 指向不存在的主机退出码 3、指向 ubuntu-wg 生效；
  找不到工具时用 ubuntu-wg。

## Notes

Changed files:
- `scripts/remote-test.sh`
- `docs/remote-testing.md`
- `AGENTS.md`
- `progress/2026-12-15-remote-test-script.md`

Rollback: 还原本次提交；远端只需删 `~/ci/telegram_media_downloader/`。
