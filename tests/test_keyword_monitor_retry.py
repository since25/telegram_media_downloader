"""关键词监控自动下载的包失败后有限次重试。"""

import asyncio
import time
from types import SimpleNamespace

import pytest

from module.task_state import FileStatus, TaskStatus
from tests.test_channel_library_download import make_download_service

PACKAGE_ID = 10


@pytest.fixture
def env(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    service.monitor_retry_delays_sec = (0.0, 0.0, 0.0)
    group = service.store.save_keyword_monitor_group(
        "监控",
        required_keywords=(),
        match_keywords=("original a",),
        blacklist_keywords=(),
    )
    value = SimpleNamespace(
        service=service,
        store=service.store,
        tasks=service.task_store,
        library_id=library["id"],
        group=group,
        loop=loop,
        tmp_path=tmp_path,
        runs=[],
        outcome={"status": "failed", "error": "download_failed", "file": "failed"},
    )
    install_runner(value, service)
    service.owner_loop = loop
    try:
        yield value
    finally:
        loop.close()


def install_runner(env, service):
    """用假下载代替真实批次执行，按 env.outcome 落结果。"""

    async def run(batch_id):
        env.runs.append(batch_id)
        batch = env.store.get_download_batch(batch_id)
        outcome = env.outcome
        for item in batch["packages"][0]["items"]:
            if outcome["file"] is None:
                continue
            path = env.tmp_path / f"{item['message_id']}.bin"
            path.write_bytes(b"x")
            env.tasks.upsert_file(
                batch["task_id"],
                item["message_id"],
                status=outcome["file"],
                save_path=str(path),
            )
        env.store.finish_download_batch_package(
            batch_id, PACKAGE_ID, outcome["status"], last_error=outcome["error"]
        )
        env.tasks.update_task(batch["task_id"], status=TaskStatus.COMPLETED_WITH_ERRORS)

    service.run_download_batch = run


def settle(env, service=None):
    """跑到没有排队中的下载、重传和重试为止。"""

    service = service or env.service

    async def drain():
        for _ in range(500):
            await asyncio.sleep(0.002)
            if not (
                service._download_batch_tasks
                or service._upload_retry_tasks
                or getattr(service, "_monitor_retry_tasks", None)
            ):
                return
        raise AssertionError("未能收敛")

    env.loop.run_until_complete(drain())


def trigger(env):
    async def run():
        return env.service.trigger_keyword_monitors()

    batch_ids = env.loop.run_until_complete(run())
    assert len(batch_ids) == 1
    return batch_ids[0]


def test_network_failure_is_retried_three_times_then_left_failed(env):
    batch_id = trigger(env)
    settle(env)

    assert env.runs == [batch_id] * 4
    assert env.store.get_download_batch(batch_id)["status"] == "failed"
    # 再扫描一轮也不会重新开始
    assert env.service.trigger_keyword_monitors() == []


def test_success_on_retry_stops_retrying(env):
    original = env.service.run_download_batch

    async def run(batch_id):
        if env.runs:
            env.outcome = {"status": "completed", "error": None, "file": "downloaded"}
        await original(batch_id)

    env.service.run_download_batch = run
    batch_id = trigger(env)
    settle(env)

    assert env.runs == [batch_id] * 2


@pytest.mark.parametrize(
    "status, error, file",
    [
        ("not_found", "not_found", None),
        ("failed", "package_exceeds_disk_capacity", "failed"),
        ("failed", "channel_unavailable", "failed"),
        ("cancelled", "cancelled", None),
        # 缺的文件都是源消息没了
        ("completed_with_errors", "download_failed", "downloaded"),
    ],
)
def test_unrecoverable_failure_is_not_retried(env, status, error, file):
    env.outcome = {"status": status, "error": error, "file": file}
    batch_id = trigger(env)
    settle(env)

    assert env.runs == [batch_id]


def test_flood_wait_give_up_is_not_retried(env):
    original = env.service.run_download_batch

    async def run(batch_id):
        env.service._flood_failed_batch_ids.add(batch_id)
        await original(batch_id)

    env.service.run_download_batch = run
    batch_id = trigger(env)
    settle(env)

    assert env.runs == [batch_id]


def test_manual_batch_is_not_retried_more_than_before(env):
    batch, _ = env.service.create_download_batch_result(
        env.library_id, "manual", package_ids=(PACKAGE_ID,)
    )
    env.service._schedule_download_batch_owned(batch["id"])
    settle(env)

    # 手动批次只有原有的那一次网络瞬时重试
    assert env.runs == [batch["id"]] * 2


def fail_once_then_wait(env):
    env.service.monitor_retry_delays_sec = (0.2, 0.0, 0.0)
    batch_id = trigger(env)

    async def first_run():
        while env.service._download_batch_tasks:
            await asyncio.sleep(0.002)
        await asyncio.sleep(0)

    env.loop.run_until_complete(first_run())
    assert env.runs == [batch_id]
    return batch_id


@pytest.mark.parametrize("change", ["disable", "keyword", "delete", "exclude", "newer"])
def test_pending_retry_is_dropped_when_no_longer_wanted(env, change):
    batch_id = fail_once_then_wait(env)
    group_id = env.group["id"]
    if change in {"disable", "keyword"}:
        env.store.save_keyword_monitor_group(
            "监控",
            group_id=group_id,
            enabled=change != "disable",
            required_keywords=(),
            match_keywords=("别的词",) if change == "keyword" else ("original a",),
            blacklist_keywords=(),
        )
    elif change == "delete":
        env.store.delete_keyword_monitor_group(group_id)
    elif change == "exclude":
        env.store.replace_package_exclusions("test", [], [PACKAGE_ID])
    else:
        with env.store.connect() as connection:
            connection.execute(
                "UPDATE channel_packages SET last_download_task_id = 'newer'"
            )
    settle(env)

    assert env.runs == [batch_id]


def test_restart_keeps_the_retry_count_and_ignores_old_failures(env, tmp_path):
    batch_id = fail_once_then_wait(env)
    # 升级前留下的失败批次：没有重试计划
    old, _ = env.service.create_download_batch_result(
        env.library_id, "keyword-monitor:20:r7", package_ids=(20,)
    )
    env.store.finish_download_batch_package(
        old["id"], 20, "failed", last_error="download_failed"
    )
    for task in env.service._monitor_retry_tasks.values():
        task.cancel()
    env.loop.run_until_complete(asyncio.sleep(0))
    env.service._monitor_retry_tasks.clear()

    async def restart():
        env.service._resume_monitor_retries()

    time.sleep(0.2)
    env.loop.run_until_complete(restart())
    settle(env)

    # 重启前跑过 1 次，重启后还能跑 3 次；升级前的旧失败一次都不跑
    assert env.runs == [batch_id] * 4


def test_upload_failure_only_uploads_again(env):
    env.outcome = {
        "status": "upload_failed",
        "error": "upload_failed",
        "file": FileStatus.UPLOAD_FAILED,
    }
    uploads = []

    async def upload_file(path):
        uploads.append(path)
        return len(uploads) > 2

    env.service.app = SimpleNamespace(
        loop=env.loop,
        save_path=str(env.tmp_path),
        cloud_drive_config=SimpleNamespace(
            enable_upload_file=True, after_upload_file_delete=False
        ),
        upload_file=upload_file,
    )
    batch_id = trigger(env)
    settle(env)

    assert env.runs == [batch_id]
    assert len(uploads) == 4
    assert env.store.get_download_batch(batch_id)["status"] == "completed"
