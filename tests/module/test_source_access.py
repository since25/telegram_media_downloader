"""讨论组可访问性检查：只影响那个讨论组里的包，不误伤整个频道。"""

import asyncio
from types import SimpleNamespace

import pytest
from pyrogram import errors

from module.channel_library_store import ChannelLibraryStore, PackageFilter
from tests.test_channel_library_items_mode import run_batch
from tests.test_channel_library_download import make_download_service

CHANNEL = -1001
OLD_GROUP = -2001
NEW_GROUP = -2002


class AccessClient:
    """closed 里的聊天报私有，broken 里的聊天报指定错误。"""

    def __init__(self):
        self.closed = set()
        self.broken = {}
        self.calls = []

    async def get_messages(self, chat_id, message_ids):
        self.calls.append((chat_id, list(message_ids)))
        if chat_id in self.broken:
            raise self.broken[chat_id]
        if chat_id in self.closed:
            raise errors.ChannelPrivate()
        return [
            SimpleNamespace(
                id=message_id,
                empty=False,
                caption="",
                media="video",
                media_group_id=None,
                video=SimpleNamespace(
                    file_name=f"{message_id}.mp4", file_size=100, mime_type="video/mp4"
                ),
            )
            for message_id in message_ids
        ]


def add_comment_package(store, library_id, package_id, group, message_ids):
    with store.connect() as connection:
        connection.execute(
            """
            INSERT INTO channel_packages (
                id, library_id, package_kind, source_chat_id, source_post_id,
                start_message_id, end_message_id, title, boundary_status,
                media_count, known_total_size, unknown_size_count,
                index_revision, created_at, updated_at
            ) VALUES (?, ?, 'comment', ?, ?, ?, ?, '占位', 'stable', ?, 100, 0, 7, 1, 1)
            """,
            (
                package_id,
                library_id,
                group,
                package_id,
                -package_id * 1000,
                -package_id * 1000,
                len(message_ids),
            ),
        )
        for ordinal, number in enumerate(message_ids, start=1):
            internal = -package_id * 1000 - number
            connection.execute(
                """
                INSERT INTO channel_media_messages (
                    library_id, message_id, source_chat_id, source_message_id,
                    message_date, media_type, file_name, file_size,
                    raw_fingerprint, first_seen_at, updated_at
                ) VALUES (?, ?, ?, ?, '2026-07-16T00:00:00+00:00', 'video',
                          'a.mp4', 100, 'f', 1, 1)
                """,
                (library_id, internal, group, number),
            )
            connection.execute(
                """
                INSERT INTO channel_package_items (
                    library_id, package_id, message_id, ordinal, media_type
                ) VALUES (?, ?, ?, ?, 'video')
                """,
                (library_id, package_id, internal, ordinal),
            )


@pytest.fixture
def env(tmp_path):
    client = AccessClient()
    service, library, loop = make_download_service(tmp_path, client=client)

    async def no_wait(_seconds):
        return None

    service.sleep = no_wait
    add_comment_package(service.store, library["id"], 50, OLD_GROUP, [5, 9])
    add_comment_package(service.store, library["id"], 51, OLD_GROUP, [7])
    add_comment_package(service.store, library["id"], 60, NEW_GROUP, [3])
    service.owner_loop = loop
    try:
        yield SimpleNamespace(
            client=client,
            service=service,
            store=service.store,
            library_id=library["id"],
            loop=loop,
        )
    finally:
        loop.close()


def check(env):
    env.loop.run_until_complete(env.service.check_source_access())


def package_errors(env):
    page = env.store.list_packages_aggregate([], PackageFilter())
    return {item["id"]: item["channel_last_error"] for item in page.items}


def test_closed_group_marks_only_its_own_packages(env):
    env.client.closed = {OLD_GROUP}

    check(env)

    assert package_errors(env) == {
        10: None,
        20: None,
        50: "channel_unavailable",
        51: "channel_unavailable",
        60: None,
    }
    assert env.store.get_library(env.library_id)["last_error"] is None


def test_each_group_is_asked_once_with_its_newest_message(env):
    check(env)

    assert sorted(env.client.calls) == [(NEW_GROUP, [3]), (OLD_GROUP, [9])]


def test_group_that_opens_again_is_cleared(env):
    env.client.closed = {OLD_GROUP}
    check(env)
    env.client.closed = set()

    check(env)

    assert set(package_errors(env).values()) == {None}


@pytest.mark.parametrize(
    "error", [asyncio.TimeoutError(), ConnectionError("x"), errors.FloodWait(5)]
)
def test_temporary_error_changes_nothing(env, error):
    env.client.closed = {OLD_GROUP}
    check(env)
    env.client.broken = {OLD_GROUP: error, NEW_GROUP: error}

    check(env)

    found = package_errors(env)
    assert (found[50], found[60]) == ("channel_unavailable", None)


def test_one_group_failing_does_not_stop_the_rest(env):
    env.client.broken = {OLD_GROUP: RuntimeError("占位"), NEW_GROUP: RuntimeError("占位")}

    check(env)

    assert len(env.client.calls) == 2


def test_failed_download_marks_the_group_and_success_clears_it(env):
    env.client.closed = {OLD_GROUP}

    def download(key):
        batch, _created = env.service.create_download_batch_result(
            env.library_id, key, package_ids=[50], redownload=True
        )
        run_batch(env, batch, {})

    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(env.service, "owner_loop", None)
        download("closed")
        assert package_errors(env)[51] == "channel_unavailable"
        assert package_errors(env)[60] is None
        assert env.store.get_library(env.library_id)["last_error"] is None
        env.client.closed = set()
        download("open")
        assert package_errors(env)[51] is None


def test_closed_channel_still_marks_channel_packages_only(env):
    env.store.set_source_error(env.library_id, CHANNEL, "channel_unavailable")

    found = package_errors(env)

    assert (found[10], found[50]) == ("channel_unavailable", None)
    assert env.store.get_library(env.library_id)["last_error"] == "channel_unavailable"


def test_cleanup_removes_only_packages_of_the_closed_group(env):
    env.client.closed = {OLD_GROUP}
    check(env)

    result = env.store.cleanup_invalid_packages()

    assert result["removed_count"] == 2
    assert sorted(package_errors(env)) == [10, 20, 60]


def test_retired_packages_are_not_probed(env):
    with env.store.connect() as connection:
        connection.execute(
            "UPDATE channel_packages SET boundary_status = 'superseded' "
            "WHERE source_chat_id = ?",
            (OLD_GROUP,),
        )

    check(env)

    assert [chat for chat, _ids in env.client.calls] == [NEW_GROUP]


def test_manual_sweep_also_checks_groups(env):
    async def no_scans():
        return []

    env.client.closed = {OLD_GROUP}
    env.service.queue_scheduled_incrementals = no_scans

    async def run():
        env.service.owner_loop = asyncio.get_running_loop()
        return await env.service.run_incremental_sweep_now()

    assert env.loop.run_until_complete(run()) == {"queued": [], "blocked": False}
    assert package_errors(env)[50] == "channel_unavailable"


def test_existing_database_gains_the_table(tmp_path):
    store = ChannelLibraryStore(tmp_path / "old.sqlite3")
    store.initialize()
    with store.connect() as connection:
        connection.execute("DROP TABLE channel_source_errors")

    store.initialize()

    with store.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM channel_source_errors"
        ).fetchone()[0] == 0
