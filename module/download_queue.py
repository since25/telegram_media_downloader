"""Process-local queue worker for individual Telegram media files."""

import asyncio
import time
from typing import Any, Awaitable, Callable

from module.app import DownloadStatus
from module.task_state import (
    FileStatus,
    TaskStatus,
    get_task_store,
    snapshot_node,
    terminal_safe_task_updates,
)
from module.transfer_progress import transfer_key


def _shift_count(node, name: str, delta: int) -> None:
    setattr(node, name, max(int(getattr(node, name, 0) or 0) + delta, 0))


async def wait_for_node_files(node) -> None:
    """等这个任务自己的文件全部收尾（含上传），不受其他任务影响。

    下载状态落定时上传还没做完，所以不能只看状态。任务停止后，还在排队的文件
    会被 worker 直接丢弃、不会再开始，因此只等已经被 worker 取走的。
    """

    while getattr(node, "worker_file_count", 0) or (
        getattr(node, "queued_file_count", 0)
        and not getattr(node, "is_stop_transmission", False)
    ):
        await asyncio.sleep(0.1)


async def enqueue_download(
    message,
    node,
    queue: asyncio.Queue,
    queue_entry_times: dict,
    activity_gate,
    pyrogram_client_type,
    logger,
) -> bool:
    """Validate and enqueue one file with its immutable naming snapshot."""

    download_intent = None
    enqueued = False
    try:
        msg_id = getattr(message, "id", None)
        logger.info(
            f"add_download_task: start "
            f"message_id={msg_id if msg_id is not None else 'N/A'} "
            f"queue_id={id(queue)} queue_size_before={queue.qsize()}"
        )
        if message is None:
            logger.error("add_download_task: message is None")
            return False
        if msg_id is None:
            logger.error(f"add_download_task: message has no id - type={type(message)}")
            return False
        if node is None:
            logger.error("add_download_task: node is None")
            return False

        if not hasattr(node, "download_status") or node.download_status is None:
            node.download_status = {}
        if not hasattr(node, "total_task") or node.total_task is None:
            node.total_task = 0
        if not hasattr(node, "total_download_task") or node.total_download_task is None:
            node.total_download_task = 0

        node.download_status[msg_id] = DownloadStatus.Downloading
        if getattr(node, "task_id", None):
            # 只写任务本身；这一条文件的状态由紧接着的 transition_file 负责，
            # 其余文件各自的生命周期转换已经写过了，不能在这里全量回写。
            snapshot_node(node, sync_files=False)
            store = get_task_store()
            store.transition_file(
                node.task_id,
                msg_id,
                task_updates=terminal_safe_task_updates(
                    store,
                    node.task_id,
                    {
                        "status": TaskStatus.QUEUED,
                        "total_count": max(
                            node.total_download_task + 1,
                            len(node.download_status),
                        ),
                    },
                ),
                file_updates={"status": FileStatus.QUEUED},
            )

        queue_entry_times[transfer_key(node, msg_id)] = time.time()
        naming_snapshot = None
        naming_context = getattr(node, "package_naming_context", None)
        if naming_context is not None:
            items = getattr(node, "package_media_items", None) or {}
            naming_snapshot = {
                "context": naming_context,
                "item": items.get(msg_id),
            }

        download_intent = await activity_gate.register_download_intent()
        _shift_count(node, "queued_file_count", 1)
        try:
            await queue.put((message, node, download_intent, naming_snapshot))
            enqueued = True
        except BaseException:
            _shift_count(node, "queued_file_count", -1)
            download_intent.cancel()
            raise

        node.total_task += 1
        node.total_download_task += 1
        logger.info(
            f"add_download_task: enqueued "
            f"message_id={msg_id} queue_id={id(queue)} "
            f"queue_size_after={queue.qsize()} "
            f"node_task_id={getattr(node, 'task_id', 'N/A')}"
        )

        bot_client = None
        if hasattr(node, "bot_client"):
            bot_client = getattr(node, "bot_client", None)
        elif hasattr(node, "bot") and isinstance(
            getattr(node, "bot", None), pyrogram_client_type
        ):
            bot_client = node.bot

        if bot_client:
            from module.pyrogram_extension import report_bot_status

            try:
                await asyncio.wait_for(
                    report_bot_status(
                        client=bot_client, node=node, immediate_reply=True
                    ),
                    timeout=5,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    f"add_download_task: report_bot_status timeout - "
                    f"message_id={msg_id}"
                )
            except Exception as error:
                logger.warning(f"add_download_task: report_bot_status failed - {error}")
        return True
    except Exception as error:
        if download_intent is not None and not enqueued:
            download_intent.cancel()
        logger.exception(f"add_download_task: failed - {error}")
        return False


async def run_worker(
    client,
    queue: asyncio.Queue,
    download_task: Callable[..., Awaitable[Any]],
    activity_gate,
    logger,
) -> None:
    """Consume file work while preserving legacy queue item compatibility."""

    logger.info("worker: 工作线程已启动")
    logger.info(f"worker start queue_id={id(queue)}")

    while True:
        item = await queue.get()
        message = None
        node = None
        real_client = None
        download_intent = None
        naming_snapshot = None
        counted = False

        try:
            logger.info(
                f"worker: got item queue_size={queue.qsize()} "
                f"queue_id={id(queue)} item_type={type(item)}"
            )

            if isinstance(item, (tuple, list)) and len(item) == 4:
                message, node, download_intent, naming_snapshot = item
            elif isinstance(item, (tuple, list)) and len(item) == 3:
                message, node, download_intent = item
            elif isinstance(item, (tuple, list)) and len(item) == 2:
                message, node = item
            else:
                logger.error(
                    "worker: invalid queue item "
                    f"(expect (message,node[,intent])): {item!r}"
                )
                continue

            if not node:
                logger.error("worker: node is None")
                continue
            _shift_count(node, "queued_file_count", -1)
            _shift_count(node, "worker_file_count", 1)
            counted = True

            msg_id = getattr(message, "id", "N/A")
            task_id = getattr(node, "task_id", "N/A")
            if getattr(node, "is_stop_transmission", False):
                logger.info(f"worker: 任务已停止 - message_id={msg_id}, task_id={task_id}")
                if download_intent is not None:
                    download_intent.cancel()
                continue

            logger.info(f"worker: 开始处理下载任务 - message_id={msg_id}, task_id={task_id}")
            real_client = getattr(node, "client", None) or client
            if download_intent is None:
                download_intent = await activity_gate.acquire_download()
            else:
                await download_intent.activate()

            extra_kwargs = (
                {"naming_snapshot": naming_snapshot}
                if naming_snapshot is not None
                else {}
            )
            file_task = asyncio.ensure_future(
                download_task(
                    real_client,
                    message,
                    node,
                    telegram_permit=download_intent,
                    **extra_kwargs,
                )
            )
            # 单独成任务并挂在 node 上：停掉卡死批次时只中止这个文件，不连累 worker
            if getattr(node, "file_tasks", None) is None:
                node.file_tasks = set()
            node.file_tasks.add(file_task)
            try:
                await asyncio.wait({file_task})
            except asyncio.CancelledError:
                file_task.cancel()
                await asyncio.gather(file_task, return_exceptions=True)
                raise
            finally:
                node.file_tasks.discard(file_task)
            if file_task.cancelled():
                logger.warning(f"worker: 下载任务已中止 - message_id={msg_id}, task_id={task_id}")
                continue
            file_task.result()
            logger.info(f"worker: 完成下载任务 - message_id={msg_id}, task_id={task_id}")
        except asyncio.CancelledError:
            logger.info("worker: cancelled, exiting")
            raise
        except Exception as error:
            logger.exception(f"worker: 处理下载任务失败: {error}")
            await asyncio.sleep(0.5)
        finally:
            if download_intent is not None:
                download_intent.release()
            try:
                queue.task_done()
            except Exception as error:
                logger.error(f"worker: task_done failed: {error}")

            if counted:
                _shift_count(node, "worker_file_count", -1)

            del message
            del node
            del real_client
            del item
