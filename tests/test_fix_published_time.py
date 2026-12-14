"""一次性修正脚本：把标成 UTC 的美东时间改成真正的 UTC。"""

import datetime
import importlib.util
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from module.channel_library_store import ChannelLibraryStore
from module.channel_library_workflow import (
    ChannelPackageIndexer,
    comment_storage_message_id,
    extract_media_row,
    extract_source_post_row,
)


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "fix_published_time.py"
UTC = datetime.timezone.utc
CHAT_ID = -1001
GROUP_ID = -2001

# 消息编号 → 真实 UTC 时间；3 和 4 的美东本地时间都落在 11 月 1 日 01 点多
CHANNEL_DATES = {
    1: "2026-07-16T08:30:00+00:00",
    2: "2026-11-01T04:59:00+00:00",
    3: "2026-11-01T05:40:00+00:00",
    4: "2026-11-01T06:10:00+00:00",
    5: "2026-12-01T17:30:00+00:00",
}
# 说明差别够大才会各成一包
CAPTIONS = {1: "Apples", 2: "Bridge", 3: "Cinema", 4: "Dolphin", 5: "Evergreen"}
POST_DATE = "2026-11-20T03:00:00+00:00"
COMMENT_DATE = "2026-11-20T03:05:00+00:00"


@pytest.fixture
def fixer():
    spec = importlib.util.spec_from_file_location("fix_published_time", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def eastern_server(monkeypatch):
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def telegram_message(message_id, real, *, mislabeled, duration=10):
    """mislabeled=True 还原旧代码的结果：美东本地时间被当成 UTC。"""

    naive = datetime.datetime.fromtimestamp(
        datetime.datetime.fromisoformat(real).timestamp()
    )
    return SimpleNamespace(
        id=message_id,
        empty=False,
        text=None,
        caption=CAPTIONS.get(message_id, "Discussion"),
        media="video",
        media_group_id=None,
        date=naive.replace(tzinfo=UTC) if mislabeled else naive,
        replies=SimpleNamespace(comments=1),
        video=SimpleNamespace(
            file_name=f"{message_id}.mp4",
            file_size=message_id * 100,
            mime_type="video/mp4",
            duration=duration,
            width=1280,
            height=720,
        ),
    )


def channel_row(message_id, *, mislabeled):
    return extract_media_row(
        telegram_message(
            message_id, CHANNEL_DATES[message_id], mislabeled=mislabeled
        ),
        source_chat_id=CHAT_ID,
        source_message_id=message_id,
    )


def comment_publication(*, mislabeled):
    post = extract_source_post_row(
        telegram_message(50, POST_DATE, mislabeled=mislabeled)
    )
    comment = extract_media_row(
        # Telegram 新版本给的视频时长是小数，指纹里写作 10.0，入库后变成整数 10
        telegram_message(900, COMMENT_DATE, mislabeled=mislabeled, duration=10.0),
        source_kind="comment",
        source_chat_id=GROUP_ID,
        source_message_id=900,
        source_post_id=50,
    )
    return post, GROUP_ID, [comment]


def build_database(path, channel_ids=tuple(CHANNEL_DATES)):
    """用真实的入库和分包代码造一份旧数据，包都标成已下载过。"""

    store = ChannelLibraryStore(path)
    store.initialize()
    library, _ = store.create_or_get_library(
        CHAT_ID, "channel", "demo", "Demo", "https://t.me/demo/1"
    )
    job = store.create_scan_job(library["id"], "full", 1, 60)
    job = store.transition_job(job["id"], "running")
    rows = [channel_row(message_id, mislabeled=True) for message_id in channel_ids]
    store.commit_fetched_batch(job["id"], rows, end_id=60)
    ChannelPackageIndexer().index_through(store, store.get_job(job["id"]), 60)
    store.publish_comment_package(job["id"], *comment_publication(mislabeled=True))
    with store.connect() as connection:
        connection.execute(
            """
            UPDATE channel_packages
            SET current_download_status = 'completed', has_successful_attempt = 1,
                completed_revision = index_revision
            """
        )
    return store, store.get_job(job["id"])


def dump(path):
    with sqlite3.connect(path) as connection:
        tables = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            )
        ]
        return {
            table: connection.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
            for table in tables
        }, connection.execute("PRAGMA user_version").fetchone()[0]


def column(path, table, name, key):
    with sqlite3.connect(path) as connection:
        return dict(connection.execute(f"SELECT {key}, {name} FROM {table}"))


def test_preview_is_default_and_writes_nothing(tmp_path, fixer, capsys):
    path = tmp_path / "library.sqlite3"
    build_database(path)
    before = dump(path)

    assert fixer.main([str(path)]) == 0

    assert dump(path) == before
    assert "预演" in capsys.readouterr().out


def test_apply_corrects_winter_summer_and_repeated_hour(tmp_path, fixer):
    path = tmp_path / "library.sqlite3"
    build_database(path)

    assert fixer.main([str(path), "--apply"]) == 0

    messages = column(path, "channel_media_messages", "message_date", "message_id")
    assert {key: messages[key] for key in CHANNEL_DATES} == CHANNEL_DATES
    assert messages[comment_storage_message_id(50, 900)] == COMMENT_DATE
    assert column(path, "channel_source_posts", "message_date", "post_id") == {
        50: POST_DATE
    }
    assert column(path, "channel_packages", "published_at", "start_message_id") == {
        **CHANNEL_DATES,
        -50: POST_DATE,
    }


def test_fixed_rows_equal_what_new_code_stores(tmp_path, fixer):
    path = tmp_path / "library.sqlite3"
    build_database(path)
    fixer.main([str(path), "--apply"])
    prints = column(path, "channel_media_messages", "raw_fingerprint", "message_id")

    for message_id in CHANNEL_DATES:
        fresh = channel_row(message_id, mislabeled=False)
        assert prints[message_id] == fresh["raw_fingerprint"]
    comment = comment_publication(mislabeled=False)[2][0]
    assert prints[comment["message_id"]] == comment["raw_fingerprint"]


@pytest.mark.parametrize("fixed", [True, False])
def test_rescan_after_fix_leaves_downloaded_packages_alone(tmp_path, fixer, fixed):
    """不改数据只换代码会把下载过的包标成有更新；一起换就不会。"""

    path = tmp_path / "library.sqlite3"
    store, job = build_database(path)
    if fixed:
        fixer.main([str(path), "--apply"])
    revision = store.get_library(job["library_id"])["index_revision"]

    store.commit_fetched_batch(
        job["id"],
        [channel_row(message_id, mislabeled=False) for message_id in CHANNEL_DATES],
        end_id=60,
    )
    indexed = ChannelPackageIndexer().index_through(store, store.get_job(job["id"]), 60)
    comment = store.publish_comment_package(
        job["id"], *comment_publication(mislabeled=False)
    )

    states = column(
        path, "channel_packages", "current_download_status", "start_message_id"
    )
    if fixed:
        assert indexed.changed_package_count == 0
        assert comment["changed"] is False
        assert set(states.values()) == {"completed"}
        assert store.get_library(job["library_id"])["index_revision"] == revision
    else:
        assert comment["changed"] is True
        assert states[-50] == "outdated"


def test_second_run_changes_nothing(tmp_path, fixer, capsys):
    path = tmp_path / "library.sqlite3"
    build_database(path)
    fixer.main([str(path), "--apply"])
    after_first = dump(path)
    capsys.readouterr()

    assert fixer.main([str(path), "--apply"]) == 0

    assert dump(path) == after_first
    assert "已经修正过" in capsys.readouterr().out


def test_lost_marker_is_still_refused(tmp_path, fixer):
    """标记丢了也不能再改一遍：换算后会晚于入库时间。"""

    path = tmp_path / "library.sqlite3"
    build_database(path)
    fixer.main([str(path), "--apply"])
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version = 0")
        connection.execute(
            """
            UPDATE channel_media_messages
            SET first_seen_at = unixepoch(message_date) + 5 WHERE message_id = 5
            """
        )
    before = dump(path)

    assert fixer.main([str(path), "--apply"]) == 1

    assert dump(path) == before


def test_failure_midway_rolls_everything_back(tmp_path, fixer):
    path = tmp_path / "library.sqlite3"
    build_database(path)
    with sqlite3.connect(path) as connection:
        # 消息和主帖都改完以后，改资源包时出错
        connection.execute(
            """
            CREATE TRIGGER broken BEFORE UPDATE ON channel_packages
            BEGIN SELECT RAISE(ABORT, 'disk trouble'); END
            """
        )
    before = dump(path)

    with pytest.raises(sqlite3.Error, match="disk trouble"):
        fixer.main([str(path), "--apply"])

    assert dump(path) == before


def test_unknown_fingerprint_stops_before_writing(tmp_path, fixer):
    path = tmp_path / "library.sqlite3"
    build_database(path)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE channel_media_messages SET caption = 'x' WHERE message_id = 5"
        )
    before = dump(path)

    assert fixer.main([str(path), "--apply"]) == 1

    assert dump(path) == before


def test_undecidable_repeated_hour_is_counted_and_uses_first(tmp_path, fixer, capsys):
    path = tmp_path / "library.sqlite3"
    build_database(path, channel_ids=(1, 2, 4, 5))

    assert fixer.main([str(path), "--apply"]) == 0

    stored = column(path, "channel_media_messages", "message_date", "message_id")
    assert stored[4] == "2026-11-01T05:10:00+00:00"
    assert "定不了 1 条" in capsys.readouterr().out


def test_other_columns_and_row_counts_stay_the_same(tmp_path, fixer):
    path = tmp_path / "library.sqlite3"
    build_database(path)
    before, _ = dump(path)
    fixer.main([str(path), "--apply"])
    after, _ = dump(path)

    allowed = {
        "channel_media_messages": {"message_date", "raw_fingerprint"},
        "channel_packages": {"published_at"},
        "channel_source_posts": {"message_date"},
    }
    assert before.keys() == after.keys()
    with sqlite3.connect(path) as connection:
        for table, rows in before.items():
            names = [
                row[1] for row in connection.execute(f"PRAGMA table_info({table})")
            ]
            assert len(rows) == len(after[table])
            changed = {
                names[index]
                for old, new in zip(rows, after[table])
                for index, value in enumerate(old)
                if value != new[index]
            }
            assert changed == allowed.get(table, set())
