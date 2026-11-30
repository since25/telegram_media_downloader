## What was done

2026-11-30 梳理「频道 → 资源包 → 下载」链路后，用户确认实现第 1 步（资源包页改造）和第 2 步（去向记到资源包上），
第 3 步（贴链接归并、按包排队）按线上实测数据不做：最近 200 个任务全部来自频道库，2467 次下载里 2464 次是单包。

### 第 1 步：资源包页一眼看全

1. **「失败」拆成具体结果**。新增派生字段 `download_result`，把 `failed` 按最近一次下载尝试拆成
   缺文件 / 下载失败 / 磁盘放不下 / 上传失败 / 源已删除。结果取自持久的批次记录，任务历史清理后仍准确。
   `current_download_status` 原样保留，外部集成和 MCP 不受影响。
2. **每种结果配一个行内动作**。下载、重试、重新下载、补下新增都是为这一个包新建单包下载，不依赖旧任务；
   「重新上传」只在任务记录还在时出现，沿用任务级上传重试；源已删除没有动作。
   单包下载接口新增可选 `redownload`，以前成功过的包需页面确认后才重下。
3. **顶部状态计数**（全部 / 未下载 / 已完成 / 需要处理，排队和下载中非零时出现），点数字即筛选；
   新接口 `GET /api/packages/counts`。筛选新增「编号」和细分状态。
4. **三页互跳**。资源包行的来源频道、任务号可点；任务详情和关键词命中记录里的资源包名可点；
   频道页「可用资源包」可点并新增「需要处理」。任务页只列最近 100 个任务，点到更早但仍保留的任务时
   用 `GET /api/task-dashboard?include=<task_id>` 带进列表。
5. **定时刷新不再收起已展开的行**（原先每 5 秒刷新会清空展开状态）。

### 第 2 步：去向记在资源包上

6. 每次下载结束时把这次尝试的保存目录（保存根目录下的相对路径，网盘同路径）和成功 / 已上传 / 失败文件数
   写到 `channel_download_batch_packages` 新增的 4 个可空列上；上传重试成功后刷新。
   记录失败只写日志，不影响下载。只记录保存根目录之内的相对路径，不含 `remote_dir`。
7. 启动时为「任务记录还在但尚未记录」的历史尝试补记一次；任务已被清理的历史尝试保持为空。
8. 资源包页展开行显示目录、文件结果、发布次数（来自发布库中已完成的交付数）。
9. `TaskStateStore` 新增 `has_task`、`get_files`，避免为了查存在性或几个文件而克隆整个任务。

## Testing

- 测试在 Spark 测试机运行（本机被全局钩子拦截）：同步到 `spark:~/ci/tgmd/src`，
  `../venv/bin/python -m pytest tests -q -p no:cacheprovider`。
- 改动前受影响模块基线：319 passed。
- 最终全量：**954 passed, 1 skipped, 0 failed**（原 938，新增 16 个，全部在
  `tests/module/test_package_result_chain.py`）。日志：`xiaowangdeai:/home/wang/ci/tgmd/full.log`。
- 页面用真实模板 + 真实样式 + 模拟接口的离线预览验证：计数筛选、缺文件重下的二次确认、重新上传、
  去向显示、资源包 ↔ 任务（含不在默认列表里的较早任务）↔ 频道互跳均通过，控制台无报错。
  这是模拟接口下的验证，不是对真实服务的端到端验证。

## Notes

- 数据库：4 个新列均可空、启动时幂等补列，**不提升 `SCHEMA_VERSION`**；旧代码可直接读同一数据库，
  回退代码不需要恢复数据库。
- 已知限制：缺文件的包只能整包重下（缺哪些文件的记录随任务清理而丢失）；上传失败且任务记录已清理的包
  没有行内动作；发布次数在清空发布历史后归零；历史上任务已清理的下载没有去向记录。
- 未处理的发现：线上 5 个「上传失败」的包里至少 2 个对应任务显示为已完成，原因未查。

### Changed files

- `module/channel_library_store.py`：细分结果 SQL、筛选字段、计数、去向列与读写方法、频道概览计数
- `module/channel_library_service.py`：下载结束记录去向、启动补记
- `module/task_state.py`：`has_task`、`get_files`
- `module/resource_bot_store.py`：`count_completed_deliveries`
- `module/web.py`：`/api/packages` 新字段与筛选、`/api/packages/counts`、单包下载 `redownload`、任务列表 `include`
- `module/templates/index.html`、`module/static/css/index.css`：资源包页、任务页、频道页、关键词页
- `tests/module/test_package_result_chain.py`（新增）、`tests/module/test_channel_library_web.py`（一条断言随页面契约更新）
- `docs/web-control-console.md`

### Rollback

回退本次提交即可；新增列留在数据库中不影响旧代码。部署回退按 `docs/deployment-rn.md`，
回滚点见同日部署记录。
