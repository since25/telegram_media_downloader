"""全局暂停与卡死看门狗的交互：暂停不算卡死，真正无进度仍会被取消重试。"""

import asyncio
import time
from types import SimpleNamespace

import pytest

from module.app import DownloadStatus, TaskNode
from module.download_stat import (
    DownloadState,
    download_progress_tracker,
    set_download_state,
    update_download_status,
)
from module.download_transfer import TransferRuntime, transfer_media

_REAL_SLEEP = asyncio.sleep


class _Log:
    def __init__(self):
        self.messages = []

    def __getattr__(self, name):
        return lambda *args, **kwargs: self.messages.append((name, str(args[0])))


@pytest.fixture(autouse=True)
def _fast_sleep_and_resume(monkeypatch):
    # 看门狗每 5 秒检查一次、暂停循环每 1 秒检查一次；统一缩成十分之一以缩短测试。
    # time.monotonic 不缩放，所以 stall_timeout 仍按真实秒计算。
    async def scaled_sleep(delay, *args, **kwargs):
        await _REAL_SLEEP(delay / 10, *args, **kwargs)

    monkeypatch.setattr(asyncio, "sleep", scaled_sleep)
    yield
    set_download_state(DownloadState.Downloading)


def _runtime(loop, update_status, logger):
    async def meta(*args, **kwargs):
        return "/nonexistent/final.mp4", "/nonexistent/temp.mp4", "mp4"

    async def fetch(client, message):
        return message

    return TransferRuntime(
        app=SimpleNamespace(hide_file_name=False, loop=loop),
        logger=logger,
        translate=lambda text: text,
        fetch_message=fetch,
        get_media_meta=meta,
        record_message_marker=lambda *args: None,
        can_download=lambda *args: True,
        is_file=lambda path: False,
        check_download_finish=lambda *args: None,
        move_to_download_path=lambda *args: None,
        retry_timed_out=lambda retry, _: retry == 2,
        update_download_status=update_status,
        remove_download_result=lambda *args: None,
        retry_timeout=0,
        stall_timeout=1,
        progress_tracker=download_progress_tracker,
    )


def _node():
    # task_id=0 时进度回调不会写任务库
    return TaskNode(chat_id=1)


def _message():
    return SimpleNamespace(id=7, empty=False, video=SimpleNamespace(file_size=100))


def test_global_pause_longer_than_stall_timeout_is_not_a_stall():
    async def scenario():
        loop = asyncio.get_running_loop()
        logger = _Log()
        attempts = []

        class Client:
            def stop_transmission(self):
                pass

            async def download_media(self, message, file_name, progress, progress_args):
                attempts.append(time.monotonic())
                # 第一块数据到达后回调因“暂停”阻塞，恢复后同一次尝试继续完成
                await progress(10, 100, *progress_args)
                await progress(100, 100, *progress_args)
                return file_name

        async def resume_later():
            # 暂停 3 秒真实时间，远超 stall_timeout=1 秒，看门狗期间会检查约 6 次
            await _REAL_SLEEP(3)
            set_download_state(DownloadState.Downloading)

        set_download_state(DownloadState.StopDownload)
        resumer = loop.create_task(resume_later())
        status, path = await transfer_media(
            Client(),
            _message(),
            ["video"],
            {"video": ["all"]},
            _node(),
            None,
            _runtime(loop, update_download_status, logger),
        )
        await resumer
        return status, path, attempts, logger.messages

    status, path, attempts, messages = asyncio.run(scenario())

    assert not [text for _, text in messages if "stalled" in text]
    assert status is DownloadStatus.SuccessDownload
    assert path == "/nonexistent/final.mp4"
    assert len(attempts) == 1


def test_cancel_during_global_pause_still_stops_transmission():
    async def scenario():
        loop = asyncio.get_running_loop()
        logger = _Log()
        node = _node()
        stopped = []

        class Client:
            def stop_transmission(self):
                stopped.append(True)
                raise asyncio.CancelledError

            async def download_media(self, message, file_name, progress, progress_args):
                await progress(10, 100, *progress_args)
                return file_name

        async def cancel_later():
            await _REAL_SLEEP(0.5)
            node.is_stop_transmission = True

        set_download_state(DownloadState.StopDownload)
        canceller = loop.create_task(cancel_later())
        with pytest.raises(asyncio.CancelledError):
            await transfer_media(
                Client(),
                _message(),
                ["video"],
                {"video": ["all"]},
                node,
                None,
                _runtime(loop, update_download_status, logger),
            )
        await canceller
        return stopped

    assert asyncio.run(scenario())


def test_real_stall_without_pause_is_still_cancelled_and_retried():
    async def scenario():
        loop = asyncio.get_running_loop()
        logger = _Log()
        attempts = []

        class Client:
            def stop_transmission(self):
                pass

            async def download_media(self, message, file_name, progress, progress_args):
                attempts.append(time.monotonic())
                await progress(10, 100, *progress_args)
                # 未暂停却再无字节进度：应由看门狗取消
                await asyncio.Event().wait()

        status, _ = await transfer_media(
            Client(),
            _message(),
            ["video"],
            {"video": ["all"]},
            _node(),
            None,
            _runtime(loop, update_download_status, logger),
        )
        return status, attempts, logger.messages

    status, attempts, messages = asyncio.run(scenario())

    assert len([text for _, text in messages if "stalled >1s" in text]) == 3
    assert status is DownloadStatus.FailedDownload
    assert len(attempts) == 3
