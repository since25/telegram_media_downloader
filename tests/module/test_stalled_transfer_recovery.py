"""限流等待不算卡死、真卡死仍按原规则处理、一批只等自己的文件。"""

import asyncio
from types import SimpleNamespace
from unittest import mock

import pyrogram
import pytest
from pyrogram import raw
from pyrogram.file_id import FileId, FileType
from pyrogram.methods.messages.inline_session import get_session
from pyrogram.session import Session

from module import download_transfer, flood_wait
from module.app import DownloadStatus, TaskNode
from module.download_transfer import TransferRuntime, transfer_media
from module.flood_wait import install_flood_wait_observer
from module.telegram_activity import TelegramActivityGate
from module.transfer_progress import TransferProgressTracker, transfer_key

_REAL_SLEEP = asyncio.sleep


@pytest.fixture(autouse=True)
def _fast_sleep(monkeypatch):
    # 看门狗、重试退避、旧连接空闲检查统一缩到百分之一；monotonic 不缩放
    async def scaled_sleep(delay, *args, **kwargs):
        await _REAL_SLEEP(delay / 100, *args, **kwargs)

    monkeypatch.setattr(asyncio, "sleep", scaled_sleep)


@pytest.fixture(autouse=True)
def _observer(monkeypatch):
    monkeypatch.setattr(Session, "send", Session.send)  # 测试后还原
    monkeypatch.setattr(flood_wait, "_last_logged", {})
    install_flood_wait_observer()


@pytest.fixture
def flood_log(monkeypatch):
    log = _Log()
    monkeypatch.setattr(flood_wait, "logger", log)
    return log


class _Log:
    def __init__(self):
        self.messages = []

    def __getattr__(self, _name):
        return lambda *args, **_kwargs: self.messages.append(str(args[0]))


def _message(message_id, dc_id=4):
    file_id = FileId(
        file_type=FileType.VIDEO, dc_id=dc_id, media_id=message_id, access_hash=1
    ).encode()
    return SimpleNamespace(
        id=message_id,
        empty=False,
        media="video",
        text=None,
        video=SimpleNamespace(file_size=100, file_id=file_id),
    )


def _transfer(client, message, logger, tracker, node=None):
    async def meta(*_args, **_kwargs):
        return f"/nonexistent/{message.id}", f"/nonexistent/t{message.id}", "mp4"

    async def fetch(_client, item):
        return item

    node = node or TaskNode(chat_id=1)

    async def progress(done, _total, *_args):
        tracker.observe(transfer_key(node, message.id), done)

    return transfer_media(
        client,
        message,
        ["video"],
        {"video": ["all"]},
        node,
        None,
        TransferRuntime(
            app=SimpleNamespace(
                hide_file_name=False, loop=asyncio.get_running_loop()
            ),
            logger=logger,
            translate=lambda text: text,
            fetch_message=fetch,
            get_media_meta=meta,
            record_message_marker=lambda *_args: None,
            can_download=lambda *_args: True,
            is_file=lambda _path: False,
            check_download_finish=lambda *_args: None,
            move_to_download_path=lambda *_args: None,
            retry_timed_out=lambda retry, _: retry == 2,
            update_download_status=progress,
            remove_download_result=lambda *_args: None,
            retry_timeout=0,
            stall_timeout=0.3,
            progress_tracker=tracker,
        ),
    )


async def _settle(predicate, timeout=5):
    async def poll():
        while not predicate():
            await _REAL_SLEEP(0.01)

    await asyncio.wait_for(poll(), timeout)


_GET_FILE = raw.functions.upload.GetFile(
    location=raw.types.InputDocumentFileLocation(
        id=1, access_hash=1, file_reference=b"", thumb_size=""
    ),
    offset=0,
    limit=1024 * 1024,
)


class _Storage:
    async def dc_id(self):
        return 4

    async def test_mode(self):
        return False

    async def auth_key(self):
        return b"k" * 256

    async def api_id(self):
        return 1


class _FakeConnection:
    """连得上、发得出，回什么由 reply 决定；None 表示永远不回。"""

    def __init__(self, reply):
        self.reply = reply
        self.session = None
        self.requests = 0

    async def connect(self):
        return None

    async def close(self):
        return None

    async def recv(self):
        await asyncio.Event().wait()

    async def send(self, _payload):
        self.requests += 1
        reply = self.reply(self.requests)
        if reply is not None:
            result = self.session.results[next(reversed(self.session.results))]
            result.value = reply
            result.event.set()


def _rpc_error(text, code=420):
    return raw.types.RpcError(error_code=code, error_message=text)


class _Client:
    """走真实 Pyrogram 的 Session.invoke，只把网络换成假的。"""

    def __init__(self, reply):
        self.name = "test"
        self.media_sessions = {}
        self.attempts = 0
        self.connection = _FakeConnection(reply)
        session = Session(self, 4, b"k" * 256, False, is_media=True)
        session.connection = self.connection
        session.is_started.set()
        self.connection.session = session
        self.media_sessions[4] = session

    async def download_media(self, message, file_name, progress, progress_args):
        self.attempts += 1
        await self.media_sessions[4].invoke(_GET_FILE, sleep_threshold=30)
        await progress(100, 100, *progress_args)
        return file_name


def _run(client, node=None, message_id=7):
    logger = _Log()
    status, _ = asyncio.run(
        _with_loop(client, logger, node, message_id)
    )
    return status, logger.messages


async def _with_loop(client, logger, node, message_id):
    return await asyncio.wait_for(
        _transfer(
            client(), _message(message_id), logger, TransferProgressTracker(), node
        ),
        20,
    )


def _capture(reply):
    """Client 内部的 Event 要在事件循环里创建，所以延后构造并留下引用。"""

    made = []

    def build():
        made.append(_Client(reply))
        return made[0]

    return build, made


@pytest.mark.parametrize("name", ["FLOOD_WAIT_7", "FLOOD_PREMIUM_WAIT_7"])
def test_short_flood_waits_are_visible_and_are_not_a_stall(name, flood_log):
    # 每次缩放后等 0.07 秒，20 次约 1.4 秒，远超 0.3 秒的卡死时限
    build, made = _capture(
        lambda count: _rpc_error(name) if count <= 20 else raw.types.Pong(
            msg_id=1, ping_id=1
        )
    )

    status, messages = _run(build)

    assert status is DownloadStatus.SuccessDownload
    assert made[0].attempts == 1
    assert not [text for text in messages if "stalled" in text]
    # 20 次限流只写一条，内容够判断是什么、等多久、哪个请求
    assert len(flood_log.messages) == 1
    for part in (name.replace("7", "X"), "7 秒", "upload.GetFile", "DC4"):
        assert part in flood_log.messages[0]


@pytest.mark.parametrize("name", ["FLOOD_WAIT_40", "FLOOD_PREMIUM_WAIT_40"])
def test_long_flood_waits_do_not_use_up_retries(name, flood_log):
    build, made = _capture(
        lambda count: _rpc_error(name) if count <= 5 else raw.types.Pong(
            msg_id=1, ping_id=1
        )
    )

    status, _ = _run(build)

    assert status is DownloadStatus.SuccessDownload
    assert made[0].attempts == 6


def test_endless_short_flood_waits_are_given_up_once(flood_log, monkeypatch):
    monkeypatch.setattr(download_transfer, "FLOOD_WAIT_GIVE_UP_SEC", 1.0)
    build, made = _capture(lambda _count: _rpc_error("FLOOD_WAIT_7"))

    status, messages = _run(build)

    assert status is DownloadStatus.FailedDownload
    assert made[0].attempts == 1
    assert [text for text in messages if "限流" in text and "放弃下载" in text]


def test_endless_long_flood_waits_are_given_up(flood_log, monkeypatch):
    monkeypatch.setattr(download_transfer, "FLOOD_WAIT_GIVE_UP_SEC", 100.0)
    build, made = _capture(lambda _count: _rpc_error("FLOOD_WAIT_40"))

    status, messages = _run(build)

    assert status is DownloadStatus.FailedDownload
    assert made[0].attempts == 3
    assert [text for text in messages if "放弃下载" in text]


def test_stopping_the_task_ends_a_flood_wait(flood_log):
    node = TaskNode(chat_id=1)
    build, made = _capture(lambda _count: _rpc_error("FLOOD_WAIT_7"))
    node.stop_transmission()

    status, messages = _run(build, node)

    assert status is DownloadStatus.FailedDownload
    assert made[0].attempts == 1
    assert [text for text in messages if "任务已停止" in text]


def test_silent_connection_is_still_a_stall(flood_log):
    class _Silent(_Client):
        async def download_media(self, *_args, **_kwargs):
            self.attempts += 1
            await asyncio.Event().wait()

    made = []

    def build():
        made.append(_Silent(lambda _count: None))
        return made[0]

    status, messages = _run(build)

    assert status is DownloadStatus.FailedDownload
    assert made[0].attempts == 3
    assert len([text for text in messages if "stalled >" in text]) == 3


def test_silence_after_a_flood_wait_is_still_a_stall(flood_log):
    """只有限流期间才算有回应；限流之后彻底没声音，照样按卡死处理。"""

    class _FloodThenSilent(_Client):
        async def download_media(self, *_args, **_kwargs):
            self.attempts += 1
            with pytest.raises(pyrogram.errors.FloodWait):
                await self.media_sessions[4].send(_GET_FILE)
            await asyncio.Event().wait()

    made = []

    def build():
        made.append(_FloodThenSilent(lambda _count: _rpc_error("FLOOD_WAIT_7")))
        return made[0]

    status, messages = _run(build)

    assert status is DownloadStatus.FailedDownload
    assert len([text for text in messages if "stalled >" in text]) == 3


def test_flood_wait_of_one_file_does_not_shield_another(flood_log):
    """两个文件同时进行：一个在限流等待，另一个真卡死，互不影响判定。"""

    async def scenario():
        client = _Client(
            lambda count: _rpc_error("FLOOD_WAIT_7")
            if count <= 30
            else raw.types.Pong(msg_id=1, ping_id=1)
        )
        original = client.download_media

        async def download_media(message, file_name, progress, progress_args):
            if message.id == 8:
                await asyncio.Event().wait()
            return await original(message, file_name, progress, progress_args)

        client.download_media = download_media
        logger, tracker = _Log(), TransferProgressTracker()
        (flooded, _), (stuck, _) = await asyncio.gather(
            _transfer(client, _message(7), logger, tracker),
            _transfer(client, _message(8), logger, tracker),
        )
        assert flooded is DownloadStatus.SuccessDownload
        assert stuck is DownloadStatus.FailedDownload
        stalls = [text for text in logger.messages if "stalled >" in text]
        assert len(stalls) == 3 and all("[8]" in text for text in stalls)

    asyncio.run(scenario())


def test_flood_log_reports_how_many_were_suppressed(flood_log, monkeypatch):
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(
        flood_wait, "time", SimpleNamespace(monotonic=lambda: clock.now)
    )
    error = pyrogram.errors.FloodWait(value=7)
    session = SimpleNamespace(dc_id=4)
    for _ in range(3):
        flood_wait._log_flood_wait(session, _GET_FILE, error)
    clock.now += flood_wait.FLOOD_LOG_INTERVAL
    flood_wait._log_flood_wait(session, _GET_FILE, error)
    assert len(flood_log.messages) == 2
    assert "2 次" in flood_log.messages[1]


def test_stall_inside_session_start_does_not_leave_a_half_started_session():
    """真实 get_session：第一条连接启动时无人回应，重试必须换一条新的。"""

    async def scenario():
        silent = True
        connections = []

        def connection_factory(**_kwargs):
            connection = _FakeConnection(
                lambda _count: None
                if silent
                else raw.types.Pong(msg_id=1, ping_id=1)
            )
            connection.session = client.media_sessions[4]
            connections.append(connection)
            return connection

        client = SimpleNamespace(
            media_sessions={},
            media_sessions_lock=asyncio.Lock(),
            storage=_Storage(),
            name="test",
            connection_factory=connection_factory,
            protocol_factory=None,
            ipv6=False,
            proxy=None,
            app_version="",
            device_model="",
            system_version="",
            system_lang_code="",
            lang_pack="",
            lang_code="",
            init_connection_params=None,
        )
        taken = []

        async def download_media(_message, file_name, progress, progress_args):
            nonlocal silent
            silent = not taken and not connections
            session = await get_session(client, 4)
            taken.append(session)
            await progress(100, 100, *progress_args)
            return file_name

        client.download_media = download_media
        logger = _Log()
        status, _ = await asyncio.wait_for(
            _transfer(client, _message(7), logger, TransferProgressTracker()), 20
        )
        assert status is DownloadStatus.SuccessDownload
        assert len([text for text in logger.messages if "stalled >" in text]) == 1
        assert taken[0].is_started.is_set()
        assert client.media_sessions == {4: taken[0]}
        taken[0].ping_task.cancel()
        taken[0].recv_task.cancel()

    asyncio.run(scenario())


def test_started_session_is_never_discarded():
    async def scenario():
        client = _Client(lambda _count: None)
        media = _message(7).video
        session = client.media_sessions[4]
        assert not download_transfer.discard_half_started_session(
            client, media, _Log()
        )
        assert client.media_sessions[4] is session

    asyncio.run(scenario())


def _prepared(message_id):
    return SimpleNamespace(
        id=message_id,
        media="video",
        caption=None,
        video=SimpleNamespace(file_name="a.mp4", file_size=1, mime_type="video/mp4"),
    )


class _Batches:
    """两个 worker 的真实队列，文件处理由测试控制何时结束。"""

    def __init__(self):
        self.release = {}
        self.started = []

    async def run_file(self, _client, message, node, telegram_permit=None, **_kwargs):
        self.started.append(message.id)
        node.download_status[message.id] = DownloadStatus.SuccessDownload
        node.success_download_task += 1
        # 状态先落定，上传收尾还没完：批次必须等到这里才算完
        await self.release.setdefault(message.id, asyncio.Event()).wait()

    def __enter__(self):
        import media_downloader

        async def report(*_args, **_kwargs):
            return None

        self.queue = asyncio.Queue()
        gate = TelegramActivityGate()
        self.patches = [
            mock.patch.object(media_downloader, "queue", self.queue),
            mock.patch.object(
                media_downloader, "get_telegram_activity_gate", return_value=gate
            ),
            mock.patch.object(media_downloader, "download_task", new=self.run_file),
            mock.patch("module.pyrogram_extension.report_bot_status", new=report),
        ]
        for patch in self.patches:
            patch.start()
        self.workers = [
            asyncio.create_task(media_downloader.worker(None)) for _ in range(2)
        ]
        return self

    def __exit__(self, *_exc):
        for worker in self.workers:
            worker.cancel()
        for patch in self.patches:
            patch.stop()

    def batch(self, *message_ids):
        import media_downloader

        node = TaskNode(chat_id=-1001)
        node.is_running = True
        task = asyncio.create_task(
            media_downloader.download_prepared_messages(
                [_prepared(item) for item in message_ids], None, node
            )
        )
        return node, task


def test_stuck_batch_does_not_hold_another_batch():
    async def scenario():
        with _Batches() as batches:
            _, stuck = batches.batch(1)
            await _settle(lambda: 1 in batches.started)
            _, healthy = batches.batch(2)
            await _settle(lambda: 2 in batches.started)
            batches.release[2].set()
            await asyncio.wait_for(healthy, 2)
            assert not stuck.done()
            batches.release[1].set()
            await asyncio.wait_for(stuck, 2)

    asyncio.run(scenario())


def test_batch_still_waits_for_its_own_upload_tail():
    async def scenario():
        with _Batches() as batches:
            _, batch = batches.batch(1, 2)
            await _settle(lambda: len(batches.started) == 2)
            batches.release[1].set()
            await _REAL_SLEEP(0.3)
            assert not batch.done()
            batches.release[2].set()
            await asyncio.wait_for(batch, 2)

    asyncio.run(scenario())


def test_stopped_batch_waits_for_active_files_but_not_for_unstarted_ones():
    async def scenario():
        with _Batches() as batches:
            _, stuck = batches.batch(1)
            await _settle(lambda: 1 in batches.started)
            node, stopped = batches.batch(2, 3)
            await _settle(lambda: 2 in batches.started)
            node.stop_transmission()
            await _REAL_SLEEP(0.3)
            assert not stopped.done()
            # 2 收尾后，还排着队的 3 会被 worker 直接丢弃，不会再下载
            batches.release[2].set()
            await asyncio.wait_for(stopped, 2)
            batches.release[1].set()
            await asyncio.wait_for(stuck, 2)
            await asyncio.wait_for(batches.queue.join(), 2)
            assert 3 not in batches.started

    asyncio.run(scenario())

