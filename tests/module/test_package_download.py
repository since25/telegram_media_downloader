import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pyrogram.errors import FloodWait

import module.task_state as task_state_module
from module.app import DownloadStatus
from module.download_transfer import TransferRuntime, transfer_media
from module.package_download import build_package_result
from module.task_state import FileStatus, TaskStateStore
from module.transfer_progress import TransferProgressTracker


def test_partial_package_result_is_completed_with_errors(tmp_path):
    store = TaskStateStore(storage_path=Path(tmp_path) / "tasks.sqlite3")
    store.create_task("partial-package")
    store.upsert_file("partial-package", 101, status=FileStatus.DOWNLOADED)
    store.upsert_file("partial-package", 102, status=FileStatus.FAILED)
    package = SimpleNamespace(
        attempt_id=501,
        package_id=51,
        expected_message_ids=(101, 102),
        failed_message_ids=[],
        items=[],
        not_found_message_ids=set(),
    )
    node = SimpleNamespace(
        task_id="partial-package",
        is_stop_transmission=False,
        skip_not_found_message_ids=set(),
        completed_file_skip_message_ids=set(),
    )

    previous_store = task_state_module._TASK_STORE
    task_state_module._TASK_STORE = store
    try:
        result = build_package_result(package, node)
    finally:
        task_state_module._TASK_STORE = previous_store

    assert result.status == "completed_with_errors"
    assert result.message_results[101].status == "completed"
    assert result.message_results[102].status == "failed"


def test_external_transfer_cancellation_is_not_retried(tmp_path):
    async def run_scenario():
        started = asyncio.Event()

        class BlockingClient:
            async def download_media(self, *_args, **_kwargs):
                started.set()
                await asyncio.Event().wait()

        async def fetch_message(_client, message):
            return message

        async def get_media_meta(*_args, **_kwargs):
            return (
                str(tmp_path / "final.bin"),
                str(tmp_path / "temp.bin"),
                "octet-stream",
            )

        loop = asyncio.get_running_loop()
        runtime = TransferRuntime(
            app=SimpleNamespace(loop=loop, hide_file_name=False),
            logger=Mock(),
            translate=lambda value: value,
            fetch_message=fetch_message,
            get_media_meta=get_media_meta,
            record_message_marker=lambda *_args: None,
            can_download=lambda *_args: True,
            is_file=lambda _path: False,
            check_download_finish=lambda *_args: None,
            move_to_download_path=lambda *_args: None,
            retry_timed_out=lambda *_args: False,
            update_download_status=lambda *_args: None,
            remove_download_result=lambda *_args: None,
            retry_timeout=0,
            stall_timeout=600,
            progress_tracker=TransferProgressTracker(),
        )
        message = SimpleNamespace(
            id=99,
            empty=False,
            document=SimpleNamespace(file_size=1),
        )
        node = SimpleNamespace(chat_id=-100, skip_not_found_download_task=0)
        task = asyncio.create_task(
            transfer_media(
                BlockingClient(),
                message,
                ["document"],
                {"document": ["all"]},
                node,
                None,
                runtime,
            )
        )
        await started.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert not runtime.progress_tracker.consume_stalled(("", "-100", "99"))

    asyncio.run(run_scenario())


def test_final_failed_attempt_removes_temp_file(tmp_path):
    async def run_scenario():
        temp_path = tmp_path / "temp.bin"

        class FailingClient:
            async def download_media(self, *_args, **_kwargs):
                temp_path.write_bytes(b"partial")
                raise RuntimeError("download failed")

        async def fetch_message(_client, message):
            return message

        async def get_media_meta(*_args, **_kwargs):
            return (
                str(tmp_path / "final.bin"),
                str(temp_path),
                "octet-stream",
            )

        runtime = TransferRuntime(
            app=SimpleNamespace(loop=asyncio.get_running_loop(), hide_file_name=False),
            logger=Mock(),
            translate=lambda value: value,
            fetch_message=fetch_message,
            get_media_meta=get_media_meta,
            record_message_marker=lambda *_args: None,
            can_download=lambda *_args: True,
            is_file=lambda _path: False,
            check_download_finish=lambda *_args: None,
            move_to_download_path=lambda *_args: None,
            retry_timed_out=lambda *_args: False,
            update_download_status=lambda *_args: None,
            remove_download_result=lambda *_args: None,
            retry_timeout=0,
            stall_timeout=600,
            progress_tracker=TransferProgressTracker(),
        )
        message = SimpleNamespace(
            id=102,
            empty=False,
            document=SimpleNamespace(file_size=10),
        )
        node = SimpleNamespace(chat_id=-100, skip_not_found_download_task=0)

        status, path = await transfer_media(
            FailingClient(),
            message,
            ["document"],
            {"document": ["all"]},
            node,
            None,
            runtime,
        )

        assert status is DownloadStatus.FailedDownload
        assert path is None
        assert not temp_path.exists()

    asyncio.run(run_scenario())


def test_flood_wait_uses_server_delay_then_retries(tmp_path):
    async def run_scenario():
        class FloodWaitClient:
            def __init__(self):
                self.calls = 0

            async def download_media(self, *_args, **_kwargs):
                self.calls += 1
                if self.calls == 1:
                    raise FloodWait(0)
                return str(tmp_path / "temp.bin")

        async def fetch_message(_client, message):
            return message

        async def get_media_meta(*_args, **_kwargs):
            return (
                str(tmp_path / "final.bin"),
                str(tmp_path / "temp.bin"),
                "octet-stream",
            )

        client = FloodWaitClient()
        runtime = TransferRuntime(
            app=SimpleNamespace(loop=asyncio.get_running_loop(), hide_file_name=False),
            logger=Mock(),
            translate=lambda value: value,
            fetch_message=fetch_message,
            get_media_meta=get_media_meta,
            record_message_marker=lambda *_args: None,
            can_download=lambda *_args: True,
            is_file=lambda _path: False,
            check_download_finish=lambda *_args: None,
            move_to_download_path=lambda *_args: None,
            retry_timed_out=lambda *_args: False,
            update_download_status=lambda *_args: None,
            remove_download_result=lambda *_args: None,
            retry_timeout=0,
            stall_timeout=600,
            progress_tracker=TransferProgressTracker(),
        )
        message = SimpleNamespace(
            id=100,
            empty=False,
            document=SimpleNamespace(file_size=1),
        )
        node = SimpleNamespace(chat_id=-100, skip_not_found_download_task=0)

        status, path = await transfer_media(
            client,
            message,
            ["document"],
            {"document": ["all"]},
            node,
            None,
            runtime,
        )

        assert status is DownloadStatus.SuccessDownload
        assert path == str(tmp_path / "final.bin")
        assert client.calls == 2

    asyncio.run(run_scenario())


def test_unexpected_refetch_error_is_failed_not_skipped(tmp_path):
    async def run_scenario():
        async def fetch_message(_client, _message):
            raise ConnectionError("temporary")

        runtime = TransferRuntime(
            app=SimpleNamespace(
                loop=asyncio.get_running_loop(),
                hide_file_name=False,
            ),
            logger=Mock(),
            translate=lambda value: value,
            fetch_message=fetch_message,
            get_media_meta=Mock(),
            record_message_marker=lambda node, attribute, message_id: getattr(
                node, attribute
            ).add(message_id),
            can_download=lambda *_args: True,
            is_file=lambda _path: False,
            check_download_finish=lambda *_args: None,
            move_to_download_path=lambda *_args: None,
            retry_timed_out=lambda *_args: False,
            update_download_status=lambda *_args: None,
            remove_download_result=lambda *_args: None,
            retry_timeout=0,
            stall_timeout=600,
            progress_tracker=TransferProgressTracker(),
        )
        message = SimpleNamespace(id=101, empty=False)
        node = SimpleNamespace(
            task_id="refetch-failure",
            chat_id=-100,
            skip_not_found_download_task=0,
            skip_not_found_message_ids=set(),
        )

        result = await transfer_media(
            object(),
            message,
            ["document"],
            {"document": ["all"]},
            node,
            None,
            runtime,
        )

        assert result == (DownloadStatus.FailedDownload, None)
        assert node.skip_not_found_download_task == 0
        assert node.skip_not_found_message_ids == set()

    asyncio.run(run_scenario())


@pytest.mark.parametrize("upload_existing", [True, False])
def test_complete_local_file_is_uploaded_only_when_asked(tmp_path, upload_existing):
    """上次没传上去的完整文件：补下时拿来直接上传，其他下载照旧跳过。"""

    final_path = tmp_path / "final.bin"
    final_path.write_bytes(b"1234")
    markers = []

    async def fetch_message(_client, message):
        return message

    async def get_media_meta(*_args, **_kwargs):
        return str(final_path), str(tmp_path / "temp.bin"), "octet-stream"

    async def run_scenario():
        runtime = TransferRuntime(
            app=SimpleNamespace(
                loop=asyncio.get_running_loop(), hide_file_name=False
            ),
            logger=Mock(),
            translate=lambda value: value,
            fetch_message=fetch_message,
            get_media_meta=get_media_meta,
            record_message_marker=lambda _node, name, _id: markers.append(name),
            can_download=lambda *_args: True,
            is_file=lambda path: path == str(final_path),
            check_download_finish=lambda *_args: None,
            move_to_download_path=lambda *_args: None,
            retry_timed_out=lambda *_args: False,
            update_download_status=lambda *_args: None,
            remove_download_result=lambda *_args: None,
            retry_timeout=0,
            stall_timeout=600,
            progress_tracker=TransferProgressTracker(),
        )
        return await transfer_media(
            SimpleNamespace(),
            SimpleNamespace(
                id=99, empty=False, document=SimpleNamespace(file_size=4)
            ),
            ["document"],
            {"document": ["all"]},
            SimpleNamespace(
                chat_id=-100,
                skip_not_found_download_task=0,
                upload_existing_files=upload_existing,
            ),
            None,
            runtime,
        )

    status, file_name = asyncio.run(run_scenario())

    if upload_existing:
        assert (status, file_name) == (DownloadStatus.SuccessDownload, str(final_path))
        assert markers == []
    else:
        assert (status, file_name) == (DownloadStatus.SkipDownload, None)
        assert markers == ["completed_file_skip_message_ids"]
    assert final_path.read_bytes() == b"1234"
