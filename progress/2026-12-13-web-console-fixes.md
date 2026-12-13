# 网页前端问题清单 WF-01～WF-15

## What was done

- WF-01：有文件上传失败的任务记为 `completed_with_errors`；旧的 `completed` 记录不迁移但允许重传；重试接口对状态不允许的情况返回 409。
- WF-02：`/api/*`、`/get_*` 未登录返回 401 JSON；网页收到后回登录页。
- WF-03、07、08、09：定时刷新内容不变不重写；翻页后轮流重取一页；终态任务不重复取明细；任务详情可翻页；资源包页只用已生效的筛选。
- WF-04、05、06、10、11、12、13、14、15：清除筛选、手机布局、文件页分列与空态、中文报错、上传失败行的“重新下载”、中断类操作确认、隐藏发布页签、版本号与多余文字。
- WF-12 与清单的差别：频道扫描“停止”会保留进度、可继续，没有加确认。
- WF-16、深色模式、日志页、预扫描按包拆明细未做。

## Testing

- 全量测试（Spark）：改前 1076 通过、1 跳过；改后 1102 通过、1 跳过。
- 本机 127.0.0.1 临时服务（临时 SQLite、编造数据），1280 与 390 两种宽度逐条验证。

## Notes

- Changed files：`module/task_state.py`、`module/web.py`、`module/templates/index.html`、`module/templates/login.html`、`module/static/css/index.css`、`tests/`、`docs/web-control-console.md`。
- 没有改数据库表结构、扫描/调度/索引代码和 18x。
- Rollback：`git revert` 本次提交后重新部署；没有数据迁移，回退无需处理数据库。
