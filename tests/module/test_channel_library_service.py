"""Tests for the recoverable channel-library scan scheduler."""

import asyncio
import datetime
import sqlite3
import threading
import time
from functools import wraps
from types import SimpleNamespace
from typing import Callable, Optional

import pytest
from pyrogram import errors

from module.channel_library_service import ChannelLibraryService
from module.download_admission import GIB
from module.channel_library_store import (
    ChannelLibraryConfig,
    ChannelLibraryStore,
    PackageFilter,
)
from module.channel_library_workflow import extract_media_row
from module.telegram_activity import TelegramActivityGate


UTC = datetime.timezone.utc


def async_test(test):
    """Run async tests without depending on pytest-asyncio."""

    @wraps(test)
    def run_test(*args, **kwargs):
        return asyncio.run(test(*args, **kwargs))

    return run_test


class SleepRecorder:
    def __init__(self):
        self.delays = []

    async def __call__(self, delay):
        self.delays.append(delay)


class InterruptingSleep(SleepRecorder):
    async def __call__(self, delay):
        await super().__call__(delay)
        raise asyncio.CancelledError


def fake_media(message_id, caption=None):
    video = SimpleNamespace(
        file_name=f"lesson-{message_id}.mp4",
        file_size=message_id * 100,
        mime_type="video/mp4",
        duration=10,
        width=1280,
        height=720,
    )
    return SimpleNamespace(
        id=message_id,
        empty=False,
        caption=caption,
        media="video",
        media_group_id=None,
        date=datetime.datetime(2026, 7, 16, tzinfo=UTC),
        audio=None,
        document=None,
        photo=None,
        video=video,
        voice=None,
        video_note=None,
    )


class FakeClient:
    def __init__(self):
        self.latest_message_id = 0
        self.requested_ids = []
        self.requested_chats = []
        self.failures = []
        self.on_request: Optional[Callable[[], None]] = None
        self.call_loops = []
        self.chat = SimpleNamespace(
            id=-1001,
            type="channel",
            username="demo",
            title="Demo",
        )

    async def get_chat(self, source_chat):
        self.call_loops.append(asyncio.get_running_loop())
        return self.chat

    async def get_chat_history(self, chat_id, limit=1):
        assert limit == 1
        self.call_loops.append(asyncio.get_running_loop())
        if self.latest_message_id:
            yield SimpleNamespace(id=self.latest_message_id)

    async def get_messages(self, chat_id, message_ids):
        self.call_loops.append(asyncio.get_running_loop())
        self.requested_chats.append(chat_id)
        self.requested_ids.append(list(message_ids))
        if self.on_request is not None:
            self.on_request()
        if self.failures:
            failure = self.failures.pop(0)
            if failure is not None:
                raise failure
        messages = [fake_media(message_id) for message_id in message_ids]
        return messages[0] if len(messages) == 1 else messages


class BlockingClient(FakeClient):
    def __init__(self):
        super().__init__()
        self.request_started = asyncio.Event()
        self.release_request = asyncio.Event()
        self.was_cancelled = False

    async def get_messages(self, chat_id, message_ids):
        self.requested_chats.append(chat_id)
        self.requested_ids.append(list(message_ids))
        self.request_started.set()
        try:
            await self.release_request.wait()
        except asyncio.CancelledError:
            self.was_cancelled = True
            raise
        return [fake_media(message_id) for message_id in message_ids]


class BlockingLinkClient(FakeClient):
    def __init__(self):
        super().__init__()
        self.latest_message_id = 3
        self.link_started = asyncio.Event()
        self.release_link = asyncio.Event()

    async def get_chat(self, source_chat):
        self.call_loops.append(asyncio.get_running_loop())
        self.link_started.set()
        await self.release_link.wait()
        return self.chat


class BlockingHistoryClient(FakeClient):
    def __init__(self):
        super().__init__()
        self.latest_message_id = 5
        self.history_started = asyncio.Event()
        self.release_history = asyncio.Event()

    async def get_chat_history(self, chat_id, limit=1):
        assert limit == 1
        self.call_loops.append(asyncio.get_running_loop())
        self.history_started.set()
        await self.release_history.wait()
        yield SimpleNamespace(id=self.latest_message_id)


def make_service(tmp_path, *, client=None, config=None, sleep=None, random_value=None):
    store = ChannelLibraryStore(tmp_path / "channel-library.sqlite3")
    store.initialize()
    library, _ = store.create_or_get_library(
        -1001, "channel", "demo", "Demo", "https://t.me/demo/1"
    )
    loop = asyncio.get_running_loop()
    app = SimpleNamespace(loop=loop)
    recorder = sleep or SleepRecorder()
    service = ChannelLibraryService(
        app,
        client or FakeClient(),
        store,
        config
        or ChannelLibraryConfig(
            full_scan_batch_size=50,
            full_scan_delay_min_sec=5.0,
            full_scan_delay_max_sec=5.0,
            transient_retry_delays_sec=(5.0, 15.0, 45.0),
        ),
        recorder,
        (
            (lambda low, _high: low)
            if random_value is None
            else (lambda _low, _high: random_value)
        ),
    )
    service.gate = TelegramActivityGate()
    return service, library, recorder


def finish_full_scan(service, library, snapshot_max=40, messages=()):
    job = service.store.create_scan_job(library["id"], "full", 1, snapshot_max)
    job = service.store.transition_job(job["id"], "running")
    rows = [extract_media_row(message) for message in messages]
    service.store.commit_fetched_batch(job["id"], rows, end_id=snapshot_max)
    service.indexer.index_through(
        service.store, service.store.get_job(job["id"]), snapshot_max
    )
    return service.store.transition_job(job["id"], "completed")


def finish_partial_scan(service, library, failures, snapshot_max=40, messages=()):
    job = service.store.create_scan_job(library["id"], "full", 1, snapshot_max)
    job = service.store.transition_job(job["id"], "running")
    rows = [extract_media_row(message) for message in messages]
    service.store.commit_fetched_batch(job["id"], rows, end_id=snapshot_max)
    recorded = []
    for start, end, anchor, uncertain_through in failures:
        recorded.append(
            service.store.record_failed_range(
                job["id"],
                start,
                end,
                "unreadable range",
                reindex_anchor_start=anchor,
                uncertain_through_message_id=uncertain_through,
            )
        )
    service.indexer.index_through(
        service.store, service.store.get_job(job["id"]), snapshot_max
    )
    service.store.transition_job(job["id"], "partial")
    return service.store.get_job(job["id"]), recorded


@async_test
async def test_full_scan_uses_50_id_batches_and_persists_progress(tmp_path):
    service, library, sleep = make_service(tmp_path)
    job = service.store.create_scan_job(library["id"], "full", 1, 150)

    await service._run_job(job)

    assert service.client.requested_ids == [
        list(range(1, 51)),
        list(range(51, 101)),
        list(range(101, 151)),
    ]
    current = service.store.get_job(job["id"])
    assert current["status"] == "completed"
    assert current["fetched_through_message_id"] == 150
    assert current["indexed_through_message_id"] == 150
    assert service.store.get_library(library["id"])["fetched_through_message_id"] == 150
    assert sleep.delays == [pytest.approx(5.0), pytest.approx(5.0)]


@async_test
async def test_completed_scan_auto_downloads_matching_stable_package(tmp_path):
    class KeywordClient(FakeClient):
        async def get_messages(self, chat_id, message_ids):
            self.requested_chats.append(chat_id)
            self.requested_ids.append(list(message_ids))
            return [
                fake_media(message_id, "Keyword package") for message_id in message_ids
            ]

    config = ChannelLibraryConfig(
        full_scan_batch_size=50,
        full_scan_delay_min_sec=5.0,
        full_scan_delay_max_sec=5.0,
    )
    service, library, _sleep = make_service(
        tmp_path, client=KeywordClient(), config=config
    )
    group = service.store.save_keyword_monitor_group(
        "Keyword",
        required_keywords=(),
        match_keywords=("keyword",),
        blacklist_keywords=(),
    )
    job = service.store.create_scan_job(library["id"], "full", 1, 1)

    await service._run_job(job)

    batches = service.store.list_download_batches(library["id"])
    assert len(batches) == 1
    assert batches[0]["status"] == "queued"
    assert [package["package_id"] for package in batches[0]["packages"]] == [1]
    with service.store.connect() as connection:
        trigger = connection.execute(
            """
            SELECT matched_keywords, package_revision, batch_id
            FROM keyword_monitor_history
            """
        ).fetchone()
    assert dict(trigger) == {
        "matched_keywords": '["keyword"]',
        "package_revision": 1,
        "batch_id": batches[0]["id"],
    }
    assert (
        service.store.list_keyword_monitor_history(group["id"]).items[0][
            "package_download_status"
        ]
        == "queued"
    )


@async_test
async def test_full_scan_uses_immutable_snapshot_and_normalizes_singleton(tmp_path):
    service, library, _sleep = make_service(tmp_path)
    service.client.latest_message_id = 999
    job = service.store.create_scan_job(library["id"], "full", 1, 51)

    await service._run_job(job)

    assert service.client.requested_ids == [list(range(1, 51)), [51]]
    assert service.store.get_job(job["id"])["snapshot_max_message_id"] == 51
    assert service.store.get_media(library["id"], 51)["message_id"] == 51


@async_test
async def test_queue_incremental_snapshots_new_tail_and_uses_low_rate_batches(
    tmp_path,
):
    service, library, sleep = make_service(tmp_path)
    finish_full_scan(service, library, snapshot_max=60)
    service.owner_loop = asyncio.get_running_loop()
    service.client.latest_message_id = 161

    incremental = await service.queue_incremental(library["id"])
    service.client.latest_message_id = 999
    await service._run_job(incremental)

    assert incremental["kind"] == "incremental"
    assert incremental["start_message_id"] == 61
    assert incremental["next_message_id"] == 61
    assert incremental["snapshot_max_message_id"] == 161
    assert service.client.requested_ids == [
        list(range(61, 111)),
        list(range(111, 161)),
        [161],
    ]
    assert sleep.delays == [pytest.approx(1.0), pytest.approx(1.0)]
    assert service.store.get_job(incremental["id"])["status"] == "completed"


@async_test
async def test_queue_incremental_rejects_incomplete_initial_full_before_snapshot(
    tmp_path,
):
    service, library, _sleep = make_service(tmp_path)
    service.store.create_scan_job(library["id"], "full", 1, 40)
    service.owner_loop = asyncio.get_running_loop()
    service.client.latest_message_id = 80

    with pytest.raises(ValueError, match="finished full scan"):
        await service.queue_incremental(library["id"])

    assert service.client.call_loops == []


@async_test
async def test_scheduled_incremental_skips_unchanged_and_recoverable_channels(
    tmp_path,
):
    service, first, _sleep = make_service(tmp_path)
    finish_full_scan(service, first, snapshot_max=40)
    second, _ = service.store.create_or_get_library(
        -1002, "channel", "two", "Two", "https://t.me/two/1"
    )
    finish_full_scan(service, second, snapshot_max=40)
    stopped = service.store.create_scan_job(second["id"], "incremental", 41, 50)
    service.store.transition_job(stopped["id"], "stopped")
    service.client.latest_message_id = 40
    service.owner_loop = asyncio.get_running_loop()

    queued = await service.queue_scheduled_incrementals()

    assert queued == []
    assert service.store.get_latest_job(first["id"])["kind"] == "full"
    assert service.store.get_latest_job(second["id"])["id"] == stopped["id"]


@async_test
async def test_scheduled_incremental_queues_new_tail_for_each_eligible_channel(
    tmp_path,
):
    service, first, _sleep = make_service(tmp_path)
    finish_full_scan(service, first, snapshot_max=40)
    second, _ = service.store.create_or_get_library(
        -1002, "channel", "two", "Two", "https://t.me/two/1"
    )
    finish_full_scan(service, second, snapshot_max=40)
    service.client.latest_message_id = 45
    service.owner_loop = asyncio.get_running_loop()

    queued = await service.queue_scheduled_incrementals()

    assert [job["library_id"] for job in queued] == [first["id"], second["id"]]
    assert all(job["kind"] == "incremental" for job in queued)
    assert all(job["start_message_id"] == 41 for job in queued)
    assert all(job["snapshot_max_message_id"] == 45 for job in queued)


@async_test
async def test_scheduled_incremental_marks_private_channel_and_clears_on_recovery(
    tmp_path,
):
    class PrivateHistoryClient(FakeClient):
        def __init__(self):
            super().__init__()
            self.private_chats = {-1002}

        async def get_chat_history(self, chat_id, limit=1):
            if chat_id in self.private_chats:
                raise errors.ChannelPrivate()
            async for message in super().get_chat_history(chat_id, limit=limit):
                yield message

    service, first, _sleep = make_service(tmp_path, client=PrivateHistoryClient())
    finish_full_scan(service, first, snapshot_max=40)
    second, _ = service.store.create_or_get_library(
        -1002, "channel", "two", "Two", "https://t.me/two/1"
    )
    finish_full_scan(service, second, snapshot_max=40)
    service.client.latest_message_id = 45
    service.owner_loop = asyncio.get_running_loop()

    queued = await service.queue_scheduled_incrementals()

    assert [job["library_id"] for job in queued] == [first["id"]]
    assert service.store.get_library(first["id"])["last_error"] is None
    assert service.store.get_library(second["id"])["last_error"] == (
        "channel_unavailable"
    )
    assert service.store.get_library(second["id"])["last_error_at"] is not None

    service.client.private_chats.clear()
    await service.queue_incremental(second["id"], skip_if_unchanged=True)

    assert service.store.get_library(second["id"])["last_error"] is None


@async_test
async def test_scheduled_incremental_sweep_skips_only_the_channel_being_rescanned(
    tmp_path,
):
    service, first, _sleep = make_service(tmp_path)
    finish_full_scan(service, first, snapshot_max=40)
    second, _ = service.store.create_or_get_library(
        -1002, "channel", "two", "Two", "https://t.me/two/1"
    )
    service.store.create_scan_job(second["id"], "full", 1, 50)
    service.client.latest_message_id = 45
    service.owner_loop = asyncio.get_running_loop()

    queued = await service.queue_scheduled_incrementals()

    assert [job["library_id"] for job in queued] == [first["id"]]
    assert service.store.get_latest_job(second["id"])["kind"] == "full"


@async_test
async def test_scheduled_incremental_continues_after_new_full_scan_appears(
    tmp_path, monkeypatch
):
    service, first, _sleep = make_service(tmp_path)
    finish_full_scan(service, first, snapshot_max=40)
    second, _ = service.store.create_or_get_library(
        -1002, "channel", "two", "Two", "https://t.me/two/1"
    )
    finish_full_scan(service, second, snapshot_max=40)
    third, _ = service.store.create_or_get_library(
        -1003, "channel", "three", "Three", "https://t.me/three/1"
    )
    service.client.latest_message_id = 45
    service.owner_loop = asyncio.get_running_loop()
    original_queue = service.queue_incremental

    async def queue_then_add_full(library_id, *, skip_if_unchanged=False):
        job = await original_queue(library_id, skip_if_unchanged=skip_if_unchanged)
        if service.store.get_latest_job(third["id"]) is None:
            service.store.create_scan_job(third["id"], "full", 1, 50)
        return job

    monkeypatch.setattr(service, "queue_incremental", queue_then_add_full)

    queued = await service.queue_scheduled_incrementals()

    assert [job["library_id"] for job in queued] == [first["id"], second["id"]]
    assert service.store.get_latest_job(third["id"])["kind"] == "full"


@async_test
async def test_repair_defaults_to_all_failures_and_resolves_complete_closures(
    tmp_path,
):
    service, library, sleep = make_service(tmp_path)
    _full, failures = finish_partial_scan(
        service,
        library,
        [(5, 6, 1, 20), (15, 16, 11, 40)],
        messages=(
            fake_media(1, "Alpha"),
            fake_media(11, "Bravo"),
            fake_media(21, "Charlie"),
        ),
    )

    repair = service.queue_repair(library["id"])
    await service._run_job(repair)

    assert service.client.requested_ids == [[5, 6], [15, 16]]
    assert sleep.delays == []
    targets = service.store.list_repair_targets(repair["id"])
    assert [target["failure_id"] for target in targets] == [
        failures[0]["id"],
        failures[1]["id"],
    ]
    assert [target["status"] for target in targets] == ["completed", "completed"]
    assert [target["failure_status"] for target in targets] == [
        "resolved",
        "resolved",
    ]
    assert service.store.get_job(repair["id"])["status"] == "completed"
    assert service.store.get_library(library["id"])["status"] == "ready"


@async_test
async def test_selected_repair_resolves_only_successful_target(tmp_path):
    service, library, _sleep = make_service(tmp_path)
    _full, failures = finish_partial_scan(
        service,
        library,
        [(5, 6, 1, 20), (25, 26, 21, 40)],
        messages=(fake_media(1, "Alpha"), fake_media(21, "Bravo")),
    )

    repair = service.queue_repair(library["id"], [failures[1]["id"]])
    await service._run_job(repair)

    assert service.client.requested_ids == [[25, 26]]
    assert service.store.get_job(repair["id"])["status"] == "partial"
    with service.store.connect() as connection:
        statuses = {
            row["id"]: row["status"]
            for row in connection.execute(
                "SELECT id, status FROM channel_scan_failures ORDER BY id"
            )
        }
    assert statuses == {
        failures[0]["id"]: "open",
        failures[1]["id"]: "resolved",
    }


@async_test
async def test_repair_resumes_each_target_from_its_persisted_cursor(tmp_path):
    service, library, _sleep = make_service(tmp_path)
    _full, failures = finish_partial_scan(
        service,
        library,
        [(1, 100, 1, 120)],
        snapshot_max=120,
    )
    repair = service.queue_repair(library["id"], [failures[0]["id"]])
    interrupted = InterruptingSleep()
    service.sleep = interrupted

    with pytest.raises(asyncio.CancelledError):
        await service._run_job(repair)

    target = service.store.list_repair_targets(repair["id"])[0]
    assert target["next_message_id"] == 51
    assert service.store.get_job(repair["id"])["status"] == "queued"

    service.sleep = SleepRecorder()
    await service._run_job(service.store.get_job(repair["id"]))

    assert service.client.requested_ids == [
        list(range(1, 51)),
        list(range(51, 101)),
    ]
    assert service.store.list_repair_targets(repair["id"])[0]["status"] == "completed"


@async_test
async def test_later_repair_closure_survives_earlier_target_and_failed_retry(
    tmp_path,
):
    service, library, _sleep = make_service(tmp_path)
    _full, failures = finish_partial_scan(
        service,
        library,
        [(5, 6, 1, 20), (25, 26, 11, 40)],
        snapshot_max=50,
        messages=(
            fake_media(1, "Alpha"),
            fake_media(11, "Bravo"),
            fake_media(21, "Charlie"),
            fake_media(31, "Delta"),
            fake_media(41, "Echo"),
        ),
    )
    repair = service.queue_repair(library["id"])
    service.client.failures = [None] + [errors.InternalServerError()] * 4

    await service._run_job(repair)

    failed = service.store.get_job(repair["id"])
    first_targets = {
        target["failure_id"]: target
        for target in service.store.list_repair_targets(repair["id"])
    }
    assert failed["status"] == "failed"
    assert first_targets[failures[0]["id"]]["status"] == "completed"
    assert first_targets[failures[0]["id"]]["failure_status"] == "resolved"
    assert first_targets[failures[1]["id"]]["status"] == "queued"
    assert first_targets[failures[1]["id"]]["failure_status"] == "repairing"
    assert first_targets[failures[1]["id"]]["uncertain_through_message_id"] == 40

    retried = service.retry_failed_job(library["id"], failed["id"])
    retry_targets = service.store.list_repair_targets(retried["id"])
    assert len(retry_targets) == 1
    assert retry_targets[0]["failure_id"] == failures[1]["id"]
    assert retry_targets[0]["uncertain_through_message_id"] == 40

    await service._run_job(retried)

    completed_target = service.store.list_repair_targets(retried["id"])[0]
    assert completed_target["status"] == "completed"
    assert completed_target["failure_status"] == "resolved"
    assert service.store.get_job(retried["id"])["status"] == "completed"
    assert service.store.get_library(library["id"])["status"] == "ready"
    with service.store.connect() as connection:
        failure_statuses = connection.execute(
            """
            SELECT status FROM channel_scan_failures
            WHERE library_id = ? ORDER BY id
            """,
            (library["id"],),
        ).fetchall()
        uncertain_count = connection.execute(
            """
            SELECT COUNT(*) FROM channel_packages
            WHERE library_id = ? AND boundary_status = 'uncertain'
            """,
            (library["id"],),
        ).fetchone()[0]
    assert [row["status"] for row in failure_statuses] == ["resolved", "resolved"]
    assert uncertain_count == 0


def test_retry_failed_job_preserves_kind_snapshot_and_checkpoint(tmp_path):
    async def scenario():
        service, library, _sleep = make_service(tmp_path)
        finish_full_scan(service, library, snapshot_max=10)
        failed = service.store.create_scan_job(library["id"], "incremental", 11, 20)
        service.store.transition_job(failed["id"], "running")
        service.store.commit_fetched_batch(failed["id"], [], end_id=15)
        service.store.commit_indexed_revision(failed["id"], 15)
        service.store.transition_job(failed["id"], "failed", last_error="offline")

        retried = service.retry_failed_job(library["id"], failed["id"])

        assert retried["id"] != failed["id"]
        assert retried["kind"] == "incremental"
        assert retried["start_message_id"] == 11
        assert retried["next_message_id"] == 16
        assert retried["snapshot_max_message_id"] == 20

    asyncio.run(scenario())


@async_test
async def test_full_incremental_and_repair_use_one_range_runner(tmp_path, monkeypatch):
    calls = []

    async def capture_range(job, start_id, end_id, delay_range):
        calls.append(
            (
                job["kind"],
                job.get("repair_failure_id"),
                start_id,
                end_id,
                delay_range,
            )
        )
        raise asyncio.CancelledError

    full_service, full_library, _sleep = make_service(tmp_path / "full")
    full = full_service.store.create_scan_job(full_library["id"], "full", 1, 10)
    monkeypatch.setattr(full_service, "_scan_range", capture_range)
    with pytest.raises(asyncio.CancelledError):
        await full_service._run_job(full)

    incremental_service, incremental_library, _sleep = make_service(
        tmp_path / "incremental"
    )
    finish_full_scan(incremental_service, incremental_library, snapshot_max=10)
    incremental_service.owner_loop = asyncio.get_running_loop()
    incremental_service.client.latest_message_id = 15
    incremental = await incremental_service.queue_incremental(incremental_library["id"])
    monkeypatch.setattr(incremental_service, "_scan_range", capture_range)
    with pytest.raises(asyncio.CancelledError):
        await incremental_service._run_job(incremental)

    repair_service, repair_library, _sleep = make_service(tmp_path / "repair")
    _full, failures = finish_partial_scan(
        repair_service,
        repair_library,
        [(5, 6, 1, 10)],
        snapshot_max=10,
    )
    repair = repair_service.queue_repair(repair_library["id"])
    monkeypatch.setattr(repair_service, "_scan_range", capture_range)
    with pytest.raises(asyncio.CancelledError):
        await repair_service._run_job(repair)

    assert calls == [
        ("full", None, 1, 10, (5.0, 5.0)),
        ("incremental", None, 11, 15, (1.0, 2.0)),
        ("repair", failures[0]["id"], 5, 6, (1.0, 2.0)),
    ]


@async_test
async def test_runner_retries_only_index_after_downloading_revision_clears(
    tmp_path, monkeypatch
):
    service, library, _sleep = make_service(tmp_path)
    finish_full_scan(
        service,
        library,
        snapshot_max=2,
        messages=(fake_media(1, "Alpha"), fake_media(2)),
    )
    with service.store.connect() as connection:
        package_id = connection.execute(
            "SELECT id FROM channel_packages WHERE library_id = ?",
            (library["id"],),
        ).fetchone()[0]

    def begin_download():
        with service.store.connect() as connection:
            connection.execute(
                """
                UPDATE channel_packages
                SET current_download_status = 'downloading'
                WHERE id = ?
                """,
                (package_id,),
            )

    waits = []

    async def finish_download():
        waits.append(True)
        with service.store.connect() as connection:
            connection.execute(
                """
                UPDATE channel_packages
                SET current_download_status = 'cancelled'
                WHERE id = ?
                """,
                (package_id,),
            )

    service.client.on_request = begin_download
    monkeypatch.setattr(service.gate, "wait_until_downloads_idle", finish_download)
    service.owner_loop = asyncio.get_running_loop()
    service.client.latest_message_id = 3
    incremental = await service.queue_incremental(library["id"])

    await service._run_job(incremental)

    with service.store.connect() as connection:
        package = dict(
            connection.execute(
                "SELECT * FROM channel_packages WHERE id = ?", (package_id,)
            ).fetchone()
        )
    assert service.client.requested_ids == [[3]]
    assert waits == [True]
    assert package["end_message_id"] == 3
    assert package["current_download_status"] == "cancelled"
    assert service.store.get_job(incremental["id"])["status"] == "completed"


@async_test
async def test_full_scan_resumes_from_persisted_next_message_id(tmp_path):
    service, library, _sleep = make_service(tmp_path)
    job = service.store.create_scan_job(library["id"], "full", 1, 100)
    running = service.store.transition_job(job["id"], "running")
    service.store.commit_fetched_batch(running["id"], [], end_id=50)
    service.store.commit_indexed_revision(running["id"], 50)
    service.store.transition_job(running["id"], "queued")

    await service._run_job(service.store.get_job(job["id"]))

    assert service.client.requested_ids == [list(range(51, 101))]
    assert service.store.get_job(job["id"])["status"] == "completed"


@async_test
async def test_resume_reindexes_fetched_checkpoint_without_refetching(tmp_path):
    service, library, _sleep = make_service(tmp_path)
    job = service.store.create_scan_job(library["id"], "full", 1, 50)
    running = service.store.transition_job(job["id"], "running")
    service.store.commit_fetched_batch(
        running["id"], [extract_media_row(fake_media(1, "Alpha"))], end_id=50
    )
    service.store.transition_job(running["id"], "queued")

    await service._run_job(service.store.get_job(job["id"]))

    current = service.store.get_job(job["id"])
    assert service.client.requested_ids == []
    assert current["fetched_through_message_id"] == 50
    assert current["indexed_through_message_id"] == 50
    assert current["status"] == "completed"


@pytest.mark.parametrize(
    ("command", "expected_status"),
    [("pause", "paused_user"), ("stop_job", "stopped")],
)
@async_test
async def test_control_request_applies_after_successful_batch_boundary(
    tmp_path, command, expected_status
):
    service, library, _sleep = make_service(tmp_path)
    job = service.store.create_scan_job(library["id"], "full", 1, 100)
    service.client.on_request = lambda: getattr(service, command)(job["id"])

    await service._run_job(job)

    current = service.store.get_job(job["id"])
    assert service.client.requested_ids == [list(range(1, 51))]
    assert current["fetched_through_message_id"] == 50
    assert current["indexed_through_message_id"] == 50
    assert current["status"] == expected_status
    assert current["control_requested"] is None


@async_test
async def test_download_activity_auto_pauses_requeues_and_sends_no_batch(tmp_path):
    service, library, _sleep = make_service(tmp_path)
    job = service.store.create_scan_job(library["id"], "full", 1, 50)
    download = await service.gate.acquire_download()

    scan = asyncio.create_task(service._run_job(job))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert service.store.get_job(job["id"])["status"] == "auto_paused_download"
    assert service.client.requested_ids == []

    await download.release_and_wait()
    await asyncio.wait_for(scan, 1)

    assert service.store.get_job(job["id"])["status"] == "queued"
    assert service.client.requested_ids == []


@async_test
async def test_transient_errors_retry_with_configured_delays(tmp_path):
    service, library, sleep = make_service(tmp_path)
    service.client.failures = [
        errors.InternalServerError(),
        errors.InternalServerError(),
        errors.InternalServerError(),
    ]
    job = service.store.create_scan_job(library["id"], "full", 1, 50)

    await service._run_job(job)

    assert service.client.requested_ids == [list(range(1, 51))] * 4
    assert sleep.delays == [5.0, 15.0, 45.0]
    current = service.store.get_job(job["id"])
    assert current["retry_count"] == 0
    assert current["status"] == "completed"


@async_test
async def test_retry_resume_uses_only_remaining_persisted_delays(tmp_path):
    service, library, sleep = make_service(tmp_path)
    job = service.store.create_scan_job(library["id"], "full", 1, 50)
    service.store.transition_job(job["id"], "running")
    service.store.record_job_retry(job["id"], "interrupted first retry")
    service.store.transition_job(job["id"], "queued")
    service.client.failures = [
        errors.InternalServerError(),
        errors.InternalServerError(),
    ]

    await service._run_job(service.store.get_job(job["id"]))

    assert service.client.requested_ids == [list(range(1, 51))] * 3
    assert sleep.delays == [15.0, 45.0]
    current = service.store.get_job(job["id"])
    assert current["retry_count"] == 0
    assert current["status"] == "completed"


@async_test
async def test_repeated_restarts_cannot_exceed_batch_retry_budget(tmp_path):
    service, library, _sleep = make_service(tmp_path)
    job = service.store.create_scan_job(library["id"], "full", 1, 50)
    service.client.failures = [errors.InternalServerError()] * 4

    for expected_count, expected_delay in [(1, 5.0), (2, 15.0), (3, 45.0)]:
        interrupted_sleep = InterruptingSleep()
        service.sleep = interrupted_sleep
        with pytest.raises(asyncio.CancelledError):
            await service._run_job(service.store.get_job(job["id"]))
        current = service.store.get_job(job["id"])
        assert current["status"] == "queued"
        assert current["retry_count"] == expected_count
        assert interrupted_sleep.delays == [expected_delay]

    service.sleep = SleepRecorder()
    await service._run_job(service.store.get_job(job["id"]))

    current = service.store.get_job(job["id"])
    assert len(service.client.requested_ids) == 4
    assert current["status"] == "partial"
    assert current["retry_count"] == 0


@async_test
async def test_success_resets_retry_budget_before_next_batch(tmp_path):
    config = ChannelLibraryConfig(
        full_scan_batch_size=50,
        full_scan_delay_min_sec=7.0,
        full_scan_delay_max_sec=7.0,
        transient_retry_delays_sec=(5.0, 15.0, 45.0),
    )
    service, library, sleep = make_service(tmp_path, config=config)
    service.client.failures = [
        errors.InternalServerError(),
        None,
        errors.InternalServerError(),
    ]
    job = service.store.create_scan_job(library["id"], "full", 1, 100)

    await service._run_job(job)

    assert service.client.requested_ids == [
        list(range(1, 51)),
        list(range(1, 51)),
        list(range(51, 101)),
        list(range(51, 101)),
    ]
    assert sleep.delays == [5.0, 7.0, 5.0]
    current = service.store.get_job(job["id"])
    assert current["retry_count"] == 0
    assert current["status"] == "completed"


@async_test
async def test_final_transient_batch_failure_is_recorded_and_scan_continues(tmp_path):
    service, library, sleep = make_service(tmp_path)
    service.client.failures = [errors.InternalServerError()] * 4
    job = service.store.create_scan_job(library["id"], "full", 1, 100)

    await service._run_job(job)

    current = service.store.get_job(job["id"])
    assert service.client.requested_ids[-1] == list(range(51, 101))
    assert current["status"] == "partial"
    assert current["fetched_through_message_id"] == 100
    assert current["indexed_through_message_id"] == 100
    assert sleep.delays == [5.0, 15.0, 45.0]


@async_test
async def test_flood_wait_persists_absolute_deadline_without_retry(tmp_path):
    service, library, sleep = make_service(tmp_path, random_value=2.0)
    service.client.failures = [errors.FloodWait(20)]
    job = service.store.create_scan_job(library["id"], "full", 1, 50)
    before = time.time()

    await service._run_job(job)

    current = service.store.get_job(job["id"])
    assert current["status"] == "waiting_rate_limit"
    assert before + 22 <= current["wait_until"] <= time.time() + 22
    assert current["wait_reason"] == "FloodWait"
    assert current["fetched_through_message_id"] == 0
    assert current["retry_count"] == 0
    assert sleep.delays == []


@async_test
async def test_permanent_permission_error_fails_without_advancing(tmp_path):
    service, library, _sleep = make_service(tmp_path)
    service.client.failures = [errors.ChannelPrivate()]
    job = service.store.create_scan_job(library["id"], "full", 1, 50)

    await service._run_job(job)

    current = service.store.get_job(job["id"])
    assert current["status"] == "failed"
    assert current["fetched_through_message_id"] == 0
    assert "CHANNEL_PRIVATE" in current["last_error"]


@async_test
async def test_sqlite_failure_never_advances_checkpoint(tmp_path, monkeypatch):
    service, library, _sleep = make_service(tmp_path)
    job = service.store.create_scan_job(library["id"], "full", 1, 50)

    def fail_commit(*_args, **_kwargs):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(service.store, "commit_fetched_batch", fail_commit)

    await service._run_job(job)

    current = service.store.get_job(job["id"])
    assert current["status"] == "failed"
    assert current["fetched_through_message_id"] == 0
    assert current["next_message_id"] == 1


@async_test
async def test_sqlite_failure_while_recording_failed_range_stops_job(
    tmp_path, monkeypatch
):
    service, library, _sleep = make_service(tmp_path)
    service.client.failures = [errors.InternalServerError()] * 4
    job = service.store.create_scan_job(library["id"], "full", 1, 50)

    def fail_record(*_args, **_kwargs):
        raise sqlite3.OperationalError("failure table unavailable")

    monkeypatch.setattr(service.store, "record_failed_range", fail_record)

    await service._run_job(job)

    current = service.store.get_job(job["id"])
    assert current["status"] == "failed"
    assert current["fetched_through_message_id"] == 0
    assert current["next_message_id"] == 1


@async_test
async def test_start_stop_are_idempotent_and_recover_interrupted_job(tmp_path):
    service, library, _sleep = make_service(tmp_path)
    job = service.store.create_scan_job(library["id"], "full", 1, 50)
    service.store.transition_job(job["id"], "running")
    service.pause(job["id"])

    await service.start()
    scheduler = service.scheduler_task
    await service.start()

    assert service.owner_loop is asyncio.get_running_loop()
    assert service.scheduler_task is scheduler
    assert service.store.get_job(job["id"])["status"] == "paused_user"

    await service.stop()
    await service.stop()
    assert scheduler.done()


@async_test
async def test_start_and_stop_own_disabled_global_incremental_cron_task(tmp_path):
    service, _library, _sleep = make_service(tmp_path)
    await service.start()
    cron_task = service.incremental_cron_task

    assert cron_task is not None and not cron_task.done()
    assert service.get_incremental_scan_settings()["enabled"] is False

    await service.stop()

    assert cron_task.done()
    assert service.incremental_cron_task is None


@async_test
async def test_incremental_cron_hot_enable_wakes_without_restart(tmp_path, monkeypatch):
    service, _library, _sleep = make_service(tmp_path)
    triggered = asyncio.Event()

    async def queue_once():
        triggered.set()
        service.store.save_incremental_scan_settings(False, "* * * * *", "UTC")
        return []

    monkeypatch.setattr(
        service, "_seconds_until_next_incremental_scan", lambda _settings: 0
    )
    monkeypatch.setattr(service, "queue_scheduled_incrementals", queue_once)
    await service.start()

    updated = await service.update_incremental_scan_settings(True, "* * * * *", "UTC")
    await asyncio.wait_for(triggered.wait(), timeout=1)

    assert updated["enabled"] is True
    assert (
        service.store.get_incremental_scan_settings()["last_triggered_at"] is not None
    )
    await service.stop()


@async_test
async def test_incremental_cron_hot_disable_prevents_pending_tick(
    tmp_path, monkeypatch
):
    service, _library, _sleep = make_service(tmp_path)
    triggered = asyncio.Event()

    async def record_tick():
        triggered.set()
        return []

    monkeypatch.setattr(
        service, "_seconds_until_next_incremental_scan", lambda _settings: 0.05
    )
    monkeypatch.setattr(service, "queue_scheduled_incrementals", record_tick)
    await service.start()
    await service.update_incremental_scan_settings(True, "* * * * *", "UTC")
    await asyncio.sleep(0)
    disabled = await service.update_incremental_scan_settings(False, "* * * * *", "UTC")
    await asyncio.sleep(0.1)

    assert disabled["enabled"] is False
    assert not triggered.is_set()
    await service.stop()


@async_test
async def test_invalid_incremental_cron_update_does_not_replace_state(tmp_path):
    service, _library, _sleep = make_service(tmp_path)
    await service.start()
    before = service.get_incremental_scan_settings()

    with pytest.raises(ValueError):
        await service.update_incremental_scan_settings(
            True, "not a cron", "Asia/Shanghai"
        )

    assert service.get_incremental_scan_settings() == before
    await service.stop()


@async_test
async def test_cron_update_does_not_cancel_active_telegram_snapshot(tmp_path):
    client = BlockingHistoryClient()
    service, library, _sleep = make_service(tmp_path, client=client)
    finish_full_scan(service, library, snapshot_max=4)
    await service.start()

    snapshot_task = asyncio.create_task(service.queue_incremental(library["id"]))
    await client.history_started.wait()
    await service.update_incremental_scan_settings(
        True, "*/15 * * * *", "Asia/Shanghai"
    )

    assert not snapshot_task.done()
    client.release_history.set()
    result = await snapshot_task
    assert result["kind"] == "incremental"
    await service.stop()


@async_test
async def test_second_service_cannot_recover_store_owned_by_live_service(
    tmp_path, monkeypatch
):
    first, library, _sleep = make_service(tmp_path)
    await first.start()
    job = first.store.create_scan_job(library["id"], "full", 1, 50)
    first.store.transition_job(job["id"], "running")
    before = first.store.get_job(job["id"])

    second, _library, _sleep = make_service(tmp_path)
    original_recover = second.store.recover_interrupted_jobs
    recovery_calls = []

    def tracked_recover(*args, **kwargs):
        recovery_calls.append(True)
        return original_recover(*args, **kwargs)

    monkeypatch.setattr(second.store, "recover_interrupted_jobs", tracked_recover)

    with pytest.raises(RuntimeError, match="already owned"):
        await second.start()

    assert recovery_calls == []
    assert second.store.get_job(job["id"]) == before

    await first.stop()
    await second.start()
    assert recovery_calls == [True]
    assert second.store.get_job(job["id"])["status"] == "queued"
    await second.stop()


@async_test
async def test_stop_waits_for_active_request_and_checkpoint_boundary(tmp_path):
    client = BlockingClient()
    service, library, _sleep = make_service(tmp_path, client=client)
    job = service.store.create_scan_job(library["id"], "full", 1, 50)
    await service.start()
    await asyncio.wait_for(client.request_started.wait(), 1)

    stopping = asyncio.create_task(service.stop())
    await asyncio.sleep(0)
    assert not stopping.done()
    assert client.was_cancelled is False

    client.release_request.set()
    await asyncio.wait_for(stopping, 1)

    current = service.store.get_job(job["id"])
    assert client.was_cancelled is False
    assert current["fetched_through_message_id"] == 50
    assert current["indexed_through_message_id"] == 50
    assert current["status"] == "queued"


@async_test
async def test_cancelled_stop_retains_ownership_until_internal_cleanup_finishes(
    tmp_path,
):
    client = BlockingClient()
    service, library, _sleep = make_service(tmp_path, client=client)
    job = service.store.create_scan_job(library["id"], "full", 1, 50)
    await service.start()
    await asyncio.wait_for(client.request_started.wait(), 1)

    stopping = asyncio.create_task(service.stop())
    await asyncio.sleep(0)
    cleanup = service._shutdown_task
    assert cleanup is not None and not cleanup.done()

    stopping.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stopping

    successor, _library, _sleep = make_service(tmp_path)
    with pytest.raises(RuntimeError, match="already owned"):
        await successor.start()
    assert client.was_cancelled is False
    assert service.scheduler_task is not None and not service.scheduler_task.done()
    assert cleanup.cancelled() is False

    client.release_request.set()
    await service.stop()

    current = service.store.get_job(job["id"])
    assert service._shutdown_task is cleanup
    assert cleanup.done() and not cleanup.cancelled()
    assert service.scheduler_task.done()
    assert client.was_cancelled is False
    assert current["fetched_through_message_id"] == 50
    assert current["indexed_through_message_id"] == 50
    assert current["status"] == "queued"

    service.store.transition_job(job["id"], "running")
    await successor.start()
    assert successor.store.get_job(job["id"])["status"] == "queued"
    await successor.stop()


@async_test
async def test_scheduler_runs_multiple_libraries_strictly_serially(tmp_path):
    service, first, _sleep = make_service(tmp_path)
    second, _ = service.store.create_or_get_library(
        -1002, "channel", "two", "Two", "https://t.me/two/1"
    )
    first_job = service.store.create_scan_job(first["id"], "full", 1, 1)
    second_job = service.store.create_scan_job(second["id"], "full", 1, 1)

    await service.start()
    deadline = asyncio.get_running_loop().time() + 1
    while (
        service.store.get_job(second_job["id"])["status"] != "completed"
        and asyncio.get_running_loop().time() < deadline
    ):
        await asyncio.sleep(0)
    await service.stop()

    assert service.store.get_job(first_job["id"])["status"] == "completed"
    assert service.store.get_job(second_job["id"])["status"] == "completed"
    assert service.client.requested_chats == [-1001, -1002]


@async_test
async def test_resolve_creates_snapshot_once_and_duplicate_returns_existing(tmp_path):
    client = FakeClient()
    client.latest_message_id = 87
    service, _library, _sleep = make_service(tmp_path, client=client)
    with service.store.connect() as connection:
        connection.execute("DELETE FROM channel_scan_jobs")
        connection.execute("DELETE FROM channel_libraries")
    await service.start()

    created = await service.resolve_and_create_library("https://t.me/demo/20")
    duplicate = await service.resolve_and_create_library("https://t.me/demo/21")

    assert created.created is True
    assert created.job["snapshot_max_message_id"] == 87
    assert duplicate.created is False
    assert duplicate.library["id"] == created.library["id"]
    assert duplicate.job["id"] == created.job["id"]
    assert client.call_loops and set(client.call_loops) == {service.owner_loop}
    await service.stop()


@async_test
async def test_threadsafe_submit_runs_resolution_on_owner_loop(tmp_path):
    client = FakeClient()
    client.latest_message_id = 3
    service, _library, _sleep = make_service(tmp_path, client=client)
    with service.store.connect() as connection:
        connection.execute("DELETE FROM channel_scan_jobs")
        connection.execute("DELETE FROM channel_libraries")
    await service.start()

    submitted = await asyncio.to_thread(
        service.submit_library_link_threadsafe, "https://t.me/demo/1"
    )
    result = await asyncio.wrap_future(submitted)

    assert result.created is True
    assert client.call_loops and set(client.call_loops) == {service.owner_loop}
    assert threading.current_thread() is threading.main_thread()
    await service.stop()


@async_test
async def test_stop_drains_blocking_link_command_before_returning(tmp_path):
    client = BlockingLinkClient()
    service, _library, _sleep = make_service(tmp_path, client=client)
    with service.store.connect() as connection:
        connection.execute("DELETE FROM channel_scan_jobs")
        connection.execute("DELETE FROM channel_libraries")
    await service.start()

    submitted = await asyncio.to_thread(
        service.submit_library_link_threadsafe, "https://t.me/demo/1"
    )
    await asyncio.wait_for(client.link_started.wait(), 1)
    stopping = asyncio.create_task(service.stop())
    await asyncio.sleep(0)

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(asyncio.shield(stopping), 0.05)
    client.release_link.set()
    result = await asyncio.wrap_future(submitted)
    await asyncio.wait_for(stopping, 1)
    calls_after_stop = len(client.call_loops)
    with pytest.raises(RuntimeError, match="not accepting"):
        service.submit_library_link_threadsafe("https://t.me/demo/2")
    with pytest.raises(RuntimeError, match="not accepting"):
        service.schedule_download_batch_threadsafe(999)
    await asyncio.sleep(0)
    assert result.created is True
    assert len(client.call_loops) == calls_after_stop


@async_test
async def test_stop_rejects_command_while_scheduler_request_is_draining(tmp_path):
    client = BlockingClient()
    service, library, _sleep = make_service(tmp_path, client=client)
    service.store.create_scan_job(library["id"], "full", 1, 50)
    await service.start()
    await asyncio.wait_for(client.request_started.wait(), 1)

    stopping = asyncio.create_task(service.stop())
    await asyncio.sleep(0)

    with pytest.raises(RuntimeError, match="not accepting"):
        service.submit_library_link_threadsafe("https://t.me/demo/2")
    client.release_request.set()
    await asyncio.wait_for(stopping, 1)


@async_test
async def test_stop_tracks_incremental_scheduled_before_coroutine_starts(tmp_path):
    client = BlockingHistoryClient()
    service, library, _sleep = make_service(tmp_path, client=client)
    full = service.store.create_scan_job(library["id"], "full", 1, 0)
    service.store.transition_job(full["id"], "running")
    service.store.transition_job(full["id"], "completed")
    await service.start()

    submitted = service.submit_incremental_threadsafe(library["id"])
    stopping = asyncio.create_task(service.stop())
    await asyncio.wait_for(client.history_started.wait(), 1)

    assert not stopping.done()
    client.release_history.set()
    incremental = await asyncio.wrap_future(submitted)
    await asyncio.wait_for(stopping, 1)
    assert incremental["kind"] == "incremental"
    assert service.store.get_job(incremental["id"])["status"] == "queued"


@async_test
async def test_resolve_rejects_non_channel_chat(tmp_path):
    client = FakeClient()
    client.chat.type = "private"
    service, _library, _sleep = make_service(tmp_path, client=client)
    await service.start()

    with pytest.raises(ValueError, match="channel or supergroup"):
        await service.resolve_and_create_library("https://t.me/demo/1")

    await service.stop()


@async_test
async def test_comment_mode_rescans_historical_post_only_when_count_changes(
    tmp_path, monkeypatch
):
    class CommentClient(FakeClient):
        def __init__(self):
            super().__init__()
            self.latest_message_id = 1
            self.comment_count = 2
            self.available_comment_count = 2

        async def get_messages(self, chat_id, message_ids):
            ids = list(message_ids) if isinstance(message_ids, list) else [message_ids]
            self.requested_chats.append(chat_id)
            self.requested_ids.append(ids)
            messages = []
            for message_id in ids:
                if message_id != 1:
                    messages.append(SimpleNamespace(id=message_id, empty=True))
                    continue
                messages.append(
                    SimpleNamespace(
                        id=1,
                        empty=False,
                        text="Source post",
                        caption=None,
                        media=None,
                        media_group_id=None,
                        date=datetime.datetime.now(UTC) - datetime.timedelta(days=1),
                        replies=SimpleNamespace(comments=self.comment_count),
                        raw=None,
                        audio=None,
                        document=None,
                        photo=None,
                        video=None,
                        voice=None,
                        video_note=None,
                    )
                )
            return messages[0] if len(messages) == 1 else messages

    scan_counts = []

    async def fake_scan_post_comments(
        _client, _chat_id, _post_id, expected_comment_count
    ):
        scan_counts.append(expected_comment_count)
        comments = []
        available_count = min(
            expected_comment_count, client.available_comment_count
        )
        for offset in range(available_count):
            comment = fake_media(101 + offset, f"Comment {offset + 1}")
            comment.chat = SimpleNamespace(id=-2001)
            comments.append(comment)
        return SimpleNamespace(
            discussion_group_id=-2001,
            comments=comments,
            failed_comment_ids=[],
        )

    monkeypatch.setattr(
        "media_downloader.scan_post_comments", fake_scan_post_comments
    )
    client = CommentClient()
    service, library, _sleep = make_service(tmp_path, client=client)
    with service.store.connect() as connection:
        connection.execute(
            "UPDATE channel_libraries SET scan_mode = 'comments' WHERE id = ?",
            (library["id"],),
        )
    full = service.store.create_scan_job(library["id"], "full", 1, 1)

    await service._run_job(full)

    packages = service.store.list_packages_aggregate(
        [], PackageFilter()
    ).items
    assert scan_counts == [2]
    assert len(packages) == 1
    assert packages[0]["package_kind"] == "comment"
    assert packages[0]["source_post_id"] == 1
    assert packages[0]["media_count"] == 2

    service.owner_loop = asyncio.get_running_loop()
    unchanged = await service.queue_incremental(library["id"])
    await service._run_job(unchanged)
    assert scan_counts == [2]

    client.comment_count = 3
    delayed = await service.queue_incremental(library["id"])
    await service._run_job(delayed)

    assert scan_counts == [2, 3]
    assert service.store.get_source_post(library["id"], 1)[
        "scanned_comment_count"
    ] == 2

    client.available_comment_count = 3
    changed = await service.queue_incremental(library["id"])
    await service._run_job(changed)

    refreshed = service.store.get_package(packages[0]["id"])
    assert scan_counts == [2, 3, 3]
    assert refreshed["media_count"] == 3
    assert refreshed["source_comment_count"] == 3


def test_explicit_package_batches_never_touch_selection_state(tmp_path):
    from module.task_state import TaskStateStore
    from tests.module.test_channel_library_web import (
        build_app,
        insert_package,
        insert_package_item,
    )

    app = build_app(tmp_path)
    store = ChannelLibraryStore(tmp_path / "channel-library.sqlite3")
    store.initialize()
    service = ChannelLibraryService(
        app,
        SimpleNamespace(),
        store,
        ChannelLibraryConfig(),
        task_store=TaskStateStore(storage_path=tmp_path / "web-tasks.sqlite3"),
    )
    library, _job, _created = store.create_or_get_library_with_full_job(
        -1001, "channel", "demo", "Demo", "https://t.me/demo/1", 10
    )
    with store.connect() as connection:
        connection.execute(
            "UPDATE channel_libraries SET status = 'ready' WHERE id = ?",
            (library["id"],),
        )
    first = insert_package(store, library["id"], 10)
    second = insert_package(store, library["id"], 20)
    insert_package_item(store, library["id"], first, 10)
    insert_package_item(store, library["id"], second, 20)
    store.set_package_selected_aggregate(first, True)
    before = store.selection_summary_aggregate()

    results = service.create_download_batches_for_packages([first, second], "mcp-key-1")

    assert len(results) == 1
    assert all(created for _batch, created in results)
    assert store.selection_summary_aggregate() == before
    app.loop.close()


def test_explicit_package_batches_are_idempotent(tmp_path):
    from module.task_state import TaskStateStore
    from tests.module.test_channel_library_web import (
        build_app,
        insert_package,
        insert_package_item,
    )

    app = build_app(tmp_path)
    store = ChannelLibraryStore(tmp_path / "channel-library.sqlite3")
    store.initialize()
    service = ChannelLibraryService(
        app,
        SimpleNamespace(),
        store,
        ChannelLibraryConfig(),
        task_store=TaskStateStore(storage_path=tmp_path / "web-tasks.sqlite3"),
    )
    library, _job, _created = store.create_or_get_library_with_full_job(
        -1001, "channel", "demo", "Demo", "https://t.me/demo/1", 10
    )
    with store.connect() as connection:
        connection.execute(
            "UPDATE channel_libraries SET status = 'ready' WHERE id = ?",
            (library["id"],),
        )
    package_id = insert_package(store, library["id"], 10)
    insert_package_item(store, library["id"], package_id, 10)

    first = service.create_download_batches_for_packages([package_id], "mcp-key-2")
    second = service.create_download_batches_for_packages([package_id], "mcp-key-2")

    assert first[0][1] is True
    assert second[0][1] is False
    assert first[0][0]["task_id"] == second[0][0]["task_id"]
    app.loop.close()


def test_explicit_package_batches_reject_unstable_packages(tmp_path):
    from module.task_state import TaskStateStore
    from tests.module.test_channel_library_web import build_app, insert_package

    app = build_app(tmp_path)
    store = ChannelLibraryStore(tmp_path / "channel-library.sqlite3")
    store.initialize()
    service = ChannelLibraryService(
        app,
        SimpleNamespace(),
        store,
        ChannelLibraryConfig(),
        task_store=TaskStateStore(storage_path=tmp_path / "web-tasks.sqlite3"),
    )
    library, _job, _created = store.create_or_get_library_with_full_job(
        -1001, "channel", "demo", "Demo", "https://t.me/demo/1", 10
    )
    package_id = insert_package(
        store, library["id"], 10, boundary_status="provisional"
    )

    with pytest.raises(ValueError):
        service.create_download_batches_for_packages([package_id], "mcp-key-3")
    app.loop.close()


@async_test
async def test_manual_incremental_sweep_reports_queued_channels(tmp_path):
    service, first, _sleep = make_service(tmp_path)
    finish_full_scan(service, first, snapshot_max=40)
    second, _ = service.store.create_or_get_library(
        -1002, "channel", "two", "Two", "https://t.me/two/1"
    )
    finish_full_scan(service, second, snapshot_max=40)
    service.client.latest_message_id = 45
    service.owner_loop = asyncio.get_running_loop()
    settings_before = service.store.get_incremental_scan_settings()

    result = await service.run_incremental_sweep_now()

    assert result["blocked"] is False
    assert [job["library_id"] for job in result["queued"]] == [
        first["id"],
        second["id"],
    ]
    after = service.store.get_incremental_scan_settings()
    assert after["last_triggered_at"] == settings_before["last_triggered_at"]


@async_test
async def test_manual_incremental_sweep_is_not_blocked_by_full_scan(tmp_path):
    service, first, _sleep = make_service(tmp_path)
    finish_full_scan(service, first, snapshot_max=40)
    second, _ = service.store.create_or_get_library(
        -1002, "channel", "two", "Two", "https://t.me/two/1"
    )
    service.store.create_scan_job(second["id"], "full", 1, 50)
    service.client.latest_message_id = 45
    service.owner_loop = asyncio.get_running_loop()

    result = await service.run_incremental_sweep_now()

    assert result["blocked"] is False
    assert [job["library_id"] for job in result["queued"]] == [first["id"]]


@async_test
async def test_package_reservation_uses_worker_window_when_item_sizes_unknown(tmp_path):
    service, _library, _sleep = make_service(tmp_path)
    service.app.cloud_drive_config = SimpleNamespace(
        enable_upload_file=True,
        after_upload_file_delete=True,
        before_upload_file_zip=False,
        upload_telegram_chat_id=None,
    )
    service.app.max_download_task = 4
    descriptor = SimpleNamespace(max_item_size=0)

    reserved = service._package_reservation_bytes(descriptor, 100 * GIB)

    assert reserved == 4 * GIB


@async_test
async def test_package_reservation_caps_unknown_item_window_at_package_size(tmp_path):
    service, _library, _sleep = make_service(tmp_path)
    service.app.cloud_drive_config = SimpleNamespace(
        enable_upload_file=True,
        after_upload_file_delete=True,
        before_upload_file_zip=False,
        upload_telegram_chat_id=None,
    )
    service.app.max_download_task = 4
    descriptor = SimpleNamespace(max_item_size=0)

    reserved = service._package_reservation_bytes(descriptor, GIB // 2)

    assert reserved == GIB // 2


@async_test
async def test_package_reservation_keeps_known_item_window(tmp_path):
    service, _library, _sleep = make_service(tmp_path)
    service.app.cloud_drive_config = SimpleNamespace(
        enable_upload_file=True,
        after_upload_file_delete=True,
        before_upload_file_zip=False,
        upload_telegram_chat_id=None,
    )
    service.app.max_download_task = 2
    descriptor = SimpleNamespace(max_item_size=3 * GIB)

    assert service._package_reservation_bytes(descriptor, 100 * GIB) == 6 * GIB
    assert service._package_reservation_bytes(descriptor, 4 * GIB) == 4 * GIB
    assert service._package_reservation_bytes(descriptor, GIB) == 3 * GIB


# --- 刷新重试与批次瞬时故障自动重试 -------------------------------------


def _refetch_descriptor(package_id=1, source_chat_id=-1001):
    return SimpleNamespace(package_id=package_id, source_chat_id=source_chat_id)


class FlakyRefetchClient(FakeClient):
    """A client whose get_messages fails a fixed number of times first."""

    def __init__(self, failures, error=None, messages=()):
        super().__init__()
        self.failures = failures
        self.error = error or asyncio.TimeoutError()
        self.messages = list(messages)
        self.calls = 0

    async def get_messages(self, _chat_id, _message_ids):
        self.calls += 1
        if self.calls <= self.failures:
            raise self.error
        return list(self.messages)


@async_test
async def test_refetch_recovers_after_a_transient_timeout(tmp_path):
    client = FlakyRefetchClient(2, messages=[SimpleNamespace(id=10)])
    service, _library, sleep = make_service(tmp_path, client=client)

    result = await service._refetch_package_messages(_refetch_descriptor(), [10])

    assert [message.id for message in result] == [10]
    assert client.calls == 3
    # 两次失败之间各退避一次，退避时长递增。
    assert sleep.delays == [5.0, 10.0]


@async_test
async def test_refetch_gives_up_without_killing_the_batch(tmp_path):
    client = FlakyRefetchClient(99)
    service, _library, _sleep = make_service(tmp_path, client=client)

    result = await service._refetch_package_messages(_refetch_descriptor(), [10])

    # 返回 None 而不是抛异常：失败被限制在这一个包，不会连累同批其他包。
    assert result is None
    assert client.calls == service.refetch_attempts


@async_test
async def test_refetch_retries_connection_errors_too(tmp_path):
    client = FlakyRefetchClient(1, error=OSError("Connection lost"), messages=[])
    service, _library, _sleep = make_service(tmp_path, client=client)

    result = await service._refetch_package_messages(_refetch_descriptor(), [10])

    assert result == []
    assert client.calls == 2


@async_test
async def test_refetch_attempts_are_configurable(tmp_path):
    client = FlakyRefetchClient(99)
    service, _library, _sleep = make_service(tmp_path, client=client)
    service.refetch_attempts = 1

    assert await service._refetch_package_messages(_refetch_descriptor(), [10]) is None
    assert client.calls == 1


class CappedRefetchClient(FakeClient):
    """Like Telegram, only resolves the first 200 ids of one request."""

    def __init__(self, fail_calls=(), error=None):
        super().__init__()
        self.requests = []
        self.fail_calls = set(fail_calls)
        self.error = error or asyncio.TimeoutError()

    async def get_messages(self, _chat_id, message_ids):
        self.requests.append(list(message_ids))
        if len(self.requests) in self.fail_calls:
            raise self.error
        return [SimpleNamespace(id=value) for value in message_ids[:200]]


@async_test
async def test_refetch_splits_packages_larger_than_telegram_limit(tmp_path):
    client = CappedRefetchClient()
    service, _library, _sleep = make_service(tmp_path, client=client)
    message_ids = list(range(1, 429))

    result = await service._refetch_package_messages(_refetch_descriptor(), message_ids)

    assert [message.id for message in result] == message_ids
    assert [len(request) for request in client.requests] == [200, 200, 28]


@async_test
async def test_refetch_retries_only_the_chunk_that_failed(tmp_path):
    client = CappedRefetchClient(fail_calls={2})
    service, _library, sleep = make_service(tmp_path, client=client)
    message_ids = list(range(1, 251))

    result = await service._refetch_package_messages(_refetch_descriptor(), message_ids)

    assert [message.id for message in result] == message_ids
    assert [request[0] for request in client.requests] == [1, 201, 201]
    assert sleep.delays == [5.0]


@async_test
async def test_refetch_fails_whole_package_when_one_chunk_never_recovers(tmp_path):
    client = CappedRefetchClient(fail_calls=range(2, 100))
    service, _library, _sleep = make_service(tmp_path, client=client)

    result = await service._refetch_package_messages(
        _refetch_descriptor(), list(range(1, 601))
    )

    # 缺一批就整包按「取消息失败」处理，不能把没取到的当成消息不存在。
    assert result is None
    assert len(client.requests) == 1 + service.refetch_attempts


def _failed_batch(service, library, *, last_error="download_failed"):
    from tests.module.test_channel_library_web import (
        insert_package,
        insert_package_item,
    )

    with service.store.connect() as connection:
        connection.execute(
            "UPDATE channel_libraries SET status = 'ready' WHERE id = ?",
            (library["id"],),
        )
    package_id = insert_package(service.store, library["id"], 10)
    insert_package_item(service.store, library["id"], package_id, 10)
    service.store.set_package_selected_aggregate(package_id, True)
    key = f"key-{package_id}-{last_error}"
    batch = service.store.create_download_batch(
        library["id"], key, f"channel-batch-{key}"
    )
    service.store.mark_download_batch_dispatched(int(batch["id"]))
    service.store.finish_download_batch_package(
        int(batch["id"]), package_id, "failed", last_error=last_error
    )
    return int(batch["id"]), package_id


@async_test
async def test_transient_batch_failure_is_retried_once(tmp_path):
    service, library, _sleep = make_service(tmp_path)
    service.owner_loop = asyncio.get_running_loop()
    scheduled = []
    service._schedule_download_batch_owned = lambda batch_id: (
        scheduled.append(batch_id) or True
    )
    batch_id, package_id = _failed_batch(service, library)

    assert service._auto_retry_transient_batch(batch_id) is True
    assert scheduled == [batch_id]
    refreshed = service.store.get_download_batch(batch_id)
    assert refreshed["status"] == "queued"
    assert refreshed["packages"][0]["status"] == "queued"

    # 第二次不再重试，坏批次不会永远占着下载槽位。
    service.store.finish_download_batch_package(
        batch_id, package_id, "failed", last_error="download_failed"
    )
    assert service._auto_retry_transient_batch(batch_id) is False
    assert scheduled == [batch_id]


@async_test
async def test_non_transient_batch_failure_is_not_retried(tmp_path):
    service, library, _sleep = make_service(tmp_path)
    service.owner_loop = asyncio.get_running_loop()
    scheduled = []
    service._schedule_download_batch_owned = lambda batch_id: (
        scheduled.append(batch_id) or True
    )
    batch_id, _package_id = _failed_batch(
        service, library, last_error="package_exceeds_disk_capacity"
    )

    assert service._auto_retry_transient_batch(batch_id) is False
    assert scheduled == []
    assert service.store.get_download_batch(batch_id)["status"] == "failed"


@async_test
async def test_shutdown_suppresses_the_auto_retry(tmp_path):
    service, library, _sleep = make_service(tmp_path)
    service.owner_loop = asyncio.get_running_loop()
    scheduled = []
    service._schedule_download_batch_owned = lambda batch_id: (
        scheduled.append(batch_id) or True
    )
    batch_id, _package_id = _failed_batch(service, library)
    service._stopping = True

    assert service._auto_retry_transient_batch(batch_id) is False
    assert scheduled == []


# ---- 下载一直在跑时的扫描插队 ----


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


async def wait_for_condition(condition, timeout=5):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        await asyncio.sleep(0.005)


def add_scanned_library(service, chat_id, name):
    library, _ = service.store.create_or_get_library(
        chat_id, "channel", name, name, f"https://t.me/{name}/1"
    )
    finish_full_scan(service, library, snapshot_max=40)
    return library


@async_test
async def test_incrementals_finish_while_downloads_never_stop(tmp_path):
    service, first, _sleep = make_service(tmp_path)
    finish_full_scan(service, first, snapshot_max=40)
    second = add_scanned_library(service, -1002, "two")
    third, _ = service.store.create_or_get_library(
        -1003, "channel", "three", "Three", "https://t.me/three/1"
    )
    full = service.store.create_scan_job(third["id"], "full", 1, 500)
    service.client.latest_message_id = 45
    service.download_scan_interval_sec = 0.02
    service.download_scan_requests = 3
    download = await service.gate.acquire_download()
    await service.start()

    result = await asyncio.wait_for(service.run_incremental_sweep_now(), 5)

    queued = result["queued"]
    assert result["blocked"] is False
    assert [job["library_id"] for job in queued] == [first["id"], second["id"]]
    await wait_for_condition(
        lambda: all(
            service.store.get_job(job["id"])["status"] == "completed"
            for job in queued
        )
    )
    # 增量排在更早建的全量重扫前面；全量也在继续推进
    await wait_for_condition(
        lambda: service.store.get_job(full["id"])["status"] == "completed"
    )
    requested = service.client.requested_ids
    assert requested.index(list(range(41, 46))) < requested.index(
        list(range(451, 501))
    )
    assert await service.gate.has_download_activity()
    await service.stop()
    await download.release_and_wait()


@async_test
async def test_inserted_scan_stops_at_quota_and_never_holds_downloads(tmp_path):
    client = BlockingClient()
    service, library, _sleep = make_service(tmp_path, client=client)
    clock = FakeClock()
    service.clock = clock
    service.download_scan_interval_sec = 0.01
    service.download_scan_requests = 3
    job = service.store.create_scan_job(library["id"], "full", 1, 500)
    download = await service.gate.acquire_download()

    parked = asyncio.create_task(service._run_job(job))
    await wait_for_condition(
        lambda: service.store.get_job(job["id"])["status"] == "auto_paused_download"
    )
    assert client.requested_ids == []
    clock.now = 1.0
    await asyncio.wait_for(parked, 5)
    assert service.store.get_job(job["id"])["status"] == "queued"

    scan = asyncio.create_task(service._run_job(service.store.get_job(job["id"])))
    await asyncio.wait_for(client.request_started.wait(), 5)
    # 扫描请求还没返回，新下载照样能开始
    another = await asyncio.wait_for(service.gate.acquire_download(), 1)
    await another.release_and_wait()
    client.release_request.set()
    await wait_for_condition(
        lambda: service.store.get_job(job["id"])["status"] == "auto_paused_download"
    )
    assert len(client.requested_ids) == 3
    assert service.store.get_job(job["id"])["next_message_id"] == 151

    await download.release_and_wait()
    await asyncio.wait_for(scan, 5)
    assert service.store.get_job(job["id"])["status"] == "queued"


@async_test
async def test_no_scan_is_inserted_while_rate_limited(tmp_path):
    service, first, _sleep = make_service(tmp_path)
    finish_full_scan(service, first, snapshot_max=40)
    second, _ = service.store.create_or_get_library(
        -1002, "channel", "two", "Two", "https://t.me/two/1"
    )
    full = service.store.create_scan_job(second["id"], "full", 1, 100)
    service.client.failures = [errors.FloodWait(value=60)]
    service.client.latest_message_id = 45
    service.owner_loop = asyncio.get_running_loop()
    service.download_scan_interval_sec = 0.01
    download = await service.gate.acquire_download()
    parked = asyncio.create_task(service._run_job(full))
    await asyncio.wait_for(parked, 5)
    await service._run_job(service.store.get_job(full["id"]))
    assert service.store.get_job(full["id"])["status"] == "waiting_rate_limit"
    history_calls = len(service.client.call_loops)

    sweep = asyncio.create_task(service.queue_scheduled_incrementals())
    await asyncio.sleep(0.1)

    assert not sweep.done()
    assert len(service.client.call_loops) == history_calls
    sweep.cancel()
    await asyncio.gather(sweep, return_exceptions=True)
    await download.release_and_wait()


@async_test
async def test_full_scan_steps_aside_for_queued_incremental(tmp_path):
    service, first, _sleep = make_service(tmp_path)
    finish_full_scan(service, first, snapshot_max=40)
    second, _ = service.store.create_or_get_library(
        -1002, "channel", "two", "Two", "https://t.me/two/1"
    )
    full = service.store.create_scan_job(second["id"], "full", 1, 150)
    incrementals = []

    def queue_incremental_once():
        if not incrementals:
            incrementals.append(
                service.store.create_scan_job(first["id"], "incremental", 41, 45)
            )

    service.client.on_request = queue_incremental_once

    await service._run_job(full)

    current = service.store.get_job(full["id"])
    assert current["status"] == "queued"
    assert current["next_message_id"] == 51
    assert service.store.claim_next_job()["id"] == incrementals[0]["id"]


@async_test
async def test_scan_parked_for_downloads_resumes_after_restart(tmp_path):
    service, library, _sleep = make_service(tmp_path)
    service.download_scan_interval_sec = 0.01
    service.download_scan_requests = 2
    job = service.store.create_scan_job(library["id"], "full", 1, 200)
    download = await service.gate.acquire_download()
    await service.start()
    await wait_for_condition(
        lambda: service.store.get_job(job["id"])["fetched_through_message_id"] >= 50
    )
    service.download_scan_interval_sec = 3600
    service._scan_requests_left = 0
    service._next_scan_window_at = service.clock() + 3600
    await wait_for_condition(
        lambda: service.store.get_job(job["id"])["status"] == "auto_paused_download"
    )
    await asyncio.wait_for(service.stop(), 5)
    await download.release_and_wait()
    checkpoint = service.store.get_job(job["id"])["next_message_id"]
    assert 1 < checkpoint <= 200

    client = FakeClient()
    restarted = ChannelLibraryService(
        SimpleNamespace(loop=asyncio.get_running_loop()),
        client,
        service.store,
        service.config,
        SleepRecorder(),
        lambda low, _high: low,
    )
    restarted.gate = TelegramActivityGate()
    await restarted.start()
    await wait_for_condition(
        lambda: service.store.get_job(job["id"])["status"] == "completed"
    )
    assert client.requested_ids[0][0] == checkpoint
    await restarted.stop()


@async_test
async def test_publication_of_downloading_package_does_not_hold_other_channels(
    tmp_path, monkeypatch
):
    service, first, _sleep = make_service(tmp_path)
    second = add_scanned_library(service, -1002, "two")
    finish_full_scan(service, first, snapshot_max=40)
    blocked = service.store.create_scan_job(first["id"], "incremental", 41, 45)
    other = service.store.create_scan_job(second["id"], "incremental", 41, 45)
    original = service.indexer.index_through

    def index_through(store, job, *args, **kwargs):
        if job["library_id"] == first["id"]:
            return SimpleNamespace(publication_deferred=True)
        return original(store, job, *args, **kwargs)

    monkeypatch.setattr(service.indexer, "index_through", index_through)
    service.download_scan_interval_sec = 0.02
    download = await service.gate.acquire_download()
    await service.start()

    await wait_for_condition(
        lambda: service.store.get_job(other["id"])["status"] == "completed"
    )

    assert service.store.get_job(blocked["id"])["status"] != "completed"
    await asyncio.wait_for(service.stop(), 5)
    await download.release_and_wait()


@async_test
async def test_comment_fetching_split_across_windows_still_finishes(tmp_path):
    class PostClient(FakeClient):
        async def get_messages(self, chat_id, message_ids):
            self.requested_ids.append(list(message_ids))
            posts = []
            for message_id in message_ids:
                post = fake_media(message_id, "post")
                post.text = "post"
                post.media = None
                post.video = None
                post.replies = SimpleNamespace(comments=5)
                posts.append(post)
            return posts

    fetched_posts = []

    async def fake_scan_post_comments(_client, chat_id, post_id, _expected):
        # 取到的评论数一直对不上主帖显示的数量
        fetched_posts.append(post_id)
        return SimpleNamespace(
            discussion_group_id=-2001, comments=[], failed_comment_ids=[]
        )

    client = PostClient()
    service, library, _sleep = make_service(tmp_path, client=client)
    service.operations = SimpleNamespace(scan_post_comments=fake_scan_post_comments)
    with service.store.connect() as connection:
        connection.execute(
            "UPDATE channel_libraries SET scan_mode = 'comments' WHERE id = ?",
            (library["id"],),
        )
    job = service.store.create_scan_job(library["id"], "full", 1, 5)
    service.download_scan_interval_sec = 0.01
    service.download_scan_requests = 3
    download = await service.gate.acquire_download()
    await service.start()

    await wait_for_condition(
        lambda: service.store.get_job(job["id"])["status"] == "completed"
    )

    assert fetched_posts == [1, 2, 3, 4, 5]
    await service.stop()
    await download.release_and_wait()
