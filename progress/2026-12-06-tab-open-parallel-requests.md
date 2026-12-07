## What was done

2026-12-06 用户反馈「网页点了反应慢」，诊断后确认慢在切换标签页时请求一轮等一轮（每轮往返约 0.2 秒，
是到服务器的网络距离决定的），服务器查询本身很快（最慢约 0.15 秒）。本次只改进页时请求的发出顺序，
不改接口、不改显示内容。

1. **资源包页**：进页时不再先等令牌、再等频道列表、最后才取包列表，改为三者同时发。
   从频道库带着指定频道跳转过来时仍保持原先的先后顺序（筛选项要先就位）。
   已选频道在别处被删除导致筛选范围变化时，按新范围重取一次。
2. **频道库页**：扫描设置与频道列表同时发；首次进入时不再把同一频道的详情取两遍；
   已选中频道时详情与列表同时取；包预览用列表里已有的索引版本与详情同时取，
   版本对不上时按详情重取。
3. 令牌只有写操作需要，改为后台预取，写操作自己仍会等令牌就绪。

关键词监控页进页仍先等令牌（仅每次打开网页后的第一次进入多一轮），本次未改。

## Testing

- 页面脚本语法检查通过（`node --check`）。
- Spark 上运行页面相关测试：`tests/module/test_channel_library_web.py`、`tests/module/test_task_page_ui.py`、
  `tests/module/test_package_result_chain.py`、`tests/test_web_csrf_contract.py`、`tests/test_release_contract.py`，
  155 passed。未运行全量测试。
- 在线上页面的单个浏览器标签页内临时套用新逻辑后实测（未部署，只发读请求）：

  | 页面 | 改前 | 改后 |
  |---|---|---|
  | 资源包：包列表到达 | 约 0.89 秒（3 轮） | 约 0.28 秒（1 轮） |
  | 频道库首次进入：全部内容到达 | 约 1.41 秒（5 轮） | 约 0.59 秒（2 轮） |
  | 频道库再次进入 | 未单独测 | 约 0.51 秒（1 轮） |

  改后资源包 50 行、频道 10 行、包预览 20 行正常显示，无错误提示。
- 未验证：从频道库「查看全部」带频道跳转、已选频道被删除这两条分支只做了代码走查，没有实际操作。

## Notes

- Changed files: `module/templates/index.html`
- 尚未部署到 RN。
- Rollback: 还原 `module/templates/index.html` 中 `activateAggregatePackages`、`pollChannelLibraries`、
  `activateChannelLibrary`、`loadChannelDetail` 四个函数的改动即可，无数据和配置变更。
