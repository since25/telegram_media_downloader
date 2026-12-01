"""Download outbox and immutable channel-package lifecycle tests."""

import asyncio
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from module.channel_library_service import ChannelLibraryService
from module.channel_library_store import (
    ChannelLibraryConfig,
    ChannelLibraryStore,
    PackageFilter,
)
from module.task_state import FileStatus, TaskStateStore, TaskStatus


def make_download_service(tmp_path, *, task_store=None, client=None):
    store = ChannelLibraryStore(tmp_path / "channel-library.sqlite3")
    store.initialize()
    library, _ = store.create_or_get_library(
        -1001, "channel", "demo", "Demo Channel", "https://t.me/demo"
    )
    with store.connect() as connection:
        connection.execute(
            "UPDATE channel_libraries SET status = 'ready' WHERE id = ?",
            (library["id"],),
        )
        for ordinal, (package_id, start_id, title) in enumerate(
            ((10, 101, "Original A"), (20, 201, "Original B")), start=1
        ):
            connection.execute(
                """
                INSERT INTO channel_packages (
                    id, library_id, start_message_id, end_message_id, title,
                    boundary_status, media_count, known_total_size,
                    unknown_size_count, index_revision, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'stable', 2, 200, 0, 7, 1, 1)
                """,
                (package_id, library["id"], start_id, start_id + 1, title),
            )
            connection.execute(
                """
                INSERT INTO channel_package_selections (
                    library_id, package_id, package_revision, selected,
                    created_at, updated_at
                ) VALUES (?, ?, 7, 1, 1, 1)
                """,
                (library["id"], package_id),
            )
            for item_ordinal, message_id in enumerate(
                (start_id, start_id + 1), start=1
            ):
                connection.execute(
                    """
                    INSERT INTO channel_media_messages (
                        library_id, message_id, message_date, media_type,
                        caption, file_name, file_size, raw_fingerprint,
                        first_seen_at, updated_at
                    ) VALUES (?, ?, '2026-07-16T00:00:00+00:00', 'video',
                              ?, ?, 100, ?, 1, 1)
                    """,
                    (
                        library["id"],
                        message_id,
                        f"caption-{message_id}",
                        f"{message_id}.mp4",
                        f"fingerprint-{message_id}",
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO channel_package_items (
                        library_id, package_id, message_id, ordinal, media_type,
                        caption_for_naming, original_caption, inherited_caption
                    ) VALUES (?, ?, ?, ?, 'video', ?, ?, 0)
                    """,
                    (
                        library["id"],
                        package_id,
                        message_id,
                        item_ordinal,
                        f"saved-{message_id}",
                        f"caption-{message_id}",
                    ),
                )
    library = store.get_library(library["id"])
    loop = asyncio.new_event_loop()
    service = ChannelLibraryService(
        SimpleNamespace(loop=loop),
        client or SimpleNamespace(),
        store,
        ChannelLibraryConfig(),
        task_store=task_store
        or TaskStateStore(storage_path=tmp_path / "web-tasks.sqlite3"),
    )
    return service, library, loop


def test_download_batch_admission_matches_worker_capacity(tmp_path):
    service, _library, loop = make_download_service(tmp_path)
    active = 0
    peak = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def blocked_run(_batch_id):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if active == 2:
            started.set()
        await release.wait()
        active -= 1
        return []

    async def exercise():
        service._download_batch_slots = asyncio.Semaphore(2)
        service.run_download_batch = blocked_run
        tasks = [
            asyncio.create_task(service._run_download_batch_with_admission(value))
            for value in (1, 2, 3)
        ]
        await asyncio.wait_for(started.wait(), timeout=1)
        await asyncio.sleep(0)
        assert peak == 2
        assert active == 2
        release.set()
        await asyncio.gather(*tasks)

    try:
        loop.run_until_complete(exercise())
        assert peak == 2
    finally:
        loop.close()


def test_shutdown_keeps_active_download_batch_resumable(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        batch, _created = service.create_download_batch_result(
            library["id"], "shutdown-resume", package_ids=(10,)
        )
        started = asyncio.Event()

        async def blocked_run(_batch_id):
            service.store.mark_download_batch_package_started(batch["id"], 10)
            started.set()
            await asyncio.Event().wait()

        service._run_download_batch_owned = blocked_run
        service._stopping = True

        async def exercise():
            task = asyncio.create_task(service.run_download_batch(batch["id"]))
            await asyncio.wait_for(started.wait(), timeout=1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        loop.run_until_complete(exercise())

        stored = service.store.get_download_batch(batch["id"])
        assert stored["status"] == "queued"
        assert stored["packages"][0]["status"] == "queued"
        assert service.task_store.get_task(batch["task_id"]).status == TaskStatus.QUEUED
    finally:
        loop.close()


def test_explicit_cancel_while_waiting_for_admission_stays_cancelled(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        batch, _created = service.create_download_batch_result(
            library["id"], "cancel-admission-wait", package_ids=(10,)
        )
        service.owner_loop = loop

        async def exercise():
            service._download_batch_slots = asyncio.Semaphore(0)
            assert service._schedule_download_batch_owned(batch["id"])
            await asyncio.sleep(0)
            return await service._cancel_download_batch_command(batch["task_id"])

        assert loop.run_until_complete(exercise()) is True
        stored = service.store.get_download_batch(batch["id"])
        assert stored["status"] == "cancelled"
        assert stored["packages"][0]["status"] == "cancelled"
        assert (
            service.task_store.get_task(batch["task_id"]).status == TaskStatus.CANCELLED
        )
    finally:
        loop.close()


def test_create_download_batch_clears_selection(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        assert service.store.selection_summary(library["id"])["selected_count"] > 0
        service.create_download_batch(library["id"], "clear-key")
        assert service.store.selection_summary(library["id"])["selected_count"] == 0
        # 幂等命中不报错、仍为已清空态
        service.create_download_batch(library["id"], "clear-key")
        assert service.store.selection_summary(library["id"])["selected_count"] == 0
    finally:
        loop.close()


def test_single_package_download_task_uses_package_title(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        batch, created = service.create_download_batch_result(
            library["id"],
            "single-title",
            package_ids=[10],
        )

        assert created is True
        assert service.task_store.get_task(batch["task_id"]).title == "Original A"
    finally:
        loop.close()


def test_cancel_queued_channel_batch_keeps_cancelled_task_history(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        batch = service.create_download_batch(library["id"], "cancel-queued")

        cancelled = loop.run_until_complete(
            service._cancel_download_batch_command(batch["task_id"])
        )

        assert cancelled is True
        stored = service.store.get_download_batch(batch["id"])
        assert stored["status"] == "cancelled"
        assert all(package["status"] == "cancelled" for package in stored["packages"])
        task = service.task_store.get_task(batch["task_id"])
        assert task is not None
        assert task.status == TaskStatus.CANCELLED
    finally:
        loop.close()


def test_restart_reconciliation_requeues_resumable_channel_batch(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        batch = service.create_download_batch(library["id"], "resume-uploading")
        service.task_store.update_task(
            batch["task_id"], status=TaskStatus.UPLOADING, error="stale"
        )

        reconciled = service.reconcile_channel_task_restarts()

        assert reconciled == [batch["task_id"]]
        task = service.task_store.get_task(batch["task_id"])
        assert task.status == TaskStatus.QUEUED
        assert task.error == ""
    finally:
        loop.close()


def test_restart_reconciliation_closes_terminal_upload_retry_task(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        batch = service.create_download_batch(library["id"], "finish-uploading")
        for package in batch["packages"]:
            service.store.finish_download_batch_package(
                batch["id"],
                package["package_id"],
                "upload_failed",
                last_error="upload_failed",
            )
            for item in package["items"]:
                service.task_store.upsert_file(
                    batch["task_id"],
                    item["message_id"],
                    status=FileStatus.UPLOAD_FAILED,
                    save_path=f"/tmp/{item['message_id']}.mp4",
                )
        service.task_store.update_task(
            batch["task_id"], status=TaskStatus.UPLOADING, error="stale"
        )

        reconciled = service.reconcile_channel_task_restarts()

        assert reconciled == [batch["task_id"]]
        task = service.task_store.get_task(batch["task_id"])
        assert task.status == TaskStatus.COMPLETED_WITH_ERRORS
        assert task.error == ""
    finally:
        loop.close()


def test_restart_reconciliation_does_not_call_failed_batch_completed(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        batch = service.create_download_batch(library["id"], "failed-terminal")
        for package in batch["packages"]:
            service.store.finish_download_batch_package(
                batch["id"],
                package["package_id"],
                "failed",
                last_error="download_failed",
            )
        service.task_store.upsert_file(
            batch["task_id"], 101, status=FileStatus.DOWNLOADED
        )
        service.task_store.update_task(
            batch["task_id"], status=TaskStatus.UPLOADING, error="stale"
        )

        service.reconcile_channel_task_restarts()

        task = service.task_store.get_task(batch["task_id"])
        assert task.status == TaskStatus.FAILED
        assert task.error == "restart_interrupted"
    finally:
        loop.close()


def test_upload_retry_reuses_retained_file_without_redownloading(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        batch = service.create_download_batch(library["id"], "upload-retry")
        retained_file = tmp_path / "retained.mp4"
        retained_file.write_bytes(b"uploaded-source")
        uploaded_paths = []

        async def upload_file(path):
            uploaded_paths.append(path)
            return True

        service.app = SimpleNamespace(
            loop=loop,
            save_path=str(tmp_path),
            cloud_drive_config=SimpleNamespace(enable_upload_file=True),
            upload_file=upload_file,
        )
        service.task_store.upsert_file(
            batch["task_id"],
            101,
            status=FileStatus.UPLOAD_FAILED,
            save_path=str(retained_file),
        )
        service.task_store.upsert_file(
            batch["task_id"], 102, status=FileStatus.DOWNLOADED
        )
        service.store.finish_download_batch_package(
            batch["id"], 10, "upload_failed", last_error="upload_failed"
        )

        retried = loop.run_until_complete(service._retry_failed_uploads(batch))

        assert retried == [101]
        assert uploaded_paths == [str(retained_file)]
        assert service.task_store.get_task(batch["task_id"]).files["101"].status == (
            FileStatus.UPLOADED
        )
        assert (
            service.store.get_download_batch(batch["id"])["packages"][0]["status"]
            == "completed"
        )
    finally:
        loop.close()


def test_download_retry_requeues_only_failed_packages(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        batch = service.create_download_batch(library["id"], "download-retry")
        service.store.finish_download_batch_package(
            batch["id"], 10, "completed", last_error=None
        )
        service.store.finish_download_batch_package(
            batch["id"], 20, "completed_with_errors", last_error="download_failed"
        )
        service.task_store.upsert_file(
            batch["task_id"], 201, status=FileStatus.FAILED, error="download_failed"
        )
        service.task_store.update_task(
            batch["task_id"], status=TaskStatus.COMPLETED_WITH_ERRORS
        )
        scheduled = []
        service._schedule_download_batch_owned = lambda batch_id: (
            scheduled.append(batch_id) or True
        )

        retried = loop.run_until_complete(
            service._schedule_download_retry_command(batch["task_id"])
        )

        assert retried is True
        stored = service.store.get_download_batch(batch["id"])
        assert stored["status"] == "queued"
        assert [package["status"] for package in stored["packages"]] == [
            "completed",
            "queued",
        ]
        assert service.task_store.get_task(batch["task_id"]).status == TaskStatus.QUEUED
        assert scheduled == [batch["id"]]
    finally:
        loop.close()


def test_download_retry_rejects_package_owned_by_an_active_batch(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        batch = service.create_download_batch(library["id"], "download-retry-old")
        service.store.finish_download_batch_package(
            batch["id"], 10, "completed", last_error=None
        )
        service.store.finish_download_batch_package(
            batch["id"], 20, "failed", last_error="download_failed"
        )
        service.task_store.update_task(
            batch["task_id"], status=TaskStatus.COMPLETED_WITH_ERRORS
        )
        competing, _created = service.create_download_batch_result(
            library["id"],
            "download-retry-active",
            redownload=True,
            package_ids=[20],
        )

        retried = loop.run_until_complete(
            service._schedule_download_retry_command(batch["task_id"])
        )

        assert retried is False
        assert (
            service.store.get_download_batch(batch["id"])["status"]
            == "completed_with_errors"
        )
        assert service.store.get_download_batch(competing["id"])["status"] == "queued"
    finally:
        loop.close()


def test_upload_retry_cleanup_removes_only_retained_failure_source(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        batch = service.create_download_batch(library["id"], "upload-cleanup")
        retained_file = tmp_path / "retained.mp4"
        retained_file.write_bytes(b"remove-me")
        service.app = SimpleNamespace(loop=loop, save_path=str(tmp_path))
        service.task_store.upsert_file(
            batch["task_id"],
            101,
            status=FileStatus.UPLOAD_FAILED,
            save_path=str(retained_file),
        )

        removed = loop.run_until_complete(service._cleanup_failed_uploads(batch))

        assert removed == [101]
        assert not retained_file.exists()
        failed_file = service.task_store.get_task(batch["task_id"]).files["101"]
        assert failed_file.status == FileStatus.UPLOAD_FAILED
        assert failed_file.error == "upload_source_removed"
    finally:
        loop.close()


def test_unknown_package_size_fails_that_package_and_continues(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        batch = service.create_download_batch(library["id"], "unknown-size")
        with service.store.connect() as connection:
            connection.execute(
                """
                UPDATE channel_download_batch_packages
                SET unknown_size_count = 1
                WHERE batch_id = ? AND package_id = 10
                """,
                (batch["id"],),
            )

        async def capture_descriptors(descriptors, **_kwargs):
            assert [descriptor.package_id for descriptor in descriptors] == [20]
            return []

        with patch(
            "media_downloader.download_prescan_packages", new=capture_descriptors
        ):
            loop.run_until_complete(service.run_download_batch(batch["id"]))

        stored = service.store.get_download_batch(batch["id"])
        skipped = stored["packages"][0]
        assert skipped["status"] == "failed"
        assert skipped["last_error"] == "unknown_package_size"
        assert service.task_store.get_task(batch["task_id"]).files["101"].error == (
            "unknown_package_size"
        )
    finally:
        loop.close()


def test_keyword_monitor_history_reports_queue_progress_and_retryable_failures(
    tmp_path,
):
    service, library, loop = make_download_service(tmp_path)
    try:
        group = service.store.save_keyword_monitor_group(
            "Original packages",
            required_keywords=(),
            match_keywords=("original",),
            blacklist_keywords=(),
        )
        batch, created = service.create_download_batch_result(
            library["id"],
            "monitor-progress",
            package_ids=(10,),
            keyword_monitor_hits=(
                {
                    "group_id": group["id"],
                    "package_id": 10,
                    "matched_keywords": ("original",),
                },
            ),
        )

        assert created is True
        queued = service.store.list_keyword_monitor_history(group["id"]).items[0]
        assert queued["queue_position"] == 1
        assert service.store.get_keyword_monitor_summary(group["id"]) == {
            "total_count": 1,
            "queued_count": 1,
            "downloading_count": 0,
            "completed_count": 0,
            "failed_count": 0,
            "cancelled_count": 0,
            "updated_at": queued["updated_at"],
            "processed_count": 0,
        }

        service.store.finish_download_batch_package(
            batch["id"], 10, "failed", last_error="telegram_refetch_failed"
        )

        failed = service.store.list_keyword_monitor_history(group["id"]).items[0]
        summary = service.store.get_keyword_monitor_summary(group["id"])
        assert failed["queue_position"] is None
        assert failed["last_error"] == "telegram_refetch_failed"
        assert summary["failed_count"] == 1
        assert summary["processed_count"] == 1
        assert service.store.list_keyword_monitor_retry_task_ids(group["id"]) == [
            batch["task_id"]
        ]
    finally:
        loop.close()


def test_keyword_monitor_bulk_retry_requeues_failed_downloads(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        group = service.store.save_keyword_monitor_group(
            "Retry failures",
            required_keywords=(),
            match_keywords=("original",),
            blacklist_keywords=(),
        )
        batch, _created = service.create_download_batch_result(
            library["id"],
            "monitor-retry",
            package_ids=(10,),
            keyword_monitor_hits=(
                {
                    "group_id": group["id"],
                    "package_id": 10,
                    "matched_keywords": ("original",),
                },
            ),
        )
        service.store.finish_download_batch_package(
            batch["id"], 10, "failed", last_error="telegram_refetch_failed"
        )
        service.task_store.update_task(
            batch["task_id"], status=TaskStatus.FAILED, error="download_failed"
        )
        scheduled = []
        service._schedule_download_batch_owned = lambda batch_id: (
            scheduled.append(batch_id) or True
        )

        result = loop.run_until_complete(
            service._retry_keyword_monitor_failures_command(group["id"])
        )

        assert result == {
            "candidate_count": 1,
            "scheduled_count": 1,
            "skipped_count": 0,
        }
        assert scheduled == [batch["id"]]
        assert service.store.get_download_batch(batch["id"])["status"] == "queued"
        assert service.task_store.get_task(batch["task_id"]).status == TaskStatus.QUEUED
    finally:
        loop.close()


def test_keyword_monitor_batch_preserves_manual_selection_and_records_history(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        store = service.store
        group = store.save_keyword_monitor_group(
            "Original packages",
            required_keywords=(),
            match_keywords=("original",),
            blacklist_keywords=(),
        )
        with store.connect() as connection:
            connection.execute(
                """
                UPDATE channel_packages
                SET current_download_status = 'completed', has_successful_attempt = 1
                WHERE library_id = ? AND id = 20
                """,
                (library["id"],),
            )
        candidates = store.list_keyword_monitor_candidates(group["id"])
        assert [candidate["id"] for candidate in candidates] == [10]

        batch, created = store.create_download_batch_result(
            library["id"],
            "auto-download-test",
            "channel-batch-auto-download-test",
            package_ids=(10,),
            keyword_monitor_hits=(
                {
                    "group_id": group["id"],
                    "package_id": 10,
                    "matched_keywords": ("original",),
                },
            ),
        )

        assert created is True
        assert [package["package_id"] for package in batch["packages"]] == [10]
        assert store.selection_summary(library["id"])["selected_count"] == 2
        assert not store.list_keyword_monitor_candidates(group["id"])
        with store.connect() as connection:
            trigger = connection.execute(
                """
                SELECT group_id, package_id, package_revision,
                       matched_keywords, batch_id
                FROM keyword_monitor_history
                """
            ).fetchone()
        assert dict(trigger) == {
            "group_id": group["id"],
            "package_id": 10,
            "package_revision": 7,
            "matched_keywords": '["original"]',
            "batch_id": batch["id"],
        }
    finally:
        loop.close()


def test_channel_library_config_ignores_legacy_auto_download_rules():
    config = ChannelLibraryConfig.from_mapping(
        {
            "auto_download_rules": [
                {"chat_id": "-1001", "keywords": ["课程", " 课程 ", ""]},
                {"chat_id": "invalid", "keywords": ["skip"]},
            ]
        }
    )

    assert not hasattr(config, "auto_download_rules")


def test_multiple_keyword_groups_create_one_package_batch_and_separate_histories(
    tmp_path,
):
    service, library, loop = make_download_service(tmp_path)
    try:
        first_group = service.store.save_keyword_monitor_group(
            "Original",
            required_keywords=(),
            match_keywords=("original",),
            blacklist_keywords=(),
        )
        second_group = service.store.save_keyword_monitor_group(
            "Original A",
            required_keywords=("original",),
            match_keywords=("a", "missing"),
            blacklist_keywords=("preview",),
        )
        with service.store.connect() as connection:
            connection.execute(
                """
                UPDATE channel_packages
                SET current_download_status = 'completed', has_successful_attempt = 1
                WHERE id = 20
                """
            )

        created_batch_ids = service.trigger_keyword_monitors()

        assert len(created_batch_ids) == 1
        batches = service.store.list_download_batches(library["id"])
        assert len(batches) == 1
        assert [item["package_id"] for item in batches[0]["packages"]] == [10]
        first_history = service.store.list_keyword_monitor_history(
            first_group["id"]
        ).items
        second_history = service.store.list_keyword_monitor_history(
            second_group["id"]
        ).items
        assert first_history[0]["batch_id"] == second_history[0]["batch_id"]
        assert first_history[0]["matched_keywords"] == ["original"]
        assert second_history[0]["matched_keywords"] == ["a"]
        assert service.trigger_keyword_monitors() == []
    finally:
        loop.close()


def _complete_package_then_mark_outdated(service, library, package_id, new_message_ids):
    """把包按第 7 版下载完成，再模拟内容更新到第 8 版并追加新媒体。"""

    store = service.store
    first, _created = store.create_download_batch_result(
        library["id"],
        f"manual-full-{package_id}",
        f"task-manual-full-{package_id}",
        package_ids=(package_id,),
    )
    with store.connect() as connection:
        connection.execute(
            """
            UPDATE channel_download_batch_packages SET status = 'completed'
            WHERE batch_id = ? AND package_id = ?
            """,
            (first["id"], package_id),
        )
        connection.execute(
            "UPDATE channel_download_batches SET status = 'completed' WHERE id = ?",
            (first["id"],),
        )
        connection.execute(
            """
            UPDATE channel_packages
            SET current_download_status = 'outdated', has_successful_attempt = 1,
                index_revision = 8
            WHERE id = ?
            """,
            (package_id,),
        )
        for ordinal, message_id in enumerate(new_message_ids, start=3):
            connection.execute(
                """
                INSERT INTO channel_media_messages (
                    library_id, message_id, message_date, media_type,
                    file_name, file_size, raw_fingerprint, first_seen_at, updated_at
                ) VALUES (?, ?, '2026-07-17T00:00:00+00:00', 'video', ?, 100, ?, 2, 2)
                """,
                (library["id"], message_id, f"{message_id}.mp4", f"fp-{message_id}"),
            )
            connection.execute(
                """
                INSERT INTO channel_package_items (
                    library_id, package_id, message_id, ordinal, media_type
                ) VALUES (?, ?, ?, ?, 'video')
                """,
                (library["id"], package_id, message_id, ordinal),
            )
    return first


def test_keyword_monitor_auto_downloads_only_new_media_of_updated_package(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        group = service.store.save_keyword_monitor_group(
            "Original A",
            required_keywords=(),
            match_keywords=("original a",),
            blacklist_keywords=(),
        )
        first = _complete_package_then_mark_outdated(service, library, 10, (103,))

        batch_ids = service.trigger_keyword_monitors()

        assert len(batch_ids) == 1
        batch = service.store.get_download_batch(batch_ids[0])
        assert batch["id"] != first["id"]
        assert batch["download_mode"] == "incremental"
        assert [
            item["message_id"] for item in batch["packages"][0]["items"]
        ] == [103]
        history = service.store.list_keyword_monitor_history(group["id"]).items
        assert [(row["package_id"], row["batch_id"]) for row in history] == [
            (10, batch["id"])
        ]
        # 同一版本只自动补一次（重启后再触发也一样，靠持久化的命中记录判断）
        assert service.trigger_keyword_monitors() == []
    finally:
        loop.close()


def test_keyword_monitor_skips_updated_package_without_new_media(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        group = service.store.save_keyword_monitor_group(
            "Original A",
            required_keywords=(),
            match_keywords=("original a",),
            blacklist_keywords=(),
        )
        first = _complete_package_then_mark_outdated(service, library, 10, ())

        assert service.trigger_keyword_monitors() == []
        assert [
            batch["id"] for batch in service.store.list_download_batches(library["id"])
        ] == [first["id"]]
        assert service.store.list_keyword_monitor_history(group["id"]).items == []
        assert service.store.get_package(10)["current_download_status"] == "outdated"
    finally:
        loop.close()


def test_keyword_monitor_batches_follow_package_time_without_group_priority(tmp_path):
    service, _library, loop = make_download_service(tmp_path)
    try:
        service.store.save_keyword_monitor_group(
            "All original",
            required_keywords=(),
            match_keywords=("original",),
            blacklist_keywords=(),
        )
        b_group = service.store.save_keyword_monitor_group(
            "B packages",
            required_keywords=(),
            match_keywords=("b",),
            blacklist_keywords=(),
        )
        with service.store.connect() as connection:
            connection.execute(
                """
                UPDATE channel_packages
                SET published_at = CASE id
                    WHEN 10 THEN '2026-07-22T00:00:00+00:00'
                    WHEN 20 THEN '2026-07-21T00:00:00+00:00'
                END
                WHERE id IN (10, 20)
                """
            )

        batch_ids = service.trigger_keyword_monitors()

        assert [
            service.store.get_download_batch(batch_id)["packages"][0]["package_id"]
            for batch_id in batch_ids
        ] == [20, 10]
        assert (
            service.store.list_keyword_monitor_history(b_group["id"]).items[0][
                "package_id"
            ]
            == 20
        )
    finally:
        loop.close()


def test_create_download_batch_is_idempotent_and_snapshots_selected_revision(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        first = service.create_download_batch(
            library["id"], "request-1", redownload=False
        )
        replay = service.create_download_batch(
            library["id"], "request-1", redownload=False
        )

        with service.store.connect() as connection:
            connection.execute(
                """
                UPDATE channel_packages
                SET title = 'Changed later', index_revision = 8
                WHERE library_id = ? AND id = 10
                """,
                (library["id"],),
            )
            connection.execute(
                """
                UPDATE channel_package_items
                SET caption_for_naming = 'changed later'
                WHERE library_id = ? AND package_id = 10
                """,
                (library["id"],),
            )

        snapshot = service.store.get_download_batch(first["id"])
        assert replay["id"] == first["id"]
        assert replay["task_id"] == first["task_id"]
        assert first["task_id"].startswith("channel-batch-")
        assert snapshot["dispatch_status"] == "dispatched"
        assert [package["package_revision"] for package in snapshot["packages"]] == [
            7,
            7,
        ]
        assert [package["title"] for package in snapshot["packages"]] == [
            "Original A",
            "Original B",
        ]
        assert snapshot["packages"][0]["items"][0]["caption_for_naming"] == "saved-101"
        assert len(service.task_store.tasks()) == 1
        assert service.task_store.get_task(first["task_id"]).status == TaskStatus.QUEUED
    finally:
        loop.close()


def test_streaming_batch_accessors_avoid_full_materialization(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        batch = service.create_download_batch(library["id"], "stream-key")
        store = service.store
        batch_id = batch["id"]

        header = store.get_download_batch_header(batch_id)
        assert header is not None
        assert header["id"] == batch_id
        assert header["task_id"] == batch["task_id"]
        assert "packages" not in header

        summaries = store.list_download_batch_package_summaries(batch_id)
        assert [summary["package_id"] for summary in summaries] == [10, 20]
        assert all("items" not in summary for summary in summaries)

        assert [
            item["message_id"]
            for item in store.get_download_batch_package_items(batch_id, 10)
        ] == [101, 102]
        assert [
            item["message_id"]
            for item in store.get_download_batch_package_items(batch_id, 20)
        ] == [201, 202]
    finally:
        loop.close()


def test_list_active_download_batches_excludes_terminal_and_undispatched(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        active = service.create_download_batch(library["id"], "active-key")
        assert [
            batch["id"] for batch in service.store.list_active_download_batches()
        ] == [active["id"]]

        with service.store.connect() as connection:
            connection.execute(
                """
                INSERT INTO channel_download_batches (
                    library_id, task_id, idempotency_key, channel_title,
                    dispatch_status, status, created_at, updated_at
                ) VALUES (?, 'channel-batch-pending', 'pending-key', 'Demo',
                          'pending_dispatch', 'queued', 2, 2)
                """,
                (library["id"],),
            )
            connection.execute(
                "UPDATE channel_download_batches SET status = 'completed' WHERE id = ?",
                (active["id"],),
            )

        # A dispatched batch that has reached a terminal status and an
        # undispatched pending batch are both kept out of the active listing,
        # while the unfiltered listing still materializes every batch.
        assert service.store.list_active_download_batches() == []
        assert len(service.store.list_download_batches(library["id"])) == 2
    finally:
        loop.close()


def test_create_download_batch_rejects_package_in_an_active_batch(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        first = service.create_download_batch(library["id"], "active-request")

        replay = service.create_download_batch(library["id"], "active-request")
        assert replay["id"] == first["id"]
        # A successful batch clears the persisted selection; re-select so the
        # active-batch guard (not "no packages selected") is what's exercised.
        service.store.set_package_selected(library["id"], 10, True)
        service.store.set_package_selected(library["id"], 20, True)
        with pytest.raises(ValueError, match="active download batch"):
            service.create_download_batch(library["id"], "different-request")

        assert len(service.store.list_download_batches(library["id"])) == 1
    finally:
        loop.close()


def test_active_attempt_survives_index_summary_revision_and_blocks_new_key(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        with service.store.connect() as connection:
            connection.execute(
                """
                UPDATE channel_packages
                SET current_download_status = 'completed',
                    has_successful_attempt = 1, completed_revision = 7
                WHERE library_id = ?
                """,
                (library["id"],),
            )
        first = service.create_download_batch(
            library["id"], "redownload-a", redownload=True
        )

        with service.store.connect() as connection:
            connection.execute(
                """
                UPDATE channel_packages
                SET current_download_status = 'outdated', index_revision = 8
                WHERE library_id = ? AND id = 10
                """,
                (library["id"],),
            )
        # A successful batch clears the persisted selection; re-select package
        # 10 at its bumped revision so the active-attempt guard is exercised
        # again instead of failing on "no packages selected".
        service.store.set_package_selected(library["id"], 10, True)

        with pytest.raises(ValueError, match="active download batch"):
            service.create_download_batch(
                library["id"], "redownload-b", redownload=True
            )

        assert [batch["id"] for batch in service.store.list_download_batches()] == [
            first["id"]
        ]
    finally:
        loop.close()


def test_channel_transaction_failure_does_not_create_web_task(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        with service.store.connect() as connection:
            connection.execute(
                """
                CREATE TRIGGER abort_download_batch
                BEFORE INSERT ON channel_download_batches
                BEGIN
                    SELECT RAISE(ABORT, 'channel commit blocked');
                END
                """
            )

        with pytest.raises(sqlite3.IntegrityError, match="channel commit blocked"):
            service.create_download_batch(library["id"], "request-before-commit")

        assert service.store.list_download_batches(library["id"]) == []
        assert service.task_store.tasks() == []
    finally:
        loop.close()


def test_restart_replays_crash_after_channel_commit_before_web_task(tmp_path):
    class FailOnceTaskStore(TaskStateStore):
        def __init__(self, path):
            super().__init__(storage_path=path)
            self.failed = False

        def ensure_task(self, *args, **kwargs):
            if not self.failed:
                self.failed = True
                raise RuntimeError("crash before web task")
            return super().ensure_task(*args, **kwargs)

    task_path = tmp_path / "web-tasks.sqlite3"
    service, library, loop = make_download_service(
        tmp_path, task_store=FailOnceTaskStore(task_path)
    )
    try:
        with pytest.raises(RuntimeError, match="crash before web task"):
            service.create_download_batch(library["id"], "request-after-channel")

        pending = service.store.list_pending_download_batches()
        assert len(pending) == 1
        assert service.task_store.tasks() == []

        restarted = ChannelLibraryService(
            SimpleNamespace(loop=loop),
            SimpleNamespace(),
            ChannelLibraryStore(service.store.path),
            ChannelLibraryConfig(),
            task_store=TaskStateStore(storage_path=task_path),
        )
        dispatched = restarted.dispatch_pending_batches()

        assert [batch["id"] for batch in dispatched] == [pending[0]["id"]]
        assert (
            restarted.store.get_download_batch(pending[0]["id"])["dispatch_status"]
            == "dispatched"
        )
        assert len(restarted.task_store.tasks()) == 1
    finally:
        loop.close()


def test_restart_replays_crash_after_web_task_before_dispatched_mark(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        with service.store.connect() as connection:
            connection.execute(
                """
                CREATE TRIGGER abort_dispatch_mark
                BEFORE UPDATE OF dispatch_status ON channel_download_batches
                WHEN NEW.dispatch_status = 'dispatched'
                BEGIN
                    SELECT RAISE(ABORT, 'dispatch mark blocked');
                END
                """
            )

        with pytest.raises(sqlite3.IntegrityError, match="dispatch mark blocked"):
            service.create_download_batch(library["id"], "request-after-web")

        pending = service.store.list_pending_download_batches()
        task_id = pending[0]["task_id"]
        task = service.task_store.get_task(task_id)
        assert task.title == "Demo Channel / 2 packages"

        with service.store.connect() as connection:
            connection.execute(
                "UPDATE channel_libraries SET title = 'Renamed Channel' WHERE id = ?",
                (library["id"],),
            )

        with service.store.connect() as connection:
            connection.execute("DROP TRIGGER abort_dispatch_mark")
        dispatched = service.dispatch_pending_batches()

        assert [batch["id"] for batch in dispatched] == [pending[0]["id"]]
        assert (
            service.store.get_download_batch(pending[0]["id"])["dispatch_status"]
            == "dispatched"
        )
        assert [task.task_id for task in service.task_store.tasks()] == [task_id]
        assert service.task_store.get_task(task_id).title == "Demo Channel / 2 packages"
    finally:
        loop.close()


def test_pending_dispatch_rejects_corrupt_deterministic_task_identity(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        pending = service.store.create_download_batch(
            library["id"],
            "corrupt-task",
            "channel-batch-corrupt-task",
        )
        service.task_store.create_task(
            pending["task_id"],
            source="web",
            task_type="channel_library",
            chat_id=-1001,
            title="Corrupt identity",
            status=TaskStatus.COMPLETED,
            total_count=99,
        )

        assert service.dispatch_pending_batches() == []

        stored = service.store.get_download_batch(pending["id"])
        assert stored["dispatch_status"] == "pending_dispatch"
        assert stored["last_error"] == "task_identity_conflict"
        corrupt = service.task_store.get_task(pending["task_id"])
        assert corrupt.title == "Corrupt identity"
        assert corrupt.status == TaskStatus.COMPLETED
    finally:
        loop.close()


def test_pending_dispatch_preserves_matching_terminal_task(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        pending = service.store.create_download_batch(
            library["id"],
            "terminal-task",
            "channel-batch-terminal-task",
        )
        terminal = service.task_store.create_task(
            pending["task_id"],
            source="web",
            task_type="channel_library",
            chat_id=-1001,
            title="Demo Channel / 2 packages",
            status=TaskStatus.COMPLETED,
            total_count=4,
        )

        dispatched = service.dispatch_pending_batches()

        assert [batch["id"] for batch in dispatched] == [pending["id"]]
        assert (
            service.store.get_download_batch(pending["id"])["dispatch_status"]
            == "dispatched"
        )
        stored_task = service.task_store.get_task(pending["task_id"])
        assert stored_task is not terminal
        assert stored_task == terminal
        assert stored_task.status == TaskStatus.COMPLETED
    finally:
        loop.close()


def test_failed_redownload_preserves_historical_success_duplicate_protection(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        with service.store.connect() as connection:
            connection.execute(
                """
                UPDATE channel_packages
                SET current_download_status = 'completed',
                    has_successful_attempt = 1, completed_revision = 7,
                    last_successful_at = 10
                WHERE library_id = ?
                """,
                (library["id"],),
            )

        batch = service.create_download_batch(
            library["id"], "explicit-redownload", redownload=True
        )
        service.store.finish_download_batch_package(
            batch["id"], 10, "failed", last_error="network"
        )

        package = service.store.list_packages(
            library["id"], PackageFilter(), limit=10
        ).items[0]
        assert package["has_successful_attempt"] == 1
        # A successful batch clears the persisted selection; re-select the
        # failed package so the redownload-confirmation guard is exercised
        # again instead of failing on "no packages selected".
        service.store.set_package_selected(library["id"], 10, True)
        with pytest.raises(ValueError, match="redownload"):
            service.create_download_batch(
                library["id"], "retry-without-confirmation", redownload=False
            )
    finally:
        loop.close()


def test_create_download_batch_rejects_nonterminal_library_and_stale_selection(
    tmp_path,
):
    service, library, loop = make_download_service(tmp_path)
    try:
        with service.store.connect() as connection:
            connection.execute(
                "UPDATE channel_libraries SET status = 'indexing' WHERE id = ?",
                (library["id"],),
            )
        with pytest.raises(ValueError, match="not ready"):
            service.create_download_batch(library["id"], "not-ready")

        with service.store.connect() as connection:
            connection.execute(
                "UPDATE channel_libraries SET status = 'partial' WHERE id = ?",
                (library["id"],),
            )
            connection.execute(
                """
                UPDATE channel_package_selections
                SET package_revision = 6 WHERE library_id = ? AND package_id = 10
                """,
                (library["id"],),
            )
        with pytest.raises(ValueError, match="revision changed"):
            service.create_download_batch(library["id"], "stale-selection")
    finally:
        loop.close()


def test_run_download_batch_streams_one_package_into_memory_at_a_time(tmp_path):
    order = []

    class TrackingClient:
        async def get_messages(self, _chat_id, message_ids):
            order.append(("refetch", list(message_ids)))
            return [
                SimpleNamespace(
                    id=message_id,
                    empty=False,
                    caption=f"live-{message_id}",
                    media="video",
                    media_group_id=None,
                    video=SimpleNamespace(
                        file_name=f"{message_id}.mp4",
                        file_size=100,
                        mime_type="video/mp4",
                    ),
                )
                for message_id in message_ids
            ]

    import media_downloader
    import module.task_state as task_state_module

    from module.app import DownloadStatus
    from module.download_stat import remove_active_task_node
    from module.task_state import FileStatus

    client = TrackingClient()
    service, library, loop = make_download_service(tmp_path, client=client)
    try:
        batch = service.create_download_batch(library["id"], "stream-run")

        async def fake_add_download_task(message, node):
            order.append(("download", message.id))
            node.total_task += 1
            node.total_download_task += 1
            node.download_status[message.id] = DownloadStatus.SuccessDownload
            node.stat(
                DownloadStatus.SuccessDownload,
                node.chat_id,
                message.id,
                f"/{message.id}.mp4",
            )
            service.task_store.upsert_file(
                node.task_id,
                message.id,
                status=FileStatus.DOWNLOADED,
                filename=f"/{message.id}.mp4",
            )
            return True

        async def fake_report(*_args, **_kwargs):
            return None

        old_store = task_state_module._TASK_STORE
        task_state_module._TASK_STORE = service.task_store
        try:
            with patch.object(
                media_downloader, "add_download_task", new=fake_add_download_task
            ), patch("module.pyrogram_extension.report_bot_status", new=fake_report):
                results = loop.run_until_complete(
                    service.run_download_batch(batch["id"])
                )
        finally:
            remove_active_task_node(batch["task_id"])
            task_state_module._TASK_STORE = old_store

        # Each package is refetched immediately before its own download; the
        # next package is not refetched until the previous one has downloaded.
        assert order == [
            ("refetch", [101, 102]),
            ("download", 101),
            ("download", 102),
            ("refetch", [201, 202]),
            ("download", 201),
            ("download", 202),
        ]
        assert [result.status for result in results] == ["completed", "completed"]
    finally:
        loop.close()


def test_run_download_batch_cross_package_no_misfile(tmp_path):
    """A package's terminal message must land under its OWN naming context,
    even when its worker settles late relative to the parent loop.

    Under the old aggregate-counter completion barrier, package A's last
    message (102) could still be mid-flight when the aggregate
    success/failed/skip counter (inflated here to stand in for a real
    worker-pool race) already satisfied package A's expected task count.
    download_prepared_messages would then return early for package A, the
    parent loop would advance and overwrite node.package_naming_context with
    package B's context, and only then would message 102 actually settle -
    landing under package B's start_message_id instead of its own.
    """

    class CompleteClient:
        async def get_messages(self, _chat_id, message_ids):
            return [
                SimpleNamespace(
                    id=message_id,
                    empty=False,
                    caption=f"live-{message_id}",
                    media="video",
                    media_group_id=None,
                    video=SimpleNamespace(
                        file_name=f"{message_id}.mp4",
                        file_size=100,
                        mime_type="video/mp4",
                    ),
                )
                for message_id in message_ids
            ]

    import media_downloader
    import module.task_state as task_state_module

    from module.app import DownloadStatus
    from module.download_stat import remove_active_task_node
    from module.task_state import FileStatus

    client = CompleteClient()
    service, library, loop = make_download_service(tmp_path, client=client)
    try:
        batch = service.create_download_batch(library["id"], "cross-package-no-misfile")

        # message_id -> the PackageNamingContext object active when that
        # message's terminal status actually landed.
        recorded = {}
        # media_downloader.asyncio IS the asyncio module (shared object), so
        # patching media_downloader.asyncio.sleep below patches asyncio.sleep
        # globally. Keep a direct reference to the real sleep so this fake's
        # own yields don't recurse into the patched fast_sleep.
        real_sleep = asyncio.sleep

        async def fake_add_download_task(message, node):
            message_id = message.id
            # Mirror the real add_download_task: it enqueues and returns
            # immediately (yielding once, like the real queue.put suspension
            # point); the worker settles the terminal status separately.
            await real_sleep(0)
            node.total_task += 1
            node.total_download_task += 1
            node.download_status[message_id] = DownloadStatus.Downloading

            def finalize():
                node.download_status[message_id] = DownloadStatus.SuccessDownload
                node.stat(
                    DownloadStatus.SuccessDownload,
                    node.chat_id,
                    message_id,
                    f"/{message_id}.mp4",
                )
                recorded[message_id] = node.package_naming_context
                service.task_store.upsert_file(
                    node.task_id,
                    message_id,
                    status=FileStatus.DOWNLOADED,
                    filename=f"/{message_id}.mp4",
                )

            if message_id == 102:
                # Package A's last message: its worker has not settled yet.
                # Give it several event-loop turns before it settles - more
                # than the couple of incidental yields the real refetch gate
                # (TelegramActivityGate.download_permit) spends preparing
                # package B - so the settle reliably lands only once package
                # B's own processing is underway.
                async def deferred_finalize():
                    for _ in range(3):
                        await real_sleep(0)
                    finalize()

                asyncio.ensure_future(deferred_finalize())
            else:
                finalize()
                if message_id == 101:
                    # Stand-in for a real worker-pool race: the aggregate
                    # success counter reaches package A's expected total
                    # (baseline 0 + 2 messages) before message 102's own
                    # terminal status has actually landed.
                    node.success_download_task += 1
            return True

        async def fake_report(*_args, **_kwargs):
            return None

        async def fast_sleep(_seconds):
            # Preserve the wait loop's yield-to-event-loop behavior (so the
            # deferred settle above gets its scheduled turns) without a real
            # 5s wait.
            await real_sleep(0)

        old_store = task_state_module._TASK_STORE
        task_state_module._TASK_STORE = service.task_store
        try:
            with patch.object(
                media_downloader, "add_download_task", new=fake_add_download_task
            ), patch(
                "module.pyrogram_extension.report_bot_status", new=fake_report
            ), patch(
                "media_downloader.asyncio.sleep", new=fast_sleep
            ):
                loop.run_until_complete(service.run_download_batch(batch["id"]))
        finally:
            remove_active_task_node(batch["task_id"])
            task_state_module._TASK_STORE = old_store

        expected_start_message_id = {101: 101, 102: 101, 201: 201, 202: 201}
        for message_id, start_message_id in expected_start_message_id.items():
            assert recorded[message_id].start_message_id == start_message_id, (
                f"message {message_id} landed under package starting at "
                f"{recorded[message_id].start_message_id}, expected "
                f"{start_message_id}"
            )
    finally:
        loop.close()


def test_run_download_batch_refetches_exact_snapshot_and_writes_package_results(
    tmp_path,
):
    class SnapshotClient:
        def __init__(self):
            self.requests = []

        async def get_messages(self, chat_id, message_ids):
            self.requests.append((chat_id, list(message_ids)))
            return [
                SimpleNamespace(
                    id=message_id,
                    empty=False,
                    caption=f"live-{message_id}",
                    media="video",
                    media_group_id=None,
                    video=SimpleNamespace(
                        file_name=f"live-{message_id}.mp4",
                        file_size=100,
                        mime_type="video/mp4",
                    ),
                )
                for message_id in message_ids
                if message_id != 102
            ]

    client = SnapshotClient()
    service, library, loop = make_download_service(tmp_path, client=client)
    try:
        batch = service.create_download_batch(library["id"], "run-exact-snapshot")
        with service.store.connect() as connection:
            connection.execute(
                "UPDATE channel_libraries SET title = 'Renamed Channel' WHERE id = ?",
                (library["id"],),
            )
        captured = []

        async def fake_download_prescan_packages(
            packages,
            channel,
            parent_node,
            selected_package_ids,
            on_package_started=None,
            on_package_finished=None,
            manage_parent_lifecycle=True,
            prepare_package=None,
        ):
            from media_downloader import PackageDownloadResult, PackageMessageResult

            assert channel == "Demo Channel"
            assert selected_package_ids == {10, 20}
            results = []
            for descriptor in packages:
                package = await prepare_package(descriptor)
                captured.append(
                    (
                        package.package_id,
                        package.package_revision,
                        package.title,
                        package.start_message_id,
                        package.end_message_id,
                        [item.caption_for_naming for item in package.items],
                        list(package.failed_message_ids),
                    )
                )
                await on_package_started(package.attempt_id, package)
                message_results = {
                    item.message.id: PackageMessageResult(
                        item.message.id,
                        "completed",
                    )
                    for item in package.items
                }
                for message_id in package.failed_message_ids:
                    message_results[message_id] = PackageMessageResult(
                        message_id,
                        "not_found",
                    )
                await on_package_finished(package.attempt_id, message_results)
                package_status = (
                    "not_found" if package.failed_message_ids else "completed"
                )
                results.append(
                    PackageDownloadResult(
                        package.attempt_id,
                        package.package_id,
                        package_status,
                        tuple(message_results),
                        message_results,
                    )
                )
            return results

        with patch(
            "media_downloader.download_prescan_packages",
            new=fake_download_prescan_packages,
        ):
            results = loop.run_until_complete(service.run_download_batch(batch["id"]))

        assert client.requests == [
            (-1001, [101, 102]),
            (-1001, [201, 202]),
        ]
        assert captured == [
            (10, 7, "Original A", 101, 102, ["saved-101"], [102]),
            (20, 7, "Original B", 201, 202, ["saved-201", "saved-202"], []),
        ]
        assert [result.status for result in results] == ["not_found", "completed"]
        stored = service.store.get_download_batch(batch["id"])
        assert [package["status"] for package in stored["packages"]] == [
            "completed_with_errors",
            "completed",
        ]
        assert stored["status"] == "completed_with_errors"
        assert stored["channel_title"] == "Demo Channel"
    finally:
        loop.close()


def test_reconcile_download_batches_uses_file_evidence_and_cancel_status(tmp_path):
    from module.task_state import FileStatus

    service, library, loop = make_download_service(tmp_path)
    try:
        completed = service.create_download_batch(library["id"], "reconcile-completed")
        for package in completed["packages"]:
            for item in package["items"]:
                service.task_store.upsert_file(
                    completed["task_id"],
                    item["message_id"],
                    status=FileStatus.DOWNLOADED,
                )
        service.task_store.complete_task(completed["task_id"])

        reconciled = service.reconcile_download_batches()

        assert [batch["id"] for batch in reconciled] == [completed["id"]]
        completed_stored = service.store.get_download_batch(completed["id"])
        assert completed_stored["status"] == "completed"
        assert all(
            package["status"] == "completed" for package in completed_stored["packages"]
        )

        # A successful batch clears the persisted selection; re-select both
        # packages so the second batch has something to work with.
        service.store.set_package_selected(library["id"], 10, True)
        service.store.set_package_selected(library["id"], 20, True)
        cancelled = service.create_download_batch(
            library["id"], "reconcile-cancelled", redownload=True
        )
        service.task_store.update_task(
            cancelled["task_id"], status=TaskStatus.CANCELLED
        )

        service.reconcile_download_batches()

        cancelled_stored = service.store.get_download_batch(cancelled["id"])
        assert cancelled_stored["status"] == "cancelled"
        assert all(
            package["status"] == "cancelled" for package in cancelled_stored["packages"]
        )
    finally:
        loop.close()


def test_reconcile_completed_with_errors_uses_per_package_file_evidence(tmp_path):
    from module.task_state import FileStatus

    service, library, loop = make_download_service(tmp_path)
    try:
        batch = service.create_download_batch(library["id"], "mixed-reconcile")
        for item in batch["packages"][0]["items"]:
            service.task_store.upsert_file(
                batch["task_id"], item["message_id"], status=FileStatus.DOWNLOADED
            )
        service.task_store.upsert_file(batch["task_id"], 201, status=FileStatus.FAILED)
        service.task_store.upsert_file(
            batch["task_id"], 202, status=FileStatus.DOWNLOADED
        )
        service.task_store.update_task(
            batch["task_id"], status=TaskStatus.COMPLETED_WITH_ERRORS
        )

        service.reconcile_download_batches()

        stored = service.store.get_download_batch(batch["id"])
        assert [package["status"] for package in stored["packages"]] == [
            "completed",
            "completed_with_errors",
        ]
        assert stored["status"] == "completed_with_errors"
    finally:
        loop.close()


def test_run_download_batch_contains_refetch_error_to_affected_package(tmp_path):
    secret = "SECRET_REFETCH_DETAIL_8472"

    class FailingFirstClient:
        def __init__(self):
            self.calls = 0
            # 由测试改成「刷新重试次数」，让第一个包耗尽重试后仍然失败。
            self.fail_calls = 1

        async def get_messages(self, _chat_id, message_ids):
            self.calls += 1
            if self.calls <= self.fail_calls:
                raise OSError(secret)
            return [
                SimpleNamespace(
                    id=message_id,
                    empty=False,
                    caption=f"live-{message_id}",
                    media="video",
                    media_group_id=None,
                    video=SimpleNamespace(
                        file_name=f"{message_id}.mp4",
                        file_size=100,
                        mime_type="video/mp4",
                    ),
                )
                for message_id in message_ids
            ]

    client = FailingFirstClient()
    service, library, loop = make_download_service(tmp_path, client=client)
    client.fail_calls = service.refetch_attempts

    async def _no_backoff(_delay):
        return None

    service.sleep = _no_backoff
    try:
        batch = service.create_download_batch(library["id"], "refetch-error")

        async def fake_download_prescan_packages(
            packages,
            channel=None,
            parent_node=None,
            selected_package_ids=None,
            on_package_started=None,
            on_package_finished=None,
            prepare_package=None,
            **_kwargs,
        ):
            from media_downloader import PackageDownloadResult, PackageMessageResult

            results = []
            for descriptor in packages:
                package = await prepare_package(descriptor)
                await on_package_started(package.attempt_id, package)
                status = "failed" if package.fetch_error else "completed"
                message_results = {
                    message_id: PackageMessageResult(
                        message_id,
                        status,
                        package.fetch_error or "",
                    )
                    for message_id in (
                        [item.message.id for item in package.items]
                        + list(package.failed_message_ids)
                    )
                }
                await on_package_finished(package.attempt_id, message_results)
                results.append(
                    PackageDownloadResult(
                        package.attempt_id,
                        package.package_id,
                        status,
                        tuple(message_results),
                        message_results,
                    )
                )
            return results

        with patch(
            "media_downloader.download_prescan_packages",
            new=fake_download_prescan_packages,
        ):
            results = loop.run_until_complete(service.run_download_batch(batch["id"]))

        assert [result.status for result in results] == ["failed", "completed"]
        stored = service.store.get_download_batch(batch["id"])
        assert [package["status"] for package in stored["packages"]] == [
            "failed",
            "completed",
        ]
        assert stored["packages"][0]["last_error"] == "telegram_refetch_failed"
        for path in (service.store.path, service.task_store.storage_path):
            with sqlite3.connect(path) as connection:
                assert secret not in "\n".join(connection.iterdump())
    finally:
        loop.close()


def test_callback_exception_persists_only_safe_error_codes(tmp_path):
    from media_downloader import PackageCallbackError

    secret = "SECRET_CALLBACK_DETAIL_9127"
    service, library, loop = make_download_service(tmp_path, client=SimpleNamespace())
    try:
        batch = service.create_download_batch(library["id"], "callback-error")

        class CompleteClient:
            async def get_messages(self, _chat_id, message_ids):
                return [
                    SimpleNamespace(
                        id=message_id,
                        empty=False,
                        caption=f"live-{message_id}",
                        media="video",
                        media_group_id=None,
                        video=SimpleNamespace(
                            file_name=f"{message_id}.mp4",
                            file_size=100,
                            mime_type="video/mp4",
                        ),
                    )
                    for message_id in message_ids
                ]

        service.client = CompleteClient()
        with patch.object(
            service.store,
            "mark_download_batch_package_started",
            side_effect=RuntimeError(secret),
        ), patch(
            "module.pyrogram_extension.report_bot_status",
            new=lambda *_args, **_kwargs: asyncio.sleep(0),
        ), pytest.raises(
            PackageCallbackError
        ):
            loop.run_until_complete(service.run_download_batch(batch["id"]))

        stored = service.store.get_download_batch(batch["id"])
        assert {package["last_error"] for package in stored["packages"]} == {
            "callback_failed"
        }
        task = service.task_store.get_task(batch["task_id"])
        assert task.status == TaskStatus.FAILED
        assert task.error == "callback_failed"
        for path in (service.store.path, service.task_store.storage_path):
            with sqlite3.connect(path) as connection:
                assert secret not in "\n".join(connection.iterdump())
    finally:
        loop.close()


def test_run_download_batch_marks_unfinished_packages_cancelled(tmp_path):
    class CompleteClient:
        async def get_messages(self, _chat_id, message_ids):
            return [
                SimpleNamespace(
                    id=message_id,
                    empty=False,
                    caption=f"live-{message_id}",
                    media="video",
                    media_group_id=None,
                    video=SimpleNamespace(
                        file_name=f"{message_id}.mp4",
                        file_size=100,
                        mime_type="video/mp4",
                    ),
                )
                for message_id in message_ids
            ]

    service, library, loop = make_download_service(tmp_path, client=CompleteClient())
    try:
        batch = service.create_download_batch(library["id"], "cancel-runner")

        async def cancelling_download(
            packages,
            channel=None,
            parent_node=None,
            selected_package_ids=None,
            on_package_started=None,
            **_kwargs,
        ):
            await on_package_started(packages[0].attempt_id, packages[0])
            raise asyncio.CancelledError

        with patch(
            "media_downloader.download_prescan_packages", new=cancelling_download
        ), pytest.raises(asyncio.CancelledError):
            loop.run_until_complete(service.run_download_batch(batch["id"]))

        stored = service.store.get_download_batch(batch["id"])
        assert stored["status"] == "cancelled"
        assert all(package["status"] == "cancelled" for package in stored["packages"])
    finally:
        loop.close()


def test_cancel_while_waiting_for_refetch_gate_cancels_batch_without_leaks(tmp_path):
    from module.download_stat import get_active_task_nodes
    from module.telegram_activity import TelegramActivityGate

    service, library, loop = make_download_service(tmp_path, client=SimpleNamespace())
    service.gate = TelegramActivityGate()
    try:
        batch = service.create_download_batch(library["id"], "cancel-gate-wait")

        async def scenario():
            scan = await service.gate.acquire_scan()
            task = asyncio.create_task(service.run_download_batch(batch["id"]))
            while service.gate._waiting_downloads == 0:
                await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            scan.release()
            await asyncio.sleep(0)
            await service.gate.wait_until_downloads_idle()

        loop.run_until_complete(scenario())

        stored = service.store.get_download_batch(batch["id"])
        assert stored["status"] == "cancelled"
        assert all(package["status"] == "cancelled" for package in stored["packages"])
        assert (
            service.task_store.get_task(batch["task_id"]).status == TaskStatus.CANCELLED
        )
        assert batch["task_id"] not in get_active_task_nodes()
        assert service._running_download_batch_ids == set()
    finally:
        loop.close()


def test_cancel_during_blocking_refetch_cancels_batch_and_releases_permit(tmp_path):
    from module.download_stat import get_active_task_nodes
    from module.telegram_activity import TelegramActivityGate

    class BlockingClient:
        def __init__(self):
            self.entered = asyncio.Event()
            self.release = asyncio.Event()

        async def get_messages(self, _chat_id, _message_ids):
            self.entered.set()
            await self.release.wait()

    client = BlockingClient()
    service, library, loop = make_download_service(tmp_path, client=client)
    service.gate = TelegramActivityGate()
    try:
        batch = service.create_download_batch(library["id"], "cancel-refetch")

        async def scenario():
            task = asyncio.create_task(service.run_download_batch(batch["id"]))
            await client.entered.wait()
            assert await service.gate.has_download_activity() is True
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await service.gate.wait_until_downloads_idle()

        loop.run_until_complete(scenario())

        stored = service.store.get_download_batch(batch["id"])
        assert stored["status"] == "cancelled"
        assert all(package["status"] == "cancelled" for package in stored["packages"])
        assert (
            service.task_store.get_task(batch["task_id"]).status == TaskStatus.CANCELLED
        )
        assert batch["task_id"] not in get_active_task_nodes()
        assert service._running_download_batch_ids == set()
    finally:
        loop.close()


def test_same_batch_concurrent_runner_is_rejected_before_second_refetch(tmp_path):
    class FirstCallBlockingClient:
        def __init__(self):
            self.calls = 0
            self.entered = asyncio.Event()
            self.release = asyncio.Event()

        async def get_messages(self, _chat_id, message_ids):
            self.calls += 1
            if self.calls == 1:
                self.entered.set()
                await self.release.wait()
            return [
                SimpleNamespace(id=message_id, empty=False)
                for message_id in message_ids
            ]

    client = FirstCallBlockingClient()
    service, library, loop = make_download_service(tmp_path, client=client)
    try:
        batch = service.create_download_batch(library["id"], "single-runner")
        competing = ChannelLibraryService(
            SimpleNamespace(loop=loop),
            client,
            ChannelLibraryStore(service.store.path),
            ChannelLibraryConfig(),
            task_store=TaskStateStore(storage_path=service.task_store.storage_path),
        )

        async def no_download(packages, prepare_package=None, **_kwargs):
            # Materialize the first package so its (blocking) refetch runs, which
            # is what holds the first runner busy while the second is rejected.
            await prepare_package(packages[0])
            return []

        async def scenario():
            first = asyncio.create_task(service.run_download_batch(batch["id"]))
            await client.entered.wait()
            try:
                with pytest.raises(RuntimeError, match="already running"):
                    await competing.run_download_batch(batch["id"])
            finally:
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first

        with patch("media_downloader.download_prescan_packages", new=no_download):
            loop.run_until_complete(scenario())

        assert client.calls == 1
        assert service._running_download_batch_ids == set()
        assert competing._running_download_batch_ids == set()
        stored = service.store.get_download_batch(batch["id"])
        assert stored["status"] == "cancelled"
    finally:
        loop.close()


def test_mark_package_started_rejects_nonqueued_attempt_state(tmp_path):
    service, library, loop = make_download_service(tmp_path)
    try:
        batch = service.create_download_batch(library["id"], "started-conflict")
        service.store.mark_download_batch_package_started(batch["id"], 10)

        with pytest.raises(ValueError, match="not queued"):
            service.store.mark_download_batch_package_started(batch["id"], 10)
    finally:
        loop.close()


def test_restart_normalizes_stale_downloading_attempt_before_resume(tmp_path):
    class CompleteClient:
        async def get_messages(self, _chat_id, message_ids):
            return [
                SimpleNamespace(
                    id=message_id,
                    empty=False,
                    caption=f"live-{message_id}",
                    media="video",
                    media_group_id=None,
                    video=SimpleNamespace(
                        file_name=f"{message_id}.mp4",
                        file_size=100,
                        mime_type="video/mp4",
                    ),
                )
                for message_id in message_ids
            ]

    service, library, loop = make_download_service(tmp_path, client=CompleteClient())
    try:
        batch = service.create_download_batch(library["id"], "restart-resume")
        service.store.mark_download_batch_package_started(batch["id"], 10)
        restarted = ChannelLibraryService(
            SimpleNamespace(loop=loop),
            CompleteClient(),
            ChannelLibraryStore(service.store.path),
            ChannelLibraryConfig(),
            task_store=TaskStateStore(storage_path=service.task_store.storage_path),
        )
        statuses_before_callbacks = []

        async def complete_download(
            packages,
            on_package_started=None,
            on_package_finished=None,
            prepare_package=None,
            **_kwargs,
        ):
            from media_downloader import PackageDownloadResult, PackageMessageResult

            statuses_before_callbacks.extend(
                package["status"]
                for package in restarted.store.get_download_batch(batch["id"])[
                    "packages"
                ]
            )
            results = []
            for descriptor in packages:
                package = await prepare_package(descriptor)
                await on_package_started(package.attempt_id, package)
                message_results = {
                    message_id: PackageMessageResult(message_id, "completed")
                    for message_id in package.expected_message_ids
                }
                await on_package_finished(package.attempt_id, message_results)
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

        with patch("media_downloader.download_prescan_packages", new=complete_download):
            loop.run_until_complete(restarted.run_download_batch(batch["id"]))

        assert statuses_before_callbacks == ["queued", "queued"]
        stored = restarted.store.get_download_batch(batch["id"])
        assert stored["status"] == "completed"
        assert all(package["status"] == "completed" for package in stored["packages"])
    finally:
        loop.close()


def test_normal_return_after_user_stop_forces_parent_and_unstarted_cancelled(tmp_path):
    class CompleteClient:
        async def get_messages(self, _chat_id, message_ids):
            return [
                SimpleNamespace(
                    id=message_id,
                    empty=False,
                    caption=f"live-{message_id}",
                    media="video",
                    media_group_id=None,
                    video=SimpleNamespace(
                        file_name=f"{message_id}.mp4",
                        file_size=100,
                        mime_type="video/mp4",
                    ),
                )
                for message_id in message_ids
            ]

    service, library, loop = make_download_service(tmp_path, client=CompleteClient())
    try:
        batch = service.create_download_batch(library["id"], "normal-stop")

        async def stopped_downloader(packages, parent_node=None, **_kwargs):
            service.task_store.update_task(
                parent_node.task_id, status=TaskStatus.COMPLETED
            )
            parent_node.stop_transmission()
            return []

        with patch(
            "media_downloader.download_prescan_packages", new=stopped_downloader
        ):
            results = loop.run_until_complete(service.run_download_batch(batch["id"]))

        assert results == []
        assert (
            service.task_store.get_task(batch["task_id"]).status == TaskStatus.CANCELLED
        )
        stored = service.store.get_download_batch(batch["id"])
        assert stored["status"] == "cancelled"
        assert all(package["status"] == "cancelled" for package in stored["packages"])
    finally:
        loop.close()


def test_inherited_caption_snapshot_reconstructs_text_zero_and_one(tmp_path):
    class CompleteClient:
        async def get_messages(self, _chat_id, message_ids):
            return [
                SimpleNamespace(
                    id=message_id,
                    empty=False,
                    caption=f"live-{message_id}",
                    media="video",
                    media_group_id=None,
                    video=SimpleNamespace(
                        file_name=f"{message_id}.mp4",
                        file_size=100,
                        mime_type="video/mp4",
                    ),
                )
                for message_id in message_ids
            ]

    service, library, loop = make_download_service(tmp_path, client=CompleteClient())
    try:
        with service.store.connect() as connection:
            connection.execute(
                """
                UPDATE channel_package_items
                SET inherited_caption = CASE message_id WHEN 101 THEN '0' ELSE '1' END
                WHERE library_id = ? AND package_id = 10
                """,
                (library["id"],),
            )
        batch = service.create_download_batch(library["id"], "caption-bool")
        captured = []

        async def capture_packages(packages, prepare_package=None, **_kwargs):
            package = await prepare_package(packages[0])
            captured.extend([item.inherited_caption for item in package.items])
            return []

        with patch("media_downloader.download_prescan_packages", new=capture_packages):
            loop.run_until_complete(service.run_download_batch(batch["id"]))

        assert captured == [False, True]
    finally:
        loop.close()


def test_channel_private_refetch_records_reason_on_package_files_and_channel(
    tmp_path,
):
    from pyrogram import errors

    class PrivateChannelClient:
        def __init__(self):
            self.calls = 0

        async def get_messages(self, _chat_id, _message_ids):
            self.calls += 1
            raise errors.ChannelPrivate()

    client = PrivateChannelClient()
    service, library, loop = make_download_service(tmp_path, client=client)

    async def _no_backoff(_delay):
        return None

    service.sleep = _no_backoff
    try:
        batch = service.create_download_batch(library["id"], "channel-private")

        async def fake_download_prescan_packages(
            packages,
            channel=None,
            parent_node=None,
            selected_package_ids=None,
            on_package_started=None,
            on_package_finished=None,
            prepare_package=None,
            **_kwargs,
        ):
            from media_downloader import PackageDownloadResult, PackageMessageResult

            results = []
            for descriptor in packages:
                package = await prepare_package(descriptor)
                await on_package_started(package.attempt_id, package)
                # 模拟真实下载器：拿不到的消息只标失败，不写原因
                for message_id in package.failed_message_ids:
                    service.task_store.upsert_file(
                        batch["task_id"], message_id, status=FileStatus.FAILED
                    )
                message_results = {
                    message_id: PackageMessageResult(message_id, "failed", "")
                    for message_id in package.failed_message_ids
                }
                await on_package_finished(package.attempt_id, message_results)
                results.append(
                    PackageDownloadResult(
                        package.attempt_id,
                        package.package_id,
                        "failed",
                        tuple(message_results),
                        message_results,
                    )
                )
            return results

        with patch(
            "media_downloader.download_prescan_packages",
            new=fake_download_prescan_packages,
        ):
            loop.run_until_complete(service.run_download_batch(batch["id"]))

        # 频道不可访问不再重试：每个包只请求一次
        assert client.calls == 2
        stored = service.store.get_download_batch(batch["id"])
        assert [package["last_error"] for package in stored["packages"]] == [
            "channel_unavailable",
            "channel_unavailable",
        ]
        task = service.task_store.get_task(batch["task_id"])
        assert task.files
        assert {item.error for item in task.files.values()} == {"channel_unavailable"}
        assert service.store.get_library(library["id"])["last_error"] == (
            "channel_unavailable"
        )
        packages = service.store.list_packages_aggregate([], PackageFilter()).items
        assert {item["channel_last_error"] for item in packages} == {
            "channel_unavailable"
        }
        assert {item["last_download_error"] for item in packages} == {
            "channel_unavailable"
        }
    finally:
        loop.close()
