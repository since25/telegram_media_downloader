"""Static DOM and style contracts for the Web task panels."""

from pathlib import Path
import re


PROJECT_ROOT = Path(__file__).resolve().parents[2]
INDEX_TEMPLATE = PROJECT_ROOT / "module/templates/index.html"
INDEX_CSS = PROJECT_ROOT / "module/static/css/index.css"


def test_task_table_uses_five_column_information_hierarchy():
    html = INDEX_TEMPLATE.read_text(encoding="utf-8")
    table = html.split('class="table task-table"', 1)[1].split("</table>", 1)[0]
    headers = re.findall(r"<th(?:\s[^>]*)?>(.*?)</th>", table, re.S)

    assert [re.sub(r"<[^>]+>", "", item).strip() for item in headers] == [
        "任务",
        "状态",
        "进度",
        "结果",
        "操作",
    ]
    assert "task-primary" in html
    assert "task-secondary" in html
    assert "task-result-grid" in html


def test_task_panel_exposes_filter_selection_and_keyboard_row_selection():
    html = INDEX_TEMPLATE.read_text(encoding="utf-8")

    assert 'class="task-filter-group"' in html
    assert 'aria-pressed="true"' in html
    assert (
        "btn.setAttribute('aria-pressed', String(btn.dataset.filter === taskFilter))"
        in html
    )
    assert 'aria-selected="${selected}"' in html
    assert 'tabindex="0"' in html
    assert "['Enter',' '].includes(e.key)" in html


def test_failed_channel_tasks_expose_retry_action():
    html = INDEX_TEMPLATE.read_text(encoding="utf-8")

    assert 'data-act="retry"' in html
    assert "重试失败项" in html
    assert "`/api/tasks/${id}/retry`" in html


def test_task_detail_has_unified_header_and_guards_async_identity():
    html = INDEX_TEMPLATE.read_text(encoding="utf-8")

    for element_id in ("detail_status", "detail_actions", "detail_title", "detail_meta"):
        assert len(re.findall(rf'id="{element_id}"', html)) == 1
    assert "detailGeneration:0" in html
    assert "generation !== state.detailGeneration" in html
    assert "state.selectedTaskId !== task.task_id" in html
    assert "正在加载任务明细" in html
    assert "无法加载任务明细" in html
    assert "taskPolling:false" in html
    assert "detailRequestTaskId:null" in html
    assert "if (state.taskPolling) return" in html
    assert "showLoading:false" in html
    assert "task.task_type === 'channel_library'" in html
    assert "`/api/tasks/${task.task_id}/packages?page=${page}&page_size=50`" in html
    assert "`/api/tasks/${task.task_id}/files?page=${page}&page_size=50`" in html
    assert "const processed = Number(t.processed_count)" in html
    assert "task-package-title" in html
    assert "escapeHtml(p.title||'未命名资源包')" in html
    assert "restart_interrupted:'服务重启，任务未自动恢复'" in html
    assert 'class="task-detail-error"' in html
    assert "renderDetail(t); pollTasks();" not in html


def test_task_list_pages_and_detail_opens_as_fixed_side_panel():
    html = INDEX_TEMPLATE.read_text(encoding="utf-8")
    css = INDEX_CSS.read_text(encoding="utf-8")

    assert "const TASK_PAGE = 20" in html
    assert 'id="task_more"' in html
    assert 'id="detail_close"' in html
    panel = re.search(r"\n\.task-detail-panel \{([^}]*)\}", css).group(1)
    assert "position: fixed" in panel
    assert "overflow-y: auto" in panel
    assert ".task-detail-panel[hidden] { display: none; }" in css


def test_task_panel_styles_are_scoped_and_responsive():
    css = INDEX_CSS.read_text(encoding="utf-8")

    for selector in (
        ".task-panel-header",
        ".task-table",
        ".task-primary",
        ".task-secondary",
        ".task-result-grid",
        ".task-detail-header",
        ".task-detail-meta",
        ".task-current-file",
    ):
        assert selector in css
    assert '.task-table tbody tr[aria-selected="true"]' in css
    assert "min-width: 820px" in css


def test_resource_delivery_has_independent_publish_page():
    html = INDEX_TEMPLATE.read_text(encoding="utf-8")
    css = INDEX_CSS.read_text(encoding="utf-8")

    assert 'data-tab="publishing"' in html
    assert 'id="tab_publishing"' in html
    assert 'id="resource_delivery_rows"' in html
    assert "下载中 ${downloaded}/${total}" in html
    assert "上传中 ${uploaded}/${total}" in html
    assert "/api/resource-deliveries?page=1&page_size=100" in html
    assert "state.timers.publishing = setInterval(pollResourceDeliveries, 1000)" in html
    assert "/api/resource-deliveries/clear-terminal" in html
    assert ".resource-delivery-table" in css


def test_console_hides_delivery_panel_when_backend_reports_disabled():
    html = INDEX_TEMPLATE.read_text(encoding="utf-8")

    assert "payload.disabled" in html
    assert "state.resourceDelivery.disabled" in html


def test_prescan_confirm_button_is_disabled_while_request_is_pending():
    html = INDEX_TEMPLATE.read_text(encoding="utf-8")
    confirm_branch = html.split("if (a==='confirm'){", 1)[1].split("return renderDetail", 1)[0]

    assert "if (c.disabled) return;" in confirm_branch
    assert "c.disabled = true;" in confirm_branch
    assert "finally { c.disabled = false; }" in confirm_branch
    # 任务行“开始”按钮走 runTaskAction，请求期间同样禁用
    run_task_action = html.split("async function runTaskAction(button){", 1)[1].split(
        "return pollTasks();", 1
    )[0]
    assert "button.disabled = true;" in run_task_action


def test_settings_rclone_path_is_read_only_with_server_config_hint():
    html = INDEX_TEMPLATE.read_text(encoding="utf-8")
    rclone_input = re.search(r'<input[^>]*id="rclone_path"[^>]*>', html).group(0)

    assert "readonly" in rclone_input
    assert "style=" not in rclone_input
    hint = re.search(r'<div id="rclone_path_hint"[^>]*>', html).group(0)
    assert 'class="text-muted"' in hint
    assert "color" not in hint
    assert "需在服务器的 config.yaml 中修改" in html
    css = INDEX_CSS.read_text(encoding="utf-8")
    readonly_rule = re.search(r"\.input\[readonly\]\s*\{([^}]*)\}", css).group(1)
    assert "cursor: not-allowed" in readonly_rule
    assert re.search(
        r"\.input\[readonly\]:hover\s*\{\s*border-color:\s*var\(--color-divider\)",
        css,
    )
