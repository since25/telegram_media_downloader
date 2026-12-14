"""下载速度归零与下载概况统计。"""

import time

import pytest

from module.channel_library_store import ChannelLibraryStore
from module.download_stat import SPEED_IDLE_SEC, DownloadResultStore


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def observe(results, clock, size):
    results.observe(
        ("task", 1, 2),
        downloaded_size=size,
        total_size=10_000_000,
        file_name="a.mp4",
        start_time=1000.0,
    )


def test_total_speed_drops_to_zero_after_downloads_stop():
    clock = Clock()
    results = DownloadResultStore(clock=clock)
    clock.now += 1
    observe(results, clock, 1_000_000)
    assert results.total_download_speed == 1_000_000

    # 限流间隔内保持上一次的速度
    clock.now += 8
    assert results.total_download_speed == 1_000_000
    clock.now += SPEED_IDLE_SEC
    assert results.total_download_speed == 0


def test_speed_after_idle_does_not_average_over_idle_time():
    clock = Clock()
    results = DownloadResultStore(clock=clock)
    clock.now += 1
    observe(results, clock, 1_000_000)
    clock.now += 3600
    observe(results, clock, 2_000_000)
    clock.now += 1
    observe(results, clock, 4_000_000)
    assert results.total_download_speed == 3_000_000


@pytest.fixture
def store(tmp_path):
    store = ChannelLibraryStore(tmp_path / "library.sqlite3")
    store.initialize()
    with store.connect() as connection:
        connection.execute("PRAGMA foreign_keys = OFF")
        for library_id in (1, 2):
            connection.execute(
                "INSERT INTO channel_libraries (id, chat_id, chat_type, title,"
                " source_link, created_at, updated_at) VALUES (?, ?, 'channel', ?, '', 0, 0)",
                (library_id, -library_id, f"频道{library_id}"),
            )
    return store


def add_attempt(store, batch_id, library_id, package_id, status, completed_at, outcomes=()):
    with store.connect() as connection:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute(
            "INSERT INTO channel_download_batch_packages (batch_id, library_id, package_id,"
            " package_revision, title, start_message_id, end_message_id, ordinal, status,"
            " created_at, updated_at, completed_at) VALUES (?, ?, ?, 1, '', 1, 1, 1, ?, 0, 0, ?)",
            (batch_id, library_id, package_id, status, completed_at),
        )
        for ordinal, outcome in enumerate(outcomes, start=1):
            message_id = package_id * 100 + ordinal
            connection.execute(
                "INSERT OR IGNORE INTO channel_media_messages (library_id, message_id,"
                " media_type, file_size, raw_fingerprint, first_seen_at, updated_at)"
                " VALUES (?, ?, 'video', 10, '', 0, 0)",
                (library_id, message_id),
            )
            connection.execute(
                "INSERT INTO channel_download_batch_items (batch_id, package_id, library_id,"
                " message_id, ordinal, media_type, outcome) VALUES (?, ?, ?, ?, ?, 'video', ?)",
                (batch_id, package_id, library_id, message_id, ordinal, outcome),
            )


def test_overview_uses_latest_attempt_and_real_downloaded_files(store):
    now = time.time()
    add_attempt(store, 1, 1, 1, "failed", now - 50, ["downloaded", "failed"])
    add_attempt(store, 2, 1, 1, "completed", now - 40, ["downloaded"])
    add_attempt(store, 3, 1, 2, "completed", now - 30, [None])
    add_attempt(store, 4, 2, 3, "completed", now - 20, ["downloaded"])
    add_attempt(store, 5, 2, 4, "upload_failed", now - 10, ["downloaded"])
    add_attempt(store, 6, 2, 5, "cancelled", now - 10)
    add_attempt(store, 7, 2, 6, "completed", now - 9999, ["downloaded"])
    add_attempt(store, 8, 2, 7, "downloading", None)

    overview = store.get_download_overview(now - 100)

    assert overview == {
        "completed_package_count": 3,
        "failed_package_count": 1,
        "downloaded_bytes": 50,
        "sources": [
            {"library_id": 1, "title": "频道1", "package_count": 2},
            {"library_id": 2, "title": "频道2", "package_count": 1},
        ],
    }
