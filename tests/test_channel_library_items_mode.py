"""「只下指定文件」批次的范围、落盘位置和结果测试。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from module.channel_library_store import ChannelLibraryStore, PackageItemsChangedError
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
