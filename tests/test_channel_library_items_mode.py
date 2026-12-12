"""「只下指定文件」批次的范围、落盘位置和结果测试。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from module.channel_library_store import (
    ChannelLibraryStore,
    PackageFilter,
    PackageItemsChangedError,
)
from tests.test_channel_library_download import make_download_service

PACKAGE_ID = 10


class EchoClient:
    """按编号原样返回占位视频消息。"""

    async def get_messages(self, _chat_id, message_ids):
        return [
            SimpleNamespace(
                id=message_id,
                empty=False,
                caption=f"live-{message_id}",
                media="video",
                media_group_id=None,
                video=SimpleNamespace(
                    file_name=f"{message_id}.mp4", file_size=100, mime_type="video/mp4"
                ),
            )
            for message_id in message_ids
        ]


def add_items(store, library_id, entries):
    """给 10 号包加条目；entries 是 (内部编号, 来源编号)。"""

    with store.connect() as connection:
        for message_id, source_message_id in entries:
            ordinal = connection.execute(
                "SELECT MAX(ordinal) + 1 FROM channel_package_items WHERE package_id = ?",
                (PACKAGE_ID,),
            ).fetchone()[0]
            connection.execute(
                """
                INSERT INTO channel_media_messages (
                    library_id, message_id, source_chat_id, source_message_id,
                    message_date, media_type, file_name, file_size,
                    raw_fingerprint, first_seen_at, updated_at
                ) VALUES (?, ?, -1001, ?, '2026-07-16T00:00:00+00:00', 'video',
                          ?, 100, ?, 1, 1)
                """,
                (
                    library_id,
                    message_id,
                    source_message_id,
                    f"{source_message_id}.mp4",
                    f"fingerprint-{message_id}",
                ),
            )
            connection.execute(
                """
                INSERT INTO channel_package_items (
                    library_id, package_id, message_id, ordinal, media_type,
                    caption_for_naming, inherited_caption
                ) VALUES (?, ?, ?, ?, 'video', ?, 0)
                """,
                (library_id, PACKAGE_ID, message_id, ordinal, f"saved-{message_id}"),
            )


@pytest.fixture
def env(tmp_path):
    service, library, loop = make_download_service(tmp_path, client=EchoClient())
    add_items(service.store, library["id"], [(103, 103), (104, 104), (105, 105)])
    try:
        yield SimpleNamespace(
            service=service,
            store=service.store,
            tasks=service.task_store,
            library_id=library["id"],
            loop=loop,
        )
    finally:
        loop.close()


def create_items(env, message_ids, key="refill"):
    return env.service.create_download_batch_result(
        env.library_id,
        key,
        download_mode="items",
        package_ids=[PACKAGE_ID],
        item_message_ids=message_ids,
    )


def batch_message_ids(batch):
    return [item["message_id"] for item in batch["packages"][0]["items"]]


def package_status(env):
    return env.store.get_package(PACKAGE_ID)["current_download_status"]


def batch_count(env):
    with env.store.connect() as connection:
        return connection.execute(
            "SELECT COUNT(*) FROM channel_download_batches"
        ).fetchone()[0]


def test_items_batch_contains_only_requested_messages(env):
    batch, created = create_items(env, [104, 102, 104])

    assert created is True
    assert batch_message_ids(batch) == [102, 104]
    assert env.tasks.get_task(batch["task_id"]).total_count == 2
    # 磁盘预留按这几个文件算，不按整包算
    assert batch["packages"][0]["known_total_size"] == 200


def test_items_batch_accepts_negative_comment_ids(env):
    add_items(env.store, env.library_id, [(-900, 900)])

    batch, _created = create_items(env, [-900])

    item = batch["packages"][0]["items"][0]
    assert (item["message_id"], item["source_message_id"]) == (-900, 900)


def test_items_batch_rejects_ids_outside_the_package(env):
    with pytest.raises(PackageItemsChangedError):
        create_items(env, [101, 201])

    assert batch_count(env) == 0
    assert package_status(env) == "never"


def test_items_batch_allows_already_completed_package(env):
    with env.store.connect() as connection:
        connection.execute(
            """
            UPDATE channel_packages SET current_download_status = 'completed',
                has_successful_attempt = 1, completed_revision = 7 WHERE id = ?
            """,
            (PACKAGE_ID,),
        )

    _batch, created = create_items(env, [103])

    assert created is True


def test_items_batch_rejects_package_already_downloading(env):
    create_items(env, [103], key="first")

    with pytest.raises(ValueError):
        create_items(env, [104], key="second")


def test_items_batch_replay_returns_same_batch(env):
    first, _created = create_items(env, [103])
    with env.store.connect() as connection:
        connection.execute(
            "DELETE FROM channel_package_items WHERE package_id = ? AND message_id = 103",
            (PACKAGE_ID,),
        )

    second, created = create_items(env, [103])

    assert created is False
    assert second["id"] == first["id"]
    assert batch_count(env) == 1


def test_items_mode_needs_exactly_one_package_and_some_items(env):
    for package_ids, message_ids in (([10, 20], [101]), (None, [101]), ([10], []), ([10], None)):
        with pytest.raises(ValueError):
            env.service.create_download_batch_result(
                env.library_id,
                "bad",
                download_mode="items",
                package_ids=package_ids,
                item_message_ids=message_ids,
            )


def saved_names(env, batch):
    """真的走一遍包下载流程，记下每个文件算出来的保存路径。"""

    import media_downloader
    import module.task_state as task_state_module
    from module.app import DownloadStatus
    from module.comment_workflow import build_package_name_for_strategy
    from module.download_stat import remove_active_task_node
    from module.task_state import FileStatus

    names = {}

    async def fake_add_download_task(message, node):
        names[message.id] = build_package_name_for_strategy(
            node.package_media_items[message.id], node.package_naming_context
        )
        node.total_task += 1
        node.total_download_task += 1
        node.download_status[message.id] = DownloadStatus.SuccessDownload
        node.stat(DownloadStatus.SuccessDownload, node.chat_id, message.id, "/x.mp4")
        env.tasks.upsert_file(
            node.task_id, message.id, status=FileStatus.DOWNLOADED, filename="/x.mp4"
        )
        return True

    async def fake_report(*_args, **_kwargs):
        return None

    old_store = task_state_module._TASK_STORE
    task_state_module._TASK_STORE = env.tasks
    try:
        with patch.object(
            media_downloader, "add_download_task", new=fake_add_download_task
        ), patch("module.pyrogram_extension.report_bot_status", new=fake_report):
            env.loop.run_until_complete(
                asyncio.wait_for(env.service.run_download_batch(batch["id"]), 30)
            )
    finally:
        remove_active_task_node(batch["task_id"])
        task_state_module._TASK_STORE = old_store
    return names


def test_items_batch_uses_the_same_folder_and_names_as_full(env):
    full, _created = env.service.create_download_batch_result(
        env.library_id, "full", package_ids=[PACKAGE_ID]
    )
    full_names = saved_names(env, full)
    several, _created = create_items(env, [103, 105], key="several")
    several_names = saved_names(env, several)
    single, _created = create_items(env, [104], key="single")
    single_names = saved_names(env, single)

    assert full_names[104].startswith("101-Original A/104 - ")
    assert several_names == {key: full_names[key] for key in (103, 105)}
    assert single_names == {104: full_names[104]}


def test_existing_database_gains_new_columns(tmp_path):
    path = tmp_path / "old.sqlite3"
    ChannelLibraryStore(path).initialize()
    added = {
        "channel_download_batches": "item_scoped",
        "channel_download_batch_packages": "previous_status",
        "channel_download_batch_items": "outcome",
    }
    store = ChannelLibraryStore(path)
    with store.connect() as connection:
        for table, column in added.items():
            connection.execute(f"ALTER TABLE {table} DROP COLUMN {column}")

    store.initialize()

    with store.connect() as connection:
        for table, column in added.items():
            columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            assert column in columns


def run_batch(env, batch, outcomes, *, fetch_fails=False):
    """跑一个批次；outcomes 是来源编号到单文件状态的对应，其余算下载成功。"""

    from media_downloader import PackageDownloadResult, PackageMessageResult

    async def fake_download(packages, **kwargs):
        env.last_node = kwargs["parent_node"]
        results = []
        for descriptor in packages:
            package = await kwargs["prepare_package"](descriptor)
            await kwargs["on_package_started"](package.attempt_id, package)
            message_results = {
                message_id: PackageMessageResult(
                    message_id, outcomes.get(message_id, "completed")
                )
                for message_id in package.expected_message_ids
            }
            await kwargs["on_package_finished"](package.attempt_id, message_results)
            results.append(
                PackageDownloadResult(
                    package.attempt_id,
                    package.package_id,
                    "completed",
                    tuple(message_results),
                    message_results,
                )
            )
        return results

    async def failed_refetch(_descriptor, _message_ids):
        return None

    with patch("media_downloader.download_prescan_packages", new=fake_download):
        if fetch_fails:
            with patch.object(
                env.service, "_refetch_package_messages", new=failed_refetch
            ):
                env.loop.run_until_complete(env.service.run_download_batch(batch["id"]))
        else:
            env.loop.run_until_complete(env.service.run_download_batch(batch["id"]))


def outcomes_of(env, batch):
    package = env.store.get_download_batch_results(batch["id"])["packages"][0]
    return {item["message_id"]: item["outcome"] for item in package["items"]}


def set_package(env, **columns):
    with env.store.connect() as connection:
        for name, value in columns.items():
            connection.execute(
                f"UPDATE channel_packages SET {name} = ? WHERE id = ?",
                (value, PACKAGE_ID),
            )


def test_results_report_each_file(env):
    add_items(env.store, env.library_id, [(-900, 900)])
    batch, _created = create_items(env, [101, 102, 103, -900])
    assert set(outcomes_of(env, batch).values()) == {None}

    run_batch(
        env,
        batch,
        {102: "not_found", 103: "upload_failed", 900: "completed_file_skip"},
    )

    assert outcomes_of(env, batch) == {
        101: "downloaded",
        102: "not_found",
        103: "failed",
        -900: "downloaded",
    }


def test_refetch_failure_is_not_reported_as_not_found(env):
    batch, _created = create_items(env, [101, 102])

    run_batch(
        env, batch, {101: "not_found", 102: "not_found"}, fetch_fails=True
    )

    assert outcomes_of(env, batch) == {101: "failed", 102: "failed"}
    results = env.store.get_download_batch_results(batch["id"])
    assert results["packages"][0]["last_error"] == "telegram_refetch_failed"


@pytest.mark.parametrize("previous", ["completed", "outdated", "failed"])
def test_failed_refill_keeps_previous_package_status(env, previous):
    set_package(
        env,
        current_download_status=previous,
        has_successful_attempt=1,
        completed_revision=7,
    )
    batch, _created = create_items(env, [103])

    run_batch(env, batch, {103: "failed"})

    assert package_status(env) == previous
    package = env.store.get_package(PACKAGE_ID)
    assert package["completed_revision"] == 7


def test_refill_that_fills_the_last_gap_completes_the_package(env):
    first, _created = create_items(env, [101, 102, 103], key="first")
    run_batch(env, first, {})
    assert package_status(env) == "failed"

    second, _created = create_items(env, [104, 105], key="second")
    run_batch(env, second, {})

    assert package_status(env) == "completed"
    package = env.store.get_package(PACKAGE_ID)
    assert (package["has_successful_attempt"], package["completed_revision"]) == (1, 7)


def test_refill_counts_files_from_old_completed_batches(env):
    # 加 outcome 列之前完成的整包批次没有逐个文件的结果
    full, _created = env.service.create_download_batch_result(
        env.library_id, "old-full", package_ids=[PACKAGE_ID]
    )
    run_batch(env, full, {})
    with env.store.connect() as connection:
        connection.execute("UPDATE channel_download_batch_items SET outcome = NULL")
    add_items(env.store, env.library_id, [(106, 106)])
    set_package(env, current_download_status="outdated", index_revision=8)
    refill, _created = create_items(env, [106])

    run_batch(env, refill, {})

    assert package_status(env) == "completed"
    assert env.store.get_package(PACKAGE_ID)["completed_revision"] == 8


def test_partial_refill_does_not_complete_the_package(env):
    batch, _created = create_items(env, [101, 102])

    run_batch(env, batch, {102: "failed"})

    assert package_status(env) == "failed"


def test_refill_without_any_file_restores_never(env):
    batch, _created = create_items(env, [101])

    run_batch(env, batch, {101: "failed"})

    assert package_status(env) == "never"


def test_package_republished_while_queued_is_outdated(env):
    set_package(
        env,
        current_download_status="completed",
        has_successful_attempt=1,
        completed_revision=7,
    )
    batch, _created = create_items(env, [103])
    set_package(env, index_revision=8)

    run_batch(env, batch, {})

    assert package_status(env) == "outdated"


def test_cancelled_refill_restores_previous_status(env):
    set_package(env, current_download_status="completed", completed_revision=7)
    batch, _created = create_items(env, [103])

    env.loop.run_until_complete(
        env.service._cancel_download_batch_command(batch["task_id"])
    )

    assert env.store.get_download_batch(batch["id"])["status"] == "cancelled"
    assert package_status(env) == "completed"


def test_restart_resumes_refill_with_the_same_items(env):
    batch, _created = create_items(env, [102, 104])
    env.store.mark_download_batch_package_started(batch["id"], PACKAGE_ID)
    env.service._requeue_interrupted_download_batch(batch["id"])

    run_batch(env, batch, {})

    assert outcomes_of(env, batch) == {102: "downloaded", 104: "downloaded"}
    # 下到了一部分，但包还没齐
    assert package_status(env) == "failed"


def test_outcome_write_failure_does_not_fail_the_package(env):
    batch, _created = create_items(env, [101])

    def broken(*_args, **_kwargs):
        raise RuntimeError("占位错误")

    with patch.object(env.store, "record_download_batch_item_outcomes", new=broken):
        run_batch(env, batch, {})

    assert env.store.get_download_batch(batch["id"])["status"] == "completed"


def test_retry_keeps_files_that_already_arrived(env):
    batch, _created = create_items(env, [101, 102])
    run_batch(env, batch, {102: "failed"})
    env.store.retry_download_batch(batch["id"])
    # 重试排队时旧结果不能当成这次的结果
    assert outcomes_of(env, batch) == {101: None, 102: None}

    run_batch(env, batch, {101: "failed", 102: "completed"})

    assert outcomes_of(env, batch) == {101: "downloaded", 102: "downloaded"}


def test_restart_reconciliation_records_outcomes(env):
    from module.task_state import FileStatus, TaskStatus

    batch, _created = create_items(env, [101, 102])
    env.tasks.upsert_file(batch["task_id"], 101, status=FileStatus.UPLOADED)
    env.tasks.upsert_file(batch["task_id"], 102, status=FileStatus.FAILED)
    env.tasks.reconcile_task(
        batch["task_id"], status=TaskStatus.COMPLETED_WITH_ERRORS, error=""
    )

    env.service.reconcile_download_batches()

    assert outcomes_of(env, batch) == {101: "downloaded", 102: "failed"}


def test_results_of_unknown_batch_is_none(env):
    assert env.store.get_download_batch_results(999) is None


def test_upload_retry_updates_outcome(env, tmp_path):
    from module.task_state import FileStatus

    batch, _created = create_items(env, [101])
    run_batch(env, batch, {101: "upload_failed"})
    assert outcomes_of(env, batch) == {101: "failed"}
    source = tmp_path / "retained.mp4"
    source.write_bytes(b"x")
    env.tasks.upsert_file(
        batch["task_id"],
        101,
        status=FileStatus.UPLOAD_FAILED,
        save_path=str(source),
    )

    async def upload_file(_path):
        return True

    env.service.app = SimpleNamespace(
        loop=env.loop,
        save_path=str(tmp_path),
        cloud_drive_config=SimpleNamespace(enable_upload_file=True),
        upload_file=upload_file,
    )

    env.loop.run_until_complete(env.service._retry_failed_uploads(batch))

    assert outcomes_of(env, batch) == {101: "downloaded"}


def test_incomplete_package_after_good_refill_is_listed_as_partial(env):
    batch, _created = create_items(env, [101, 102])

    run_batch(env, batch, {})

    page = env.store.list_packages_aggregate([], PackageFilter(download_result="partial"))
    assert [item["id"] for item in page.items] == [PACKAGE_ID]


def test_unknown_size_counts_only_requested_files(env):
    with env.store.connect() as connection:
        connection.execute(
            "UPDATE channel_media_messages SET file_size = NULL WHERE message_id = 105"
        )
        connection.execute(
            "UPDATE channel_packages SET unknown_size_count = 1 WHERE id = ?",
            (PACKAGE_ID,),
        )

    known, _created = create_items(env, [101], key="known")
    assert known["packages"][0]["unknown_size_count"] == 0
    env.store.finish_download_batch_package(known["id"], PACKAGE_ID, "failed")
    unknown, _created = create_items(env, [105], key="unknown")
    assert unknown["packages"][0]["unknown_size_count"] == 1


def test_only_items_batch_uploads_files_left_behind(env):
    full, _created = env.service.create_download_batch_result(
        env.library_id, "full", package_ids=[PACKAGE_ID]
    )
    run_batch(env, full, {})
    assert not getattr(env.last_node, "upload_existing_files", False)

    refill, _created = create_items(env, [101])
    run_batch(env, refill, {})
    assert env.last_node.upload_existing_files is True


@pytest.mark.parametrize(
    "enabled, delete_after, expected",
    [(True, True, True), (True, False, False), (False, True, False)],
)
def test_full_batch_uploads_unsent_files_only_when_sent_ones_are_deleted(
    env, enabled, delete_after, expected
):
    # 重启打断上传后，整包会重跑；本地完整文件只有在「传完就删」时才能断定没传过
    full, _created = env.service.create_download_batch_result(
        env.library_id, "full", package_ids=[PACKAGE_ID]
    )
    env.service.app.cloud_drive_config = SimpleNamespace(
        enable_upload_file=enabled, after_upload_file_delete=delete_after
    )

    run_batch(env, full, {})

    assert env.last_node.upload_existing_files is expected


@pytest.mark.parametrize("outcomes", [{103: "failed"}, {}])
def test_refill_of_completed_package_keeps_download_time(env, outcomes):
    # 18x 拿这个时间判断「下完还没整理」，补几个文件不能让整个包重新等整理
    set_package(
        env,
        current_download_status="completed",
        completed_revision=7,
        last_downloaded_at=111.0,
    )
    batch, _created = create_items(env, [103])

    run_batch(env, batch, outcomes)

    assert env.store.get_package(PACKAGE_ID)["last_downloaded_at"] == 111.0


def test_refill_that_completes_the_package_updates_download_time(env):
    set_package(env, last_downloaded_at=111.0)
    batch, _created = create_items(env, [101, 102, 103, 104, 105])

    run_batch(env, batch, {})

    assert env.store.get_package(PACKAGE_ID)["last_downloaded_at"] > 111.0


def test_saved_dir_survives_an_attempt_without_files(env):
    full, _created = env.service.create_download_batch_result(
        env.library_id, "full", package_ids=[PACKAGE_ID]
    )
    env.store.record_download_batch_package_files(
        full["id"],
        PACKAGE_ID,
        saved_dir="101-Original A",
        success_file_count=5,
        uploaded_file_count=5,
        failed_file_count=0,
    )
    env.store.finish_download_batch_package(full["id"], PACKAGE_ID, "completed")

    def listed():
        page = env.store.list_packages_aggregate([], PackageFilter(package_id=PACKAGE_ID))
        return page.items[0]["last_saved_dir"]

    batch, _created = create_items(env, [103])
    assert listed() == "101-Original A"
    run_batch(env, batch, {103: "failed"})
    assert listed() == "101-Original A"


def test_results_include_current_package_status(env):
    batch, _created = create_items(env, [101])

    def status():
        results = env.store.get_download_batch_results(batch["id"])
        return results["packages"][0]["current_download_status"]

    assert status() == "queued"
    run_batch(env, batch, {101: "failed"})
    assert status() == "never"
