"""资源包封面（给 18x 取）与「不要下载」名单。"""

import asyncio
import io
from types import SimpleNamespace

import pytest
from pyrogram import errors

from module.channel_library_store import ChannelLibraryStore, PackageExcludedError
from module.package_covers import package_folder_names, sniff_image_mime
from tests.module.test_channel_library_web import (  # noqa: F401  (web_env 是夹具)
    create_library,
    csrf_headers,
    insert_package,
    insert_package_item,
    web_env,
)
from tests.module.test_channel_library_workflow import (
    fake_media,
    make_running_job,
    package_rows,
    persist_messages,
)
from tests.test_channel_library_download import make_download_service

JPEG = b"\xff\xd8\xff\xe0" + b"jpegdata" * 10
PNG = b"\x89PNG\r\n\x1a\n" + b"pngdata" * 10


class CoverClient:
    """get_messages 按编号返回带缩略图的视频；download_media 按 file_id 返回图片。"""

    def __init__(self):
        self.gone = set()
        self.no_thumb = set()
        self.photos = {}  # message id -> photo file_size
        self.bad_download = set()
        self.files = {}
        self.calls = []
        self.downloads = []
        self.flood = False

    async def get_messages(self, chat_id, message_ids):
        self.calls.append((chat_id, list(message_ids)))
        if self.flood:
            raise errors.FloodWait(value=30)
        out = []
        for message_id in message_ids:
            if message_id in self.gone:
                out.append(SimpleNamespace(id=message_id, empty=True))
                continue
            if message_id in self.photos:
                out.append(
                    SimpleNamespace(
                        id=message_id,
                        empty=False,
                        video=None,
                        photo=SimpleNamespace(
                            file_id=f"photo-{message_id}",
                            file_size=self.photos[message_id],
                            thumbs=None,
                        ),
                    )
                )
                continue
            thumbs = (
                []
                if message_id in self.no_thumb
                else [
                    SimpleNamespace(file_id=f"small-{message_id}", file_size=10),
                    SimpleNamespace(file_id=f"big-{message_id}", file_size=999),
                ]
            )
            out.append(
                SimpleNamespace(
                    id=message_id,
                    empty=False,
                    video=SimpleNamespace(thumbs=thumbs),
                    photo=None,
                )
            )
        return out

    async def download_media(self, file_id, in_memory=False):
        self.downloads.append(file_id)
        assert in_memory
        if file_id in self.bad_download:
            return io.BytesIO(b"<html>error</html>")
        return io.BytesIO(self.files.get(file_id, JPEG))


@pytest.fixture
def env(tmp_path):
    client = CoverClient()
    service, library, loop = make_download_service(tmp_path, client=client)
    with service.store.connect() as connection:
        connection.execute(
            "UPDATE channel_media_messages SET source_message_id = message_id"
        )

    async def no_wait(_seconds):
        return None

    service.sleep = no_wait
    service.owner_loop = loop
    try:
        yield SimpleNamespace(
            client=client, service=service, store=service.store, loop=loop,
            library_id=library["id"],
        )
    finally:
        loop.close()


def collect(env, **kwargs):
    return env.loop.run_until_complete(env.service.collect_package_covers(**kwargs))


# ---- 采集 ----


def test_collects_largest_thumbnail_of_first_video_per_package(env):
    summary = collect(env)

    assert summary["ok"] == 2 and summary["error"] == 0
    # 两个包的第一条视频是 101 和 201，一次请求取完
    assert env.client.calls == [(-1001, [201, 101])] or env.client.calls == [
        (-1001, [101, 201])
    ]
    assert sorted(env.client.downloads) == ["big-101", "big-201"]
    cover = env.store.get_package_cover(10)
    assert cover["available"] and cover["image"] == JPEG
    assert cover["mime_type"] == "image/jpeg"


def test_second_pass_does_not_refetch(env):
    collect(env)
    env.client.calls.clear()

    summary = collect(env)

    assert summary["examined"] == 0
    assert env.client.calls == []


def test_reasons_are_recorded_separately(env):
    env.client.gone.add(101)
    env.client.no_thumb.add(201)

    summary = collect(env)

    assert summary["gone"] == 1 and summary["none"] == 1
    assert env.store.get_package_cover(10) == {
        "available": False, "reason": "source_deleted",
    }
    assert env.store.get_package_cover(20)["reason"] == "no_thumbnail"


def test_package_without_video_uses_first_photo(env):
    with env.store.connect() as connection:
        connection.execute(
            "UPDATE channel_package_items SET media_type = 'photo' "
            "WHERE package_id = 10"
        )
        connection.execute(
            "UPDATE channel_media_messages SET media_type = 'photo' "
            "WHERE message_id IN (101, 102)"
        )
    env.client.photos[101] = 5000
    env.client.files["photo-101"] = PNG

    collect(env)

    cover = env.store.get_package_cover(10)
    assert cover["available"] and cover["mime_type"] == "image/png"


def test_video_is_preferred_over_an_earlier_photo(env):
    with env.store.connect() as connection:
        connection.execute(
            "UPDATE channel_package_items SET media_type = 'photo' "
            "WHERE package_id = 10 AND message_id = 101"
        )
    item = env.store.cover_item_for_package(10)
    assert item["message_id"] == 102 and item["media_type"] == "video"


def test_oversized_photo_without_thumbnail_gets_no_cover(env):
    with env.store.connect() as connection:
        connection.execute(
            "UPDATE channel_package_items SET media_type = 'photo' "
            "WHERE package_id = 10"
        )
    env.client.photos[101] = 50_000_000

    collect(env)

    assert env.store.get_package_cover(10)["reason"] == "no_thumbnail"


def test_non_image_download_is_a_retryable_error_not_a_cover(env):
    env.client.bad_download.add("big-101")

    summary = collect(env)

    assert summary["error"] == 1 and summary["ok"] == 1
    assert env.store.get_package_cover(10)["reason"] == "fetch_failed"


def test_failed_cover_is_retried_only_after_a_day_and_up_to_three_times(env):
    env.client.bad_download.add("big-101")
    collect(env)
    assert [p["package_id"] for p in env.store.list_packages_needing_cover(10)] == []
    later = 10**10
    for attempt in range(2, 4):
        pending = env.store.list_packages_needing_cover(10, now=later)
        assert [p["message_id"] for p in pending] == [101]
        env.store.save_cover(env.library_id, 101, "error", error="x", now=later)
        later += 10**6
    # 三次之后不再试
    assert env.store.list_packages_needing_cover(10, now=later + 10**9) == []


def test_flood_wait_stops_the_pass_and_stores_nothing(env):
    env.client.flood = True

    summary = collect(env)

    assert summary["stopped"] == "flood_wait"
    assert env.store.get_package_cover(10)["reason"] == "not_collected"


def test_get_messages_failure_marks_error_and_keeps_going(env):
    async def boom(chat_id, ids):
        raise RuntimeError("network")

    env.client.get_messages = boom

    summary = collect(env)

    assert summary["error"] == 2
    assert env.store.get_package_cover(10)["reason"] == "fetch_failed"


def test_unavailable_source_is_gone_not_error_and_stops_asking(env):
    async def private(chat_id, ids):
        env.client.calls.append((chat_id, list(ids)))
        raise errors.ChannelPrivate()

    env.client.get_messages = private

    summary = collect(env)

    assert summary["gone"] == 2 and summary["error"] == 0
    assert env.store.get_package_cover(10)["reason"] == "source_deleted"
    assert len(env.client.calls) == 1
    assert collect(env)["examined"] == 0


def test_backfill_runs_until_nothing_is_pending(env):
    async def run():
        assert env.service.backfill_package_covers_threadsafe  # 存在
        await env.service._run_cover_backfill()

    env.loop.run_until_complete(run())

    assert env.store.cover_stats()["ok"] == 2
    assert env.store.cover_stats()["pending_packages"] == 0


def test_cover_survives_a_package_being_replaced_by_a_new_id(env):
    collect(env)
    with env.store.connect() as connection:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute("UPDATE channel_package_items SET package_id = 11 "
                           "WHERE package_id = 10")
        connection.execute("UPDATE channel_packages SET id = 11 WHERE id = 10")
    assert env.store.get_package_cover(11)["available"]


def test_sniff_image_mime():
    assert sniff_image_mime(JPEG) == "image/jpeg"
    assert sniff_image_mime(PNG) == "image/png"
    assert sniff_image_mime(b"RIFF1234WEBPxxxx") == "image/webp"
    assert sniff_image_mime(b"<html>") is None


# ---- HTTP：封面 ----


def seed_web(env):
    library, _ = create_library(env)
    with env.store.connect() as connection:
        connection.execute(
            "UPDATE channel_libraries SET status = 'ready' WHERE id = ?",
            (library["id"],),
        )
    first = insert_package(env.store, library["id"], 100, title="示例 资源包")
    insert_package_item(env.store, library["id"], first, 100)
    second = insert_package(env.store, library["id"], 200, title="另一个")
    insert_package_item(env.store, library["id"], second, 200)
    return library, first, second


def test_cover_endpoint_returns_image_with_cache_headers_and_etag(web_env):
    env = web_env
    library, first, _second = seed_web(env)
    env.store.save_cover(library["id"], 100, "ok", image=JPEG, mime_type="image/jpeg")

    response = env.client.get(f"/api/packages/{first}/cover")

    assert response.status_code == 200
    assert response.data == JPEG
    assert response.headers["Content-Type"] == "image/jpeg"
    assert response.headers["X-Cover-Source"] == "rn"
    assert "max-age" in response.headers["Cache-Control"]
    again = env.client.get(
        f"/api/packages/{first}/cover",
        headers={"If-None-Match": response.headers["ETag"]},
    )
    assert again.status_code == 304


@pytest.mark.parametrize(
    "status, reason",
    [(None, "not_collected"), ("none", "no_thumbnail"), ("gone", "source_deleted"),
     ("error", "fetch_failed")],
)
def test_cover_endpoint_404_names_the_reason(web_env, status, reason):
    env = web_env
    library, first, _ = seed_web(env)
    if status:
        env.store.save_cover(library["id"], 100, status)

    response = env.client.get(f"/api/packages/{first}/cover")

    assert response.status_code == 404
    body = response.get_json()
    assert body["error_code"] == "cover_not_found"
    assert body["reason"] == reason


def test_cover_endpoint_unknown_package_is_404_package_missing(web_env):
    response = web_env.client.get("/api/packages/999999/cover")

    assert response.status_code == 404
    assert response.get_json()["reason"] == "package_missing"


def test_cover_availability_batch(web_env):
    env = web_env
    library, first, second = seed_web(env)
    env.store.save_cover(library["id"], 100, "ok", image=JPEG, mime_type="image/jpeg")

    response = env.client.get(f"/api/packages/covers?ids={first},{second},424242")

    items = response.get_json()["items"]
    assert items[str(first)] == {
        "available": True, "bytes": len(JPEG),
        "fetched_at": items[str(first)]["fetched_at"],
    }
    assert items[str(second)] == {"available": False, "reason": "not_collected"}
    assert items["424242"] == {"available": False, "reason": "package_missing"}


@pytest.mark.parametrize("ids", ["", "a,b", ",".join(str(i) for i in range(501))])
def test_cover_availability_rejects_bad_ids(web_env, ids):
    assert web_env.client.get(f"/api/packages/covers?ids={ids}").status_code == 400


def test_cover_by_folder_matches_numbered_and_bare_folder_names(web_env):
    env = web_env
    library, first, _ = seed_web(env)
    env.store.save_cover(library["id"], 100, "ok", image=JPEG, mime_type="image/jpeg")

    for name in ("100-示例 资源包", "示例 资源包"):
        response = env.client.get("/api/package-covers/by-folder", query_string={"folder": name})
        assert response.status_code == 200, name
        assert response.data == JPEG
        assert response.headers["X-Package-Id"] == str(first)

    missing = env.client.get("/api/package-covers/by-folder", query_string={"folder": "没有的"})
    assert missing.status_code == 404
    assert missing.get_json()["error_code"] == "cover_not_found"
    assert env.client.get("/api/package-covers/by-folder").status_code == 400


def test_cover_stats_and_backfill_endpoints(web_env):
    env = web_env
    library, _first, _second = seed_web(env)
    env.store.save_cover(library["id"], 100, "ok", image=JPEG, mime_type="image/jpeg")
    # 夹具里 insert_package_item 不写来源编号，所以没有待取的；统计仍应给出计数
    stats = env.client.get("/api/package-covers/stats").get_json()
    assert stats["ok"] == 1 and "pending_packages" in stats

    unavailable = env.client.post("/api/package-covers/backfill", headers=csrf_headers(env))
    assert unavailable.status_code == 503
    assert env.client.post("/api/package-covers/backfill").status_code in {400, 403}


# ---- 不要下载 ----


def test_exclusion_put_replaces_per_source_and_reports_matches(web_env):
    env = web_env
    library, first, second = seed_web(env)
    headers = csrf_headers(env)

    put = env.client.put(
        "/api/package-exclusions",
        json={"source": "18x", "folders": ["100-示例 资源包"], "package_ids": [second]},
        headers=headers,
    )

    assert put.status_code == 200
    body = put.get_json()
    assert body["folders"] == 1 and body["package_ids"] == 1
    assert body["matched_package_ids"] == sorted([first, second])
    listed = env.client.get("/api/package-exclusions").get_json()
    assert listed["count"] == 2

    env.client.put(
        "/api/package-exclusions", json={"source": "18x", "folders": [], "package_ids": []},
        headers=headers,
    )
    assert env.client.get("/api/package-exclusions").get_json()["count"] == 0


def test_exclusion_sources_do_not_overwrite_each_other(web_env):
    env = web_env
    headers = csrf_headers(env)
    env.client.put("/api/package-exclusions",
                   json={"source": "a", "folders": ["x"]}, headers=headers)
    env.client.put("/api/package-exclusions",
                   json={"source": "b", "folders": ["y"]}, headers=headers)
    env.client.put("/api/package-exclusions",
                   json={"source": "a", "folders": []}, headers=headers)

    items = env.client.get("/api/package-exclusions").get_json()["items"]
    assert [(i["source"], i["value"]) for i in items] == [("b", "y")]


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"source": ""},
        {"source": "18x", "folders": "x"},
        {"source": "18x", "folders": [1]},
        {"source": "18x", "package_ids": ["1"]},
        {"source": "18x", "package_ids": [-1]},
        {"source": "18x", "extra": 1},
    ],
)
def test_exclusion_put_validates_input(web_env, payload):
    response = web_env.client.put(
        "/api/package-exclusions", json=payload, headers=csrf_headers(web_env)
    )
    assert response.status_code == 400


def test_exclusion_put_requires_csrf(web_env):
    response = web_env.client.put(
        "/api/package-exclusions", json={"source": "18x", "folders": []}
    )
    assert response.status_code in {400, 403}


def test_packages_listing_flags_excluded(web_env):
    env = web_env
    _library, first, second = seed_web(env)
    env.store.replace_package_exclusions("18x", [], [first])

    items = env.client.get("/api/packages").get_json()["items"]

    flags = {item["id"]: item["excluded"] for item in items}
    assert flags == {first: True, second: False}


# ---- 不要下载：创建批次时拦截 ----


def test_excluded_package_cannot_get_a_download_batch(env):
    env.store.replace_package_exclusions("18x", [], [10])

    with pytest.raises(PackageExcludedError) as caught:
        env.service.create_download_batch_result(
            env.library_id, "k1", package_ids=[10, 20]
        )

    assert caught.value.package_ids == [10]
    # 没排除的包照常可下
    batch, created = env.service.create_download_batch_result(
        env.library_id, "k2", package_ids=[20]
    )
    assert created


def test_exclusion_by_folder_name_blocks_selection_based_batch(env):
    # 夹具里两个包都已被选中；用文件夹名排除其中一个
    env.store.replace_package_exclusions("18x", ["101-Original A"], [])

    with pytest.raises(PackageExcludedError) as caught:
        env.service.create_download_batch_result(env.library_id, "k3")

    assert caught.value.package_ids == [10]


def test_existing_batch_is_not_affected_by_later_exclusion(env):
    batch, _ = env.service.create_download_batch_result(
        env.library_id, "k4", package_ids=[10]
    )
    env.store.replace_package_exclusions("18x", [], [10])

    again, created = env.service.create_download_batch_result(
        env.library_id, "k4", package_ids=[10]
    )

    assert not created and again["id"] == batch["id"]


def test_keyword_monitor_skips_excluded_packages_quietly(env):
    env.store.save_keyword_monitor_group("g", [], ["Original"], [])
    env.store.replace_package_exclusions("18x", [], [10])

    created = env.service.trigger_keyword_monitors()

    # 包 10 被排除；只有包 20 提交了批次
    assert len(created) == 1
    with env.store.connect() as connection:
        rows = connection.execute(
            "SELECT package_id FROM channel_download_batch_packages WHERE batch_id = ?",
            (created[0],),
        ).fetchall()
    assert [row["package_id"] for row in rows] == [20]


def test_web_batch_endpoints_answer_409_package_excluded(web_env):
    env = web_env
    library, first, _second = seed_web(env)
    env.store.replace_package_exclusions("18x", [], [first])
    headers = {**csrf_headers(env), "Idempotency-Key": "abc"}

    response = env.client.post(
        f"/api/packages/{first}/download-batch", json={}, headers=headers
    )

    assert response.status_code == 409
    assert response.get_json()["error_code"] == "package_excluded"


# ---- 不要下载：同标题的包、编号变化、重试（审查遗留 B5）----


def add_package(env, package_id, start_id, title, *, post_id=None):
    with env.store.connect() as connection:
        connection.execute(
            """
            INSERT INTO channel_packages (
                id, library_id, start_message_id, end_message_id, title,
                source_post_id, boundary_status, media_count, known_total_size,
                unknown_size_count, index_revision, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'stable', 1, 100, 0, 7, 1, 1)
            """,
            (package_id, env.library_id, start_id, start_id, title, post_id),
        )
    insert_package_item(env.store, env.library_id, package_id, 9000 + package_id)


def blocked(env, key, package_ids):
    """建批次被挡下的包编号；没被挡返回空列表。"""

    try:
        env.service.create_download_batch_result(
            env.library_id, key, package_ids=package_ids
        )
    except PackageExcludedError as error:
        return error.package_ids
    return []


def test_package_id_only_blocks_one_of_two_same_title_packages(env):
    add_package(env, 30, 301, "Original A")  # 和包 10 同标题
    env.store.replace_package_exclusions("18x", [], [10])

    assert blocked(env, "s1", [10]) == [10]
    assert blocked(env, "s2", [30]) == []


def test_numbered_folder_blocks_only_the_package_it_names(env):
    add_package(env, 30, 301, "Original A")  # 同标题，编号前缀不同
    add_package(env, 40, 401, "101-Original A")  # 标题字面上等于那个文件夹名
    add_package(env, 50, -900, "Post T", post_id=900)  # 评论区的包，前缀是帖子编号
    result = env.store.replace_package_exclusions(
        "18x", ["101-Original A", "900-Post T"], []
    )

    assert result["matched_package_ids"] == [10, 50]
    assert blocked(env, "n1", [10]) == [10]
    assert blocked(env, "n2", [30]) == []
    assert blocked(env, "n3", [40]) == []
    assert blocked(env, "n4", [50]) == [50]


def test_plain_title_folder_still_blocks_every_same_title_package(env):
    # 认不出是哪个包时保持原来的行为，宁可多挡不漏挡
    add_package(env, 30, 301, "Original A")
    env.store.replace_package_exclusions("18x", ["Original A"], [])

    assert blocked(env, "p1", [10, 30]) == [10, 30]
    assert blocked(env, "p2", [20]) == []


def test_folder_that_only_looks_numbered_falls_back_to_title_match(env):
    add_package(env, 30, 301, "2024-合集")
    env.store.replace_package_exclusions("18x", ["2024-合集"], [])

    assert blocked(env, "f1", [30]) == [30]


# 编号作废后的接替包：用真正的重新发布流程生成新旧包，不手工改接替字段


@pytest.fixture
def republish(tmp_path):
    store = ChannelLibraryStore(tmp_path / "channel_library.sqlite3")
    store.initialize()
    job = make_running_job(store, snapshot_max_id=6)
    job = persist_messages(
        store, job, [fake_media(n, None) for n in range(1, 7)], end_id=6
    )

    def publish(*layout):
        """按 (起点, 终点, 标题) 重新划分 1～6 号消息，返回 起点 -> 包。"""

        store.publish_indexed_packages(
            job["id"],
            6,
            1,
            [
                {
                    "start_message_id": start,
                    "end_message_id": end,
                    "title": title,
                    "published_at": None,
                    "boundary_status": "stable",
                    "media_count": end - start + 1,
                    "known_total_size": 0,
                    "unknown_size_count": 0,
                    "items": [
                        {
                            "message_id": n,
                            "ordinal": n - start,
                            "media_type": "video",
                            "caption_for_naming": None,
                            "original_caption": None,
                            "inherited_caption": False,
                        }
                        for n in range(start, end + 1)
                    ],
                }
                for start, end, title in layout
            ],
        )
        return {
            row["start_message_id"]: row
            for row in package_rows(store, job["library_id"])
            if row["boundary_status"] != "superseded"
        }

    return SimpleNamespace(store=store, publish=publish)


def excluded_starts(env, packages):
    wanted = set(env.store.excluded_among(packages.values()))
    return sorted(start for start, row in packages.items() if row["id"] in wanted)


@pytest.mark.parametrize("by_folder", [False, True])
def test_first_message_deleted_blocks_the_new_package_not_the_previous(
    republish, by_folder
):
    env = republish
    old = env.publish((1, 2, "Alpha"), (3, 4, "Bravo"), (5, 6, "Charlie"))
    if by_folder:
        env.store.replace_package_exclusions("18x", ["3-Bravo"], [])
    else:
        env.store.replace_package_exclusions("18x", [], [old[3]["id"]])

    new = env.publish((1, 2, "Alpha"), (4, 4, "Bravo"), (5, 6, "Charlie"))

    assert new[4]["id"] != old[3]["id"]
    assert excluded_starts(env, new) == [4]
    assert env.store.excluded_package_ids_for_source("18x") == {
        old[3]["id"], new[4]["id"],
    }


def test_vanished_package_blocks_nothing_and_is_not_reported_as_matched(republish):
    env = republish
    old = env.publish((1, 2, "Alpha"), (3, 4, "Bravo"), (5, 6, "Charlie"))

    new = env.publish((1, 2, "Alpha"), (5, 6, "Charlie"))
    result = env.store.replace_package_exclusions("18x", [], [old[3]["id"]])

    assert excluded_starts(env, new) == []
    assert result["matched_package_ids"] == []


def test_numbered_folder_naming_a_vanished_package_falls_back_to_title(republish):
    env = republish
    env.publish((1, 2, "Alpha"), (3, 4, "Bravo"), (5, 6, "Bravo"))
    env.store.replace_package_exclusions("18x", ["3-Bravo"], [])

    # 3 号起的包消失后，这个名字认不出包了：不误挡前一个包，也不按标题连带
    new = env.publish((1, 2, "Alpha"), (5, 6, "Bravo"))
    assert excluded_starts(env, new) == []

    # 纯标题照旧全挡
    env.store.replace_package_exclusions("18x", ["Bravo"], [])
    assert excluded_starts(env, new) == [5]


def test_merge_into_differently_titled_package_is_not_blocked(republish):
    env = republish
    old = env.publish((1, 2, "Alpha"), (3, 4, "Bravo"), (5, 6, "Charlie"))
    env.store.replace_package_exclusions("18x", [], [old[3]["id"]])

    new = env.publish((1, 4, "Alpha"), (5, 6, "Charlie"))

    assert excluded_starts(env, new) == []
    assert env.store.excluded_package_ids_for_source("18x") == set()


def test_merge_into_same_titled_package_stays_blocked(republish):
    env = republish
    old = env.publish((1, 2, "Bravo"), (3, 4, "Bravo"), (5, 6, "Charlie"))
    env.store.replace_package_exclusions("18x", [], [old[3]["id"]])

    new = env.publish((1, 4, "Bravo"), (5, 6, "Charlie"))

    assert excluded_starts(env, new) == [1]


def test_retired_package_split_into_pieces_blocks_every_piece(republish):
    env = republish
    old = env.publish((1, 2, "Alpha"), (3, 6, "Bravo"))
    env.store.replace_package_exclusions("18x", [], [old[3]["id"]])

    new = env.publish((1, 2, "Alpha"), (4, 4, "Bravo"), (5, 6, "Delta"))

    assert excluded_starts(env, new) == [4, 5]


def test_retired_comment_package_has_no_replacement(env):
    add_package(env, 50, -900, "Post T", post_id=900)
    with env.store.connect() as connection:
        connection.execute(
            "UPDATE channel_packages SET package_kind = 'comment', "
            "boundary_status = 'superseded' WHERE id = 50"
        )

    result = env.store.replace_package_exclusions("18x", [], [50])

    assert result["matched_package_ids"] == []
    assert blocked(env, "c1", [10, 20]) == []


def fail_batch(env, batch_id):
    with env.store.connect() as connection:
        connection.execute(
            "UPDATE channel_download_batches SET status = 'failed' WHERE id = ?",
            (batch_id,),
        )
        connection.execute(
            "UPDATE channel_download_batch_packages SET status = 'failed' "
            "WHERE batch_id = ?",
            (batch_id,),
        )


def attempt_statuses(env, batch_id):
    with env.store.connect() as connection:
        rows = connection.execute(
            "SELECT package_id, status FROM channel_download_batch_packages "
            "WHERE batch_id = ?",
            (batch_id,),
        ).fetchall()
    return {row["package_id"]: row["status"] for row in rows}


def test_retry_skips_packages_marked_not_wanted_after_failing(env, caplog):
    batch, _ = env.service.create_download_batch_result(
        env.library_id, "t1", package_ids=[10, 20]
    )
    fail_batch(env, batch["id"])
    env.store.replace_package_exclusions("18x", [], [10])

    with caplog.at_level("WARNING"):
        retried = env.store.retry_download_batch(batch["id"])

    assert retried["status"] == "queued"
    assert attempt_statuses(env, batch["id"]) == {10: "failed", 20: "queued"}
    assert "not-wanted" in caplog.text


def test_retry_does_nothing_when_every_failed_package_is_not_wanted(env):
    batch, _ = env.service.create_download_batch_result(
        env.library_id, "t2", package_ids=[10]
    )
    fail_batch(env, batch["id"])
    env.store.replace_package_exclusions("18x", ["101-Original A"], [])

    assert env.store.retry_download_batch(batch["id"]) is None
    assert attempt_statuses(env, batch["id"]) == {10: "failed"}
    assert env.store.get_download_batch(batch["id"])["status"] == "failed"


def test_web_put_with_package_ids_only_blocks_download(web_env):
    env = web_env
    _library, first, second = seed_web(env)
    headers = csrf_headers(env)

    put = env.client.put(
        "/api/package-exclusions",
        json={"source": "18x", "package_ids": [first]},
        headers=headers,
    )

    assert put.status_code == 200
    assert put.get_json()["matched_package_ids"] == [first]
    refused = env.client.post(
        f"/api/packages/{first}/download-batch",
        json={},
        headers={**headers, "Idempotency-Key": "only-ids-1"},
    )
    assert refused.status_code == 409
    assert refused.get_json()["error_code"] == "package_excluded"
    allowed = env.client.post(
        f"/api/packages/{second}/download-batch",
        json={},
        headers={**headers, "Idempotency-Key": "only-ids-2"},
    )
    assert allowed.status_code != 409


def test_web_put_old_style_folders_and_ids_together_still_works(web_env):
    env = web_env
    _library, first, second = seed_web(env)

    put = env.client.put(
        "/api/package-exclusions",
        json={"source": "18x", "folders": ["示例 资源包"], "package_ids": [second]},
        headers=csrf_headers(env),
    )

    assert put.status_code == 200
    assert put.get_json()["matched_package_ids"] == sorted([first, second])
    items = env.client.get("/api/packages").get_json()["items"]
    assert {item["id"]: item["excluded"] for item in items} == {
        first: True, second: True,
    }


def test_package_folder_names():
    names = package_folder_names(
        {"start_message_id": 7, "title": "A/B:C", "source_post_id": 9}
    )
    assert "7-" + sorted(n for n in names if not n[0].isdigit())[0] in names
    assert any(n.startswith("9-") for n in names)
