# 测试改成能并行跑

## What was done

- `tests/test_media_downloader.py`、`tests/module/test_app.py` 的配置/数据文件改放临时目录，不再写仓库目录。
- `tests/utils/test_file_management.py` 的两个用例原来共用同目录同名文件，改为每个用例独立临时目录。
- `scripts/remote-test.sh` 不带参数时改为 `pytest tests -q -n 16`，`docs/remote-testing.md` 同步更新。
- 只改测试、测试脚本和文档；`pytest-xdist` 仍只装在远程测试环境。

- 后续补漏：并行时多个进程同时生成 `module/parsetab.py`（远端源码每趟清空重放），会偶发收集失败。
  `tests/conftest.py` 在主进程先生成一次再开子进程。

## Testing

- 并行全量连续 3 趟（ubuntu-wg）：每趟 1179 passed, 1 skipped；pytest 用时 17.76 / 17.95 / 17.76 秒，
  连同同步的总耗时 63（首趟）/ 22 / 21 秒。

## Notes

- Changed files: 上述 3 个测试文件、`scripts/remote-test.sh`、`docs/remote-testing.md`。
- Rollback: 回退本次提交即可。
