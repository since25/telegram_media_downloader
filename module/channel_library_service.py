"""Event-loop-owned scheduler for recoverable channel-library scans."""

from __future__ import annotations

import asyncio
import concurrent.futures
import datetime
import logging
import os
import random
import threading
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Callable, Optional, Sequence

import pytz
from croniter import croniter
from pyrogram import errors

from module.channel_library_store import (
    RETRYABLE_DOWNLOAD_ATTEMPT_STATUSES,
    RETRYABLE_DOWNLOAD_BATCH_STATUSES,
    ChannelLibraryConfig,
    ChannelLibraryStore,
    NoIncrementalItemsError,
)
from module.download_admission import (
    DiskCapacityExceededError,
    DiskReservation,
    DiskSpaceAdmission,
    GIB,
)
from module.channel_library_workflow import (
    ChannelPackageIndexer,
    extract_media_row,
    extract_source_post_row,
)
from module.cloud_drive import defer_local_file_delete
from module.comment_workflow import (
    build_message_package_workflow_request,
    filter_media_comments,
)
from module.download_models import PackageCallbackError
from module.download_operations import (
    DownloadOperations,
    get_compatibility_operations,
)
from module.file_cleanup import remove_uploaded_source
from module.package_covers import (
    COVER_MAX_BYTES,
    COVER_STATUS_ERROR,
    COVER_STATUS_GONE,
    COVER_STATUS_NONE,
    COVER_STATUS_OK,
    sniff_image_mime,
)
from module.telegram_activity import get_telegram_activity_gate
from module.task_state import (
    FileStatus,
    RESTART_INTERRUPTED_ERROR,
    TaskIdentityConflictError,
    TaskStatus,
    get_task_store,
)


LOGGER = logging.getLogger(__name__)
_SERVICE_OWNER_LOCK = threading.Lock()
_SERVICE_OWNERS: dict[str, Any] = {}
_DOWNLOAD_BATCH_RUNNER_LOCK = threading.Lock()
# 下载一直在跑时，扫描每隔这么久插进去一次，每次最多发这么多个请求（不挡下载）。
# 请求之间仍按原有扫描间隔；10 个请求最多占几十秒，一小时 120 个，够各频道增量扫完。
DOWNLOAD_SCAN_INTERVAL_SEC = 300.0
DOWNLOAD_SCAN_REQUESTS = 10
# 刷新重试的退避基数（秒），第 N 次重试等待 N 倍。
REFETCH_RETRY_BACKOFF_SEC = 5.0
# 可以自动重试一次的失败原因：都是网络瞬时故障，不是内容本身有问题。
TRANSIENT_DOWNLOAD_ERROR_CODES = frozenset(
    {"telegram_refetch_failed", "download_failed"}
)
# 监控自动下载的包失败后，隔这么久各重试一次，用完就停在失败状态。
MONITOR_RETRY_DELAYS_SEC = (300.0, 1800.0, 7200.0)
MONITOR_BATCH_KEY_PREFIXES = ("keyword-monitor:", "keyword-monitor-incremental:")
# 频道被封或不可访问：重试没有意义，记为该错误码并写到频道上。
CHANNEL_UNAVAILABLE_ERROR = "channel_unavailable"
_CHANNEL_UNAVAILABLE_EXCEPTIONS = tuple(
    error_type
    for error_type in (
        getattr(errors, name, None)
        for name in (
            "ChannelPrivate",
            "ChannelInvalid",
            "ChannelBanned",
            "ChatForbidden",
        )
    )
    if isinstance(error_type, type)
)


def _is_channel_unavailable(error: BaseException) -> bool:
    return isinstance(error, _CHANNEL_UNAVAILABLE_EXCEPTIONS)

_DOWNLOAD_BATCH_RUNNERS: set[tuple[str, int]] = set()


@dataclass(frozen=True)
class SubmitLibraryResult:
    """Result of resolving and deduplicating one submitted channel link."""

    library: dict
    created: bool
    job: Optional[dict]


class _TransientBatchFailure(Exception):
    """Internal marker for a Telegram batch that exhausted normal retries."""


# Telegram 单次按编号取消息最多返回 200 条，多出的编号会被直接忽略
TELEGRAM_GET_MESSAGES_LIMIT = 200

# 主帖发布后这么多天内每次扫描都重查评论数；更早的每隔 RECHECK 天查一次，
# 每次扫描每个频道最多查 LIMIT 条，避免连续请求触发 Telegram 限流
COMMENT_RECENT_SEC = 7 * 86400
COMMENT_STALE_RECHECK_SEC = 7 * 86400
COMMENT_STALE_LIMIT = 50
# 批次长时间没有任何推进而被停掉时记的错误码；不在自动重试名单里
BATCH_STALLED = "batch_stalled"
# 讨论组能否访问一天查一次就够，一天扫多次时不跟着重复查（留 4 小时余量）
SOURCE_ACCESS_INTERVAL_SEC = 20 * 3600
# Pyrogram 遇到限流会在请求里自己等，不抛错也不留日志；只能靠耗时看出来
SLOW_REQUEST_WARNING_SEC = 10.0


def _is_monitor_batch(batch: dict) -> bool:
    return str(batch.get("idempotency_key") or "").startswith(
        MONITOR_BATCH_KEY_PREFIXES
    )


def normalize_messages(messages: Any) -> list[Any]:
    """Normalize Pyrogram's singleton/list response without splitting objects."""

    if messages is None:
        return []
    if isinstance(messages, (list, tuple)):
        return list(messages)
    return [messages]


def _snapshot_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _package_error_code(status: str) -> Optional[str]:
    if status == "completed":
        return None
    if status in {"upload_failed", "not_found", "cancelled"}:
        return status
    return "download_failed"


# A package is failed with this code instead of waiting forever when its full
# known size plus the configured free-disk margin can never fit, even after
# every in-flight reservation settles. Failing it immediately keeps the FIFO
# disk admission queue (and therefore every download slot) from deadlocking
# behind a package that can never run on the current disk.
PACKAGE_EXCEEDS_DISK_CAPACITY = "package_exceeds_disk_capacity"


class _ScanPostponed(Exception):
    """扫描任务暂时做不下去，先让位，断点保留。"""


class _ScanTurnUnavailable(_ScanPostponed):
    """下载在跑，还没轮到扫描插队。"""


class _PublicationDeferred(_ScanPostponed):
    """要改的资源包正在下载，暂时不能发布。"""


class _BatchStalled(Exception):
    """Internal marker for a batch stopped after making no progress."""


class ChannelLibraryService:
    """Own channel resolution and one global scan scheduler on Application.loop."""

    def __init__(
        self,
        app: Any,
        client: Any,
        store: ChannelLibraryStore,
        config: ChannelLibraryConfig,
        sleep: Callable[[float], Any] = asyncio.sleep,
        random_uniform: Callable[[float, float], float] = random.uniform,
        task_store: Optional[Any] = None,
        disk_admission: Optional[DiskSpaceAdmission] = None,
        operations: Optional[DownloadOperations] = None,
    ) -> None:
        self.app = app
        self.client = client
        self.store = store
        self.config = config
        self.sleep = sleep
        self.random_uniform = random_uniform
        self.task_store = task_store or get_task_store()
        self.disk_admission = disk_admission or DiskSpaceAdmission(
            getattr(app, "save_path", "."), config.min_free_disk_bytes
        )
        self.operations = operations
        self.indexer = ChannelPackageIndexer()
        self.gate = get_telegram_activity_gate()
        self.owner_loop: Optional[asyncio.AbstractEventLoop] = None
        self.scheduler_task: Optional[asyncio.Task[None]] = None
        self.incremental_cron_task: Optional[asyncio.Task[None]] = None
        self._wake_event: Optional[asyncio.Event] = None
        self._cron_wake_event: Optional[asyncio.Event] = None
        self._source_access_checked_at: Optional[float] = None
        self._stopping = False
        self._telegram_request_active = False
        self._telegram_request_finished: Optional[asyncio.Event] = None
        self.clock = time.monotonic
        self.download_scan_interval_sec = DOWNLOAD_SCAN_INTERVAL_SEC
        self.download_scan_requests = DOWNLOAD_SCAN_REQUESTS
        self._scan_requests_left = 0
        self._next_scan_window_at: Optional[float] = None
        self._flood_until = 0.0
        self._priority_scan_waiters = 0
        self._deferred_jobs: dict[int, float] = {}
        # 本任务里已经取过评论的主帖，让位后接着做时不再重复取
        self._fetched_comment_posts: dict[int, set[tuple[int, int]]] = {}
        self._ownership_key: Optional[str] = None
        self._shutdown_task: Optional[asyncio.Task[None]] = None
        self._running_download_batch_ids: set[int] = set()
        self._download_batch_tasks: dict[int, asyncio.Task[Any]] = {}
        self._download_batch_slots: Optional[asyncio.Semaphore] = None
        # 正在收尾的卡死批次、正在等磁盘额度的批次
        self._stalled_batch_ids: set[int] = set()
        self._disk_waiting_batch_ids: set[int] = set()
        self._auto_retried_batch_ids: set[int] = set()
        self.monitor_retry_delays_sec = MONITOR_RETRY_DELAYS_SEC
        self._monitor_retry_tasks: dict[int, asyncio.Task[Any]] = {}
        # 因限流放弃过文件的批次：这次失败不自动重试，免得多发请求
        self._flood_failed_batch_ids: set[int] = set()
        self._upload_retry_tasks: dict[str, asyncio.Task[Any]] = {}
        self._retained_upload_reservations: dict[str, DiskReservation] = {}
        self._command_lock = threading.Lock()
        self._accepting_commands = False
        self._command_futures: set[concurrent.futures.Future[Any]] = set()
        self.refetch_timeout_sec = max(
            float(getattr(app, "channel_library_refetch_timeout_sec", 300.0)), 1.0
        )
        self.refetch_attempts = max(
            int(getattr(app, "channel_library_refetch_attempts", 3)), 1
        )
        self.batch_timeout_sec = max(
            float(getattr(app, "channel_library_batch_timeout_sec", 21600.0)), 60.0
        )

    def _download_operations(self) -> DownloadOperations:
        """Return explicitly injected operations or the legacy facade adapter."""

        return self.operations or get_compatibility_operations()

    def _package_reservation_bytes(self, descriptor: Any, total_bytes: int) -> int:
        """Reserve the steady-state disk window instead of the full package size.

        With cloud upload enabled and local deletion after a successful upload,
        every download worker holds at most one file on disk at a time
        (download -> upload -> delete is serial per worker), so a package's peak
        footprint is bounded by the worker count times its largest single file.
        Reserving that window lets a package whose total size exceeds the disk
        still download file by file without overflowing it.

        Falls back to the full known size when the upload/delete guarantees do
        not hold (upload disabled, zipping enabled, or Telegram forwarding), or
        when individual item sizes are unknown.
        """

        cloud = getattr(self.app, "cloud_drive_config", None)
        if cloud is None or not getattr(cloud, "enable_upload_file", False):
            return total_bytes
        if not getattr(cloud, "after_upload_file_delete", False):
            return total_bytes
        if getattr(cloud, "before_upload_file_zip", False):
            return total_bytes
        # Telegram forwarding (node.upload_telegram_chat_id) skips the cloud
        # upload/delete path entirely, so files would accumulate; channel
        # library batches never configure it, but stay conservative.
        if getattr(cloud, "upload_telegram_chat_id", None):
            return total_bytes
        max_item = int(getattr(descriptor, "max_item_size", 0) or 0)
        workers = max(1, int(getattr(self.app, "max_download_task", 1) or 1))
        if max_item <= 0:
            # Individual sizes unknown: never reserve the whole package. Fall
            # back to a bounded window so oversized packages can still stream
            # file by file instead of being rejected outright.
            return min(total_bytes, workers * GIB)
        return max(int(max_item), min(total_bytes, workers * int(max_item)))

    async def start(self) -> None:
        """Initialize recovery and start exactly one scheduler task."""

        loop = asyncio.get_running_loop()
        app_loop = getattr(self.app, "loop", loop)
        if app_loop is not loop:
            raise RuntimeError("ChannelLibraryService must start on Application.loop")
        if self.scheduler_task is not None and not self.scheduler_task.done():
            return
        self._acquire_store_ownership()
        try:
            self.owner_loop = loop
            self._download_batch_slots = asyncio.Semaphore(
                max(1, int(getattr(self.app, "max_download_task", 1) or 1))
            )
            self.store.initialize()
            self.store.recover_interrupted_jobs()
            self.dispatch_pending_batches()
            self.reconcile_channel_task_restarts()
            self.reconcile_download_batches()
            self._backfill_package_file_outcomes()
            self._wake_event = asyncio.Event()
            self._cron_wake_event = asyncio.Event()
            self._telegram_request_finished = asyncio.Event()
            self._telegram_request_finished.set()
            self._stopping = False
            self._shutdown_task = None
            self.scheduler_task = loop.create_task(
                self._run_scheduler(), name="channel-library-scheduler"
            )
            self.incremental_cron_task = loop.create_task(
                self._run_incremental_cron(),
                name="channel-library-incremental-cron",
            )
            self.schedule_pending_download_batches()
            self._resume_monitor_retries()
            with self._command_lock:
                self._accepting_commands = True
        except BaseException:
            with self._command_lock:
                self._accepting_commands = False
            owned_tasks = list(self._download_batch_tasks.values()) + list(
                self._monitor_retry_tasks.values()
            )
            if self.scheduler_task is not None:
                owned_tasks.append(self.scheduler_task)
            if self.incremental_cron_task is not None:
                owned_tasks.append(self.incremental_cron_task)
            for task in owned_tasks:
                if not task.done():
                    task.cancel()
            if owned_tasks:
                await asyncio.gather(*owned_tasks, return_exceptions=True)
            self._download_batch_tasks.clear()
            self._download_batch_slots = None
            self._release_store_ownership()
            raise

    async def stop(self) -> None:
        """Stop the scheduler without cancelling an active Telegram request."""

        with self._command_lock:
            self._accepting_commands = False
            command_futures = tuple(self._command_futures)
        cleanup = self._shutdown_task
        if cleanup is None:
            self._stopping = True
            await self.wake()
            cleanup = asyncio.get_running_loop().create_task(
                self._finish_shutdown(command_futures),
                name="channel-library-shutdown",
            )
            self._shutdown_task = cleanup
        await asyncio.shield(cleanup)

    async def _finish_shutdown(
        self, command_futures: Sequence[concurrent.futures.Future[Any]]
    ) -> None:
        """Finish scheduler shutdown independently of public stop waiters."""

        if command_futures:
            await asyncio.gather(
                *(asyncio.wrap_future(future) for future in command_futures),
                return_exceptions=True,
            )
        task = self.scheduler_task
        cron_task = self.incremental_cron_task
        try:
            if cron_task is not None and not cron_task.done():
                cron_task.cancel()
            if task is None:
                return
            if not task.done():
                if (
                    self._telegram_request_active
                    and self._telegram_request_finished is not None
                ):
                    await self._telegram_request_finished.wait()
                task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        finally:
            owned_tasks = list(self._download_batch_tasks.values()) + list(
                self._upload_retry_tasks.values()
            ) + list(self._monitor_retry_tasks.values())
            if cron_task is not None:
                owned_tasks.append(cron_task)
            for owned_task in owned_tasks:
                if not owned_task.done():
                    owned_task.cancel()
            if owned_tasks:
                await asyncio.gather(*owned_tasks, return_exceptions=True)
            self._download_batch_tasks.clear()
            self._download_batch_slots = None
            self._upload_retry_tasks.clear()
            self._monitor_retry_tasks.clear()
            self._retained_upload_reservations.clear()
            self.incremental_cron_task = None
            self._cron_wake_event = None
            if task is None or task.done():
                self._release_store_ownership()

    async def wake(self) -> None:
        """Wake the owner-loop scheduler after a persisted command."""

        if self._wake_event is not None:
            self._wake_event.set()

    def create_download_batch(
        self,
        library_id: int,
        idempotency_key: str,
        redownload: bool = False,
    ) -> dict:
        """Commit a channel snapshot before idempotently creating its Web task."""

        batch, _created = self.create_download_batch_result(
            library_id, idempotency_key, redownload=redownload
        )
        return batch

    def create_download_batch_result(
        self,
        library_id: int,
        idempotency_key: str,
        redownload: bool = False,
        download_mode: str = "full",
        package_ids: Optional[Sequence[int]] = None,
        auto_download_rule_key: Optional[str] = None,
        matched_keywords: Sequence[str] = (),
        keyword_monitor_hits: Sequence[dict[str, object]] = (),
        item_message_ids: Optional[Sequence[int]] = None,
    ) -> tuple[dict, bool]:
        """Return dispatched batch plus atomic channel-transaction creation state."""

        key = str(idempotency_key or "").strip()
        if not key:
            raise ValueError("Idempotency key is required")
        deterministic_uuid = uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"telegram-media-downloader:channel-library:{library_id}:{key}",
        )
        batch, created = self.store.create_download_batch_result(
            library_id,
            key,
            f"channel-batch-{deterministic_uuid}",
            allow_redownload=redownload,
            download_mode=download_mode,
            package_ids=package_ids,
            auto_download_rule_key=auto_download_rule_key,
            matched_keywords=matched_keywords,
            keyword_monitor_hits=keyword_monitor_hits,
            item_message_ids=item_message_ids,
        )
        return self._dispatch_download_batch_task(batch), created

    def create_download_batches_for_packages(
        self,
        package_ids: Sequence[int],
        idempotency_key: str,
        redownload: bool = False,
    ) -> list[tuple[dict, bool]]:
        """Create batches for exactly these packages without reading selection."""

        key = str(idempotency_key or "").strip()
        if not key:
            raise ValueError("Idempotency key is required")
        if len(key) > 160:
            raise ValueError("Idempotency key is too long")
        ordered_ids = list(dict.fromkeys(int(value) for value in package_ids))
        if not ordered_ids:
            raise ValueError("At least one package is required")

        groups: dict[tuple[int, int], list[int]] = {}
        for package_id in ordered_ids:
            package = self.store.get_package(package_id)
            if package is None:
                raise KeyError(f"Channel package {package_id} does not exist")
            if package["boundary_status"] != "stable":
                raise ValueError(
                    f"Channel package {package_id} is not a stable package"
                )
            library_id = int(package["library_id"])
            source_chat_id = int(
                package["source_chat_id"] or package["chat_id"]
            )
            groups.setdefault((library_id, source_chat_id), []).append(package_id)

        results = []
        for (library_id, source_chat_id), grouped_ids in groups.items():
            batch, created = self.create_download_batch_result(
                library_id,
                f"{key}:library:{library_id}:source:{source_chat_id}",
                redownload=redownload,
                package_ids=grouped_ids,
            )
            results.append((batch, created))
        return results

    def _trigger_auto_downloads(self, _library_id: int) -> list[int]:
        return self.trigger_keyword_monitors()

    def trigger_keyword_monitors(self) -> list[int]:
        """Create one chronological exact-package batch for each aggregate match."""

        package_hits: dict[tuple[int, int], dict[str, object]] = {}
        for group in self.store.list_keyword_monitor_groups():
            if not group["enabled"]:
                continue
            group_id = int(group["id"])
            candidates = self.store.list_keyword_monitor_candidates(group_id)
            # 标了「不要」的包不再自动提交；静默跳过，不每轮刷警告
            skipped = set(self.store.excluded_among(candidates))
            for package in candidates:
                package_id = int(package["id"])
                if package_id in skipped:
                    continue
                package_revision = int(package["index_revision"])
                hit = package_hits.setdefault(
                    (package_id, package_revision),
                    {
                        "package": package,
                        "monitor_hits": [],
                    },
                )
                hit["monitor_hits"].append(
                    {
                        "group_id": group_id,
                        "package_id": package_id,
                        "matched_keywords": package["matched_keywords"],
                    }
                )

        created_batch_ids = []
        ordered_hits = sorted(
            package_hits.values(),
            key=lambda value: (
                value["package"]["published_at"] or "",
                int(value["package"]["library_id"]),
                int(value["package"]["start_message_id"]),
                int(value["package"]["id"]),
            ),
        )
        for hit in ordered_hits:
            package = hit["package"]
            library_id = int(package["library_id"])
            package_id = int(package["id"])
            package_revision = int(package["index_revision"])
            # 下载过、内容又更新的包只补下新增文件，不整包重下
            incremental = package["current_download_status"] == "outdated"
            if incremental:
                key = f"keyword-monitor-incremental:{package_id}:r{package_revision}"
            else:
                key = f"keyword-monitor:{package_id}:r{package_revision}"
            try:
                batch, created = self.create_download_batch_result(
                    library_id,
                    key,
                    redownload=incremental,
                    download_mode="incremental" if incremental else "full",
                    package_ids=(package_id,),
                    keyword_monitor_hits=hit["monitor_hits"],
                )
            except NoIncrementalItemsError:
                # 只是删了媒体或改了文字，没有新文件可补；每轮扫描都会再判断一次，不刷警告
                LOGGER.debug(
                    "Keyword monitor found no new media in updated package %s",
                    package_id,
                )
                continue
            except (KeyError, ValueError) as error:
                LOGGER.warning(
                    "Keyword monitor skipped package %s in library %s: %s",
                    package_id,
                    library_id,
                    error,
                )
                continue
            if not created:
                continue
            created_batch_ids.append(int(batch["id"]))
            if self.owner_loop is not None:
                self._schedule_download_batch_owned(int(batch["id"]))
        return created_batch_ids

    def schedule_pending_download_batches(self) -> list[int]:
        """Schedule every resumable dispatched batch once in this process."""

        scheduled = []
        for batch in self.store.list_active_download_batches():
            if self._schedule_download_batch_owned(int(batch["id"])):
                scheduled.append(int(batch["id"]))
        return scheduled

    def schedule_download_batch_threadsafe(
        self, batch_id: int
    ) -> concurrent.futures.Future[bool]:
        """Wake the owner loop to run one persisted download batch."""

        return self._submit_owner_command(
            lambda: self._schedule_download_batch_command(int(batch_id))
        )

    async def _schedule_download_batch_command(self, batch_id: int) -> bool:
        return self._schedule_download_batch_owned(batch_id)

    def cancel_download_batch_threadsafe(
        self, task_id: str
    ) -> concurrent.futures.Future[bool]:
        """Cancel one persisted channel batch through its owner loop."""

        return self._submit_owner_command(
            lambda: self._cancel_download_batch_command(str(task_id))
        )

    async def _cancel_download_batch_command(self, task_id: str) -> bool:
        batch = self.store.get_download_batch_header_by_task_id(task_id)
        if batch is None:
            return False
        batch_id = int(batch["id"])
        from module.download_stat import get_active_task_nodes

        node = get_active_task_nodes().get(task_id)
        if node is not None:
            node.stop_transmission()
            self.task_store.update_task(
                task_id, status=TaskStatus.CANCELLED, error="cancelled"
            )
            return True

        upload_retry = self._upload_retry_tasks.get(task_id)
        if upload_retry is not None and not upload_retry.done():
            upload_retry.cancel()
            await asyncio.gather(upload_retry, return_exceptions=True)
            self.task_store.update_task(
                task_id, status=TaskStatus.CANCELLED, error="cancelled"
            )
            return True

        download_task = self._download_batch_tasks.get(batch_id)
        if download_task is not None and not download_task.done():
            download_task.cancel()
            await asyncio.gather(download_task, return_exceptions=True)
            self._cancel_unfinished_download_batch(batch_id)
        else:
            self._cancel_unfinished_download_batch(batch_id)
        return True

    def schedule_upload_retry_threadsafe(
        self, task_id: str
    ) -> concurrent.futures.Future[bool]:
        """Schedule an upload-only retry for one persisted channel batch."""

        return self._submit_owner_command(
            lambda: self._schedule_upload_retry_command(str(task_id))
        )

    async def _schedule_upload_retry_command(self, task_id: str) -> bool:
        batch = self.store.get_download_batch_by_task_id(task_id)
        if batch is None:
            return False
        task = self.task_store.get_task(task_id)
        if task is None or not any(
            item.status == FileStatus.UPLOAD_FAILED for item in task.files.values()
        ):
            return False
        existing = self._upload_retry_tasks.get(task_id)
        if existing is not None and not existing.done():
            return False
        self.task_store.retry_task(task_id)
        retry_task = asyncio.create_task(
            self._retry_failed_uploads(batch),
            name=f"channel-library-upload-retry-{task_id}",
        )
        self._upload_retry_tasks[task_id] = retry_task

        def discard(completed: asyncio.Task[Any]) -> None:
            if self._upload_retry_tasks.get(task_id) is completed:
                self._upload_retry_tasks.pop(task_id, None)
            if not completed.cancelled():
                try:
                    completed.exception()
                except Exception:  # pragma: no cover - defensive task callback
                    LOGGER.exception("Channel-library upload retry failed")
                if not self._stopping:
                    self._plan_monitor_retry(batch)

        retry_task.add_done_callback(discard)
        return True

    def schedule_download_retry_threadsafe(
        self, task_id: str
    ) -> concurrent.futures.Future[bool]:
        """Schedule failed package downloads from one persisted channel batch."""

        return self._submit_owner_command(
            lambda: self._schedule_download_retry_command(str(task_id))
        )

    async def _schedule_download_retry_command(self, task_id: str) -> bool:
        batch = self.store.get_download_batch_header_by_task_id(task_id)
        if batch is None:
            return False
        batch_id = int(batch["id"])
        existing = self._download_batch_tasks.get(batch_id)
        if existing is not None and not existing.done():
            return False
        task = self.task_store.get_task(task_id)
        if task is None or task.status not in {
            TaskStatus.COMPLETED_WITH_ERRORS,
            TaskStatus.FAILED,
        }:
            return False
        retried = self.store.retry_download_batch(batch_id)
        if retried is None:
            return False
        self.task_store.retry_task(task_id)
        return self._schedule_download_batch_owned(batch_id)

    def retry_keyword_monitor_failures_threadsafe(
        self, group_id: int
    ) -> concurrent.futures.Future[dict[str, int]]:
        """Retry all currently recoverable batches for one monitor group."""

        return self._submit_owner_command(
            lambda: self._retry_keyword_monitor_failures_command(int(group_id))
        )

    async def _retry_keyword_monitor_failures_command(
        self, group_id: int
    ) -> dict[str, int]:
        task_ids = self.store.list_keyword_monitor_retry_task_ids(group_id)
        scheduled_count = 0
        skipped_count = 0
        for task_id in task_ids:
            try:
                task = self.task_store.get_task(task_id)
                if task is None:
                    batch = self.store.get_download_batch_by_task_id(task_id)
                    if batch is None:
                        skipped_count += 1
                        continue
                    retried = self.store.retry_download_batch(int(batch["id"]))
                    if retried is None:
                        skipped_count += 1
                        continue
                    self._dispatch_download_batch_task(retried)
                    scheduled = self._schedule_download_batch_owned(int(retried["id"]))
                elif any(
                    item.status == FileStatus.UPLOAD_FAILED
                    for item in task.files.values()
                ):
                    scheduled = await self._schedule_upload_retry_command(task_id)
                else:
                    scheduled = await self._schedule_download_retry_command(task_id)
            except (
                Exception
            ):  # noqa: BLE001 - one bad history row must not block the rest
                LOGGER.exception(
                    "Keyword monitor retry scheduling failed for task %s", task_id
                )
                scheduled = False
            if scheduled:
                scheduled_count += 1
            else:
                skipped_count += 1
        return {
            "candidate_count": len(task_ids),
            "scheduled_count": scheduled_count,
            "skipped_count": skipped_count,
        }

    def schedule_upload_cleanup_threadsafe(
        self, task_id: str
    ) -> concurrent.futures.Future[bool]:
        """Schedule explicit removal of retained upload-failure source files."""

        return self._submit_owner_command(
            lambda: self._schedule_upload_cleanup_command(str(task_id))
        )

    async def _schedule_upload_cleanup_command(self, task_id: str) -> bool:
        batch = self.store.get_download_batch_by_task_id(task_id)
        if batch is None:
            return False
        task = self.task_store.get_task(task_id)
        if task is None or not any(
            item.status == FileStatus.UPLOAD_FAILED for item in task.files.values()
        ):
            return False
        existing = self._upload_retry_tasks.get(task_id)
        if existing is not None and not existing.done():
            return False
        cleanup_task = asyncio.create_task(
            self._cleanup_failed_uploads(batch),
            name=f"channel-library-upload-cleanup-{task_id}",
        )
        self._upload_retry_tasks[task_id] = cleanup_task

        def discard(completed: asyncio.Task[Any]) -> None:
            if self._upload_retry_tasks.get(task_id) is completed:
                self._upload_retry_tasks.pop(task_id, None)
            if not completed.cancelled():
                try:
                    completed.exception()
                except Exception:  # pragma: no cover - defensive task callback
                    LOGGER.exception("Channel-library upload cleanup failed")

        cleanup_task.add_done_callback(discard)
        return True

    async def _retry_failed_uploads(self, batch: dict) -> list[int]:
        """Retry only retained local files whose prior cloud upload failed."""

        if not getattr(self.app.cloud_drive_config, "enable_upload_file", False):
            raise RuntimeError("Cloud upload is not enabled")
        task_id = str(batch["task_id"])
        task = self.task_store.get_task(task_id)
        if task is None:
            raise KeyError(f"Task {task_id} does not exist")
        self.task_store.update_task(task_id, status=TaskStatus.UPLOADING, error="")
        retried_message_ids = []
        for file_snapshot in task.files.values():
            if file_snapshot.status != FileStatus.UPLOAD_FAILED:
                continue
            message_id = int(file_snapshot.message_id)
            file_path = file_snapshot.save_path
            if not file_path or not os.path.isfile(file_path):
                self.task_store.upsert_file(
                    task_id,
                    message_id,
                    status=FileStatus.UPLOAD_FAILED,
                    error="upload_source_missing",
                )
                continue
            self.task_store.upsert_file(
                task_id,
                message_id,
                status=FileStatus.UPLOADING,
                error="",
            )
            try:
                with defer_local_file_delete():
                    uploaded = await self.app.upload_file(file_path)
            except Exception:  # noqa: BLE001 - persist a safe retry state
                LOGGER.exception("Upload retry failed for %s", file_path)
                uploaded = False
            if uploaded:
                self.task_store.upsert_file(
                    task_id,
                    message_id,
                    status=FileStatus.UPLOADED,
                    error="",
                )
                if getattr(
                    self.app.cloud_drive_config,
                    "after_upload_file_delete",
                    False,
                ):
                    remove_uploaded_source(
                        os.path.realpath(self.app.save_path), file_path, LOGGER
                    )
                retried_message_ids.append(message_id)
            else:
                self.task_store.upsert_file(
                    task_id,
                    message_id,
                    status=FileStatus.UPLOAD_FAILED,
                    error="upload_failed",
                )

        refreshed = self.task_store.get_task(task_id)
        if refreshed is not None:
            for package in batch["packages"]:
                self._record_item_outcomes_from_files(
                    int(batch["id"]), package, refreshed.files
                )
                item_files = [
                    refreshed.files.get(
                        str(item.get("source_message_id") or item["message_id"])
                    )
                    for item in package["items"]
                ]
                if item_files and all(
                    item is not None
                    and item.status
                    in {
                        FileStatus.DOWNLOADED,
                        FileStatus.UPLOADED,
                        FileStatus.SKIPPED,
                    }
                    for item in item_files
                ):
                    self.store.finish_download_batch_package(
                        int(batch["id"]),
                        int(package["package_id"]),
                        "completed",
                    )
                    self._record_package_file_outcome(
                        task_id, int(batch["id"]), int(package["package_id"])
                    )
                    reservation = self._retained_upload_reservations.pop(
                        f"{batch['id']}:{package['package_id']}", None
                    )
                    if reservation is not None:
                        await reservation.release()
            self.task_store.complete_task(task_id)
        return retried_message_ids

    async def _cleanup_failed_uploads(self, batch: dict) -> list[int]:
        """Delete explicitly selected retained upload-failure local files only."""

        task_id = str(batch["task_id"])
        task = self.task_store.get_task(task_id)
        if task is None:
            raise KeyError(f"Task {task_id} does not exist")
        save_root = os.path.realpath(str(getattr(self.app, "save_path", ".")))
        removed_message_ids = []
        for file_snapshot in task.files.values():
            if file_snapshot.status != FileStatus.UPLOAD_FAILED:
                continue
            message_id = int(file_snapshot.message_id)
            raw_file_path = file_snapshot.save_path or ""
            file_path = os.path.realpath(raw_file_path)
            try:
                is_saved_file = (
                    bool(raw_file_path)
                    and os.path.commonpath((save_root, file_path)) == save_root
                )
            except ValueError:
                is_saved_file = False
            if not is_saved_file:
                self.task_store.upsert_file(
                    task_id,
                    message_id,
                    status=FileStatus.UPLOAD_FAILED,
                    error="upload_source_missing",
                )
                continue
            try:
                if os.path.exists(file_path):
                    os.remove(file_path)
                removed_message_ids.append(message_id)
                self.task_store.upsert_file(
                    task_id,
                    message_id,
                    status=FileStatus.UPLOAD_FAILED,
                    error="upload_source_removed",
                )
            except OSError:
                LOGGER.exception("Unable to clean retained upload source %s", file_path)
                continue

        for package in batch["packages"]:
            reservation = self._retained_upload_reservations.pop(
                f"{batch['id']}:{package['package_id']}", None
            )
            if reservation is not None:
                await reservation.release()
        self.task_store.complete_task(task_id)
        return removed_message_ids

    async def _run_download_batch_with_admission(self, batch_id: int) -> list[Any]:
        """Bound Telegram refetch and queue producers to the worker capacity."""

        slots = self._download_batch_slots
        if slots is None:
            slots = asyncio.Semaphore(
                max(1, int(getattr(self.app, "max_download_task", 1) or 1))
            )
            self._download_batch_slots = slots
        try:
            async with slots:
                return await self._run_download_batch_watched(batch_id)
        except _BatchStalled:
            LOGGER.error(
                "Channel download batch %s made no progress for %.0fs and was "
                "stopped; retry it manually",
                batch_id,
                self.batch_timeout_sec,
            )
            raise

    async def _run_download_batch_watched(self, batch_id: int) -> list[Any]:
        """运行一批；连续 batch_timeout_sec 没有任何推进才停掉，总时长不限。"""

        run = asyncio.ensure_future(self.run_download_batch(batch_id))
        try:
            loop = asyncio.get_running_loop()
            header = None
            activity: Optional[tuple] = None
            since = loop.time()
            while True:
                done, _ = await asyncio.wait(
                    {run}, timeout=min(self.batch_timeout_sec / 10, 30.0)
                )
                if done:
                    return run.result()
                header = header or self.store.get_download_batch_header(batch_id)
                if header is None:
                    continue
                try:
                    current, waiting = self._batch_activity(
                        batch_id, header["task_id"]
                    )
                except Exception:  # noqa: BLE001 - 检查出错不能打断正常下载
                    LOGGER.exception("Unable to check progress of batch %s", batch_id)
                    continue
                if waiting or current != activity:
                    activity, since = current, loop.time()
                elif loop.time() - since >= self.batch_timeout_sec:
                    break
            await self._stop_stalled_batch(batch_id, header["task_id"], run)
            raise _BatchStalled(batch_id)
        finally:
            if not run.done():
                run.cancel()
                await asyncio.gather(run, return_exceptions=True)

    def _batch_activity(self, batch_id: int, task_id: str) -> tuple[tuple, bool]:
        """返回（进度指纹，是否只是在排队或暂停）。指纹一变就说明还在推进。"""

        from module.download_stat import (
            DownloadState,
            download_progress_tracker,
            get_active_task_nodes,
            get_download_state,
        )

        # 等磁盘额度：只要还有别的批次没在等磁盘，就由它腾空间，它卡死也由它自己承担
        waiting = batch_id in self._disk_waiting_batch_ids and bool(
            self._running_download_batch_ids - self._disk_waiting_batch_ids
        )
        node = get_active_task_nodes().get(task_id)
        if node is None:
            return (), waiting
        queued = getattr(node, "queued_file_count", 0)
        # 文件都还排在别的任务后面，或用户按了暂停
        waiting = (
            waiting
            or bool(queued and not getattr(node, "worker_file_count", 0))
            or get_download_state() == DownloadState.StopDownload
        )
        return (
            # 第一个包回查完之前节点上还没有这个字段
            getattr(node, "replay_message", None),
            node.success_download_task,
            node.failed_download_task,
            node.skip_download_task,
            node.upload_success_count,
            node.total_task,
            download_progress_tracker.downloaded_total(task_id),
            tuple(
                sorted(
                    (message_id, stat.transferred)
                    for message_id, stat in node.cloud_drive_upload_stat_dict.items()
                )
            ),
        ), waiting

    async def _stop_stalled_batch(
        self, batch_id: int, task_id: str, run: asyncio.Future
    ) -> None:
        """停掉卡死批次和它手上的文件，让下载 worker 和并发名额空出来。"""

        from module.download_stat import get_active_task_nodes

        node = get_active_task_nodes().get(task_id)
        file_tasks = set(getattr(node, "file_tasks", ()))
        # 用户已经点了取消、只是收尾卡住时，仍按取消记
        if node is None or not node.is_stop_transmission:
            self._stalled_batch_ids.add(batch_id)
        if node is not None:
            node.stop_transmission()
        for file_task in file_tasks:
            file_task.cancel()
        run.cancel()
        _, pending = await asyncio.wait(file_tasks | {run}, timeout=60)
        if pending:
            LOGGER.error(
                "Stalled download batch %s still has %s unfinished tasks",
                batch_id,
                len(pending),
            )

    def _fail_stalled_download_batch(self, batch_id: int) -> None:
        """卡死批次记为可手动重试的失败；已下好的本地文件留着供重试直接上传。"""

        header = self.store.get_download_batch_header(batch_id)
        if header is None:
            return
        task_id = header["task_id"]
        drive_config = getattr(self.app, "cloud_drive_config", None)
        done_statuses = {FileStatus.UPLOADED, FileStatus.SKIPPED}
        if getattr(drive_config, "enable_upload_file", False) is not True:
            done_statuses.add(FileStatus.DOWNLOADED)
        failed = False
        for summary in self.store.list_download_batch_package_summaries(batch_id):
            if summary["status"] not in {"queued", "downloading"}:
                continue
            package_id = int(summary["package_id"])
            message_ids = [
                int(item.get("source_message_id") or item["message_id"])
                for item in self.store.get_download_batch_package_items(
                    batch_id, package_id
                )
            ]
            files = self.task_store.get_files(task_id, message_ids)
            outcomes = {}
            stalled = 0
            for message_id in message_ids:
                snapshot = files.get(str(message_id))
                status = snapshot.status if snapshot is not None else None
                outcomes[message_id] = (
                    "downloaded" if status in done_statuses else "failed"
                )
                if status in done_statuses or status == FileStatus.UPLOAD_FAILED:
                    continue
                stalled += 1
                self.task_store.upsert_file(
                    task_id,
                    message_id,
                    status=FileStatus.FAILED,
                    error=BATCH_STALLED,
                )
            done_count = list(outcomes.values()).count("downloaded")
            if done_count == len(outcomes):
                status, error = "completed", None
            elif not stalled:
                status, error = "upload_failed", "upload_failed"
            else:
                status = "completed_with_errors" if done_count else "failed"
                error = BATCH_STALLED
            failed = failed or status != "completed"
            self._record_item_outcomes(batch_id, package_id, outcomes)
            self.store.finish_download_batch_package(
                batch_id, package_id, status, last_error=error
            )
            self._record_package_file_outcome(task_id, batch_id, package_id)
        self.task_store.reconcile_task(
            task_id,
            status=TaskStatus.FAILED if failed else TaskStatus.COMPLETED,
            error=BATCH_STALLED if failed else "",
        )

    def _schedule_download_batch_owned(self, batch_id: int) -> bool:
        existing = self._download_batch_tasks.get(batch_id)
        if existing is not None and not existing.done():
            return False
        if self.owner_loop is None:
            raise RuntimeError("ChannelLibraryService is not running")
        task = self.owner_loop.create_task(
            self._run_download_batch_with_admission(batch_id),
            name=f"channel-library-download-{batch_id}",
        )
        self._download_batch_tasks[batch_id] = task

        def discard(completed: asyncio.Task[Any]) -> None:
            if self._download_batch_tasks.get(batch_id) is completed:
                self._download_batch_tasks.pop(batch_id, None)
            if not completed.cancelled():
                try:
                    completed.exception()
                except Exception:  # pragma: no cover - defensive task callback
                    LOGGER.exception("Channel-library download task failed")
                # 必须等这里才重试：任务已从表中摘除，新的一次才排得进去。
                header = self.store.get_download_batch_header(batch_id)
                if header is not None and _is_monitor_batch(header):
                    self._plan_monitor_retry(header)
                else:
                    self._auto_retry_transient_batch(batch_id)

        task.add_done_callback(discard)
        return True

    def _plan_monitor_retry(self, header: dict) -> None:
        """监控批次新发生了可能自己恢复的失败时，记下下一次重试。"""

        batch_id = int(header["id"])
        flood_failed = batch_id in self._flood_failed_batch_ids
        self._flood_failed_batch_ids.discard(batch_id)
        if self._stopping or self.owner_loop is None or flood_failed:
            return
        if not _is_monitor_batch(header):
            return
        batch = self.store.get_download_batch(batch_id)
        if batch is None or not self._is_recoverable_failure(batch):
            return
        due = self.store.plan_monitor_retry(batch_id, self.monitor_retry_delays_sec)
        if due is not None:
            self._arm_monitor_retry(batch_id, due)

    def _is_recoverable_failure(self, batch: dict) -> bool:
        """只认网络、超时这类：取消息失败，或有文件下载失败、上传失败。"""

        if batch["status"] not in RETRYABLE_DOWNLOAD_BATCH_STATUSES:
            return False
        task = self.task_store.get_task(batch["task_id"])
        if task is not None and task.status == TaskStatus.CANCELLED:
            return False
        failed = [
            package
            for package in batch["packages"]
            # 上传失败的包不在重下范围里，单独算上，只走重传
            if package["status"]
            in RETRYABLE_DOWNLOAD_ATTEMPT_STATUSES | {"upload_failed"}
        ]
        for package in failed:
            error = package.get("last_error")
            if error == "telegram_refetch_failed":
                continue
            if error not in {"download_failed", "upload_failed"} or task is None:
                return False
            wanted = (
                FileStatus.UPLOAD_FAILED
                if package["status"] == "upload_failed"
                else FileStatus.FAILED
            )
            keys = (
                str(item.get("source_message_id") or item["message_id"])
                for item in package["items"]
            )
            if not any(
                key in task.files and task.files[key].status == wanted for key in keys
            ):
                return False
        return bool(failed)

    def _resume_monitor_retries(self) -> None:
        """重启后只接着做已经记下的重试；没有记录的旧失败不动。"""

        for batch_id, due in self.store.list_pending_monitor_retries():
            self._arm_monitor_retry(batch_id, due)

    def _arm_monitor_retry(self, batch_id: int, due: float) -> None:
        existing = self._monitor_retry_tasks.get(batch_id)
        if existing is not None and not existing.done():
            return
        self._monitor_retry_tasks[batch_id] = self.owner_loop.create_task(
            self._run_monitor_retry(batch_id, due),
            name=f"channel-library-monitor-retry-{batch_id}",
        )

    async def _run_monitor_retry(self, batch_id: int, due: float) -> None:
        try:
            while True:
                # 扫描碰到的限流还没过期时一起等
                limited_until = max(
                    self._flood_until, self.store.next_rate_limit_deadline() or 0.0
                )
                wait = max(due, limited_until) - time.time()
                if wait <= 0:
                    break
                await asyncio.sleep(wait)
        finally:
            self._monitor_retry_tasks.pop(batch_id, None)
        try:
            await self._retry_monitor_batch(batch_id)
        except Exception:  # noqa: BLE001 - 一个坏批次不能影响别的
            LOGGER.exception("Keyword monitor auto retry failed for batch %s", batch_id)

    async def _retry_monitor_batch(self, batch_id: int) -> None:
        # 先记成做过：宁可少试一次，也不能超过次数
        self.store.finish_monitor_retry(batch_id)
        batch = self.store.get_download_batch(batch_id)
        if (
            batch is None
            or batch["status"] not in RETRYABLE_DOWNLOAD_BATCH_STATUSES
            or not self.store.monitor_batch_still_wanted(batch_id)
        ):
            return
        package_ids = [int(package["package_id"]) for package in batch["packages"]]
        if not self.store.without_excluded_packages(batch_id, package_ids):
            return
        task_id = str(batch["task_id"])
        task = self.task_store.get_task(task_id)
        files = list(task.files.values()) if task is not None else []
        if task is not None and task.status == TaskStatus.CANCELLED:
            return
        # 人工清掉了上传失败的本地文件，就是不要这次上传了
        if any(item.error == "upload_source_removed" for item in files):
            return
        LOGGER.warning("Keyword monitor auto retry for batch %s", batch_id)
        # 本地文件还在的上传失败只重传，不重下
        if any(
            item.status == FileStatus.UPLOAD_FAILED
            and item.save_path
            and os.path.isfile(item.save_path)
            for item in files
        ):
            if getattr(self.app.cloud_drive_config, "enable_upload_file", False):
                await self._schedule_upload_retry_command(task_id)
            return
        for package_id in package_ids:
            reservation = self._retained_upload_reservations.pop(
                f"{batch_id}:{package_id}", None
            )
            if reservation is not None:
                await reservation.release()
        if task is not None:
            await self._schedule_download_retry_command(task_id)
            return
        retried = self.store.retry_download_batch(batch_id)
        if retried is not None:
            self._dispatch_download_batch_task(retried)
            self._schedule_download_batch_owned(batch_id)

    def dispatch_pending_batches(self) -> list[dict]:
        """Replay committed outbox rows into the persistent Web task store."""

        dispatched = []
        for batch in self.store.list_pending_download_batches():
            try:
                dispatched.append(self._dispatch_download_batch_task(batch))
            except TaskIdentityConflictError:
                continue
        return dispatched

    def _dispatch_download_batch_task(self, batch: dict) -> dict:
        library = self.store.get_library(int(batch["library_id"]))
        if library is None:
            raise KeyError(f"Channel library {batch['library_id']} does not exist")
        total_count = sum(len(package["items"]) for package in batch["packages"])
        existing_task = self.task_store.get_task(batch["task_id"])
        if existing_task is not None:
            task_title = existing_task.title
        elif len(batch["packages"]) == 1:
            task_title = (
                str(batch["packages"][0].get("title") or "").strip()
                or batch["channel_title"]
            )
        else:
            task_title = f"{batch['channel_title']} / {len(batch['packages'])} packages"
        try:
            self.task_store.ensure_task(
                batch["task_id"],
                source="web",
                task_type="channel_library",
                chat_id=int(batch.get("source_chat_id") or library["chat_id"]),
                title=task_title,
                status=TaskStatus.QUEUED,
                total_count=total_count,
            )
        except TaskIdentityConflictError:
            self.store.mark_download_batch_dispatch_error(
                int(batch["id"]), "task_identity_conflict"
            )
            raise
        return self.store.mark_download_batch_dispatched(int(batch["id"]))

    def reconcile_download_batches(self) -> list[dict]:
        """Repair unfinished package summaries from durable Web task evidence."""

        reconciled: list[dict] = []
        for batch in self.store.list_active_download_batches():
            task = self.task_store.get_task(batch["task_id"])
            if task is not None and task.status not in {
                TaskStatus.COMPLETED,
                TaskStatus.COMPLETED_WITH_ERRORS,
                TaskStatus.CANCELLED,
                TaskStatus.FAILED,
            }:
                continue
            for package in batch["packages"]:
                if package["status"] not in {"queued", "downloading"}:
                    continue
                status = "failed"
                error = "download_failed"
                if task is not None and task.status == TaskStatus.CANCELLED:
                    status = "cancelled"
                    error = "cancelled"
                elif task is not None and task.status in {
                    TaskStatus.COMPLETED,
                    TaskStatus.COMPLETED_WITH_ERRORS,
                }:
                    item_files = [
                        task.files.get(
                            str(item.get("source_message_id") or item["message_id"])
                        )
                        for item in package["items"]
                    ]
                    file_statuses = {
                        item.status for item in item_files if item is not None
                    }
                    if len(item_files) == len(package["items"]) and all(
                        item is not None
                        and item.status in {FileStatus.DOWNLOADED, FileStatus.UPLOADED}
                        for item in item_files
                    ):
                        status = "completed"
                        error = None
                    elif FileStatus.UPLOAD_FAILED in file_statuses:
                        status = "upload_failed"
                        error = "upload_failed"
                    elif file_statuses & {
                        FileStatus.DOWNLOADED,
                        FileStatus.UPLOADED,
                    }:
                        status = "completed_with_errors"
                        error = "download_failed"
                    else:
                        error = "download_failed"
                elif task is not None:
                    error = "download_failed"
                if status != "cancelled":
                    self._record_item_outcomes_from_files(
                        int(batch["id"]),
                        package,
                        task.files if task is not None else {},
                    )
                self.store.finish_download_batch_package(
                    int(batch["id"]),
                    int(package["package_id"]),
                    status,
                    last_error=error,
                )
            refreshed = self.store.get_download_batch(int(batch["id"]))
            if refreshed is not None:
                reconciled.append(refreshed)
        return reconciled

    def reconcile_channel_task_restarts(self) -> list[str]:
        """Normalize persisted channel tasks against their durable batch state."""

        reconciled = []
        for task in self.task_store.tasks():
            if task.task_type != "channel_library" or task.status in {
                TaskStatus.COMPLETED,
                TaskStatus.COMPLETED_WITH_ERRORS,
                TaskStatus.CANCELLED,
                TaskStatus.FAILED,
            }:
                continue
            batch = self.store.get_download_batch_header_by_task_id(task.task_id)
            if batch is None:
                self.task_store.reconcile_task(
                    task.task_id,
                    status=TaskStatus.FAILED,
                    error=RESTART_INTERRUPTED_ERROR,
                    needs_confirmation=False,
                )
            elif batch["status"] in {"queued", "downloading"}:
                self.task_store.reconcile_task(
                    task.task_id,
                    status=TaskStatus.QUEUED,
                    error="",
                    needs_confirmation=False,
                )
            elif batch["status"] == "cancelled":
                self.task_store.reconcile_task(
                    task.task_id,
                    status=TaskStatus.CANCELLED,
                    error="cancelled",
                    needs_confirmation=False,
                )
            elif batch["status"] == "completed":
                self.task_store.update_task(task.task_id, error="")
                self.task_store.complete_task(task.task_id)
            elif any(
                item.status in {FileStatus.FAILED, FileStatus.UPLOAD_FAILED}
                for item in task.files.values()
            ):
                self.task_store.update_task(task.task_id, error="")
                self.task_store.complete_task(task.task_id)
            else:
                self.task_store.reconcile_task(
                    task.task_id,
                    status=TaskStatus.FAILED,
                    error=batch.get("last_error") or RESTART_INTERRUPTED_ERROR,
                    needs_confirmation=False,
                )
            reconciled.append(task.task_id)
        return reconciled

    async def run_download_batch(self, batch_id: int) -> list[Any]:
        """Claim and run one batch exactly once on this service owner loop."""

        batch_id = int(batch_id)
        runner_key = (str(self.store.path.resolve()), batch_id)
        with _DOWNLOAD_BATCH_RUNNER_LOCK:
            if runner_key in _DOWNLOAD_BATCH_RUNNERS:
                raise RuntimeError(f"Download batch {batch_id} is already running")
            _DOWNLOAD_BATCH_RUNNERS.add(runner_key)
        self._running_download_batch_ids.add(batch_id)
        try:
            self.store.prepare_download_batch_for_run(batch_id)
            header = self.store.get_download_batch_header(batch_id)
            if header is not None:
                self.task_store.reconcile_task(
                    header["task_id"], status=TaskStatus.QUEUED, error=""
                )
            return await self._run_download_batch_owned(batch_id)
        except asyncio.CancelledError:
            if self._stopping:
                self._requeue_interrupted_download_batch(batch_id)
            elif batch_id in self._stalled_batch_ids:
                self._fail_stalled_download_batch(batch_id)
            else:
                self._cancel_unfinished_download_batch(batch_id)
            raise
        finally:
            self._running_download_batch_ids.discard(batch_id)
            self._stalled_batch_ids.discard(batch_id)
            with _DOWNLOAD_BATCH_RUNNER_LOCK:
                _DOWNLOAD_BATCH_RUNNERS.discard(runner_key)

    def _requeue_interrupted_download_batch(self, batch_id: int) -> None:
        """Keep shutdown-interrupted work resumable for the next process."""

        header = self.store.get_download_batch_header(batch_id)
        if header is None or header["status"] not in {"queued", "downloading"}:
            return
        self.store.prepare_download_batch_for_run(batch_id)
        self.task_store.reconcile_task(
            header["task_id"], status=TaskStatus.QUEUED, error=""
        )

    def _cleanup_package_local_files(self, batch: dict, package_id: int) -> None:
        """Remove downloaded-but-unuploaded local files for a failed package.

        Cancelled and download-failed packages otherwise leave their partially
        downloaded files on disk forever. Upload-failed files are intentionally
        kept for a later upload-only retry, so this only runs for terminal
        states that can never be resumed from local data.
        """

        save_root = os.path.realpath(str(getattr(self.app, "save_path", ".")))
        task = self.task_store.get_task(str(batch["task_id"]))
        if task is None:
            return
        for item in self.store.get_download_batch_package_items(
            int(batch["id"]), package_id
        ):
            message_key = str(item.get("source_message_id") or item["message_id"])
            file_snapshot = task.files.get(message_key)
            if file_snapshot is None:
                continue
            raw_path = file_snapshot.save_path or ""
            if not raw_path:
                continue
            file_path = os.path.realpath(raw_path)
            try:
                inside = os.path.commonpath((save_root, file_path)) == save_root
            except ValueError:
                inside = False
            if not inside:
                continue
            if os.path.exists(file_path):
                try:
                    os.remove(file_path)
                except OSError:
                    LOGGER.exception(
                        "Unable to remove failed package file %s", file_path
                    )

    def _package_file_outcome(
        self, task_id: str, batch_id: int, package_id: int
    ) -> dict:
        """Summarize where one package's files landed and how they ended."""

        save_root = os.path.realpath(str(getattr(self.app, "save_path", ".")))
        keys = [
            str(item.get("source_message_id") or item["message_id"])
            for item in self.store.get_download_batch_package_items(
                batch_id, package_id
            )
        ]
        directories = set()
        success = uploaded = failed = 0
        for file_snapshot in self.task_store.get_files(task_id, keys).values():
            status = file_snapshot.status
            if status in {
                FileStatus.DOWNLOADED,
                FileStatus.UPLOADED,
                FileStatus.SKIPPED,
            }:
                success += 1
            if status == FileStatus.UPLOADED:
                uploaded += 1
            if status in {FileStatus.FAILED, FileStatus.UPLOAD_FAILED}:
                failed += 1
            raw_path = file_snapshot.save_path or ""
            if not raw_path or status == FileStatus.FAILED:
                continue
            directory = os.path.dirname(os.path.realpath(raw_path))
            try:
                inside = os.path.commonpath((save_root, directory)) == save_root
            except ValueError:
                inside = False
            if inside:
                directories.add(os.path.relpath(directory, save_root))
        saved_dir = None
        if directories:
            saved_dir = (
                next(iter(directories))
                if len(directories) == 1
                else os.path.commonpath(sorted(directories))
            )
            if saved_dir == ".":
                saved_dir = ""
        return {
            "saved_dir": saved_dir,
            "success_file_count": success,
            "uploaded_file_count": uploaded,
            "failed_file_count": failed,
        }

    def _record_package_file_outcome(
        self, task_id: Any, batch_id: int, package_id: int
    ) -> None:
        """Persist a package's destination so it outlives pruned task history.

        This is bookkeeping for the package page only; it must never fail the
        download that it describes.
        """

        try:
            if not self.task_store.has_task(task_id):
                return
            self.store.record_download_batch_package_files(
                int(batch_id),
                int(package_id),
                **self._package_file_outcome(
                    str(task_id), int(batch_id), int(package_id)
                ),
            )
        except Exception:  # pylint: disable=broad-except
            LOGGER.exception(
                "Unable to record file outcome for package %s in batch %s",
                package_id,
                batch_id,
            )

    def _record_item_outcomes(
        self, batch_id: int, package_id: int, outcomes: dict[int, str]
    ) -> None:
        """记下每个文件的结果；记不下来只写日志，不影响下载收尾。"""

        try:
            self.store.record_download_batch_item_outcomes(
                batch_id, package_id, outcomes
            )
        except Exception:  # pylint: disable=broad-except
            LOGGER.exception(
                "Unable to record item outcomes for package %s in batch %s",
                package_id,
                batch_id,
            )

    def _record_item_outcomes_from_files(
        self, batch_id: int, package: dict, files: dict[str, Any]
    ) -> None:
        """没有下载回调时，按任务里留下的文件状态补记结果。"""

        arrived = {FileStatus.DOWNLOADED, FileStatus.UPLOADED, FileStatus.SKIPPED}
        outcomes = {}
        for item in package["items"]:
            key = item.get("source_message_id") or item["message_id"]
            snapshot = files.get(str(key))
            outcomes[int(key)] = (
                "downloaded"
                if snapshot is not None and snapshot.status in arrived
                else "failed"
            )
        self._record_item_outcomes(batch_id, int(package["package_id"]), outcomes)

    def _backfill_package_file_outcomes(self) -> int:
        """Record destinations for finished attempts whose task is still kept."""

        recorded = 0
        try:
            for row in self.store.list_download_batch_packages_missing_files():
                if not self.task_store.has_task(row["task_id"]):
                    continue
                self._record_package_file_outcome(
                    row["task_id"], row["batch_id"], row["package_id"]
                )
                recorded += 1
        except Exception:  # pylint: disable=broad-except
            LOGGER.exception("Unable to backfill package file outcomes")
        if recorded:
            LOGGER.info("Backfilled file outcomes for %s package attempts", recorded)
        return recorded

    def _cancel_unfinished_download_batch(self, batch_id: int) -> None:
        header = self.store.get_download_batch_header(batch_id)
        if header is None:
            return
        for summary in self.store.list_download_batch_package_summaries(batch_id):
            if summary["status"] in {"queued", "downloading"}:
                self._cleanup_package_local_files(header, int(summary["package_id"]))
                self.store.finish_download_batch_package(
                    batch_id,
                    int(summary["package_id"]),
                    "cancelled",
                    last_error="cancelled",
                )
        self.task_store.update_task(
            header["task_id"], status=TaskStatus.CANCELLED, error="cancelled"
        )

    async def _refetch_package_messages(
        self, descriptor: Any, message_ids: list[int]
    ) -> Optional[list[Any]]:
        """Refetch one package's messages in requests Telegram can answer.

        Telegram silently ignores ids past the first 200 of one request, which
        used to mark the rest of every larger package as not found. Returns
        ``None`` when any chunk could not be fetched, so a partial answer is
        never mistaken for deleted messages.
        """

        messages: list[Any] = []
        for start in range(0, len(message_ids), TELEGRAM_GET_MESSAGES_LIMIT):
            chunk = await self._refetch_message_chunk(
                descriptor, message_ids[start : start + TELEGRAM_GET_MESSAGES_LIMIT]
            )
            if chunk is None:
                return None
            messages.extend(normalize_messages(chunk))
        return messages

    async def _refetch_message_chunk(
        self, descriptor: Any, message_ids: list[int]
    ) -> Optional[Any]:
        """Refetch one request's messages, retrying across a connection blip.

        Returns the raw messages, or ``None`` when every attempt failed. A
        single timeout used to abort the whole batch; a short Telegram outage
        then wiped out every package that happened to start during it, so the
        failure is now retried and, if it persists, contained to this package.
        """

        for attempt in range(1, self.refetch_attempts + 1):
            try:
                async with self.gate.download_permit():
                    return await asyncio.wait_for(
                        self.client.get_messages(
                            int(descriptor.source_chat_id), message_ids
                        ),
                        timeout=self.refetch_timeout_sec,
                    )
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError:
                LOGGER.error(
                    "Telegram refetch timed out for package %s after %.0fs "
                    "(attempt %d/%d)",
                    descriptor.package_id,
                    self.refetch_timeout_sec,
                    attempt,
                    self.refetch_attempts,
                )
            except Exception as error:  # noqa: BLE001 - contained to one package
                LOGGER.exception(
                    "Telegram refetch failed for channel package %s "
                    "(attempt %d/%d)",
                    descriptor.package_id,
                    attempt,
                    self.refetch_attempts,
                )
                if _is_channel_unavailable(error):
                    # 频道不可访问不是瞬时故障，直接放弃剩余重试
                    descriptor.refetch_error = CHANNEL_UNAVAILABLE_ERROR
                    return None
            if attempt < self.refetch_attempts:
                await self.sleep(REFETCH_RETRY_BACKOFF_SEC * attempt)
        return None

    def _label_failed_files(
        self, task_id: Any, batch_id: int, package_id: int, error_code: str
    ) -> None:
        """给没有原因的失败文件补上包级错误码，便于 Web 和外部集成展示。"""

        task = self.task_store.get_task(task_id)
        if task is None:
            return
        for item in self.store.get_download_batch_package_items(batch_id, package_id):
            message_id = str(item.get("source_message_id") or item["message_id"])
            file_snapshot = task.files.get(message_id)
            if (
                file_snapshot is None
                or file_snapshot.status != FileStatus.FAILED
                or file_snapshot.error
            ):
                continue
            self.task_store.upsert_file(task_id, message_id, error=error_code)

    def _auto_retry_transient_batch(self, batch_id: int) -> bool:
        """Requeue one batch that a transient Telegram fault knocked out.

        Only ever fires once per batch per process: a genuinely broken batch
        must not spin through the download slots forever.
        """

        if self._stopping or self.owner_loop is None:
            return False
        if batch_id in self._auto_retried_batch_ids:
            return False
        batch = self.store.get_download_batch(batch_id)
        if batch is None or batch["status"] not in RETRYABLE_DOWNLOAD_BATCH_STATUSES:
            return False
        # 批次表不记录失败原因，逐个包看。只有当所有可重试的包都是因为
        # 网络瞬时故障才重试；掺了磁盘容量、内容缺失等原因就不碰。
        errors = {
            str(package.get("last_error") or "")
            for package in batch["packages"]
            if package["status"] in RETRYABLE_DOWNLOAD_ATTEMPT_STATUSES
        }
        if not errors or not errors <= TRANSIENT_DOWNLOAD_ERROR_CODES:
            return False
        try:
            retried = self.store.retry_download_batch(batch_id)
        except KeyError:
            return False
        if retried is None:
            return False
        self._auto_retried_batch_ids.add(batch_id)
        LOGGER.warning(
            "Auto-retrying channel download batch %s after transient errors %s",
            batch_id,
            sorted(errors),
        )
        return self._schedule_download_batch_owned(batch_id)

    async def _run_download_batch_owned(self, batch_id: int) -> list[Any]:
        """Serially download one committed immutable batch snapshot.

        Each package is materialized (its item snapshots loaded and its Telegram
        messages refetched) immediately before its own download and released
        afterwards, so a large batch never holds every package's messages in
        memory at once.
        """

        from module.app import TaskNode
        from module.comment_workflow import (
            MessagePackagePlan,
            PackageMediaItem,
            build_size_summary,
            summarize_comments,
        )
        from module.prescan_workflow import PrescanPackage

        batch = self.store.get_download_batch_header(batch_id)
        if batch is None:
            raise KeyError(f"Download batch {batch_id} does not exist")
        library = self.store.get_library(int(batch["library_id"]))
        if library is None:
            raise KeyError(f"Channel library {batch['library_id']} does not exist")

        descriptors = []
        attempt_packages = {}
        attempt_errors: dict[str, Optional[str]] = {}
        reservations: dict[str, DiskReservation] = {}
        for summary in self.store.list_download_batch_package_summaries(batch_id):
            if summary["status"] not in {"queued", "downloading"}:
                continue
            if int(summary.get("unknown_size_count") or 0) > 0:
                self.store.finish_download_batch_package(
                    batch_id,
                    int(summary["package_id"]),
                    "failed",
                    last_error="unknown_package_size",
                )
                for item in self.store.get_download_batch_package_items(
                    batch_id, int(summary["package_id"])
                ):
                    self.task_store.upsert_file(
                        batch["task_id"],
                        item.get("source_message_id") or item["message_id"],
                        status=FileStatus.FAILED,
                        error="unknown_package_size",
                    )
                continue
            attempt_id = f"{batch_id}:{int(summary['package_id'])}"
            descriptor = SimpleNamespace(
                package_id=int(summary["package_id"]),
                package_revision=int(summary["package_revision"]),
                title=summary["title"],
                start_message_id=int(summary["start_message_id"]),
                end_message_id=int(summary["end_message_id"]),
                known_total_size=int(summary["known_total_size"]),
                max_item_size=int(summary.get("max_item_size") or 0),
                package_kind=summary.get("package_kind", "channel"),
                source_chat_id=int(
                    summary.get("source_chat_id")
                    or batch.get("source_chat_id")
                    or library["chat_id"]
                ),
                source_post_id=summary.get("source_post_id"),
                attempt_id=attempt_id,
            )
            descriptors.append(descriptor)
            attempt_packages[attempt_id] = descriptor.package_id

        node = TaskNode(
            chat_id=int(batch.get("source_chat_id") or library["chat_id"]),
            bot=None,
            task_id=batch["task_id"],
        )
        node.client = self.client
        node.preserve_task_identity = True
        node.completed_file_skip_message_ids = set()
        # 开了「上传后删本地」时，本地还留着的完整文件就是没传上去的（重启打断、上次失败），
        # 要直接上传；没开时已传过的也会留在本地，不能据此重传。
        drive_config = getattr(self.app, "cloud_drive_config", None)
        node.upload_existing_files = bool(batch.get("item_scoped")) or (
            getattr(drive_config, "enable_upload_file", False) is True
            and bool(getattr(drive_config, "after_upload_file_delete", False))
        )

        async def prepare_package(descriptor: Any) -> Any:
            item_snapshots = self.store.get_download_batch_package_items(
                batch_id, descriptor.package_id
            )
            message_ids = [
                int(item.get("source_message_id") or item["message_id"])
                for item in item_snapshots
            ]
            fetch_error: Optional[str] = None
            raw_messages = await self._refetch_package_messages(
                descriptor, message_ids
            )
            if raw_messages is None:
                raw_messages = []
                fetch_error = (
                    getattr(descriptor, "refetch_error", None)
                    or "telegram_refetch_failed"
                )
                if fetch_error == CHANNEL_UNAVAILABLE_ERROR:
                    self.store.set_source_error(
                        int(batch["library_id"]),
                        int(descriptor.source_chat_id),
                        fetch_error,
                    )
            else:
                self.store.clear_source_error(
                    int(batch["library_id"]), int(descriptor.source_chat_id)
                )
            found_by_id = {
                int(message.id): message
                for message in normalize_messages(raw_messages)
                if message is not None and getattr(message, "id", None) is not None
            }
            media_items = []
            failed_message_ids = []
            # 这个任务里已经传上云盘的文件（续跑、重试时）不再重下
            uploaded = set()
            if getattr(drive_config, "enable_upload_file", False) is True:
                uploaded = {
                    int(key)
                    for key, snapshot in self.task_store.get_files(
                        batch["task_id"], message_ids
                    ).items()
                    if snapshot.status == FileStatus.UPLOADED
                }
                node.completed_file_skip_message_ids.update(uploaded)
            for item_snapshot in item_snapshots:
                message_id = int(
                    item_snapshot.get("source_message_id")
                    or item_snapshot["message_id"]
                )
                if message_id in uploaded:
                    continue
                message = found_by_id.get(message_id)
                if message is None or getattr(message, "empty", False):
                    failed_message_ids.append(message_id)
                    continue
                media_items.append(
                    PackageMediaItem(
                        message=message,
                        media_type=item_snapshot["media_type"],
                        caption_for_naming=item_snapshot["caption_for_naming"],
                        original_caption=item_snapshot["original_caption"],
                        inherited_caption=_snapshot_bool(
                            item_snapshot["inherited_caption"]
                        ),
                    )
                )
            messages = [item.message for item in media_items]
            package_plan = MessagePackagePlan(
                items=media_items,
                package_title=descriptor.title,
                summary=summarize_comments(messages),
                size_summary=build_size_summary(messages),
            )
            package = PrescanPackage(
                package_id=descriptor.package_id,
                title=descriptor.title,
                start_message_id=descriptor.start_message_id,
                end_message_id=descriptor.end_message_id,
                items=media_items,
                package_plan=package_plan,
                messages=messages,
                failed_message_ids=failed_message_ids,
                expected_message_ids=message_ids,
            )
            package.package_revision = descriptor.package_revision
            package.attempt_id = descriptor.attempt_id
            package.package_kind = descriptor.package_kind
            package.source_post_id = descriptor.source_post_id
            package.sort_message_id = (
                int(descriptor.source_post_id)
                if descriptor.source_post_id is not None
                else descriptor.start_message_id
            )
            package.not_found_message_ids = (
                set(failed_message_ids) if fetch_error is None else set()
            )
            package.fetch_error = fetch_error
            attempt_errors[descriptor.attempt_id] = fetch_error
            return package

        def fail_package_for_disk_capacity(descriptor: Any, _package: Any) -> None:
            """让这个包失败并放行队列，而不是让它无限期占住下载位。"""

            descriptor.skip_download = True
            _package.skip_download = True
            self.store.finish_download_batch_package(
                batch_id,
                attempt_packages[descriptor.attempt_id],
                "failed",
                last_error=PACKAGE_EXCEEDS_DISK_CAPACITY,
            )
            self.task_store.update_task(
                batch["task_id"],
                status=TaskStatus.QUEUED,
                error="",
            )

        async def on_package_started(attempt_id: Any, _package: Any) -> None:
            descriptor = next(
                item for item in descriptors if item.attempt_id == attempt_id
            )
            required_bytes = int(descriptor.known_total_size or 0)
            reservation_bytes = self._package_reservation_bytes(
                descriptor, required_bytes
            )
            try:
                snapshot = await self.disk_admission.snapshot()
                settled_free_bytes = snapshot.free_bytes + snapshot.reserved_bytes
                single_file_window = int(
                    getattr(descriptor, "max_item_size", 0) or 0
                )
                if single_file_window <= 0:
                    single_file_window = min(
                        int(descriptor.known_total_size or 0),
                        max(
                            1,
                            int(getattr(self.app, "max_download_task", 1) or 1),
                        )
                        * GIB,
                    )
                if (
                    single_file_window + snapshot.minimum_free_bytes
                    > settled_free_bytes
                ):
                    # Even the smallest useful window (one file plus the
                    # safety margin) can never fit on the current disk. The
                    # FIFO admission would otherwise hold a download slot
                    # forever and block every later package, so fail it now
                    # and keep going.
                    LOGGER.warning(
                        "Package %s (%s) single-file window %.1f GiB + "
                        "minimum-free %.1f GiB cannot fit in %.1f GiB; "
                        "failing with %s to keep the queue moving",
                        descriptor.package_id,
                        descriptor.title,
                        single_file_window / GIB,
                        snapshot.minimum_free_bytes / GIB,
                        settled_free_bytes / GIB,
                        PACKAGE_EXCEEDS_DISK_CAPACITY,
                    )
                    fail_package_for_disk_capacity(descriptor, _package)
                    return
            except Exception:  # pragma: no cover - defensive fallback
                LOGGER.exception(
                    "Disk capacity check failed for package %s; falling back "
                    "to FIFO admission",
                    descriptor.package_id,
                )
            self.task_store.update_task(
                batch["task_id"],
                status=TaskStatus.QUEUED,
                error="waiting_for_disk_space",
            )
            try:
                self._disk_waiting_batch_ids.add(batch_id)
                try:
                    reservation = await self.disk_admission.acquire(
                        str(attempt_id), reservation_bytes
                    )
                finally:
                    self._disk_waiting_batch_ids.discard(batch_id)
            except DiskCapacityExceededError:
                # 事前检查用的是单文件窗口，实际预留的是整包窗口，两者不一致时
                # 事前检查会放行一个永远排不上队的包。这里兜住，只让这个包失败。
                LOGGER.warning(
                    "Package %s (%s) reservation %.1f GiB never fit the disk; "
                    "failing with %s to keep the queue moving",
                    descriptor.package_id,
                    descriptor.title,
                    reservation_bytes / GIB,
                    PACKAGE_EXCEEDS_DISK_CAPACITY,
                )
                fail_package_for_disk_capacity(descriptor, _package)
                return
            reservations[str(attempt_id)] = reservation
            self.store.mark_download_batch_package_started(
                batch_id, attempt_packages[attempt_id]
            )
            self.task_store.update_task(batch["task_id"], error="")

        async def on_package_finished(
            attempt_id: Any, message_results: dict[int, Any]
        ) -> None:
            status = "failed"
            try:
                statuses = {result.status for result in message_results.values()}
                completed_statuses = {"completed", "completed_file_skip"}
                if statuses and statuses <= completed_statuses:
                    status = "completed"
                elif "upload_failed" in statuses:
                    status = "upload_failed"
                elif statuses & completed_statuses:
                    status = "completed_with_errors"
                elif "not_found" in statuses:
                    status = "not_found"
                elif "failed" in statuses:
                    status = "failed"
                elif "cancelled" in statuses:
                    status = "cancelled"
                else:
                    status = "failed"
                descriptor = next(
                    item for item in descriptors if item.attempt_id == attempt_id
                )
                if getattr(descriptor, "skip_download", False):
                    last_error = PACKAGE_EXCEEDS_DISK_CAPACITY
                    self._cleanup_package_local_files(
                        batch, attempt_packages[attempt_id]
                    )
                    for item in self.store.get_download_batch_package_items(
                        batch_id, attempt_packages[attempt_id]
                    ):
                        self.task_store.upsert_file(
                            batch["task_id"],
                            item.get("source_message_id") or item["message_id"],
                            status=FileStatus.FAILED,
                            error=PACKAGE_EXCEEDS_DISK_CAPACITY,
                        )
                elif attempt_errors.get(attempt_id):
                    last_error = attempt_errors[attempt_id]
                    self._cleanup_package_local_files(
                        batch, attempt_packages[attempt_id]
                    )
                else:
                    if set(
                        getattr(node, "flood_gave_up_message_ids", ())
                    ) & set(message_results):
                        self._flood_failed_batch_ids.add(batch_id)
                    last_error = _package_error_code(status)
                    if status in {"failed", "not_found"}:
                        self._cleanup_package_local_files(
                            batch, attempt_packages[attempt_id]
                        )
                # 取消息本身失败时不能说源已删：那只是这次没取到
                missing = "failed" if attempt_errors.get(attempt_id) else "not_found"
                self._record_item_outcomes(
                    batch_id,
                    attempt_packages[attempt_id],
                    {
                        message_id: (
                            "downloaded"
                            if result.status in completed_statuses
                            else missing if result.status == "not_found" else "failed"
                        )
                        for message_id, result in message_results.items()
                    },
                )
                self.store.finish_download_batch_package(
                    batch_id,
                    attempt_packages[attempt_id],
                    status,
                    last_error=last_error,
                )
                self._record_package_file_outcome(
                    batch["task_id"], batch_id, attempt_packages[attempt_id]
                )
                if last_error:
                    self._label_failed_files(
                        batch["task_id"],
                        batch_id,
                        attempt_packages[attempt_id],
                        last_error,
                    )
            finally:
                reservation = reservations.pop(str(attempt_id), None)
                if reservation is not None:
                    if status == "upload_failed":
                        self._retained_upload_reservations[str(attempt_id)] = (
                            reservation
                        )
                    else:
                        await reservation.release()

        if not descriptors:
            self.task_store.complete_task(batch["task_id"])
            return []

        try:
            results = await self._download_operations().download_prescan_packages(
                descriptors,
                channel=batch["channel_title"],
                parent_node=node,
                selected_package_ids={
                    descriptor.package_id for descriptor in descriptors
                },
                on_package_started=on_package_started,
                on_package_finished=on_package_finished,
                prepare_package=prepare_package,
            )
        except Exception as error:
            error_code = (
                "callback_failed"
                if isinstance(error, PackageCallbackError)
                else "download_failed"
            )
            LOGGER.exception("Channel package batch download failed")
            for summary in self.store.list_download_batch_package_summaries(batch_id):
                if summary["status"] in {"queued", "downloading"}:
                    self._cleanup_package_local_files(
                        batch, int(summary["package_id"])
                    )
                    self.store.finish_download_batch_package(
                        batch_id,
                        int(summary["package_id"]),
                        "failed",
                        last_error=error_code,
                    )
            self.task_store.update_task(
                batch["task_id"], status=TaskStatus.FAILED, error=error_code
            )
            raise
        finally:
            for reservation in reservations.values():
                await reservation.release()
            reservations.clear()
        completed_package_ids = {result.package_id for result in results}
        remaining_status = "cancelled" if node.is_stop_transmission else "failed"
        for descriptor in descriptors:
            if descriptor.package_id in completed_package_ids:
                continue
            self.store.finish_download_batch_package(
                batch_id,
                descriptor.package_id,
                remaining_status,
                last_error=(
                    "cancelled"
                    if remaining_status == "cancelled"
                    else "download_failed"
                ),
            )
        if node.is_stop_transmission:
            self.task_store.reconcile_task(
                batch["task_id"], status=TaskStatus.CANCELLED, error="cancelled"
            )
        return results

    def _wake_threadsafe(self) -> None:
        if self.owner_loop is None or self._wake_event is None:
            return
        self.owner_loop.call_soon_threadsafe(self._wake_event.set)

    async def _run_scheduler(self) -> None:
        """Claim and execute persisted jobs one at a time."""

        while not self._stopping:
            self.store.recover_interrupted_jobs()
            job = self.store.claim_next_job(exclude_ids=await self._deferred_job_ids())
            if job is not None:
                try:
                    await self._run_job(job)
                except asyncio.CancelledError:
                    raise
                except Exception:  # pragma: no cover - last-resort scheduler guard
                    LOGGER.exception(
                        "Channel-library scheduler job failed unexpectedly"
                    )
                    current = self.store.get_job(job["id"])
                    if current is not None and current["status"] == "running":
                        self.store.transition_job(
                            job["id"], "failed", last_error="internal scheduler error"
                        )
                continue
            await self._wait_for_work()

    async def _wait_for_work(self) -> None:
        if self._wake_event is None:
            return
        self._wake_event.clear()
        timeouts = [until - self.clock() for until in self._deferred_jobs.values()]
        deadline = self.store.next_rate_limit_deadline()
        if deadline is not None:
            timeouts.append(deadline - time.time())
        if not timeouts:
            await self._wake_event.wait()
            return
        timeout = max(0.0, min(timeouts))
        try:
            await asyncio.wait_for(self._wake_event.wait(), timeout)
        except asyncio.TimeoutError:
            pass

    async def _deferred_job_ids(self) -> tuple[int, ...]:
        """发布被推迟的任务；下载停了或等够一个间隔就放回来。"""

        if not await self.gate.has_download_activity():
            self._deferred_jobs.clear()
        now = self.clock()
        self._deferred_jobs = {
            job_id: until
            for job_id, until in self._deferred_jobs.items()
            if until > now
        }
        return tuple(self._deferred_jobs)

    def _hold_download_scans(self, flood_seconds: float = 0.0) -> None:
        """遇到限流：清掉剩下的插队额度，限流期间和之后一个间隔内不再插队。"""

        self._flood_until = max(self._flood_until, time.time() + flood_seconds)
        self._scan_requests_left = 0
        self._next_scan_window_at = self.clock() + self.download_scan_interval_sec

    def _download_scan_delay(self) -> float:
        """下载在跑时，还要等几秒才能插一个扫描请求；0 表示现在可以。"""

        flood = max(
            self._flood_until, self.store.next_rate_limit_deadline() or 0.0
        ) - time.time()
        if flood > 0:
            self._scan_requests_left = 0
            return flood
        if self._scan_requests_left <= 0:
            now = self.clock()
            if self._next_scan_window_at is None:
                self._next_scan_window_at = now + self.download_scan_interval_sec
            if now < self._next_scan_window_at:
                return self._next_scan_window_at - now
            self._scan_requests_left = self.download_scan_requests
            self._next_scan_window_at = now + self.download_scan_interval_sec
        return 0.0

    async def _wait_downloads_idle_for(self, seconds: float) -> None:
        # 最多睡 1 秒就返回，调用方循环检查停机和新排进来的任务
        try:
            await asyncio.wait_for(
                self.gate.wait_until_downloads_idle(), min(seconds, 1.0)
            )
        except asyncio.TimeoutError:
            pass

    async def _acquire_scan_turn(self, wait: bool) -> Any:
        """取一次扫描请求的名额。

        没有下载时和以前一样独占（新下载等这个请求结束）；下载在跑时按插队
        额度放行，且不挡下载。轮不到时 wait=False 抛 _ScanTurnUnavailable。
        """

        while True:
            if not await self.gate.has_download_activity():
                permit = await self.gate.acquire_scan_if_idle()
                if permit is not None:
                    return permit
                continue
            delay = self._download_scan_delay()
            if delay <= 0:
                self._scan_requests_left -= 1
                return await self.gate.acquire_scan(during_downloads=True)
            if not wait or self._stopping:
                raise _ScanTurnUnavailable
            self._priority_scan_waiters += 1
            try:
                await self._wait_downloads_idle_for(delay)
            finally:
                self._priority_scan_waiters -= 1

    @asynccontextmanager
    async def _scan_slot(self, *, wait: bool = False):
        permit = await self._acquire_scan_turn(wait)
        started = self.clock()
        try:
            yield
        except errors.FloodWait as error:
            self._hold_download_scans(float(error.value or 0))
            raise
        finally:
            permit.release()
            # Pyrogram 会在请求内部自己等限流，只能从耗时看出来
            if self.clock() - started >= SLOW_REQUEST_WARNING_SEC:
                self._hold_download_scans()

    async def _park_for_downloads(self, job_id: int) -> None:
        """没轮到插队：任务记为让位下载，等到轮到了再放回队列。"""

        job = self._get_required_job(job_id)
        if job["status"] != "running" or self.store.consume_job_control(job_id):
            return
        self.store.transition_job(job_id, "auto_paused_download")
        full = job["kind"] == "full"
        while not self._stopping:
            if not await self.gate.has_download_activity():
                break
            # 全量重扫给增量让路：有增量排着就马上交出调度器
            if full and self.store.has_queued_priority_job(tuple(self._deferred_jobs)):
                break
            delay = self._download_scan_delay()
            if full and self._priority_scan_waiters:
                delay = max(delay, 1.0)
            if delay <= 0:
                break
            await self._wait_downloads_idle_for(delay)
        paused = self.store.get_job(job_id)
        if paused is not None and paused["status"] == "auto_paused_download":
            self.store.transition_job(job_id, "queued")
            await self.wake()

    async def _full_scan_steps_aside(self, job: dict) -> bool:
        """批次边界上，全量重扫给增量和补扫让位。返回 True 表示本任务已放回队列。"""

        if job["kind"] != "full":
            return False
        if self.store.has_queued_priority_job(tuple(self._deferred_jobs)):
            self.store.transition_job(job["id"], "queued")
            await self.wake()
            return True
        if self._priority_scan_waiters and await self.gate.has_download_activity():
            raise _ScanTurnUnavailable
        return False

    async def _run_incremental_cron(self) -> None:
        """Run the global incremental schedule without accumulating missed ticks."""

        while not self._stopping:
            wake_event = self._cron_wake_event
            if wake_event is None:
                return
            wake_event.clear()
            settings = self.store.get_incremental_scan_settings()
            if not settings["enabled"]:
                await wake_event.wait()
                continue
            delay = self._seconds_until_next_incremental_scan(settings)
            try:
                await asyncio.wait_for(wake_event.wait(), timeout=delay)
                continue
            except asyncio.TimeoutError:
                pass
            if self._stopping:
                return
            current = self.store.get_incremental_scan_settings()
            if (
                not current["enabled"]
                or current["updated_at"] != settings["updated_at"]
            ):
                continue
            self.store.mark_incremental_scan_triggered()
            try:
                await self.queue_scheduled_incrementals()
            except Exception:  # pragma: no cover - keep future cron ticks alive
                LOGGER.exception("Scheduled incremental scan sweep failed")
            try:
                if self._source_access_check_due():
                    await self.check_source_access()
            except Exception:  # pragma: no cover - keep future cron ticks alive
                LOGGER.exception("Scheduled source access check failed")
            try:
                await self.collect_package_covers()
            except Exception:  # pragma: no cover - keep future cron ticks alive
                LOGGER.exception("Scheduled package cover collection failed")

    @staticmethod
    def _next_incremental_scan_at(settings: dict) -> Optional[float]:
        if not settings["enabled"]:
            return None
        timezone = pytz.timezone(settings["timezone"])
        next_run = croniter(settings["cron"], datetime.datetime.now(timezone)).get_next(
            datetime.datetime
        )
        return next_run.timestamp()

    def _seconds_until_next_incremental_scan(self, settings: dict) -> float:
        next_run_at = self._next_incremental_scan_at(settings)
        if next_run_at is None:
            return 0.0
        return max(0.0, next_run_at - time.time())

    def get_incremental_scan_settings(self) -> dict:
        settings = self.store.get_incremental_scan_settings()
        return {
            **settings,
            "next_run_at": self._next_incremental_scan_at(settings),
        }

    async def update_incremental_scan_settings(
        self, enabled: bool, expression: str, timezone: str
    ) -> dict:
        self._require_owner_loop()
        settings = self.store.save_incremental_scan_settings(
            enabled, expression, timezone
        )
        if self._cron_wake_event is not None:
            self._cron_wake_event.set()
        return {
            **settings,
            "next_run_at": self._next_incremental_scan_at(settings),
        }

    async def resolve_and_create_library(
        self, link: str, scan_mode: str = "messages"
    ) -> SubmitLibraryResult:
        """Resolve a Telegram message link and queue a snapshotted full scan."""

        self._require_owner_loop()
        request = build_message_package_workflow_request(str(link or "").strip())
        if request is None:
            raise ValueError("A direct Telegram channel message link is required")
        async with self.gate.download_permit():
            chat = await self.client.get_chat(request.source_chat)
            chat_type = self._chat_type_name(getattr(chat, "type", None))
            if chat_type not in {"channel", "supergroup"}:
                raise ValueError(
                    "Telegram link must resolve to a channel or supergroup"
                )
            snapshot_max = 0
            async for message in self.client.get_chat_history(chat.id, limit=1):
                if message is not None and getattr(message, "id", None) is not None:
                    snapshot_max = int(message.id)
                    break

        library, job, created = self.store.create_or_get_library_with_full_job(
            int(chat.id),
            chat_type,
            getattr(chat, "username", None),
            str(
                getattr(chat, "title", None)
                or getattr(chat, "username", None)
                or chat.id
            ),
            request.url,
            snapshot_max,
            scan_mode=scan_mode,
        )
        if job["status"] == "queued":
            await self.wake()
        return SubmitLibraryResult(library=library, created=created, job=job)

    async def queue_incremental(
        self, library_id: int, *, skip_if_unchanged: bool = False
    ) -> Optional[dict]:
        """Snapshot and queue the new tail of a finished channel library."""

        self._require_owner_loop()
        library = self.store.get_library(library_id)
        if library is None:
            raise KeyError(f"Channel library {library_id} does not exist")
        if not self.store.has_finished_full_scan(library_id):
            raise ValueError("Incremental scan requires a finished full scan")

        snapshot_max = 0
        async with self._scan_slot(wait=True):
            async for message in self.client.get_chat_history(
                library["chat_id"], limit=1
            ):
                if message is not None and getattr(message, "id", None) is not None:
                    snapshot_max = int(message.id)
                    break
        # 等名额期间别的扫描可能推进过断点，重新读一次
        library = self.store.get_library(library_id)
        if library is None:
            raise KeyError(f"Channel library {library_id} does not exist")
        self.store.clear_library_error(library_id)
        start_message_id = int(library["fetched_through_message_id"]) + 1
        if (
            skip_if_unchanged
            and snapshot_max < start_message_id
            and library.get("scan_mode", "messages") == "messages"
        ):
            return None
        snapshot_max = max(snapshot_max, start_message_id - 1)
        job = self.store.create_scan_job(
            library_id,
            "incremental",
            start_message_id,
            snapshot_max,
        )
        await self.wake()
        return job

    async def queue_scheduled_incrementals(self) -> list[dict]:
        """Queue new tails for every eligible channel at one global cron tick."""

        self._require_owner_loop()
        queued = []
        # 清扫期间全量重扫不和它抢插队额度
        self._priority_scan_waiters += 1
        try:
            for index, library in enumerate(
                self.store.list_scheduled_incremental_libraries()
            ):
                if index and await self.gate.has_download_activity():
                    await self.sleep(
                        self.random_uniform(*self._incremental_delay_range())
                    )
                try:
                    job = await self.queue_incremental(
                        int(library["id"]), skip_if_unchanged=True
                    )
                except _ScanTurnUnavailable:
                    break  # 服务正在停止
                except (KeyError, ValueError):
                    LOGGER.info(
                        "Scheduled incremental scan skipped changed library %s",
                        library["id"],
                    )
                    continue
                except Exception as error:  # noqa: BLE001 - isolate one channel
                    LOGGER.exception(
                        "Scheduled incremental scan check failed for library %s",
                        library["id"],
                    )
                    if _is_channel_unavailable(error):
                        self.store.set_library_error(
                            int(library["id"]), CHANNEL_UNAVAILABLE_ERROR
                        )
                    continue
                if job is not None:
                    queued.append(job)
        finally:
            self._priority_scan_waiters -= 1
        return queued

    def _source_access_check_due(self) -> bool:
        checked_at = self._source_access_checked_at
        return (
            checked_at is None or time.time() - checked_at >= SOURCE_ACCESS_INTERVAL_SEC
        )

    async def check_source_access(self) -> None:
        """逐个确认讨论组还能不能访问，把进不去的记下来。

        频道会换讨论组，旧组之后可能变私有。频道扫描只看频道本身，发现不了，
        以前要等真去下载才知道。只有 Telegram 明确说进不去才记；超时、断线、
        限流都说明不了问题，保持原来的结论。
        """

        self._require_owner_loop()
        for index, source in enumerate(self.store.list_discussion_sources()):
            if index:
                await self.sleep(self.random_uniform(*self._full_delay_range()))
            library_id = int(source["library_id"])
            source_chat_id = int(source["source_chat_id"])
            permit = await self.gate.acquire_scan_if_idle()
            if permit is None:
                return  # 下载在跑：下一轮定时再查，别卡住定时扫描
            try:
                try:
                    await asyncio.wait_for(
                        self.client.get_messages(
                            source_chat_id, [int(source["message_id"])]
                        ),
                        timeout=self.refetch_timeout_sec,
                    )
                finally:
                    permit.release()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - 一个组出错不影响其他组
                if _is_channel_unavailable(error):
                    LOGGER.warning(
                        "Discussion group %s of library %s is no longer accessible",
                        source_chat_id,
                        library_id,
                    )
                    self.store.set_source_error(
                        library_id, source_chat_id, CHANNEL_UNAVAILABLE_ERROR
                    )
                else:
                    LOGGER.warning(
                        "Access check of discussion group %s was inconclusive: %s",
                        source_chat_id,
                        type(error).__name__,
                    )
                continue
            self.store.clear_source_error(library_id, source_chat_id)
        self._source_access_checked_at = time.time()

    async def collect_package_covers(
        self, limit: int = 300, *, wait_for_downloads: bool = False
    ) -> dict:
        """给还没有封面的资源包取封面：第一条视频（没有就第一张图片）的缩略图。

        同一个来源的消息合并成一次请求；遇到限流立刻停下，下一轮接着取。
        取不到的原因分开记：消息被删、没有缩略图、暂时失败（最多再试 3 次）。
        """

        self._require_owner_loop()
        pending = self.store.list_packages_needing_cover(int(limit))
        summary = {"examined": len(pending), "ok": 0, "none": 0, "gone": 0,
                   "error": 0, "stopped": None}
        by_chat: dict[int, list[dict]] = {}
        for entry in pending:
            by_chat.setdefault(int(entry["chat_id"]), []).append(entry)
        for chat_id, entries in by_chat.items():
            for start in range(0, len(entries), TELEGRAM_GET_MESSAGES_LIMIT):
                chunk = entries[start : start + TELEGRAM_GET_MESSAGES_LIMIT]
                permit = await self._cover_permit(wait_for_downloads)
                if permit is None:
                    summary["stopped"] = "downloading"
                    return summary
                try:
                    try:
                        messages = await asyncio.wait_for(
                            self.client.get_messages(
                                chat_id, [int(e["source_message_id"]) for e in chunk]
                            ),
                            timeout=self.refetch_timeout_sec,
                        )
                    finally:
                        permit.release()
                except asyncio.CancelledError:
                    raise
                except errors.FloodWait as error:
                    summary["stopped"] = "flood_wait"
                    LOGGER.warning("Cover collection stopped by flood wait: %s", error)
                    return summary
                except Exception as error:  # noqa: BLE001 - 一个来源出错不影响其他来源
                    LOGGER.warning(
                        "Cover fetch of chat %s failed: %s", chat_id, type(error).__name__
                    )
                    if _is_channel_unavailable(error):
                        # 来源已进不去（频道被移除/变私有），再试也取不到：
                        # 这个来源剩下的包一次记完，不再逐批请求
                        for entry in entries[start:]:
                            self.store.save_cover(
                                entry["library_id"], entry["message_id"],
                                COVER_STATUS_GONE,
                            )
                            summary["gone"] += 1
                        break
                    for entry in chunk:
                        self.store.save_cover(
                            entry["library_id"],
                            entry["message_id"],
                            COVER_STATUS_ERROR,
                            error=type(error).__name__,
                        )
                        summary["error"] += 1
                    continue
                by_id = {
                    int(message.id): message
                    for message in normalize_messages(messages)
                    if message is not None
                }
                for entry in chunk:
                    outcome = await self._store_cover(
                        entry,
                        by_id.get(int(entry["source_message_id"])),
                        wait_for_downloads,
                    )
                    if outcome is None:
                        summary["stopped"] = "downloading"
                        return summary
                    summary[outcome] += 1
        return summary

    async def _cover_permit(self, wait_for_downloads: bool) -> Any:
        """定时清扫里取封面不等下载（返回 None）；手动补封面照旧等到下载空闲。"""

        if wait_for_downloads:
            return await self.gate.acquire_scan()
        return await self.gate.acquire_scan_if_idle()

    async def _store_cover(
        self, entry: dict, message: Any, wait_for_downloads: bool
    ) -> Optional[str]:
        library_id, message_id = int(entry["library_id"]), int(entry["message_id"])
        if message is None or getattr(message, "empty", False):
            self.store.save_cover(library_id, message_id, COVER_STATUS_GONE)
            return COVER_STATUS_GONE
        media = getattr(message, "video", None) or getattr(message, "photo", None)
        thumbs = list(getattr(media, "thumbs", None) or [])
        target = None
        if thumbs:
            target = max(thumbs, key=lambda item: int(getattr(item, "file_size", 0) or 0))
        elif getattr(message, "photo", None) is not None:
            # 图片没有单独的缩略图：只在原图不大时直接用原图
            if int(getattr(media, "file_size", 0) or 0) <= COVER_MAX_BYTES:
                target = media
        if media is None or target is None:
            self.store.save_cover(library_id, message_id, COVER_STATUS_NONE)
            return COVER_STATUS_NONE
        permit = await self._cover_permit(wait_for_downloads)
        if permit is None:
            return None
        try:
            try:
                downloaded = await asyncio.wait_for(
                    self.client.download_media(target.file_id, in_memory=True),
                    timeout=self.refetch_timeout_sec,
                )
            finally:
                permit.release()
            data = downloaded.getvalue() if hasattr(downloaded, "getvalue") else None
        except asyncio.CancelledError:
            raise
        except errors.FloodWait:
            raise
        except Exception as error:  # noqa: BLE001 - 单个封面失败不影响其他
            self.store.save_cover(
                library_id, message_id, COVER_STATUS_ERROR, error=type(error).__name__
            )
            return COVER_STATUS_ERROR
        mime = sniff_image_mime(data) if data else None
        if not data or mime is None or len(data) > COVER_MAX_BYTES:
            self.store.save_cover(
                library_id, message_id, COVER_STATUS_ERROR, error="invalid_image"
            )
            return COVER_STATUS_ERROR
        self.store.save_cover(
            library_id, message_id, COVER_STATUS_OK, image=data, mime_type=mime
        )
        return COVER_STATUS_OK

    def backfill_package_covers_threadsafe(self) -> bool:
        """后台把所有缺封面的包补完；已有补全任务在跑就不再起。返回是否新起。"""

        if self.owner_loop is None:
            raise RuntimeError("Channel library service is not running")
        started = concurrent.futures.Future()

        def start() -> None:
            running = getattr(self, "_cover_backfill_task", None)
            if running is not None and not running.done():
                started.set_result(False)
                return
            self._cover_backfill_task = self.owner_loop.create_task(
                self._run_cover_backfill()
            )
            started.set_result(True)

        self.owner_loop.call_soon_threadsafe(start)
        return started.result(timeout=5)

    async def _run_cover_backfill(self) -> None:
        try:
            while not self._stopping:
                summary = await self.collect_package_covers(
                    limit=200, wait_for_downloads=True
                )
                if summary["stopped"] or summary["examined"] == 0:
                    return
                # 全是暂时失败时不原地空转：失败的要隔天才会再进候选
                if summary["ok"] + summary["none"] + summary["gone"] == 0:
                    return
                await self.sleep(1.0)
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - 后台任务不能把服务带崩
            LOGGER.exception("Package cover backfill failed")

    async def run_incremental_sweep_now(self) -> dict:
        """人工触发一次与 cron 相同的全频道增量清扫，不改动计划本身。"""

        self._require_owner_loop()
        queued = await self.queue_scheduled_incrementals()
        await self.check_source_access()
        try:
            await self.collect_package_covers()
        except Exception:  # noqa: BLE001 - 封面取不到不影响清扫结果
            LOGGER.exception("Package cover collection failed")
        return {"queued": queued, "blocked": False}

    def queue_repair(
        self, library_id: int, failure_ids: Optional[Sequence[int]] = None
    ) -> dict:
        """Queue all or selected unresolved ranges for one partial library."""

        job = self.store.create_repair_job(library_id, failure_ids)
        self._wake_threadsafe()
        return job

    def retry_failed_job(self, library_id: int, failed_job_id: int) -> dict:
        """Create a new same-kind job from a failed job's durable checkpoint."""

        failed = self._get_required_job(failed_job_id)
        if failed["library_id"] != library_id:
            raise ValueError("Failed scan does not belong to the requested library")
        if failed["status"] != "failed":
            raise ValueError("Only failed scans can be retried")
        if failed["kind"] == "repair":
            retried = self.store.retry_failed_repair_job(failed_job_id)
        else:
            retried = self.store.create_scan_job(
                library_id,
                failed["kind"],
                int(failed["start_message_id"]),
                int(failed["snapshot_max_message_id"]),
            )
        self._wake_threadsafe()
        return retried

    def submit_library_link_threadsafe(
        self, link: str, scan_mode: str = "messages"
    ) -> concurrent.futures.Future[SubmitLibraryResult]:
        """Schedule link resolution from Flask without calling Pyrogram there."""

        return self._submit_owner_command(
            lambda: self.resolve_and_create_library(link, scan_mode)
        )

    def submit_incremental_threadsafe(
        self, library_id: int
    ) -> concurrent.futures.Future[dict]:
        """Schedule an incremental snapshot on the service owner loop."""

        return self._submit_owner_command(lambda: self.queue_incremental(library_id))

    def submit_incremental_sweep_threadsafe(
        self,
    ) -> concurrent.futures.Future[dict]:
        """在 Flask 线程发起一次全频道增量清扫，实际执行仍在服务循环。"""

        return self._submit_owner_command(self.run_incremental_sweep_now)

    def submit_incremental_scan_settings_threadsafe(
        self, enabled: bool, expression: str, timezone: str
    ) -> concurrent.futures.Future[dict]:
        """Persist and apply the global incremental schedule on the owner loop."""

        return self._submit_owner_command(
            lambda: self.update_incremental_scan_settings(enabled, expression, timezone)
        )

    def _submit_owner_command(
        self, coroutine_factory: Callable[[], Any]
    ) -> concurrent.futures.Future[Any]:
        """Atomically accept and track one owner-loop command through completion."""

        with self._command_lock:
            if not self._accepting_commands:
                raise RuntimeError("ChannelLibraryService is not accepting commands")
            loop = self.owner_loop
            if loop is None or not loop.is_running():
                raise RuntimeError("ChannelLibraryService is not running")
            coroutine = coroutine_factory()
            try:
                future = asyncio.run_coroutine_threadsafe(coroutine, loop)
            except BaseException:
                coroutine.close()
                raise
            self._command_futures.add(future)
        future.add_done_callback(self._discard_command_future)
        return future

    def _discard_command_future(self, future: concurrent.futures.Future[Any]) -> None:
        with self._command_lock:
            self._command_futures.discard(future)

    def pause(self, job_id: int) -> dict:
        """Persist a user pause, deferring it when a batch is running."""

        job = self._get_required_job(job_id)
        if job["status"] == "paused_user":
            return job
        if job["status"] == "running":
            result = self.store.request_job_control(job_id, "pause")
        else:
            result = self.store.transition_job(job_id, "paused_user")
        self._wake_threadsafe()
        return result

    def resume(self, job_id: int) -> dict:
        """Resume the same paused or stopped persisted job."""

        job = self._get_required_job(job_id)
        if job["status"] == "queued":
            return job
        result = self.store.transition_job(job_id, "queued")
        self._wake_threadsafe()
        return result

    def stop_job(self, job_id: int) -> dict:
        """Persist a stop, deferring it when a batch is running."""

        job = self._get_required_job(job_id)
        if job["status"] == "stopped":
            return job
        if job["status"] == "running":
            result = self.store.request_job_control(job_id, "stop")
        else:
            result = self.store.transition_job(job_id, "stopped")
        self._wake_threadsafe()
        return result

    async def _run_job(self, job: dict) -> None:
        """Dispatch full, incremental, and repair work through one range runner."""

        current = self._get_required_job(job["id"])
        if current["status"] == "queued":
            current = self.store.transition_job(current["id"], "running")
        if current["status"] != "running":
            return

        try:
            if current["kind"] == "repair":
                for target in self.store.list_repair_targets(current["id"]):
                    if target["status"] == "completed":
                        continue
                    repair_job = dict(current)
                    repair_job["repair_failure_id"] = int(target["failure_id"])
                    finished = await self._scan_range(
                        repair_job,
                        int(target["next_message_id"]),
                        int(target["end_message_id"]),
                        self._incremental_delay_range(),
                    )
                    if not finished:
                        return
                    await self._index_until_published(
                        self._get_required_job(current["id"]),
                        int(target["uncertain_through_message_id"]),
                        resolve_failure_id=int(target["failure_id"]),
                        repair_failure_id=int(target["failure_id"]),
                    )
                    current = self._get_required_job(current["id"])
            else:
                library = self.store.get_library(int(current["library_id"]))
                if library is None:
                    raise KeyError(
                        f"Channel library {current['library_id']} does not exist"
                    )
                if current["kind"] == "incremental" and library.get("scan_mode") in {
                    "comments",
                    "both",
                }:
                    if not await self._refresh_comment_posts(current):
                        return
                    current = self._get_required_job(current["id"])
                if int(current["indexed_through_message_id"]) < int(
                    current["fetched_through_message_id"]
                ):
                    if library.get("scan_mode") == "comments":
                        self.store.advance_index_checkpoint(
                            current["id"], int(current["fetched_through_message_id"])
                        )
                    else:
                        await self._index_until_published(
                            current, int(current["fetched_through_message_id"])
                        )
                    current = self._get_required_job(current["id"])
                delay_range = (
                    self._full_delay_range()
                    if current["kind"] == "full"
                    else self._incremental_delay_range()
                )
                finished = await self._scan_range(
                    current,
                    int(current["next_message_id"]),
                    int(current["snapshot_max_message_id"]),
                    delay_range,
                )
                if not finished:
                    return

            current = self._get_required_job(current["id"])
            final_status = (
                "partial"
                if self.store.has_open_failures(current["library_id"])
                else "completed"
            )
            self.store.transition_job(current["id"], final_status)
            self._fetched_comment_posts.pop(current["id"], None)
            self._trigger_auto_downloads(int(current["library_id"]))
        except asyncio.CancelledError:
            cancelled_job = self.store.get_job(job["id"])
            if cancelled_job is not None and cancelled_job["status"] == "running":
                controlled = self.store.consume_job_control(cancelled_job["id"])
                if controlled is None:
                    self.store.transition_job(cancelled_job["id"], "queued")
            raise
        except _ScanTurnUnavailable:
            await self._park_for_downloads(job["id"])
        except _PublicationDeferred:
            deferred = self.store.get_job(job["id"])
            if (
                deferred is not None
                and deferred["status"] == "running"
                and not self.store.consume_job_control(job["id"])
            ):
                self._deferred_jobs[job["id"]] = (
                    self.clock() + self.download_scan_interval_sec
                )
                self.store.transition_job(job["id"], "queued")
        except Exception as error:
            failed_job = self.store.get_job(job["id"])
            if failed_job is not None and failed_job["status"] == "running":
                self.store.transition_job(
                    failed_job["id"], "failed", last_error=str(error)
                )

    async def _scan_range(
        self,
        job: dict,
        start_id: int,
        end_id: int,
        delay_range: tuple[float, float],
    ) -> bool:
        """Run one durable ID range with shared gate, retry, and control behavior."""

        next_id = start_id
        while next_id <= end_id:
            current = self._get_required_job(job["id"])
            if current["status"] != "running":
                return False
            controlled = self.store.consume_job_control(current["id"])
            if controlled is not None:
                return False
            if await self._full_scan_steps_aside(current):
                return False

            batch_ids = list(
                range(next_id, min(next_id + self._batch_size(current), end_id + 1))
            )
            batch_succeeded = True
            batch_job = dict(current)
            if job.get("repair_failure_id") is not None:
                batch_job["repair_failure_id"] = int(job["repair_failure_id"])
            try:
                await self._fetch_commit_and_index(batch_job, batch_ids)
            except _ScanPostponed:
                raise
            except errors.FloodWait as error:
                wait_seconds = float(error.value or 0) + self.random_uniform(1, 3)
                self.store.transition_job(
                    current["id"],
                    "waiting_rate_limit",
                    wait_until=time.time() + wait_seconds,
                    wait_reason="FloodWait",
                    last_error=str(error),
                )
                return False
            except self._permanent_errors() as error:
                self.store.transition_job(
                    current["id"], "failed", last_error=str(error)
                )
                return False
            except _TransientBatchFailure as error:
                if current["kind"] == "repair":
                    self.store.transition_job(
                        current["id"], "failed", last_error=str(error)
                    )
                    return False
                batch_succeeded = False
                try:
                    anchor = self.store.reindex_anchor_for_message(
                        int(current["library_id"]), batch_ids[0]
                    )
                    self.store.record_failed_range(
                        current["id"],
                        batch_ids[0],
                        batch_ids[-1],
                        str(error),
                        reindex_anchor_start=anchor,
                        uncertain_through_message_id=batch_ids[-1],
                    )
                    self.store.commit_fetched_batch(
                        current["id"], [], end_id=batch_ids[-1]
                    )
                    await self._index_until_published(
                        self._get_required_job(current["id"]), batch_ids[-1]
                    )
                except _ScanPostponed:
                    raise
                except Exception as persistence_error:
                    self.store.transition_job(
                        current["id"], "failed", last_error=str(persistence_error)
                    )
                    return False
            except Exception as error:
                self.store.transition_job(
                    current["id"], "failed", last_error=str(error)
                )
                return False

            next_id = batch_ids[-1] + 1
            current = self._get_required_job(current["id"])
            controlled = self.store.consume_job_control(current["id"])
            if controlled is not None:
                return False
            if self._stopping:
                self.store.transition_job(current["id"], "queued")
                return False
            if next_id <= end_id and batch_succeeded:
                await self.sleep(self.random_uniform(*delay_range))
        return True

    async def _fetch_commit_and_index(
        self, job: dict, batch_ids: Sequence[int]
    ) -> None:
        messages = await self._fetch_batch(
            int(job["id"]), int(job["library_id"]), batch_ids
        )
        library = self.store.get_library(int(job["library_id"]))
        if library is None:
            raise KeyError(f"Channel library {job['library_id']} does not exist")
        normalized = normalize_messages(messages)
        source_posts = [
            post
            for item in normalized
            if (post := extract_source_post_row(item)) is not None
        ]
        if library.get("scan_mode") in {"comments", "both"}:
            await self._scan_changed_comment_posts(job, source_posts)
        rows = [
            row
            for item in normalized
            if library.get("scan_mode") in {"messages", "both"}
            and (
                row := extract_media_row(
                    item,
                    source_chat_id=int(library["chat_id"]),
                    source_message_id=getattr(item, "id", None),
                )
            )
            is not None
        ]
        self.store.commit_fetched_batch(
            job["id"],
            rows,
            end_id=batch_ids[-1],
            source_posts=(
                source_posts if library.get("scan_mode") in {"comments", "both"} else ()
            ),
            repair_failure_id=job.get("repair_failure_id"),
        )
        if library.get("scan_mode") == "comments":
            self.store.advance_index_checkpoint(job["id"], batch_ids[-1])
        else:
            await self._index_until_published(
                self._get_required_job(job["id"]),
                batch_ids[-1],
                repair_failure_id=job.get("repair_failure_id"),
            )

    async def _refresh_comment_posts(self, job: dict) -> bool:
        """重查近期主帖和一批最久没查的老帖，只有评论数变了的才重取评论。"""

        created_at = float(job["created_at"])
        post_ids = self.store.list_source_posts_to_refresh(
            int(job["library_id"]),
            checked_before=created_at,
            recent_after=created_at - COMMENT_RECENT_SEC,
            stale_before=created_at - COMMENT_STALE_RECHECK_SEC,
            stale_limit=COMMENT_STALE_LIMIT,
        )
        batch_size = self._batch_size(job)
        for index in range(0, len(post_ids), batch_size):
            current = self._get_required_job(job["id"])
            if current["status"] != "running":
                return False
            if self.store.consume_job_control(current["id"]) is not None:
                return False
            if await self._full_scan_steps_aside(current):
                return False
            batch_ids = post_ids[index : index + batch_size]
            messages = await self._fetch_batch(
                int(job["id"]), int(job["library_id"]), batch_ids
            )
            source_posts = [
                post
                for item in normalize_messages(messages)
                if (post := extract_source_post_row(item)) is not None
            ]
            await self._scan_changed_comment_posts(current, source_posts)
            self.store.upsert_source_posts(int(job["library_id"]), source_posts)
            self.store.mark_source_posts_checked(int(job["library_id"]), batch_ids)
            # 最后一批之后也等：后面紧跟着本频道的新消息和下一个频道，
            # 间隔用全量扫描的值，实测连续几小时都不会被限流
            await self.sleep(self.random_uniform(*self._full_delay_range()))
        return True

    async def _scan_changed_comment_posts(
        self,
        job: dict,
        source_posts: Sequence[dict],
    ) -> None:
        """Publish comment packages only when Telegram's visible count changed."""

        library = self.store.get_library(int(job["library_id"]))
        if library is None:
            raise KeyError(f"Channel library {job['library_id']} does not exist")
        for source_post in source_posts:
            observed = source_post.get("observed_comment_count")
            if observed is None:
                continue
            previous = self.store.get_source_post(
                int(job["library_id"]), int(source_post["post_id"])
            )
            if (
                previous is not None
                and previous.get("scanned_comment_count") == observed
            ):
                continue

            fetched = self._fetched_comment_posts.setdefault(int(job["id"]), set())
            key = (int(source_post["post_id"]), int(observed))
            if key in fetched:
                continue
            discussion_group_id = (
                previous.get("discussion_group_id") if previous is not None else None
            )
            media_rows = []
            scanned_comment_count = 0
            if int(observed) > 0:
                async with self._scan_slot():
                    self._mark_request_started()
                    try:
                        result = await self._download_operations().scan_post_comments(
                            self.client,
                            int(library["chat_id"]),
                            int(source_post["post_id"]),
                            int(observed),
                        )
                    finally:
                        self._mark_request_finished()
                discussion_group_id = int(result.discussion_group_id)
                scanned_comment_count = len(result.comments)
                media_rows = [
                    row
                    for comment in filter_media_comments(result.comments)
                    if (
                        row := extract_media_row(
                            comment,
                            source_kind="comment",
                            source_chat_id=discussion_group_id,
                            source_message_id=int(comment.id),
                            source_post_id=int(source_post["post_id"]),
                        )
                    )
                    is not None
                ]

            while True:
                publication = self.store.publish_comment_package(
                    int(job["id"]),
                    {
                        **source_post,
                        "scanned_comment_count": scanned_comment_count,
                    },
                    discussion_group_id,
                    media_rows,
                )
                if not publication["publication_deferred"]:
                    break
                await self._wait_for_publication()
            fetched.add(key)

    async def _index_until_published(
        self,
        job: dict,
        through_message_id: int,
        resolve_failure_id: Optional[int] = None,
        repair_failure_id: Optional[int] = None,
    ) -> None:
        while True:
            result = self.indexer.index_through(
                self.store,
                self._get_required_job(job["id"]),
                through_message_id,
                resolve_failure_id=resolve_failure_id,
                repair_failure_id=repair_failure_id,
            )
            if not result.publication_deferred:
                return
            await self._wait_for_publication()

    async def _wait_for_publication(self) -> None:
        # 下载队列一直不空时原地等会堵住所有频道，让任务先放一边
        if await self.gate.has_download_activity():
            raise _PublicationDeferred
        await self.gate.wait_until_downloads_idle()

    def _batch_size(self, job: dict) -> int:
        if job["kind"] == "full":
            return int(self.config.full_scan_batch_size)
        return int(self.config.incremental_scan_batch_size)

    def _full_delay_range(self) -> tuple[float, float]:
        return (
            float(self.config.full_scan_delay_min_sec),
            float(self.config.full_scan_delay_max_sec),
        )

    def _incremental_delay_range(self) -> tuple[float, float]:
        return (
            float(self.config.incremental_scan_delay_min_sec),
            float(self.config.incremental_scan_delay_max_sec),
        )

    async def _fetch_batch(
        self, job_id: int, library_id: int, batch_ids: Sequence[int]
    ) -> Any:
        library = self.store.get_library(library_id)
        if library is None:
            raise KeyError(f"Channel library {library_id} does not exist")
        retry_delays = tuple(self.config.transient_retry_delays_sec)
        job = self._get_required_job(job_id)
        retries_used = int(job["retry_count"])
        while True:
            try:
                async with self._scan_slot():
                    self._mark_request_started()
                    started = time.monotonic()
                    try:
                        return await self.client.get_messages(
                            library["chat_id"], list(batch_ids)
                        )
                    finally:
                        self._mark_request_finished()
                        elapsed = time.monotonic() - started
                        if elapsed >= SLOW_REQUEST_WARNING_SEC:
                            LOGGER.warning(
                                "Scan request for library %s took %.0f s, "
                                "probably waiting out a Telegram rate limit",
                                library_id,
                                elapsed,
                            )
            except (errors.FloodWait,) + self._permanent_errors():
                raise
            except self._transient_errors() as error:
                if retries_used >= len(retry_delays):
                    raise _TransientBatchFailure(str(error)) from error
                updated = self.store.record_job_retry(job_id, str(error))
                delay = float(retry_delays[retries_used]) + self.random_uniform(0, 1)
                retries_used = int(updated["retry_count"])
                await self.sleep(delay)

    def _mark_request_started(self) -> None:
        self._telegram_request_active = True
        if self._telegram_request_finished is not None:
            self._telegram_request_finished.clear()

    def _mark_request_finished(self) -> None:
        self._telegram_request_active = False
        if self._telegram_request_finished is not None:
            self._telegram_request_finished.set()

    def _require_owner_loop(self) -> None:
        if self.owner_loop is None:
            raise RuntimeError("ChannelLibraryService is not running")
        if asyncio.get_running_loop() is not self.owner_loop:
            raise RuntimeError("Telegram resolution must run on the service owner loop")

    def _get_required_job(self, job_id: int) -> dict:
        job = self.store.get_job(job_id)
        if job is None:
            raise KeyError(f"Scan job {job_id} does not exist")
        return job

    def _acquire_store_ownership(self) -> None:
        key = str(self.store.path.expanduser().resolve())
        with _SERVICE_OWNER_LOCK:
            owner = _SERVICE_OWNERS.get(key)
            if owner is not None and owner is not self:
                raise RuntimeError(f"Channel library store is already owned: {key}")
            _SERVICE_OWNERS[key] = self
            self._ownership_key = key

    def _release_store_ownership(self) -> None:
        key = self._ownership_key
        if key is None:
            return
        with _SERVICE_OWNER_LOCK:
            if _SERVICE_OWNERS.get(key) is self:
                del _SERVICE_OWNERS[key]
        self._ownership_key = None

    @staticmethod
    def _chat_type_name(value: Any) -> str:
        raw = getattr(value, "value", value)
        return str(raw or "").rsplit(".", 1)[-1].lower()

    @staticmethod
    def _permanent_errors() -> tuple[type[BaseException], ...]:
        return (
            errors.BadRequest,
            errors.Unauthorized,
            errors.Forbidden,
            errors.NotAcceptable,
        )

    @staticmethod
    def _transient_errors() -> tuple[type[BaseException], ...]:
        return (
            errors.RPCError,
            OSError,
            TimeoutError,
            ConnectionError,
        )
