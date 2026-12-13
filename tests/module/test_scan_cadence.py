"""评论区扫描节奏：近帖每次查、老帖轮着查、被下载打断后不从头来。"""

import asyncio
import datetime
from types import SimpleNamespace

import pytest

from module import channel_library_service, channel_library_store
from module.channel_library_service import ChannelLibraryService
from module.channel_library_store import ChannelLibraryConfig, ChannelLibraryStore
from module.telegram_activity import TelegramActivityGate

CHANNEL = -1001
GROUP = -2001
HOUR = 3600.0
DAY = 24 * HOUR
START = datetime.datetime(2026, 12, 1, tzinfo=datetime.timezone.utc).timestamp()


def fake_message(message_id, at, **fields):
    values = dict.fromkeys(
        ("audio", "document", "photo", "video", "voice", "video_note")
    )
    values.update(
        id=message_id,
        empty=False,
        text=None,
        caption=None,
        media=None,
        media_group_id=None,
        raw=None,
        replies=None,
        date=datetime.datetime.fromtimestamp(at, datetime.timezone.utc),
    )
    values.update(fields)
    return SimpleNamespace(**values)


class FakeTelegram:
    """一个频道加一个讨论组；时间不到的主帖和评论都看不见。"""

    def __init__(self, clock):
        self.clock = clock
        self.posts = {}
        self.deleted = set()
        self.comments = {}
        self.extra_count = {}
        self.post_requests = []
        self.reply_requests = []
        self.request_times = []
        self.on_post_request = None

    def visible_comments(self, post_id):
        return [
            (number, at)
            for number, at in self.comments.get(post_id, [])
            if at <= self.clock.now
        ]

    async def get_chat_history(self, _chat_id, limit=1):
        visible = [i for i, at in self.posts.items() if at <= self.clock.now]
        if visible:
            yield SimpleNamespace(id=max(visible))

    async def get_messages(self, _chat_id, message_ids):
        self.post_requests.append(list(message_ids))
        self.request_times.append(self.clock.now)
        if self.on_post_request is not None:
            await self.on_post_request()
        result = []
        for post_id in message_ids:
            if post_id in self.deleted or post_id not in self.posts:
                result.append(SimpleNamespace(id=post_id, empty=True))
                continue
            count = len(self.visible_comments(post_id)) + self.extra_count.get(
                post_id, 0
            )
            result.append(
                fake_message(
                    post_id,
                    self.posts[post_id],
                    text=f"post {post_id}",
                    replies=SimpleNamespace(replies=count),
                )
            )
        return result

    async def scan_post_comments(self, _client, _chat_id, post_id, expected):
        self.reply_requests.append(post_id)
        comments = [
            fake_message(
                number,
                at,
                media="video",
                video=SimpleNamespace(
                    file_name=f"{number}.mp4",
                    file_size=10,
                    mime_type="video/mp4",
                    duration=1,
                    width=1,
                    height=1,
                ),
                chat=SimpleNamespace(id=GROUP),
            )
            for number, at in self.visible_comments(post_id)
        ]
        return SimpleNamespace(
            discussion_group_id=GROUP,
            comments=comments[:expected],
            failed_comment_ids=[],
        )


class Clock:
    def __init__(self, now=START):
        self.now = now

    def time(self):
        # 每次读都往前走一点，和真实时钟一样不会读到两个相同的值
        self.now += 0.001
        return self.now

    async def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def env(tmp_path, monkeypatch):
    clock = Clock()
    shim = SimpleNamespace(time=clock.time, monotonic=lambda: clock.now)
    monkeypatch.setattr(channel_library_store, "time", shim)
    monkeypatch.setattr(channel_library_service, "time", shim)
    client = FakeTelegram(clock)
    store = ChannelLibraryStore(tmp_path / "channel-library.sqlite3")
    store.initialize()
    library, _ = store.create_or_get_library(
        CHANNEL, "channel", "demo", "Demo", "https://t.me/demo/1"
    )
    with store.connect() as connection:
        connection.execute("UPDATE channel_libraries SET scan_mode = 'comments'")
    service = ChannelLibraryService(
        SimpleNamespace(),
        client,
        store,
        ChannelLibraryConfig(),
        sleep=clock.sleep,
        operations=SimpleNamespace(scan_post_comments=client.scan_post_comments),
    )
    service.gate = TelegramActivityGate()
    return SimpleNamespace(
        clock=clock, client=client, store=store, service=service, library=library
    )


async def drain(env):
    """把排队的扫描跑完，被打断后重新排队的也接着跑。"""

    while (job := env.store.claim_next_job()) is not None:
        await env.service._run_job(job)


async def sweep(env, at):
    env.clock.now = at
    env.service.owner_loop = asyncio.get_running_loop()
    env.client.post_requests.clear()
    env.client.reply_requests.clear()
    await env.service.queue_scheduled_incrementals()
    await drain(env)
    assert env.store.list_scheduled_incremental_libraries()


async def full_scan(env, at=START):
    env.clock.now = at
    visible = [i for i, posted in env.client.posts.items() if posted <= at]
    env.store.create_scan_job(env.library["id"], "full", 1, max(visible, default=0))
    await drain(env)


def package_sizes(env):
    with env.store.connect() as connection:
        return dict(
            connection.execute(
                "SELECT source_post_id, media_count FROM channel_packages"
            ).fetchall()
        )


def requested_posts(env):
    return [i for batch in env.client.post_requests for i in batch]


def test_late_comments_are_picked_up_by_the_next_scan(env):
    async def scenario():
        env.client.posts = {1: START - DAY}
        await full_scan(env)
        # 主帖 22:30 发，评论 23:50 到次日 02:30 陆续补完
        post_at = START + 22.5 * HOUR
        env.client.posts[2] = post_at
        env.client.comments[2] = [
            (100 + n, post_at + offset * HOUR)
            for n, offset in enumerate((1.3, 2.0, 3.0, 4.0))
        ]
        await sweep(env, START + 24 * HOUR)
        assert package_sizes(env) == {2: 1}
        await sweep(env, START + 31 * HOUR)
        assert package_sizes(env) == {2: 4}

    asyncio.run(scenario())


def test_old_posts_are_rechecked_weekly_in_bounded_batches(env):
    async def scenario():
        env.client.posts = {i: START - 60 * DAY for i in range(1, 121)}
        env.client.posts[121] = START - HOUR
        await full_scan(env)

        # 老帖刚查过：只查近帖
        await sweep(env, START + 8 * HOUR)
        assert requested_posts(env) == [121]

        # 到期后每次最多 50 条，查过的轮到后面
        seen = []
        for step in range(4):
            await sweep(env, START + 8 * DAY + step * 8 * HOUR)
            assert len(requested_posts(env)) <= 50
            seen += requested_posts(env)
        assert sorted(seen) == list(range(1, 122))

        # 老帖晚来的评论最迟在下一轮被发现
        env.client.comments[3] = [(500, START + 9.5 * DAY)]
        for step in range(8 * 3):
            await sweep(env, START + 10 * DAY + step * 8 * HOUR)
        assert package_sizes(env) == {3: 1}

    asyncio.run(scenario())


def test_deleted_old_posts_do_not_consume_every_scan(env):
    async def scenario():
        env.client.posts = {i: START - 60 * DAY for i in range(1, 11)}
        await full_scan(env)
        env.client.deleted = set(range(1, 11))
        await sweep(env, START + 8 * DAY)
        assert len(requested_posts(env)) == 10
        await sweep(env, START + 8 * DAY + 8 * HOUR)
        assert requested_posts(env) == []

    asyncio.run(scenario())


def test_unreachable_comment_count_stops_being_retried_every_scan(env):
    async def scenario():
        env.client.posts = {1: START - HOUR}
        env.client.comments[1] = [(100, START - HOUR)]
        env.client.extra_count[1] = 1  # Telegram 数到 2 条，但只取得到 1 条
        await full_scan(env)
        retries = []
        for step in range(1, 28 * 3 + 1):
            await sweep(env, START + step * 8 * HOUR)
            retries.append(len(env.client.reply_requests))
        assert sum(retries[: 7 * 3]) <= 21
        assert sum(retries[7 * 3 :]) <= 3
        assert package_sizes(env) == {1: 1}

    asyncio.run(scenario())


def test_scan_interrupted_by_download_continues_where_it_stopped(env):
    async def scenario():
        env.client.posts = {i: START - HOUR for i in range(1, 201)}
        await full_scan(env)

        downloads = []

        async def start_download():
            # 每发一次请求就来一个下载，一共打断 3 次
            if len(downloads) < 3:
                downloads.append(await env.service.gate.register_download_intent())
                asyncio.get_running_loop().call_later(0.01, downloads[-1].cancel)

        env.client.on_post_request = start_download
        await sweep(env, START + 8 * HOUR)
        assert len(downloads) == 3
        assert requested_posts(env) == list(range(1, 201))

    asyncio.run(scenario())


def test_refresh_batches_are_spaced_like_full_scan(env):
    async def scenario():
        env.client.posts = {i: START - HOUR for i in range(1, 121)}
        await full_scan(env)
        env.client.posts[121] = START + HOUR
        env.client.request_times.clear()
        await sweep(env, START + 8 * HOUR)
        times = env.client.request_times
        assert len(times) == 4  # 三批近帖加一批新消息
        assert all(later - earlier >= 4 for earlier, later in zip(times, times[1:]))

    asyncio.run(scenario())


def test_discussion_access_check_runs_once_a_day(env):
    async def scenario():
        env.service.owner_loop = asyncio.get_running_loop()
        assert env.service._source_access_check_due()
        await env.service.check_source_access()
        env.clock.now += 8 * HOUR
        assert not env.service._source_access_check_due()
        env.clock.now += 16 * HOUR - 60
        assert env.service._source_access_check_due()

    asyncio.run(scenario())


def test_slow_request_is_logged_as_probable_rate_limit(env, caplog):
    async def scenario():
        env.client.posts = {1: START - HOUR}

        async def rate_limited():
            env.clock.now += 18

        env.client.on_post_request = rate_limited
        with caplog.at_level("WARNING"):
            await full_scan(env)

    asyncio.run(scenario())
    assert "took 18 s" in caplog.text
