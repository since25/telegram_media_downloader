"""test app"""

import asyncio
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import module.app
from module.app import Application, ChatDownloadConfig, CloudDrive, DownloadStatus

sys.path.append("..")  # Adds higher directory to python modules path.


def test_channel_library_config_is_clamped():
    app = Application("", "")
    app.assign_config(
        {
            "api_id": "",
            "api_hash": "",
            "media_types": [],
            "file_formats": {},
            "channel_library": {
                "full_scan_batch_size": 999,
                "full_scan_delay_min_sec": 0,
                "incremental_scan_delay_min_sec": 0,
                "incremental_scan_cron": "*/15 * * * *",
                "incremental_scan_timezone": "Asia/Shanghai",
            },
        }
    )

    assert app.channel_library_config.full_scan_batch_size == 100
    assert app.channel_library_config.full_scan_delay_min_sec == 2.0
    assert app.channel_library_config.incremental_scan_delay_min_sec == 0.5
    assert not hasattr(app.channel_library_config, "incremental_scan_cron")
    assert not hasattr(app.channel_library_config, "incremental_scan_timezone")


def test_resource_bot_token_defaults_empty():
    app = Application("", "")

    assert app.resource_bot_token == ""
    assert app.resource_staging_chat_id == 0


def test_resource_bot_token_loads_from_config():
    app = Application("", "")

    app.assign_config(
        {
            "api_id": "",
            "api_hash": "",
            "bot_token": "admin-token",
            "resource_bot_token": "resource-token",
            "resource_staging_chat_id": -1009,
            "media_types": [],
            "file_formats": {},
        }
    )

    assert app.bot_token == "admin-token"
    assert app.resource_bot_token == "resource-token"
    assert app.resource_staging_chat_id == -1009


def _trusted_proxy_app(extra: dict) -> Application:
    app = Application("", "")
    app.assign_config(
        {"api_id": "", "api_hash": "", "media_types": [], "file_formats": {}, **extra}
    )
    return app


def test_web_trusted_proxy_count_defaults_to_zero():
    assert Application("", "").web_trusted_proxy_count == 0
    assert _trusted_proxy_app({}).web_trusted_proxy_count == 0


def test_web_trusted_proxy_count_loads_non_negative_integer():
    assert (
        _trusted_proxy_app({"web_trusted_proxy_count": 2}).web_trusted_proxy_count
        == 2
    )


def test_web_trusted_proxy_count_invalid_values_fall_back_to_zero():
    for value in (-1, "1", 1.5, True, None):
        with mock.patch.object(module.app.logger, "warning") as warning:
            app = _trusted_proxy_app({"web_trusted_proxy_count": value})
        assert app.web_trusted_proxy_count == 0, value
        assert any(
            "web_trusted_proxy_count" in str(call.args[0])
            for call in warning.call_args_list
        ), value


def test_aligo_upload_passes_callable_to_application_executor(monkeypatch):
    app = Application("", "")
    app.cloud_drive_config.enable_upload_file = True
    app.cloud_drive_config.upload_adapter = "aligo"
    calls = []

    def fake_aligo_upload(*args):
        calls.append(args)
        return True

    async def fake_run_in_executor(executor, function):
        assert executor is app.executor
        assert callable(function)
        return function()

    monkeypatch.setattr(CloudDrive, "aligo_upload_file", fake_aligo_upload)
    monkeypatch.setattr(app.loop, "run_in_executor", fake_run_in_executor)
    try:
        result = app.loop.run_until_complete(app.upload_file("/tmp/source.bin"))
    finally:
        app.executor.shutdown(wait=True)
        app.loop.close()

    assert result is True
    assert calls == [(app.cloud_drive_config, app.save_path, "/tmp/source.bin")]


def test_runtime_resources_close_executor_and_loop_once():
    app = Application("", "")
    app.executor.shutdown(wait=True)
    app.loop.close()
    calls = []

    class RecordingExecutor:
        def shutdown(self, **kwargs):
            calls.append(("executor.shutdown", kwargs))

    class RecordingLoop:
        def is_closed(self):
            return False

        def close(self):
            calls.append(("loop.close", {}))

    app.executor = RecordingExecutor()
    app.loop = RecordingLoop()

    app.close_runtime_resources()
    app.close_runtime_resources()

    assert calls == [
        (
            "executor.shutdown",
            {"wait": True, "cancel_futures": True},
        ),
        ("loop.close", {}),
    ]


class AppTestCase(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        config_test = os.path.join(os.path.abspath("."), "config_test.yaml")
        data_test = os.path.join(os.path.abspath("."), "data_test.yaml")
        if os.path.exists(config_test):
            os.remove(config_test)
        if os.path.exists(data_test):
            os.remove(data_test)

    def test_app(self):
        app = Application("", "")
        self.assertEqual(app.save_path, os.path.join(os.path.abspath("."), "downloads"))
        self.assertEqual(app.proxy, {})
        self.assertEqual(app.restart_program, False)

        app.chat_download_config[123] = ChatDownloadConfig()
        app.chat_download_config[123].last_read_message_id = 13
        app.chat_download_config[123].node.download_status[
            6
        ] = DownloadStatus.Downloading
        app.chat_download_config[123].ids_to_retry.append(7)
        # download success
        app.chat_download_config[123].node.download_status[
            8
        ] = DownloadStatus.SuccessDownload
        app.chat_download_config[123].finish_task += 1
        # download success
        app.chat_download_config[123].node.download_status[
            10
        ] = DownloadStatus.SuccessDownload
        app.chat_download_config[123].finish_task += 1
        # not exist message
        app.chat_download_config[123].node.download_status[
            13
        ] = DownloadStatus.SuccessDownload
        app.config["chat"] = [{"chat_id": 123, "last_read_message_id": 5}]

        app.update_config(False)

        self.assertEqual(
            app.chat_download_config[123].last_read_message_id + 1,
            app.config["chat"][0]["last_read_message_id"],
        )
        self.assertEqual(
            [6, 7],
            app.app_data["chat"][0]["ids_to_retry"],
        )

    @mock.patch("module.app.atomic_write_yaml_pair")
    def test_update_config(self, mock_atomic_write_pair):
        app = Application("", "")
        app.config_file = "config_test.yaml"
        app.app_data_file = "data_test.yaml"
        app.config["chat"] = [{"chat_id": 123, "last_read_message_id": 0}]
        app.update_config()
        self.assertEqual(mock_atomic_write_pair.call_count, 1)
        self.assertEqual(
            mock_atomic_write_pair.call_args.args[:4],
            (
                module.app.Path("config_test.yaml"),
                app.config,
                module.app.Path("data_test.yaml"),
                app.app_data,
            ),
        )

    @mock.patch("module.app.atomic_write_yaml_pair")
    def test_update_config_serializes_concurrent_writes(
        self,
        mock_atomic_write_pair,
    ):
        active_writes = 0
        max_active_writes = 0
        counter_lock = threading.Lock()

        def record_write(*_args, **_kwargs):
            nonlocal active_writes, max_active_writes
            with counter_lock:
                active_writes += 1
                max_active_writes = max(max_active_writes, active_writes)
            time.sleep(0.02)
            with counter_lock:
                active_writes -= 1

        mock_atomic_write_pair.side_effect = record_write
        with tempfile.TemporaryDirectory() as tmp_dir:
            app = Application(
                os.path.join(tmp_dir, "config.yaml"),
                os.path.join(tmp_dir, "data.yaml"),
            )
            app.config = {"chat": []}
            app.app_data = {}
            workers = [threading.Thread(target=app.update_config) for _ in range(2)]

            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=2)

        self.assertTrue(all(not worker.is_alive() for worker in workers))
        self.assertEqual(max_active_writes, 1)
        self.assertEqual(mock_atomic_write_pair.call_count, 2)


def _finished_chat(last_read_message_id: int, retry_ids=()) -> ChatDownloadConfig:
    chat = ChatDownloadConfig()
    chat.last_read_message_id = last_read_message_id
    chat.finish_task = 1
    for message_id in retry_ids:
        chat.node.download_status[message_id] = DownloadStatus.FailedDownload
    return chat


def test_update_config_matches_chat_by_id_when_entry_without_chat_id_comes_first():
    app = Application("", "")
    app.config = {
        "chat": [
            {"last_read_message_id": 1},
            {"chat_id": 111, "last_read_message_id": 5},
            {"chat_id": 222, "last_read_message_id": 7},
        ]
    }
    app.app_data = {}
    app.chat_download_config[111] = _finished_chat(50, retry_ids=[11])
    app.chat_download_config[222] = _finished_chat(70, retry_ids=[22])

    app.update_config(False)

    assert app.config["chat"][0] == {"last_read_message_id": 1}
    assert app.config["chat"][1]["last_read_message_id"] == 51
    assert app.config["chat"][2]["last_read_message_id"] == 71
    retry_by_chat = {
        chat["chat_id"]: chat["ids_to_retry"] for chat in app.app_data["chat"]
    }
    assert retry_by_chat == {111: [11], 222: [22]}


def test_update_config_with_duplicate_chat_id_writes_entry_used_on_load():
    app = Application("", "")
    app.config = {
        "chat": [
            {"chat_id": 111, "last_read_message_id": 3},
            {"chat_id": 111, "last_read_message_id": 5},
            {"chat_id": 222, "last_read_message_id": 7},
        ]
    }
    app.assign_config(
        {
            "api_id": 1,
            "api_hash": "hash",
            "media_types": [],
            "file_formats": {},
            **app.config,
        }
    )
    # 加载时重复 chat_id 折叠为一个，取最后一条的值
    assert list(app.chat_download_config) == [111, 222]
    assert app.chat_download_config[111].last_read_message_id == 5
    app.chat_download_config[111] = _finished_chat(50)
    app.chat_download_config[222] = _finished_chat(70)

    app.update_config(False)

    # 进度写回加载时生效的最后一条
    assert app.config["chat"][0]["last_read_message_id"] == 3
    assert app.config["chat"][1]["last_read_message_id"] == 51
    assert app.config["chat"][2]["last_read_message_id"] == 71


def test_update_config_order_differs_from_yaml_lists():
    app = Application("", "")
    app.config = {
        "chat": [
            {"chat_id": 222, "last_read_message_id": 7},
            {"chat_id": 111, "last_read_message_id": 5},
        ]
    }
    app.app_data = {
        "chat": [
            {"chat_id": 0},
            {"chat_id": 111, "ids_to_retry": [1]},
        ]
    }
    app.chat_download_config[111] = _finished_chat(50, retry_ids=[11])
    app.chat_download_config[222] = _finished_chat(70, retry_ids=[22])
    # 运行时新增、配置里还没有的频道
    app.chat_download_config[333] = _finished_chat(90)

    app.update_config(False)

    config_by_chat = {
        chat["chat_id"]: chat["last_read_message_id"] for chat in app.config["chat"]
    }
    assert config_by_chat == {222: 71, 111: 51, 333: 91}
    retry_by_chat = {
        chat["chat_id"]: chat.get("ids_to_retry") for chat in app.app_data["chat"]
    }
    assert retry_by_chat == {0: None, 111: [11], 222: [22], 333: []}
