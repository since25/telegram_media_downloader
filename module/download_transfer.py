"""Single-file Telegram transfer engine and filesystem primitives."""

import asyncio
import os
import shutil
import time
from collections import deque
from dataclasses import dataclass
from functools import partial
from typing import Any, Awaitable, Callable, Optional

import pyrogram
from pyrogram.file_id import FileId

from module.app import DownloadStatus
from module.flood_wait import (
    FLOOD_WAIT_ERRORS,
    flood_wait_listener,
    flood_wait_seconds,
)
from module.task_state import FileStatus, get_task_store
from module.transfer_progress import (
    TransferKey,
    TransferProgressTracker,
    transfer_key,
)

_MESSAGE_NOT_FOUND_ERRORS = tuple(
    error_type
    for error_type in (
        getattr(pyrogram.errors, "BadRequest", None),
        getattr(pyrogram.errors, "NotFound", None),
    )
    if isinstance(error_type, type) and issubclass(error_type, Exception)
)

# Pyrogram 的 get_file 会吞掉媒体会话里抛出的任何异常，然后返回一个空文件。
# 媒体会话一旦假死（例如 Session.restart() 自己失败），它会一直被缓存复用，
# 之后每个文件都下成 0 字节，进程不重启就永远好不了。这里靠连续空文件计数
# 把缓存的媒体会话丢掉，让 pyrogram 下次下载时重新建立连接。
EMPTY_DOWNLOAD_RESET_THRESHOLD = 6
MEDIA_SESSION_RESET_COOLDOWN = 60.0
MEDIA_SESSION_STOP_TIMEOUT = 10.0
# 按 Telegram 要求等待的文件不算卡死、不消耗重试次数，但不能无限占着下载位：
# 连续这么久没有新字节（或长限流累计等了这么久）就放弃。批次总时限是 6 小时。
FLOOD_WAIT_GIVE_UP_SEC = 3600.0
_empty_download_streak = 0
_last_media_session_reset = 0.0
_media_session_reset_lock = asyncio.Lock()
# 事件循环只弱引用任务，后台关闭旧会话期间要自己留住
_closing_sessions: "set[asyncio.Task]" = set()


class EmptyDownloadError(ValueError):
    """Pyrogram 静默返回了空文件，通常意味着媒体会话已经假死。"""


def note_download_success() -> None:
    """一次成功下载就足以证明媒体会话是好的，清零连续空文件计数。"""

    global _empty_download_streak

    _empty_download_streak = 0


async def reset_media_sessions(client, logger) -> int:
    """丢弃并停止缓存的媒体会话，让下一次下载重新建立连接。"""

    sessions = getattr(client, "media_sessions", None)
    if not isinstance(sessions, dict) or not sessions:
        return 0
    # 不去抢 pyrogram 的 media_sessions_lock：会话已经卡死时，抢锁会把自己也挂住。
    # 直接清空字典即可，get_session 之后会按需重建。
    stale_sessions = list(sessions.items())
    sessions.clear()
    for dc_id, session in stale_sessions:
        await _stop_media_session(dc_id, session, logger)
    return len(stale_sessions)


async def _stop_media_session(dc_id, session, logger) -> None:
    try:
        await asyncio.wait_for(session.stop(), timeout=MEDIA_SESSION_STOP_TIMEOUT)
    except Exception as error:
        logger.warning(
            f"重建媒体会话: 停止 DC{dc_id} 的旧会话失败 "
            f"({type(error).__name__}: {error})"
        )


def discard_half_started_session(client, media, logger) -> bool:
    """文件卡死时，丢掉该数据中心没启动完的媒体会话；返回是否丢了。

    pyrogram 的 get_session 先写缓存再启动。卡在启动里被取消后，半成品会留在缓存，
    之后的重试都拿它、再各空等五六分钟。必须在取消下载之前调用：取消会放开
    media_sessions_lock，排队的下一个文件会立刻取走缓存里的半成品。

    只动没启动完的：它此刻传不了任何数据，丢掉不会误伤正在下载的文件。不抢锁。
    """

    try:
        dc_id = FileId.decode(media.file_id).dc_id
        session = client.media_sessions.get(dc_id)
        if session is None or session.is_started.is_set():
            return False
    except Exception:
        return False
    client.media_sessions.pop(dc_id)
    logger.warning(f"DC{dc_id} 的媒体会话没启动完，已丢弃，下次下载重新连接")
    closer = asyncio.get_running_loop().create_task(
        _stop_media_session(dc_id, session, logger)
    )
    _closing_sessions.add(closer)
    closer.add_done_callback(_closing_sessions.discard)
    return True


async def note_empty_download(client, logger) -> bool:
    """累计空文件次数，达到阈值就重建媒体会话；返回是否真的重建了。"""

    global _empty_download_streak, _last_media_session_reset

    async with _media_session_reset_lock:
        _empty_download_streak += 1
        if _empty_download_streak < EMPTY_DOWNLOAD_RESET_THRESHOLD:
            return False
        now = time.monotonic()
        if now - _last_media_session_reset < MEDIA_SESSION_RESET_COOLDOWN:
            return False
        _last_media_session_reset = now
        _empty_download_streak = 0
        logger.warning(
            f"连续 {EMPTY_DOWNLOAD_RESET_THRESHOLD} 次下载返回空文件，"
            "判定媒体会话假死，正在重建..."
        )
        closed = await reset_media_sessions(client, logger)
    logger.warning(f"媒体会话已重建: 关闭了 {closed} 个旧会话，后续下载将重新连接")
    return True


def check_download_finish(
    media_size: int, download_path: str, ui_file_name: str, logger, translate
) -> None:
    """Validate the completed file and remove an invalid target."""

    download_size = os.path.getsize(download_path)
    if media_size == download_size:
        logger.success(f"{translate('Successfully downloaded')} - {ui_file_name}")
        return

    logger.warning(
        f"{translate('Media downloaded with wrong size')}: "
        f"{download_size}, {translate('actual')}: "
        f"{media_size}, {translate('file name')}: {ui_file_name}"
    )
    try:
        os.remove(download_path)
    except Exception:
        pass
    if download_size == 0 and media_size > 0:
        raise EmptyDownloadError(f"size mismatch: {download_size} != {media_size}")
    raise ValueError(f"size mismatch: {download_size} != {media_size}")


def move_to_download_path(temp_download_path: str, download_path: str) -> None:
    """Move a completed temporary file into its final directory."""

    directory, _ = os.path.split(download_path)
    os.makedirs(directory, exist_ok=True)
    shutil.move(temp_download_path, download_path)


def retry_timed_out(retry: int, _: int) -> bool:
    """Return whether the legacy retry counter reached its timeout point."""

    return retry == 2


def can_download(
    media_type: str, file_formats: dict, file_format: Optional[str]
) -> bool:
    """Return whether a media format is enabled by configuration."""

    if media_type in {"audio", "document", "video"}:
        allowed_formats: list = file_formats[media_type]
        if file_format not in allowed_formats and allowed_formats[0] != "all":
            return False
    return True


def is_file(file_path: str) -> bool:
    """Return whether a path exists and is not a directory."""

    return not os.path.isdir(file_path) and os.path.exists(file_path)


@dataclass(frozen=True)
class TransferRuntime:
    """Dependencies owned by the compatibility entrypoint."""

    app: Any
    logger: Any
    translate: Callable[[str], str]
    fetch_message: Callable[..., Awaitable[Any]]
    get_media_meta: Callable[..., Awaitable[tuple[str, str, Optional[str]]]]
    record_message_marker: Callable[..., None]
    can_download: Callable[..., bool]
    is_file: Callable[[str], bool]
    check_download_finish: Callable[..., None]
    move_to_download_path: Callable[..., None]
    retry_timed_out: Callable[..., bool]
    update_download_status: Callable[..., Any]
    remove_download_result: Callable[..., None]
    retry_timeout: float
    stall_timeout: int
    progress_tracker: TransferProgressTracker


def _needs_cloud_upload(file_name: str, node, runtime: TransferRuntime) -> bool:
    """本地已有的完整文件是否还得交给云盘上传，而不是当「已下载」跳过。

    只有记录里最后一次是上传成功才跳过；查不到记录的也交给上传，
    云盘上已有同名同大小的文件时上传只做核对、不重传。
    """

    config = getattr(runtime.app, "cloud_drive_config", None)
    if getattr(config, "enable_upload_file", False) is not True or getattr(
        node, "upload_telegram_chat_id", None
    ):
        return False
    # 传完就删的配置下，还留在本地的就是没传上去的
    if getattr(config, "after_upload_file_delete", False) is True:
        return True
    return get_task_store().latest_file_status(file_name) != FileStatus.UPLOADED


async def watch_stall(
    key: TransferKey,
    message_id: int,
    timeout_s: int,
    target_task: asyncio.Task,
    ui_file_name: str,
    runtime: TransferRuntime,
    is_stopped: Callable[[], bool] = lambda: False,
    before_stall_cancel: Callable[[], Any] = lambda: None,
) -> None:
    """Cancel a transfer only after its byte progress has stopped."""

    runtime.progress_tracker.start(key)
    while not target_task.done():
        await asyncio.sleep(5)
        flood_waited = runtime.progress_tracker.flood_waited(key)
        if flood_waited is not None and (
            flood_waited > FLOOD_WAIT_GIVE_UP_SEC or is_stopped()
        ):
            runtime.progress_tracker.mark_flood_given_up(key)
            target_task.cancel()
            return
        last_ts = runtime.progress_tracker.last_progress_at(key)
        if last_ts is None:
            continue
        if time.monotonic() - last_ts > timeout_s:
            runtime.logger.warning(
                f"Message[{message_id}] {ui_file_name}: stalled for > "
                f"{timeout_s}s, cancelling download..."
            )
            runtime.progress_tracker.mark_stalled(key)
            before_stall_cancel()
            target_task.cancel()
            return


async def transfer_media(
    client,
    message,
    media_types: list[str],
    file_formats: dict,
    node,
    naming_snapshot: Optional[dict],
    runtime: TransferRuntime,
):
    """Download one Telegram media file with bounded, classified retries."""

    file_name = ""
    temp_file_name = ""
    last_download_path = ""
    ui_file_name = ""
    task_start_time = time.time()
    media_size = 0
    media = None
    # 没传上云盘的本地完整文件要直接上传，否则会当成「已下载」跳过、记成完成。
    upload_existing = getattr(node, "upload_existing_files", False) is True

    try:
        message = await runtime.fetch_message(client, message)
        if not message or getattr(message, "empty", False):
            message_id = getattr(message, "id", "N/A") if message else "N/A"
            runtime.logger.info(f"Message[{message_id}]: message不存在或为空，跳过下载")
            node.skip_not_found_download_task += 1
            runtime.record_message_marker(
                node, "skip_not_found_message_ids", message_id
            )
            return DownloadStatus.SkipDownload, None
    except Exception as error:
        message_id = getattr(message, "id", "N/A")
        if isinstance(error, _MESSAGE_NOT_FOUND_ERRORS):
            runtime.logger.info(
                f"Message[{message_id}]: 无法获取message "
                f"({type(error).__name__}: {error})，跳过下载"
            )
            node.skip_not_found_download_task += 1
            runtime.record_message_marker(
                node, "skip_not_found_message_ids", message_id
            )
            return DownloadStatus.SkipDownload, None
        runtime.logger.warning(
            f"Message[{message_id}]: 获取message失败 "
            f"({type(error).__name__})，标记下载失败"
        )
        return DownloadStatus.FailedDownload, None

    try:
        for media_type in media_types:
            media = getattr(message, media_type, None)
            if media is None:
                continue
            file_name, temp_file_name, file_format = await runtime.get_media_meta(
                node.chat_id,
                message,
                media,
                media_type,
                node,
                naming_snapshot=naming_snapshot,
            )
            media_size = getattr(media, "file_size", 0)
            ui_file_name = file_name
            if runtime.app.hide_file_name:
                ui_file_name = f"****{os.path.splitext(file_name)[-1]}"

            if not runtime.can_download(media_type, file_formats, file_format):
                return DownloadStatus.SkipDownload, None
            upload_existing = upload_existing or _needs_cloud_upload(
                file_name, node, runtime
            )
            if runtime.is_file(file_name):
                local_size = os.path.getsize(file_name)
                if local_size == media_size and upload_existing:
                    return DownloadStatus.SuccessDownload, file_name
                if local_size == media_size:
                    runtime.logger.info(
                        f"id={message.id} {ui_file_name} "
                        f"{runtime.translate('already download,download skipped')}.\n"
                    )
                    runtime.record_message_marker(
                        node, "completed_file_skip_message_ids", message.id
                    )
                    return DownloadStatus.SkipDownload, None
                runtime.logger.warning(
                    f"id={message.id} {ui_file_name} local size {local_size} "
                    f"!= {media_size}, remove and redownload."
                )
                os.remove(file_name)
            break
    except Exception as error:
        runtime.logger.error(
            f"Message[{message.id}]: "
            f"{runtime.translate('could not be downloaded due to following exception')}:"
            f"\n[{error}].",
            exc_info=True,
        )
        return DownloadStatus.FailedDownload, None

    if media is None:
        return DownloadStatus.SkipDownload, None

    message_id = message.id
    progress_key = transfer_key(node, message_id)
    runtime.logger.info(f"Message[{message_id}] {ui_file_name}")
    max_retries = 3
    initial_retry_delay = 1
    max_retry_delay = 30
    attempts = deque(range(max_retries))
    flood_slept = 0

    def is_stopped() -> bool:
        return getattr(node, "is_stop_transmission", False) is True

    try:
        while attempts:
            retry = attempts.popleft()
            download_task = None
            watchdog_task = None
            try:
                runtime.logger.info(
                    f"Message[{message_id}] ({ui_file_name}): "
                    f"Starting retry {retry + 1}/{max_retries}..."
                )
                runtime.progress_tracker.start(progress_key)
                runtime.remove_download_result(node, message_id)

                try:
                    if temp_file_name and os.path.exists(temp_file_name):
                        runtime.logger.warning(
                            f"Message[{message_id}] removing temp file: "
                            f"{temp_file_name}"
                        )
                        os.remove(temp_file_name)
                    else:
                        runtime.logger.info(
                            f"Message[{message_id}] no temp file to remove: "
                            f"{temp_file_name}"
                        )

                    if file_name and os.path.exists(file_name):
                        local_size = os.path.getsize(file_name)
                        if local_size != media_size:
                            runtime.logger.warning(
                                f"Message[{message_id}] removing incomplete file: "
                                f"{file_name} (size {local_size} != {media_size})"
                            )
                            os.remove(file_name)
                        elif upload_existing:
                            return DownloadStatus.SuccessDownload, file_name
                        else:
                            runtime.logger.info(
                                f"Message[{message_id}] file exists and size is "
                                f"correct, no need to remove: {file_name}"
                            )
                            runtime.record_message_marker(
                                node, "completed_file_skip_message_ids", message_id
                            )
                            return DownloadStatus.SkipDownload, None
                    else:
                        runtime.logger.info(
                            f"Message[{message_id}] final file not found, "
                            f"no need to remove: {file_name}"
                        )
                except Exception as error:
                    runtime.logger.warning(
                        f"Message[{message_id}] error removing files: {error}"
                    )

                retry_delay = min(initial_retry_delay * (2**retry), max_retry_delay)
                if retry > 0:
                    runtime.logger.info(
                        f"Message[{message_id}] Waiting {retry_delay}s before retry..."
                    )
                    await asyncio.sleep(retry_delay)

                listener_token = flood_wait_listener.set(
                    partial(runtime.progress_tracker.note_flood_wait, progress_key)
                )
                download_task = runtime.app.loop.create_task(
                    client.download_media(
                        message,
                        file_name=temp_file_name,
                        progress=runtime.update_download_status,
                        progress_args=(
                            message_id,
                            ui_file_name,
                            task_start_time,
                            node,
                            client,
                        ),
                    )
                )
                flood_wait_listener.reset(listener_token)
                watchdog_task = runtime.app.loop.create_task(
                    watch_stall(
                        progress_key,
                        message_id,
                        runtime.stall_timeout,
                        download_task,
                        ui_file_name,
                        runtime,
                        is_stopped,
                        partial(
                            discard_half_started_session,
                            client,
                            media,
                            runtime.logger,
                        ),
                    )
                )
                temp_download_path = await download_task
                last_download_path = (
                    temp_download_path
                    if isinstance(temp_download_path, str)
                    else ""
                )
                if temp_download_path and isinstance(temp_download_path, str):
                    runtime.check_download_finish(
                        media_size, temp_download_path, ui_file_name
                    )
                    await asyncio.sleep(0.5)
                    runtime.move_to_download_path(temp_download_path, file_name)
                    note_download_success()
                    return DownloadStatus.SuccessDownload, file_name
                raise EmptyDownloadError("download_media returned empty path")

            except asyncio.CancelledError:
                if runtime.progress_tracker.flood_given_up(progress_key):
                    reason = (
                        "任务已停止"
                        if is_stopped()
                        else f"被限流超过 {FLOOD_WAIT_GIVE_UP_SEC:.0f} 秒仍没有新数据"
                    )
                    runtime.logger.error(
                        f"Message[{message_id}] {ui_file_name}: {reason}，放弃下载"
                    )
                    runtime.record_message_marker(
                        node, "flood_gave_up_message_ids", message_id
                    )
                    return DownloadStatus.FailedDownload, None
                if not runtime.progress_tracker.consume_stalled(progress_key):
                    raise
                runtime.logger.warning(
                    f"Message[{message_id}]: stalled >{runtime.stall_timeout}s "
                    f"(no progress), cancelled and retrying... "
                    f"({retry + 1}/{max_retries})"
                )
                await asyncio.sleep(1)

            except pyrogram.errors.BadRequest:
                if runtime.retry_timed_out(retry, message_id):
                    runtime.logger.error(
                        f"Message[{message_id}]: file reference expired for "
                        "3 retries, download skipped."
                    )
                    return DownloadStatus.FailedDownload, None
                runtime.logger.warning(
                    f"Message[{message_id}]: file reference expired, refetching..."
                )
                await asyncio.sleep(runtime.retry_timeout)
                message = await runtime.fetch_message(client, message)

            except FLOOD_WAIT_ERRORS as error:
                # 读不出秒数时也至少等 1 秒，否则不消耗重试次数会变成空转
                wait_seconds = max(flood_wait_seconds(error), 1)
                flood_slept += wait_seconds
                if flood_slept > FLOOD_WAIT_GIVE_UP_SEC or is_stopped():
                    runtime.logger.error(
                        f"Message[{message_id}] {ui_file_name}: "
                        f"限流要求再等 {wait_seconds} 秒，累计 {flood_slept} 秒，放弃下载"
                    )
                    runtime.record_message_marker(
                        node, "flood_gave_up_message_ids", message_id
                    )
                    return DownloadStatus.FailedDownload, None
                runtime.logger.warning(
                    "Message[{}]: FlowWait {}", message_id, wait_seconds
                )
                await asyncio.sleep(wait_seconds)
                attempts.appendleft(retry)  # 等待不计入重试次数

            except TypeError:
                if runtime.retry_timed_out(retry, message_id):
                    runtime.logger.error(
                        f"Message[{message_id}]: Timing out after 3 reties, "
                        "download skipped."
                    )
                    return DownloadStatus.FailedDownload, None
                runtime.logger.warning(
                    f"{runtime.translate('Timeout Error occurred when downloading Message')}"
                    f"[{message_id}], {runtime.translate('retrying after')} "
                    f"{runtime.retry_timeout} {runtime.translate('seconds')} "
                    f"({retry + 1}/{max_retries})"
                )
                await asyncio.sleep(runtime.retry_timeout)

            except ValueError as error:
                runtime.logger.warning(
                    f"Message[{message_id}]: {error}, retrying... "
                    f"({retry + 1}/{max_retries})"
                )
                if isinstance(error, EmptyDownloadError):
                    await note_empty_download(client, runtime.logger)
                await asyncio.sleep(1)

            except Exception as error:
                server_error_cls = getattr(pyrogram.errors, "ServerError", None)
                connection_error_cls = getattr(pyrogram.errors, "ConnectionError", None)
                if server_error_cls and isinstance(error, server_error_cls):
                    runtime.logger.warning(
                        f"Message[{message_id}]: Telegram Server Error - "
                        f"retrying after {initial_retry_delay * 2}s... "
                        f"({retry + 1}/{max_retries})"
                    )
                    await asyncio.sleep(initial_retry_delay * 2)
                    continue
                if connection_error_cls and isinstance(error, connection_error_cls):
                    runtime.logger.warning(
                        f"Message[{message_id}]: Connection Error - "
                        f"retrying after {initial_retry_delay * 3}s... "
                        f"({retry + 1}/{max_retries})"
                    )
                    await asyncio.sleep(initial_retry_delay * 3)
                    continue

                runtime.logger.error(
                    f"Message[{message_id}]: "
                    f"{runtime.translate('could not be downloaded due to following exception')}: "
                    f"[{error}].",
                    exc_info=True,
                )
                retry_delay = min(initial_retry_delay * (2**retry), max_retry_delay)
                await asyncio.sleep(retry_delay)
            finally:
                if watchdog_task:
                    watchdog_task.cancel()
                if download_task and not download_task.done():
                    download_task.cancel()

        runtime.logger.error(
            f"Message[{message_id}] ({ui_file_name}): "
            f"All {retry + 1} retries failed."
        )
        return DownloadStatus.FailedDownload, None
    finally:
        runtime.progress_tracker.clear(progress_key)
        runtime.remove_download_result(node, message_id)
        # The retry loop cleans the previous attempt before starting the next
        # one, but there is no next iteration after the final failure or an
        # external cancellation. Remove only paths owned by this transfer and
        # never remove the completed destination file.
        destination = os.path.abspath(file_name) if file_name else ""
        candidates = {temp_file_name, last_download_path}
        for candidate in candidates:
            if not candidate:
                continue
            try:
                if os.path.abspath(candidate) == destination:
                    continue
                if os.path.isfile(candidate):
                    os.remove(candidate)
            except OSError as error:
                runtime.logger.warning(
                    f"Message[{message_id}] failed to remove temp file "
                    f"{candidate}: {error}"
                )
