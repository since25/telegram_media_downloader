"""让 Telegram 的限流等待看得见，并告诉正在下载的文件“这是在等，不是卡死”。

Pyrogram 的 ``Session.invoke`` 收到限流且秒数不超过阈值时，会睡完再发、没有次数上限，
只打一条 warning；而那条 warning 和超时重连噪音同出一个函数，被 ``LogFilter`` 一起屏蔽了。
这里改在 ``Session.send`` 抛出限流错误的地方旁听：只记录和通知，错误照原样继续抛。
"""

import contextvars
import functools
import time
from typing import Callable, Optional

import pyrogram
from loguru import logger
from pyrogram.session import Session

# FloodPremiumWait 不是 FloodWait 的子类，只接 FloodWait 会漏掉它
FLOOD_WAIT_ERRORS = tuple(
    error_type
    for error_type in (
        getattr(pyrogram.errors, "FloodWait", None),
        getattr(pyrogram.errors, "FloodPremiumWait", None),
    )
    if isinstance(error_type, type) and issubclass(error_type, Exception)
)

# 同一种限流（错误名 + 请求 + 数据中心）每隔多久最多写一条日志
FLOOD_LOG_INTERVAL = 60.0

# 当前下载挂上的通知回调；下载任务及其内部调用继承同一份上下文，不会串到别的文件
flood_wait_listener: "contextvars.ContextVar[Optional[Callable[[], None]]]" = (
    contextvars.ContextVar("flood_wait_listener", default=None)
)

_last_logged: dict[tuple, tuple[float, int]] = {}


def flood_wait_seconds(error: BaseException) -> int:
    """Read the wait duration across supported Pyrogram versions."""

    value = getattr(error, "value", None)
    if value is None:
        value = getattr(error, "seconds", None)
    if value is None:
        return 0
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        return 0


def _log_flood_wait(session, data, error) -> None:
    inner = getattr(data, "query", data)
    request = str(getattr(inner, "QUALNAME", type(inner).__name__))
    request = request.replace("functions.", "", 1)
    name = str(getattr(error, "ID", None) or type(error).__name__)
    dc_id = getattr(session, "dc_id", "?")
    key = (name, request, dc_id)
    now = time.monotonic()
    logged_at, suppressed = _last_logged.get(key, (None, 0))
    if logged_at is not None and now - logged_at < FLOOD_LOG_INTERVAL:
        _last_logged[key] = (logged_at, suppressed + 1)
        return
    _last_logged[key] = (now, 0)
    extra = f"，上一条之后另有 {suppressed} 次同类限流未写出" if suppressed else ""
    logger.warning(
        f"Telegram 限流: {name}，要求等待 {flood_wait_seconds(error)} 秒，"
        f"请求 {request}，DC{dc_id}{extra}"
    )


def install_flood_wait_observer() -> None:
    """Observe flood errors on every Pyrogram session; safe to call repeatedly."""

    original = Session.send
    if getattr(original, "observes_flood_wait", False):
        return

    @functools.wraps(original)
    async def send(self, data, *args, **kwargs):
        try:
            return await original(self, data, *args, **kwargs)
        except FLOOD_WAIT_ERRORS as error:
            _log_flood_wait(self, data, error)
            listener = flood_wait_listener.get()
            if listener is not None:
                listener()
            raise

    send.observes_flood_wait = True  # type: ignore[attr-defined]
    Session.send = send
