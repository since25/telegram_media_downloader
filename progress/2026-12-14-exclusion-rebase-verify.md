# 「不要」名单修复跟上最新主分支并复测

## What was done

- 把两个已审提交变基到 origin/master `d82de35`（任务页概况），没有冲突，代码内容与变基前逐行一致（`git range-diff` 两条都是 `=`）。
- 新提交号：`297ac32` → `0768682`，`a4b47dd` → `606ea8f`。此前两份日志里的测试数字对应变基前的基线。
- 变基前位置保留在本地备份分支 `backup/review-later-b4-b5-a4b47dd`。

## Testing

- 机器：ubuntu-wg，Python 3.11.18（自带 SQLite 3.55.0）。
- 全量：**1179 通过，1 跳过（仅限 Windows 的用例），0 失败**。
- 第一次用系统 Python 3.11 跑是 1177 通过、2 失败、1 跳过，两个都是环境问题：
  - `test_lost_marker_is_still_refused`：系统 SQLite 3.37.2 没有 `unixepoch`（3.38 起才有，仓库里只有测试用到）。
  - `test_built_wheel_contains_runtime_packages_and_web_assets`：虚拟环境缺 `wheel`。

## Notes

- 测试环境在 ubuntu-wg 的 `~/ci/tgmd-review-later/`（`src`、`python`、`venv-py311-sqlite355`），没有用 sudo，没有改系统配置。
- Changed files：只有本日志。
- Rollback：`git reset --hard backup/review-later-b4-b5-a4b47dd`（回到变基前）。
- 未合并、未推送、未上线。
