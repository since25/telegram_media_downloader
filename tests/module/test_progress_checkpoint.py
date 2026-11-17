"""频道完成时立即落盘进度的测试（不经过关停路径）。"""
import asyncio
import os
from unittest import mock

import module.download_entry as download_entry
from module.app import Application, ChatDownloadConfig, DownloadStatus


def _make_app(tmp_path) -> Application:
    app = Application(
        os.path.join(tmp_path, "config.yaml"),
        os.path.join(tmp_path, "data.yaml"),
    )
    app.config = {
        "api_id": 1,
        "api_hash": "hash",
        "media_types": [],
        "file_formats": {},
        "chat": [
            {"chat_id": 111, "last_read_message_id": 5},
            {"chat_id": 222, "last_read_message_id": 7},
        ],
    }
    app.app_data = {}
    app.bot_token = None
    for chat_id in (111, 222):
        app.chat_download_config[chat_id] = ChatDownloadConfig()
    return app


def _finish_chat(chat: ChatDownloadConfig, last_message_id: int, failed_id: int):
    chat.need_check = True
    chat.total_task = 2
    chat.finish_task = 2
    chat.last_read_message_id = last_message_id
    chat.node.download_status[last_message_id] = DownloadStatus.SuccessDownload
    chat.node.download_status[failed_id] = DownloadStatus.FailedDownload


def _load(tmp_path) -> Application:
    loaded = Application(
        os.path.join(tmp_path, "config.yaml"),
        os.path.join(tmp_path, "data.yaml"),
    )
    loaded.load_config()
    return loaded


def test_finished_chat_progress_is_saved_without_shutdown(tmp_path):
    app = _make_app(tmp_path)
    _finish_chat(app.chat_download_config[111], 50, 40)
    _finish_chat(app.chat_download_config[222], 70, 60)

    with mock.patch.object(download_entry, "app", app):
        asyncio.run(download_entry.run_until_all_task_finish())

    loaded = _load(tmp_path)
    assert loaded.chat_download_config[111].last_read_message_id == 51
    assert loaded.chat_download_config[222].last_read_message_id == 71
    assert loaded.chat_download_config[111].ids_to_retry == [40]
    assert loaded.chat_download_config[222].ids_to_retry == [60]


def test_each_chat_is_saved_once_while_loop_keeps_running(tmp_path):
    app = _make_app(tmp_path)
    app.bot_token = "token"
    iterations = 0

    async def fake_sleep(_seconds):
        nonlocal iterations
        iterations += 1
        if iterations == 2:
            # 第二轮轮询时频道 111 才完成
            _finish_chat(app.chat_download_config[111], 50, 40)
        if iterations == 5:
            app.restart_program = True

    with mock.patch.object(download_entry, "app", app), mock.patch.object(
        download_entry.asyncio, "sleep", fake_sleep
    ), mock.patch.object(app, "update_config", wraps=app.update_config) as update:
        asyncio.run(download_entry.run_until_all_task_finish())

    assert update.call_count == 1
    loaded = _load(tmp_path)
    assert loaded.chat_download_config[111].last_read_message_id == 51
    assert loaded.chat_download_config[222].last_read_message_id == 7


def test_save_failure_is_logged_and_loop_continues(tmp_path):
    app = _make_app(tmp_path)
    app.bot_token = "token"
    _finish_chat(app.chat_download_config[111], 50, 40)
    iterations = 0

    async def fake_sleep(_seconds):
        nonlocal iterations
        iterations += 1
        if iterations == 3:
            app.restart_program = True

    with mock.patch.object(download_entry, "app", app), mock.patch.object(
        download_entry.asyncio, "sleep", fake_sleep
    ), mock.patch.object(
        app, "update_config", side_effect=OSError("disk full")
    ) as update, mock.patch.object(
        download_entry.logger, "warning"
    ) as warning:
        asyncio.run(download_entry.run_until_all_task_finish())

    assert iterations == 3
    assert update.call_count == 1
    assert any("disk full" in str(call.args[0]) for call in warning.call_args_list)
