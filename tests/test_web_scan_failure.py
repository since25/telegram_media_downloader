"""Web 链接在解析阶段（建任务之前）失败时，必须留下一条可见的失败任务记录。"""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest import mock

import pytest

import module.web as web
from module.comment_workflow import (
    build_comment_workflow_request,
    build_message_package_workflow_request,
)
from module.task_state import (
    TaskStateStore,
    TaskStatus,
    get_task_store,
    reset_task_store_for_tests,
)


class _FakeGate:
    @asynccontextmanager
    async def download_permit(self):
        yield


@pytest.fixture(autouse=True)
def isolated_store(monkeypatch):
    reset_task_store_for_tests(TaskStateStore())
    monkeypatch.setattr(web, "get_telegram_activity_gate", lambda: _FakeGate())
    yield
    with web._prescan_lock:
        web._active_web_prescan_task_id = None
    reset_task_store_for_tests(TaskStateStore())


def _failing_client(message="CHANNEL_PRIVATE"):
    client = mock.Mock()
    client.get_chat = mock.AsyncMock(side_effect=RuntimeError(message))
    return client


def _assert_failed_web_task(task_id, task_type, workflow_type, title, error):
    task = get_task_store().get_task(task_id)
    assert task is not None, "解析阶段失败也必须留下任务记录"
    assert task.source == "web"
    assert task.task_type == task_type
    assert task.title == title
    assert task.status == TaskStatus.FAILED
    assert task.error == error
    assert task.workflow.workflow_type == workflow_type
    assert task.workflow.status == TaskStatus.FAILED
    assert task.workflow.error == error
    assert task_id not in web._scanning_web_task_nodes
    listed = {item["task_id"]: item for item in get_task_store().serialize_tasks()}
    assert listed[task_id]["status"] == TaskStatus.FAILED


def test_package_link_resolve_failure_records_failed_task():
    request = build_message_package_workflow_request("https://t.me/demo_channel/99")

    asyncio.run(
        web._run_web_package_task(
            mock.Mock(), _failing_client(), "web-fail-package", request
        )
    )

    _assert_failed_web_task(
        "web-fail-package",
        "package",
        "message_package",
        "demo_channel/99",
        "CHANNEL_PRIVATE",
    )


def test_comment_link_resolve_failure_records_failed_task():
    request = build_comment_workflow_request(
        "https://t.me/demo_channel/99?comment=101"
    )

    asyncio.run(
        web._run_web_comment_task(
            mock.Mock(), _failing_client(), "web-fail-comment", request
        )
    )

    _assert_failed_web_task(
        "web-fail-comment",
        "comment",
        "comment",
        "demo_channel/99?comment=101",
        "CHANNEL_PRIVATE",
    )


def test_prescan_link_resolve_failure_records_failed_task():
    request = build_message_package_workflow_request("https://t.me/demo_channel/99")

    asyncio.run(
        web._run_web_prescan_task(
            mock.Mock(),
            _failing_client(),
            "web-fail-prescan",
            request,
            web._prescan_limits_from_payload({}),
        )
    )

    _assert_failed_web_task(
        "web-fail-prescan",
        "prescan",
        "prescan",
        "Prescan demo_channel/99",
        "CHANNEL_PRIVATE",
    )
    assert web._active_web_prescan_task_id is None


def test_prescan_slot_busy_records_failed_task():
    request = build_message_package_workflow_request("https://t.me/demo_channel/99")
    with web._prescan_lock:
        web._active_web_prescan_task_id = "web-other-prescan"
    client = _failing_client()

    asyncio.run(
        web._run_web_prescan_task(
            mock.Mock(),
            client,
            "web-slot-busy",
            request,
            web._prescan_limits_from_payload({}),
        )
    )

    _assert_failed_web_task(
        "web-slot-busy",
        "prescan",
        "prescan",
        "Prescan demo_channel/99",
        "another web prescan is already running",
    )
    client.get_chat.assert_not_called()
    assert web._active_web_prescan_task_id == "web-other-prescan"


def test_failure_after_task_created_keeps_resolved_title():
    """建任务之后的失败仍走原来的更新路径，不覆盖已解析出的标题。"""
    request = build_message_package_workflow_request("https://t.me/demo_channel/99")
    client = mock.Mock()
    client.get_chat = mock.AsyncMock(
        return_value=SimpleNamespace(username="resolved", title="T", id=-100123)
    )
    operations = mock.Mock()
    operations.scan_message_package = mock.AsyncMock(
        side_effect=RuntimeError("FLOOD_WAIT")
    )

    with mock.patch.object(web, "_get_download_operations", return_value=operations):
        asyncio.run(
            web._run_web_package_task(mock.Mock(), client, "web-fail-late", request)
        )

    task = get_task_store().get_task("web-fail-late")
    assert task.title == "resolved/99"
    assert task.chat_id == -100123
    assert task.status == TaskStatus.FAILED
    assert task.error == "FLOOD_WAIT"
