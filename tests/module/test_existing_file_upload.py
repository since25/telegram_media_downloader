"""本地已有完整文件时，只有云盘上传成功过才可以跳过上传。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from module.app import DownloadStatus
from module.download_transfer import TransferRuntime, transfer_media
from module.task_state import FileStatus, get_task_store
from module.transfer_progress import TransferProgressTracker


def _run(path, *, enable=True, delete_after=False, task_id="new", forward=None):
    markers = []

    async def fetch_message(_client, message):
        return message

    async def get_media_meta(*_args, **_kwargs):
        return str(path), str(path) + ".temp", "bin"

    runtime = TransferRuntime(
        app=SimpleNamespace(
            hide_file_name=False,
            cloud_drive_config=SimpleNamespace(
                enable_upload_file=enable, after_upload_file_delete=delete_after
            ),
        ),
        logger=Mock(),
        translate=lambda value: value,
        fetch_message=fetch_message,
        get_media_meta=get_media_meta,
        record_message_marker=lambda _node, name, _id: markers.append(name),
        can_download=lambda *_args: True,
        is_file=lambda _path: True,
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
        id=7, empty=False, document=SimpleNamespace(file_size=4)
    )
    node = SimpleNamespace(
        chat_id=-100, task_id=task_id, upload_telegram_chat_id=forward
    )
    status, _ = asyncio.run(
        transfer_media(
            None, message, ["document"], {"document": ["all"]}, node, None, runtime
        )
    )
    return status, markers


@pytest.fixture
def local_file(tmp_path):
    path = tmp_path / "video.bin"
    path.write_bytes(b"data")
    return path


def _record(path, task_id, status):
    get_task_store().upsert_file(task_id, 7, status=status, save_path=str(path))


@pytest.mark.parametrize("delete_after", [False, True])
def test_failed_upload_is_uploaded_again(local_file, delete_after):
    _record(local_file, "old", FileStatus.UPLOAD_FAILED)

    status, markers = _run(local_file, delete_after=delete_after)

    assert status is DownloadStatus.SuccessDownload
    assert markers == []


def test_file_without_any_record_goes_to_upload(local_file):
    assert _run(local_file)[0] is DownloadStatus.SuccessDownload


def test_interrupted_upload_in_the_same_task_is_resumed(local_file):
    # 重启续传：同一个任务再跑时，旧状态已被改成「下载中」，但还带着文件路径
    _record(local_file, "resumed", FileStatus.DOWNLOADING)

    assert _run(local_file, task_id="resumed")[0] is DownloadStatus.SuccessDownload


def test_uploaded_file_is_not_uploaded_again(local_file):
    _record(local_file, "old", FileStatus.UPLOADED)

    status, markers = _run(local_file)

    assert status is DownloadStatus.SkipDownload
    assert markers == ["completed_file_skip_message_ids"]


def test_later_failure_overrides_earlier_upload(local_file):
    _record(local_file, "older", FileStatus.UPLOADED)
    _record(local_file, "newer", FileStatus.UPLOAD_FAILED)

    assert _run(local_file)[0] is DownloadStatus.SuccessDownload


@pytest.mark.parametrize("options", [{"enable": False}, {"forward": -200}])
def test_without_cloud_upload_existing_file_is_still_skipped(local_file, options):
    status, markers = _run(local_file, **options)

    assert status is DownloadStatus.SkipDownload
    assert markers == ["completed_file_skip_message_ids"]
