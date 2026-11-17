"""待确认工作流会话过期清扫的测试。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import module.bot as bot_module
from module.comment_workflow import COMMENT_WORKFLOW_PREFIX, PACKAGE_WORKFLOW_PREFIX
from module.prescan_workflow import PRESCAN_WORKFLOW_PREFIX
from tests.test_common import MockMessage, MockUser

TTL = bot_module.PENDING_WORKFLOW_TTL_SECONDS
PENDING_DICT_NAMES = (
    "pending_comment_workflows",
    "pending_package_workflows",
    "pending_prescan_sessions",
    "pending_prescan_workflows",
)


def run(coroutine):
    return asyncio.run(coroutine)


class FakeClient:
    def __init__(self):
        self.edits = []
        self.sent_messages = []

    async def edit_message_text(self, chat_id, message_id, text, **kwargs):
        self.edits.append((chat_id, message_id, text))

    async def send_message(self, chat_id, text, **kwargs):
        self.sent_messages.append((chat_id, text))
        return SimpleNamespace(id=999)


def _query(data):
    return SimpleNamespace(
        data=data,
        message=MockMessage(id=10, from_user=MockUser(id=123)),
        from_user=MockUser(id=123),
    )


def test_ttl_is_sixty_minutes():
    assert TTL == 60 * 60


def test_sweep_removes_only_expired_entries_in_all_four_dicts():
    bot = bot_module.DownloadBot()
    task_node = object()
    bot.task_node = {7: task_node}
    for name in PENDING_DICT_NAMES:
        getattr(bot, name).update(
            {
                "old": {"created_at": 1000.0},
                "edge": {"created_at": 1000.0 + 1},
                "fresh": {"created_at": 1000.0 + TTL},
            }
        )

    with patch("module.bot._pending_workflow_now", return_value=1000.0 + TTL + 1):
        bot.sweep_expired_pending_workflows()

    for name in PENDING_DICT_NAMES:
        # 恰好等于存活时间的条目不过期，超过才清掉
        assert set(getattr(bot, name)) == {"edge", "fresh"}, name
    # 清扫只动待确认字典，不碰进行中的任务节点
    assert bot.task_node == {7: task_node}


def test_sweep_stamps_entries_without_created_at_then_expires_them():
    bot = bot_module.DownloadBot()
    bot.pending_comment_workflows["legacy"] = {}

    with patch("module.bot._pending_workflow_now", return_value=50.0):
        bot.sweep_expired_pending_workflows()
    assert bot.pending_comment_workflows["legacy"]["created_at"] == 50.0

    with patch("module.bot._pending_workflow_now", return_value=50.0 + TTL + 1):
        bot.sweep_expired_pending_workflows()
    assert bot.pending_comment_workflows == {}


def test_start_prescan_mode_records_created_at_from_injectable_clock():
    bot = bot_module.DownloadBot()
    client = FakeClient()
    message = MockMessage(id=5, text="/prescan", from_user=MockUser(id=123))

    with patch("module.bot._bot", new=bot), patch(
        "module.bot._pending_workflow_now", return_value=123.0
    ):
        run(bot_module.start_prescan_mode(client, message))

    assert bot.pending_prescan_sessions[123]["created_at"] == 123.0


def test_update_reply_message_sweeps_each_round_and_survives_sweep_errors():
    bot = bot_module.DownloadBot()
    bot.is_running = True
    calls = []

    def failing_sweep():
        calls.append("sweep")
        raise RuntimeError("boom")

    sleeps = []

    async def fake_sleep(_seconds):
        sleeps.append(_seconds)
        if len(sleeps) >= 2:
            bot.is_running = False

    bot.sweep_expired_pending_workflows = failing_sweep
    with patch("module.bot.asyncio.sleep", new=fake_sleep):
        run(bot.update_reply_message())

    # 清扫出错也不能让周期循环退出：两轮都执行了清扫
    assert calls == ["sweep", "sweep"]
    assert len(sleeps) == 2


def test_update_reply_message_actually_expires_pending_entries():
    bot = bot_module.DownloadBot()
    bot.is_running = True
    bot.pending_package_workflows["old"] = {"created_at": 0.0}

    async def fake_sleep(_seconds):
        bot.is_running = False

    with patch("module.bot.asyncio.sleep", new=fake_sleep), patch(
        "module.bot._pending_workflow_now", return_value=TTL + 1.0
    ):
        run(bot.update_reply_message())

    assert bot.pending_package_workflows == {}


def _expire_all(bot):
    with patch("module.bot._pending_workflow_now", return_value=10 * TTL):
        bot.sweep_expired_pending_workflows()


def test_expired_comment_workflow_button_reports_expired():
    bot = bot_module.DownloadBot()
    bot.pending_comment_workflows["tok"] = {"created_at": 0.0}
    _expire_all(bot)
    client = FakeClient()

    with patch("module.bot._bot", new=bot):
        handled = run(
            bot_module.handle_comment_workflow_callback(
                client, _query(f"{COMMENT_WORKFLOW_PREFIX}:tok:C")
            )
        )

    assert handled is True
    assert client.edits == [(123, 10, "任务已过期，请重新发送链接")]
    assert bot.task_node == {}


def test_expired_package_workflow_buttons_report_expired():
    for data in (
        f"{PACKAGE_WORKFLOW_PREFIX}:tok:C",
        f"{PACKAGE_WORKFLOW_PREFIX}:tok:{bot_module.PACKAGE_WITH_FOLLOWING_ACTION}:2",
    ):
        bot = bot_module.DownloadBot()
        bot.pending_package_workflows["tok"] = {"created_at": 0.0}
        _expire_all(bot)
        client = FakeClient()

        with patch("module.bot._bot", new=bot):
            handled = run(
                bot_module.handle_package_workflow_callback(client, _query(data))
            )

        assert handled is True, data
        assert client.edits == [(123, 10, "任务已过期，请重新发送链接")], data
        assert bot.task_node == {}


def test_expired_prescan_workflow_buttons_report_expired():
    for data in (
        f"{PRESCAN_WORKFLOW_PREFIX}:tok:toggle:1",
        f"{PRESCAN_WORKFLOW_PREFIX}:tok:page:1",
        f"{PRESCAN_WORKFLOW_PREFIX}:tok:download",
        f"{PRESCAN_WORKFLOW_PREFIX}:tok:cancel",
    ):
        bot = bot_module.DownloadBot()
        bot.pending_prescan_workflows["tok"] = {"created_at": 0.0}
        _expire_all(bot)
        client = FakeClient()

        with patch("module.bot._bot", new=bot):
            handled = run(
                bot_module.handle_prescan_workflow_callback(client, _query(data))
            )

        assert handled is True, data
        assert client.edits == [(123, 10, "预扫任务已过期，请重新开始。")], data
        assert bot.task_node == {}


def test_expired_prescan_session_no_longer_captures_links():
    bot = bot_module.DownloadBot()
    bot.pending_prescan_sessions[123] = {
        "mode": "awaiting_prescan_link",
        "created_at": 0.0,
    }
    _expire_all(bot)
    message = MockMessage(
        id=6,
        text="https://t.me/c/1298283297/126711",
        from_user=MockUser(id=123),
    )

    with patch("module.bot._bot", new=bot):
        handled = run(bot_module._handle_prescan_link_message(FakeClient(), message))

    # 预扫等待会话没有按钮；过期后链接回到普通链接处理流程
    assert handled is False
