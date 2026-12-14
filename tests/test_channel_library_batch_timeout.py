"""批次卡死才停：按「多久没有推进」判断，停掉后可手动重试，已上传的不重下。"""

import asyncio

import pytest

from module.download_stat import (
    DownloadState,
    download_progress_tracker,
    get_active_task_nodes,
    set_download_state,
)
from module.task_state import TaskStatus
from tests.batch_run_harness import BatchEnv, hang

LIMIT = 0.5


@pytest.fixture
def env(tmp_path, monkeypatch):
    # 别的测试可能把全局下载状态留在暂停
    set_download_state(DownloadState.Downloading)
    value = BatchEnv(tmp_path, monkeypatch)
    value.service.batch_timeout_sec = LIMIT
    try:
        yield value
    finally:
        set_download_state(DownloadState.Downloading)
        value.close()


def start(env, batch):
    assert env.service._schedule_download_batch_owned(batch["id"])


def test_stalled_batch_fails_releases_everything_and_retries_the_rest(env):
    env.downloads[102] = hang

    async def scenario():
        batch = env.batch("stalled", (10,))
        start(env, batch)
        await env.drain()

        assert env.statuses(batch["id"]) == (
            "completed_with_errors",
            [(10, "completed_with_errors", "batch_stalled")],
        )
        task = env.tasks.get_task(batch["task_id"])
        assert (task.status, task.error) == (TaskStatus.FAILED, "batch_stalled")
        assert env.files(batch["task_id"]) == {
            "101": ("uploaded", ""),
            "102": ("failed", "batch_stalled"),
        }
        assert env.service._download_batch_slots._value == 1
        assert (await env.service.disk_admission.snapshot()).reserved_bytes == 0
        assert batch["task_id"] not in get_active_task_nodes()
        # 不会自己再跑
        assert env.service.schedule_pending_download_batches() == []

        # 卡住的文件已中止，唯一的 worker 能接着干别的批次
        other = env.batch("other", (20,))
        start(env, other)
        await env.drain()
        assert env.statuses(other["id"])[0] == "completed"

        del env.downloads[102]
        env.downloaded.clear()
        assert await env.service._schedule_download_retry_command(batch["task_id"])
        await env.drain()
        assert env.statuses(batch["id"])[0] == "completed"
        assert env.downloaded == [102]

    env.run(scenario)


def test_slow_but_progressing_batch_runs_past_the_limit(env):
    async def slow(_message_id):
        await env.real_sleep(LIMIT * 0.6)

    env.downloads.update({101: slow, 102: slow, 201: slow, 202: slow})

    async def scenario():
        batch = env.batch("slow", (10, 20))
        began = env.loop.time()
        start(env, batch)
        await env.drain()
        assert env.loop.time() - began > LIMIT * 2
        assert env.statuses(batch["id"])[0] == "completed"
        assert env.downloaded == [101, 102, 201, 202]

    env.run(scenario)


def test_slow_refetch_before_first_package_does_not_break_the_batch(env):
    original = env.service.client.get_messages

    async def slow_get_messages(*args):
        await env.real_sleep(LIMIT * 0.4)
        return await original(*args)

    env.service.client.get_messages = slow_get_messages

    async def scenario():
        batch = env.batch("refetch", (10,))
        start(env, batch)
        await env.drain()
        assert env.statuses(batch["id"])[0] == "completed"

    env.run(scenario)


def test_one_large_file_with_growing_bytes_is_not_stalled(env):
    async def growing(message_id):
        task_id = next(iter(get_active_task_nodes()))
        key = (task_id, "-1001", str(message_id))
        download_progress_tracker.start(key)
        try:
            for size in range(1, 13):
                download_progress_tracker.observe(key, size)
                await env.real_sleep(LIMIT / 5)
        finally:
            download_progress_tracker.clear(key)

    env.downloads[101] = growing

    async def scenario():
        batch = env.batch("large", (10,))
        start(env, batch)
        await env.drain()
        assert env.statuses(batch["id"])[0] == "completed"

    env.run(scenario)


def test_waiting_behind_other_batches_is_not_counted(env):
    env.service.app.max_download_task = 2  # 两个批次同时在跑，但只有一个 worker

    async def slow(_message_id):
        await env.real_sleep(LIMIT * 0.8)

    env.downloads.update({101: slow, 102: slow})

    async def scenario():
        first = env.batch("first", (10,))
        second = env.batch("second", (20,))
        start(env, first)
        start(env, second)
        await env.drain()
        assert env.statuses(first["id"])[0] == "completed"
        assert env.statuses(second["id"])[0] == "completed"

    env.run(scenario)


def test_paused_downloads_are_not_counted(env):
    async def paused(_message_id):
        set_download_state(DownloadState.StopDownload)
        await env.real_sleep(LIMIT * 2)
        set_download_state(DownloadState.Downloading)

    env.downloads[101] = paused

    async def scenario():
        batch = env.batch("paused", (10,))
        start(env, batch)
        await env.drain()
        assert env.statuses(batch["id"])[0] == "completed"

    env.run(scenario)


def test_hung_upload_keeps_local_file_and_retry_does_not_count_as_uploaded(env):
    async def stuck(_node, _message_id):
        await hang()

    env.uploads[102] = stuck

    async def scenario():
        batch = env.batch("upload", (10,))
        start(env, batch)
        await env.drain()
        assert env.files(batch["task_id"])["102"] == ("failed", "batch_stalled")
        assert (env.tmp_path / "save" / "102.mp4").exists()

        del env.uploads[102]
        env.uploaded.clear()
        assert await env.service._schedule_download_retry_command(batch["task_id"])
        await env.drain()
        assert env.statuses(batch["id"])[0] == "completed"
        assert env.uploaded == [102]

    env.run(scenario)


def test_stalled_monitor_batch_is_not_auto_retried(env):
    env.service.monitor_retry_delays_sec = (0.0, 0.0, 0.0)
    env.store.save_keyword_monitor_group(
        "监控",
        required_keywords=(),
        match_keywords=("original a",),
        blacklist_keywords=(),
    )
    env.downloads[101] = hang

    async def scenario():
        (batch_id,) = env.service.trigger_keyword_monitors()
        await env.drain()
        assert env.statuses(batch_id)[0] != "queued"
        assert not env.service._monitor_retry_tasks
        assert env.store.list_pending_monitor_retries() == []
        assert env.downloaded.count(101) == 1

    env.run(scenario)


def test_user_cancel_and_shutdown_are_not_treated_as_stall(env):
    env.service.batch_timeout_sec = 30
    env.downloads[101] = hang
    env.downloads[201] = hang

    async def scenario():
        cancelled = env.batch("cancel", (10,))
        start(env, cancelled)
        while not env.downloaded:
            await asyncio.sleep(0.01)
        assert await env.service._cancel_download_batch_command(cancelled["task_id"])
        env.service._download_batch_tasks[cancelled["id"]].cancel()
        await asyncio.gather(
            *env.service._download_batch_tasks.values(), return_exceptions=True
        )
        assert env.statuses(cancelled["id"])[0] == "cancelled"
        assert env.service.schedule_pending_download_batches() == []

        stopped = env.batch("stop", (20,))
        start(env, stopped)
        await env.real_sleep(0.1)
        env.service._stopping = True
        task = env.service._download_batch_tasks[stopped["id"]]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert env.statuses(stopped["id"]) == ("queued", [(20, "queued", None)])

    env.run(scenario)


def test_disk_wait_counts_only_when_nobody_can_free_space(env):
    service = env.service
    service._running_download_batch_ids = {1, 2}
    service._disk_waiting_batch_ids = {1}
    assert service._batch_activity(1, "none")[1] is True
    service._disk_waiting_batch_ids = {1, 2}
    assert service._batch_activity(1, "none")[1] is False
