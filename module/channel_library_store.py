"""Persistent storage foundation for the Web channel library."""

import base64
import binascii
import datetime
import json
import os
import sqlite3
import time
import unicodedata
from dataclasses import dataclass, replace as dataclass_replace
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence, Union

import pytz
from croniter import croniter

from module.package_covers import (
    COVER_SCHEMA,
    PackageCoverMixin,
    PackageExcludedError,
)


SCHEMA_VERSION = 9

LIBRARY_STATUSES = frozenset(
    {"new", "indexing", "ready", "partial", "paused", "stopped", "failed"}
)
SCAN_JOB_KINDS = frozenset({"full", "incremental", "repair"})
CHANNEL_SCAN_MODES = frozenset({"messages", "comments", "both"})
SCAN_JOB_STATUSES = frozenset(
    {
        "queued",
        "running",
        "paused_user",
        "auto_paused_download",
        "waiting_rate_limit",
        "stopped",
        "completed",
        "partial",
        "failed",
    }
)
PACKAGE_BOUNDARY_STATUSES = frozenset(
    {"stable", "provisional", "uncertain", "superseded"}
)
PACKAGE_DOWNLOAD_STATUSES = frozenset(
    {
        "never",
        "queued",
        "downloading",
        "completed",
        "outdated",
        "failed",
        "cancelled",
    }
)
# 资源包页用的细分结果：把笼统的 failed 按最近一次下载尝试拆开。
PACKAGE_FAILED_RESULTS = frozenset(
    {"partial", "upload_failed", "download_failed", "disk_full", "not_found"}
)
# 用户还能处理的失败；not_found 的源消息已删除，无事可做。
PACKAGE_ACTIONABLE_RESULTS = ("partial", "upload_failed", "download_failed", "disk_full")
PACKAGE_RESULT_NEEDS_ACTION = "needs_action"
PACKAGE_RESULT_FILTERS = (
    (PACKAGE_DOWNLOAD_STATUSES - {"failed"})
    | PACKAGE_FAILED_RESULTS
    | {PACKAGE_RESULT_NEEDS_ACTION}
)
PACKAGE_RESULT_SQL = """
    CASE WHEN p.current_download_status != 'failed'
         THEN p.current_download_status
         ELSE COALESCE((
             SELECT CASE
                 WHEN bp.status = 'completed_with_errors' THEN 'partial'
                 -- 指定的几个文件都下到了，但整个包还没齐
                 WHEN bp.status = 'completed' THEN 'partial'
                 WHEN bp.status = 'upload_failed' THEN 'upload_failed'
                 WHEN bp.status = 'not_found' THEN 'not_found'
                 WHEN bp.last_error = 'package_exceeds_disk_capacity'
                     THEN 'disk_full'
                 ELSE 'download_failed' END
             FROM channel_download_batch_packages AS bp
             JOIN channel_download_batches AS b ON b.id = bp.batch_id
             WHERE b.task_id = p.last_download_task_id
               AND bp.package_id = p.id
         ), 'download_failed') END
"""
SCAN_FAILURE_STATUSES = frozenset({"open", "repairing", "resolved"})
DOWNLOAD_DISPATCH_STATUSES = frozenset({"pending_dispatch", "dispatched"})
DOWNLOAD_ATTEMPT_TERMINAL_STATUSES = frozenset(
    {
        "completed",
        "completed_with_errors",
        "failed",
        "upload_failed",
        "cancelled",
        "not_found",
    }
)
RETRYABLE_DOWNLOAD_ATTEMPT_STATUSES = frozenset(
    {"completed_with_errors", "failed", "not_found"}
)
RETRYABLE_DOWNLOAD_BATCH_STATUSES = frozenset({"completed_with_errors", "failed"})
# 包自己的来源能不能访问：频道帖看频道，评论区看它所在的讨论组。
PACKAGE_SOURCE_JOIN_SQL = """
    LEFT JOIN channel_source_errors AS se
      ON se.library_id = p.library_id AND se.source_chat_id = p.source_chat_id
"""
PACKAGE_SOURCE_ERROR_SQL = """
    CASE WHEN COALESCE(p.source_chat_id, l.chat_id) = l.chat_id
         THEN l.{column} ELSE se.{column} END
"""
DOWNLOAD_ITEM_OUTCOMES = frozenset({"downloaded", "not_found", "failed"})
DOWNLOAD_ERROR_CODES = frozenset(
    {
        "telegram_refetch_failed",
        "download_failed",
        "callback_failed",
        "task_identity_conflict",
        "cancelled",
        "upload_failed",
        "not_found",
        "unknown_package_size",
        "package_exceeds_disk_capacity",
        "channel_unavailable",
        "batch_stalled",
    }
)
# 监控批次的自动重试计划记在 channel_package_auto_download_triggers 里：
# rule_key 是「前缀:批次:第几次」，created_at 是到点时间，matched_keywords 是下面两个状态。
MONITOR_RETRY_PREFIX = "auto-retry:"
MONITOR_RETRY_PENDING = "pending"
MONITOR_RETRY_DONE = "done"
DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200
SQLITE_MAX_INTEGER = 2**63 - 1
SIGNED_CURSOR_KEYS = frozenset({"start_message_id", "message_id"})


class RedownloadRequiredError(ValueError):
    """The selected snapshot requires explicit historical-download consent."""


class NoIncrementalItemsError(ValueError):
    """The current package revision has no media absent from completed attempts."""


class PackageItemsChangedError(ValueError):
    """Requested message IDs are no longer part of the current package."""


ALLOWED_SCAN_TRANSITIONS = {
    "queued": {"running", "paused_user", "stopped", "failed"},
    "running": {
        "queued",
        "paused_user",
        "auto_paused_download",
        "waiting_rate_limit",
        "stopped",
        "completed",
        "partial",
        "failed",
    },
    "auto_paused_download": {"queued", "paused_user", "stopped", "failed"},
    "waiting_rate_limit": {"queued", "paused_user", "stopped", "failed"},
    "paused_user": {"queued", "stopped"},
    "stopped": {"queued"},
    "completed": set(),
    "partial": set(),
    "failed": set(),
}


@dataclass(frozen=True)
class PackageFilter:
    """Typed, allow-listed package query fields."""

    q: Optional[str] = None
    date_from: Optional[Union[str, datetime.date, datetime.datetime]] = None
    date_to: Optional[Union[str, datetime.date, datetime.datetime]] = None
    message_id_min: Optional[int] = None
    message_id_max: Optional[int] = None
    media_count_min: Optional[int] = None
    media_count_max: Optional[int] = None
    size_min: Optional[int] = None
    size_max: Optional[int] = None
    include_unknown_size: bool = False
    download_status: Optional[str] = None
    download_result: Optional[str] = None
    package_id: Optional[int] = None


@dataclass(frozen=True)
class QueryPage:
    """One keyset page and the revision of its read snapshot."""

    items: list[dict]
    next_cursor: Optional[str]
    library_revision: Optional[int] = None


def _normalize_title(value: object) -> str:
    if value is None:
        return ""
    return unicodedata.normalize("NFKC", str(value)).casefold()


def _monitor_matches(group: dict, title: str) -> list[str]:
    """监控组在这个标题上命中的关键词；不满足必含词或踩了黑名单时为空。"""

    normalized_title = _normalize_title(title)
    if not all(
        _normalize_title(value) in normalized_title
        for value in group["required_keywords"]
    ) or any(
        _normalize_title(value) in normalized_title
        for value in group["blacklist_keywords"]
    ):
        return []
    return [
        value
        for value in group["match_keywords"]
        if _normalize_title(value) in normalized_title
    ]


def _safe_download_error_code(
    value: Optional[str], status: Optional[str] = None
) -> Optional[str]:
    if value is None:
        return None
    code = str(value)
    if code in DOWNLOAD_ERROR_CODES:
        return code
    if status == "cancelled":
        return "cancelled"
    if status == "upload_failed":
        return "upload_failed"
    if status == "not_found":
        return "not_found"
    return "download_failed"


def _normalize_utc_boundary(
    value: Union[str, datetime.date, datetime.datetime], field_name: str
) -> str:
    if isinstance(value, datetime.datetime):
        parsed = value
    elif isinstance(value, datetime.date):
        parsed = datetime.datetime.combine(value, datetime.time.min)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{field_name} must not be empty")
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            parsed = datetime.datetime.fromisoformat(text)
        except ValueError as error:
            raise ValueError(f"{field_name} must be an ISO datetime") from error
    else:
        raise ValueError(f"{field_name} must be an ISO datetime")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc).isoformat()


def _encode_cursor(payload: Mapping[str, int]) -> str:
    encoded = json.dumps(dict(payload), sort_keys=True, separators=(",", ":")).encode(
        "ascii"
    )
    return base64.urlsafe_b64encode(encoded).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str, required_keys: frozenset[str]) -> dict[str, int]:
    if not isinstance(cursor, str) or not cursor or len(cursor) > 512:
        raise ValueError("Invalid cursor")
    try:
        padding = "=" * (-len(cursor) % 4)
        decoded = base64.b64decode(
            f"{cursor}{padding}", altchars=b"-_", validate=True
        ).decode("utf-8")

        def reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("Invalid cursor")
                result[key] = value
            return result

        payload = json.loads(decoded, object_pairs_hook=reject_duplicate_keys)
    except (
        binascii.Error,
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValueError,
    ) as error:
        raise ValueError("Invalid cursor") from error
    if not isinstance(payload, dict) or frozenset(payload) != required_keys:
        raise ValueError("Invalid cursor")
    if any(
        type(payload[key]) is not int
        or abs(payload[key]) > SQLITE_MAX_INTEGER
        or (payload[key] < 0 and key not in SIGNED_CURSOR_KEYS)
        for key in required_keys
    ):
        raise ValueError("Invalid cursor")
    return payload


@dataclass(frozen=True)
class ChannelLibraryConfig:
    """Validated, immutable channel-library runtime configuration."""

    full_scan_batch_size: int = 50
    full_scan_delay_min_sec: float = 4.0
    full_scan_delay_max_sec: float = 6.0
    incremental_scan_batch_size: int = 50
    incremental_scan_delay_min_sec: float = 1.0
    incremental_scan_delay_max_sec: float = 2.0
    transient_retry_delays_sec: Sequence[float] = (5.0, 15.0, 45.0)
    min_free_disk_bytes: int = 3 * 1024**3

    @classmethod
    def from_mapping(cls, raw: Optional[dict]) -> "ChannelLibraryConfig":
        raw = raw or {}
        full_min = max(float(raw.get("full_scan_delay_min_sec", 4)), 2.0)
        inc_min = max(float(raw.get("incremental_scan_delay_min_sec", 1)), 0.5)
        return cls(
            full_scan_batch_size=min(
                max(int(raw.get("full_scan_batch_size", 50)), 1), 100
            ),
            full_scan_delay_min_sec=full_min,
            full_scan_delay_max_sec=max(
                float(raw.get("full_scan_delay_max_sec", 6)), full_min
            ),
            incremental_scan_batch_size=min(
                max(int(raw.get("incremental_scan_batch_size", 50)), 1), 100
            ),
            incremental_scan_delay_min_sec=inc_min,
            incremental_scan_delay_max_sec=max(
                float(raw.get("incremental_scan_delay_max_sec", 2)), inc_min
            ),
            transient_retry_delays_sec=tuple(
                float(value)
                for value in raw.get("transient_retry_delays_sec", (5, 15, 45))
            ),
            min_free_disk_bytes=max(
                int(raw.get("min_free_disk_bytes", 3 * 1024**3)), 0
            ),
        )


class ChannelLibraryStore(PackageCoverMixin):
    """SQLite storage for channel-library state."""

    def __init__(self, path: Union[str, Path]):
        self.path = Path(path)
        self._keyword_distribution_cache: dict[
            int, tuple[tuple[int, int, float], list[dict]]
        ] = {}
        self._resource_distribution_cache: dict[int, tuple[int, dict]] = {}

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.create_function(
            "unicode_nfkc_casefold", 1, _normalize_title, deterministic=True
        )
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    @staticmethod
    def validate_scan_mode(scan_mode: str) -> str:
        value = str(scan_mode or "").strip()
        if value not in CHANNEL_SCAN_MODES:
            raise ValueError(f"Unsupported channel scan mode: {value}")
        return value

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS schema_meta (
                    version INTEGER PRIMARY KEY,
                    applied_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS channel_library_settings (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    incremental_scan_enabled INTEGER NOT NULL DEFAULT 0
                        CHECK (incremental_scan_enabled IN (0, 1)),
                    incremental_scan_cron TEXT NOT NULL DEFAULT '',
                    incremental_scan_timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
                    incremental_scan_last_triggered_at REAL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS channel_libraries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL UNIQUE,
                    chat_type TEXT NOT NULL
                        CHECK (chat_type IN ('channel', 'supergroup')),
                    scan_mode TEXT NOT NULL DEFAULT 'messages'
                        CHECK (scan_mode IN ('messages', 'comments', 'both')),
                    username TEXT,
                    title TEXT NOT NULL,
                    source_link TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'new'
                        CHECK (status IN (
                            'new', 'indexing', 'ready', 'partial', 'paused',
                            'stopped', 'failed'
                        )),
                    fetched_through_message_id INTEGER NOT NULL DEFAULT 0,
                    indexed_through_message_id INTEGER NOT NULL DEFAULT 0,
                    index_revision INTEGER NOT NULL DEFAULT 0,
                    last_full_scan_at REAL,
                    last_incremental_scan_at REAL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS channel_scan_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    library_id INTEGER NOT NULL,
                    kind TEXT NOT NULL
                        CHECK (kind IN ('full', 'incremental', 'repair')),
                    status TEXT NOT NULL DEFAULT 'queued'
                        CHECK (status IN (
                            'queued', 'running', 'paused_user',
                            'auto_paused_download', 'waiting_rate_limit',
                            'stopped', 'completed', 'partial', 'failed'
                        )),
                    snapshot_max_message_id INTEGER NOT NULL DEFAULT 0,
                    start_message_id INTEGER NOT NULL DEFAULT 1,
                    next_message_id INTEGER NOT NULL DEFAULT 1,
                    fetched_through_message_id INTEGER NOT NULL DEFAULT 0,
                    indexed_through_message_id INTEGER NOT NULL DEFAULT 0,
                    index_revision INTEGER NOT NULL DEFAULT 0,
                    scanned_id_count INTEGER NOT NULL DEFAULT 0,
                    visible_message_count INTEGER NOT NULL DEFAULT 0,
                    media_count INTEGER NOT NULL DEFAULT 0,
                    stable_package_count INTEGER NOT NULL DEFAULT 0,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    wait_until REAL,
                    wait_reason TEXT,
                    last_error TEXT,
                    control_requested TEXT
                        CHECK (control_requested IN ('pause', 'stop')),
                    created_at REAL NOT NULL,
                    started_at REAL,
                    updated_at REAL NOT NULL,
                    completed_at REAL,
                    UNIQUE (id, library_id),
                    FOREIGN KEY (library_id) REFERENCES channel_libraries(id)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS channel_media_messages (
                    library_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    source_kind TEXT NOT NULL DEFAULT 'channel'
                        CHECK (source_kind IN ('channel', 'comment')),
                    source_chat_id INTEGER,
                    source_message_id INTEGER,
                    source_post_id INTEGER,
                    message_date TEXT,
                    media_type TEXT NOT NULL,
                    media_group_id TEXT,
                    caption TEXT,
                    file_name TEXT,
                    file_size INTEGER,
                    mime_type TEXT,
                    duration INTEGER,
                    width INTEGER,
                    height INTEGER,
                    raw_fingerprint TEXT NOT NULL,
                    first_seen_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (library_id, message_id),
                    FOREIGN KEY (library_id) REFERENCES channel_libraries(id)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS channel_source_posts (
                    library_id INTEGER NOT NULL,
                    post_id INTEGER NOT NULL,
                    message_date TEXT,
                    title TEXT NOT NULL,
                    observed_comment_count INTEGER,
                    scanned_comment_count INTEGER,
                    discussion_group_id INTEGER,
                    last_error TEXT,
                    first_seen_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    last_scanned_at REAL,
                    PRIMARY KEY (library_id, post_id),
                    FOREIGN KEY (library_id) REFERENCES channel_libraries(id)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS channel_packages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    library_id INTEGER NOT NULL,
                    package_kind TEXT NOT NULL DEFAULT 'channel'
                        CHECK (package_kind IN ('channel', 'comment')),
                    source_chat_id INTEGER,
                    source_post_id INTEGER,
                    source_comment_count INTEGER,
                    start_message_id INTEGER NOT NULL,
                    end_message_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    published_at TEXT,
                    boundary_status TEXT NOT NULL DEFAULT 'provisional'
                        CHECK (boundary_status IN (
                            'stable', 'provisional', 'uncertain', 'superseded'
                        )),
                    media_count INTEGER NOT NULL DEFAULT 0,
                    known_total_size INTEGER NOT NULL DEFAULT 0,
                    unknown_size_count INTEGER NOT NULL DEFAULT 0,
                    current_download_status TEXT NOT NULL DEFAULT 'never'
                        CHECK (current_download_status IN (
                            'never', 'queued', 'downloading', 'completed',
                            'outdated', 'failed', 'cancelled'
                        )),
                    has_successful_attempt INTEGER NOT NULL DEFAULT 0
                        CHECK (has_successful_attempt IN (0, 1)),
                    completed_revision INTEGER,
                    last_successful_at REAL,
                    last_download_task_id TEXT,
                    last_downloaded_at REAL,
                    download_attempt_count INTEGER NOT NULL DEFAULT 0,
                    superseded_by_package_id INTEGER,
                    index_revision INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE (library_id, start_message_id),
                    UNIQUE (library_id, id),
                    FOREIGN KEY (library_id) REFERENCES channel_libraries(id)
                        ON DELETE CASCADE,
                    FOREIGN KEY (library_id, superseded_by_package_id)
                        REFERENCES channel_packages(library_id, id)
                );

                CREATE TABLE IF NOT EXISTS channel_package_items (
                    library_id INTEGER NOT NULL,
                    package_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    ordinal INTEGER NOT NULL,
                    media_type TEXT NOT NULL,
                    caption_for_naming TEXT,
                    original_caption TEXT,
                    inherited_caption TEXT,
                    PRIMARY KEY (library_id, package_id, message_id),
                    UNIQUE (library_id, package_id, ordinal),
                    FOREIGN KEY (library_id, package_id)
                        REFERENCES channel_packages(library_id, id)
                        ON DELETE CASCADE,
                    FOREIGN KEY (library_id, message_id)
                        REFERENCES channel_media_messages(library_id, message_id)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS channel_scan_failures (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id INTEGER NOT NULL,
                    library_id INTEGER NOT NULL,
                    start_message_id INTEGER NOT NULL,
                    end_message_id INTEGER NOT NULL,
                    attempt_count INTEGER NOT NULL DEFAULT 1,
                    last_error TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'open'
                        CHECK (status IN ('open', 'repairing', 'resolved')),
                    reindex_anchor_start INTEGER NOT NULL,
                    uncertain_through_message_id INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    resolved_at REAL,
                    UNIQUE (id, library_id),
                    FOREIGN KEY (job_id, library_id)
                        REFERENCES channel_scan_jobs(id, library_id)
                        ON DELETE CASCADE,
                    FOREIGN KEY (library_id) REFERENCES channel_libraries(id)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS channel_scan_repair_targets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id INTEGER NOT NULL,
                    failure_id INTEGER NOT NULL,
                    library_id INTEGER NOT NULL,
                    next_message_id INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    completed_at REAL,
                    UNIQUE (job_id, failure_id),
                    FOREIGN KEY (job_id, library_id)
                        REFERENCES channel_scan_jobs(id, library_id)
                        ON DELETE CASCADE,
                    FOREIGN KEY (failure_id, library_id)
                        REFERENCES channel_scan_failures(id, library_id)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS channel_package_selections (
                    library_id INTEGER NOT NULL,
                    package_id INTEGER NOT NULL,
                    package_revision INTEGER NOT NULL,
                    selected INTEGER NOT NULL DEFAULT 1
                        CHECK (selected IN (0, 1)),
                    invalidation_reason TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (library_id, package_id),
                    FOREIGN KEY (library_id, package_id)
                        REFERENCES channel_packages(library_id, id)
                        ON DELETE CASCADE
                );

                -- 频道以外的来源（讨论组）进不去时记在这里；频道会换讨论组，
                -- 旧组失效不能算成整个频道失效
                CREATE TABLE IF NOT EXISTS channel_source_errors (
                    library_id INTEGER NOT NULL,
                    source_chat_id INTEGER NOT NULL,
                    last_error TEXT NOT NULL,
                    last_error_at REAL NOT NULL,
                    PRIMARY KEY (library_id, source_chat_id),
                    FOREIGN KEY (library_id) REFERENCES channel_libraries(id)
                        ON DELETE CASCADE
                );

                -- 资源包封面与「不要下载」名单见 module/package_covers.py
                """ + COVER_SCHEMA + """
                CREATE TABLE IF NOT EXISTS channel_download_batches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    library_id INTEGER NOT NULL,
                    source_chat_id INTEGER,
                    task_id TEXT NOT NULL UNIQUE,
                    idempotency_key TEXT NOT NULL,
                    channel_title TEXT NOT NULL,
                    dispatch_status TEXT NOT NULL DEFAULT 'pending_dispatch'
                        CHECK (dispatch_status IN (
                            'pending_dispatch', 'dispatched'
                        )),
                    status TEXT NOT NULL DEFAULT 'queued',
                    download_mode TEXT NOT NULL DEFAULT 'full'
                        CHECK (download_mode IN ('full', 'incremental')),
                    allow_redownload INTEGER NOT NULL DEFAULT 0
                        CHECK (allow_redownload IN (0, 1)),
                    last_error TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    dispatched_at REAL,
                    completed_at REAL,
                    UNIQUE (library_id, idempotency_key),
                    UNIQUE (library_id, id),
                    FOREIGN KEY (library_id) REFERENCES channel_libraries(id)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS channel_download_batch_packages (
                    batch_id INTEGER NOT NULL,
                    library_id INTEGER NOT NULL,
                    package_id INTEGER NOT NULL,
                    package_kind TEXT NOT NULL DEFAULT 'channel',
                    source_chat_id INTEGER,
                    source_post_id INTEGER,
                    package_revision INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    start_message_id INTEGER NOT NULL,
                    end_message_id INTEGER NOT NULL,
                    known_total_size INTEGER NOT NULL DEFAULT 0,
                    unknown_size_count INTEGER NOT NULL DEFAULT 0,
                    ordinal INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    last_error TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    completed_at REAL,
                    PRIMARY KEY (batch_id, package_id),
                    UNIQUE (batch_id, ordinal),
                    UNIQUE (batch_id, package_id, library_id),
                    FOREIGN KEY (library_id, batch_id)
                        REFERENCES channel_download_batches(library_id, id)
                        ON DELETE CASCADE,
                    FOREIGN KEY (library_id, package_id)
                        REFERENCES channel_packages(library_id, id)
                );

                CREATE TABLE IF NOT EXISTS channel_download_batch_items (
                    batch_id INTEGER NOT NULL,
                    package_id INTEGER NOT NULL,
                    library_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    source_chat_id INTEGER,
                    source_message_id INTEGER,
                    ordinal INTEGER NOT NULL,
                    media_type TEXT NOT NULL,
                    caption_for_naming TEXT,
                    original_caption TEXT,
                    inherited_caption TEXT,
                    PRIMARY KEY (batch_id, package_id, message_id),
                    UNIQUE (batch_id, package_id, ordinal),
                    FOREIGN KEY (batch_id, package_id, library_id)
                        REFERENCES channel_download_batch_packages(
                            batch_id, package_id, library_id
                        ) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS channel_package_auto_download_triggers (
                    library_id INTEGER NOT NULL,
                    package_id INTEGER NOT NULL,
                    package_revision INTEGER NOT NULL,
                    rule_key TEXT NOT NULL,
                    matched_keywords TEXT NOT NULL,
                    batch_id INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (
                        library_id, package_id, package_revision, rule_key
                    ),
                    FOREIGN KEY (library_id, package_id)
                        REFERENCES channel_packages(library_id, id)
                        ON DELETE CASCADE,
                    FOREIGN KEY (batch_id) REFERENCES channel_download_batches(id)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS keyword_monitor_groups (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1
                        CHECK (enabled IN (0, 1)),
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS keyword_monitor_terms (
                    group_id INTEGER NOT NULL,
                    term_type TEXT NOT NULL
                        CHECK (term_type IN (
                            'required', 'match', 'blacklist'
                        )),
                    keyword TEXT NOT NULL,
                    normalized_keyword TEXT NOT NULL,
                    ordinal INTEGER NOT NULL,
                    PRIMARY KEY (group_id, term_type, normalized_keyword),
                    UNIQUE (group_id, term_type, ordinal),
                    FOREIGN KEY (group_id) REFERENCES keyword_monitor_groups(id)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS keyword_monitor_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id INTEGER NOT NULL,
                    library_id INTEGER NOT NULL,
                    package_id INTEGER NOT NULL,
                    package_revision INTEGER NOT NULL,
                    package_title TEXT NOT NULL,
                    matched_keywords TEXT NOT NULL,
                    batch_id INTEGER NOT NULL,
                    task_id TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE (group_id, package_id, package_revision),
                    FOREIGN KEY (group_id) REFERENCES keyword_monitor_groups(id)
                        ON DELETE CASCADE,
                    FOREIGN KEY (library_id, package_id)
                        REFERENCES channel_packages(library_id, id)
                        ON DELETE CASCADE,
                    FOREIGN KEY (batch_id) REFERENCES channel_download_batches(id)
                        ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_channel_libraries_status_updated
                    ON channel_libraries(status, updated_at);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_channel_scan_jobs_active_library
                    ON channel_scan_jobs(library_id)
                    WHERE status IN (
                        'queued', 'running', 'paused_user',
                        'auto_paused_download', 'waiting_rate_limit', 'stopped'
                    );
                CREATE INDEX IF NOT EXISTS idx_channel_scan_jobs_status_created
                    ON channel_scan_jobs(status, created_at, id);
                CREATE INDEX IF NOT EXISTS idx_channel_media_messages_group
                    ON channel_media_messages(library_id, media_group_id);
                CREATE INDEX IF NOT EXISTS idx_channel_source_posts_refresh
                    ON channel_source_posts(
                        library_id, observed_comment_count, scanned_comment_count,
                        post_id
                    );
                CREATE INDEX IF NOT EXISTS idx_channel_packages_listing
                    ON channel_packages(
                        library_id, boundary_status, start_message_id, id
                    );
                CREATE INDEX IF NOT EXISTS idx_channel_packages_download_status
                    ON channel_packages(library_id, current_download_status);
                CREATE INDEX IF NOT EXISTS idx_channel_package_items_message
                    ON channel_package_items(library_id, message_id);
                CREATE INDEX IF NOT EXISTS idx_channel_scan_failures_open_range
                    ON channel_scan_failures(
                        library_id, status, start_message_id, end_message_id
                    );
                CREATE INDEX IF NOT EXISTS idx_channel_scan_repair_targets_status
                    ON channel_scan_repair_targets(job_id, status, id);
                CREATE INDEX IF NOT EXISTS idx_channel_package_selections_selected
                    ON channel_package_selections(library_id, selected, package_id);
                CREATE INDEX IF NOT EXISTS idx_channel_download_batches_dispatch
                    ON channel_download_batches(dispatch_status, created_at, id);
                CREATE INDEX IF NOT EXISTS idx_channel_download_batches_status
                    ON channel_download_batches(library_id, status, created_at);
                CREATE INDEX IF NOT EXISTS idx_channel_auto_download_triggers_batch
                    ON channel_package_auto_download_triggers(batch_id);
                CREATE INDEX IF NOT EXISTS idx_keyword_monitor_groups_enabled
                    ON keyword_monitor_groups(enabled, updated_at, id);
                CREATE INDEX IF NOT EXISTS idx_keyword_monitor_history_group
                    ON keyword_monitor_history(group_id, created_at DESC, id DESC);
                CREATE INDEX IF NOT EXISTS idx_keyword_monitor_history_batch
                    ON keyword_monitor_history(batch_id);
                """
            )
            now = time.time()
            connection.execute(
                """
                INSERT OR IGNORE INTO channel_library_settings (
                    id, incremental_scan_enabled, incremental_scan_cron,
                    incremental_scan_timezone, created_at, updated_at
                ) VALUES (1, 0, '', 'Asia/Shanghai', ?, ?)
                """,
                (now, now),
            )
            scan_job_columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(channel_scan_jobs)")
            }
            if "control_requested" not in scan_job_columns:
                connection.execute(
                    """
                    ALTER TABLE channel_scan_jobs
                    ADD COLUMN control_requested TEXT
                        CHECK (control_requested IN ('pause', 'stop'))
                    """
                )
                connection.execute(
                    "INSERT OR IGNORE INTO schema_meta (version, applied_at) VALUES (2, ?)",
                    (time.time(),),
                )
            download_batch_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(channel_download_batches)"
                )
            }
            if "channel_title" not in download_batch_columns:
                connection.execute(
                    "ALTER TABLE channel_download_batches ADD COLUMN channel_title TEXT"
                )
                connection.execute(
                    """
                    UPDATE channel_download_batches
                    SET channel_title = (
                        SELECT title FROM channel_libraries
                        WHERE channel_libraries.id = channel_download_batches.library_id
                    )
                    WHERE channel_title IS NULL
                    """
                )
                connection.execute(
                    "INSERT OR IGNORE INTO schema_meta (version, applied_at) VALUES (3, ?)",
                    (time.time(),),
                )
            batch_package_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(channel_download_batch_packages)"
                )
            }
            if "known_total_size" not in batch_package_columns:
                connection.execute(
                    """
                    ALTER TABLE channel_download_batch_packages
                    ADD COLUMN known_total_size INTEGER NOT NULL DEFAULT 0
                    """
                )
                connection.execute(
                    """
                    ALTER TABLE channel_download_batch_packages
                    ADD COLUMN unknown_size_count INTEGER NOT NULL DEFAULT 0
                    """
                )
                connection.execute(
                    """
                    UPDATE channel_download_batch_packages AS attempt
                    SET known_total_size = (
                            SELECT COALESCE(SUM(media.file_size), 0)
                            FROM channel_download_batch_items AS item
                            JOIN channel_media_messages AS media
                              ON media.library_id = item.library_id
                             AND media.message_id = item.message_id
                            WHERE item.batch_id = attempt.batch_id
                              AND item.package_id = attempt.package_id
                        ),
                        unknown_size_count = (
                            SELECT COUNT(*)
                            FROM channel_download_batch_items AS item
                            LEFT JOIN channel_media_messages AS media
                              ON media.library_id = item.library_id
                             AND media.message_id = item.message_id
                            WHERE item.batch_id = attempt.batch_id
                              AND item.package_id = attempt.package_id
                              AND (media.file_size IS NULL OR media.file_size <= 0)
                        )
                    """
                )
            library_columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(channel_libraries)")
            }
            if "scan_mode" not in library_columns:
                connection.execute(
                    """
                    ALTER TABLE channel_libraries
                    ADD COLUMN scan_mode TEXT NOT NULL DEFAULT 'messages'
                        CHECK (scan_mode IN ('messages', 'comments', 'both'))
                    """
                )
            media_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(channel_media_messages)"
                )
            }
            for column_sql in (
                "source_kind TEXT NOT NULL DEFAULT 'channel'",
                "source_chat_id INTEGER",
                "source_message_id INTEGER",
                "source_post_id INTEGER",
            ):
                column_name = column_sql.split()[0]
                if column_name not in media_columns:
                    connection.execute(
                        f"ALTER TABLE channel_media_messages ADD COLUMN {column_sql}"
                    )
            package_columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(channel_packages)")
            }
            for column_sql in (
                "package_kind TEXT NOT NULL DEFAULT 'channel'",
                "source_chat_id INTEGER",
                "source_post_id INTEGER",
                "source_comment_count INTEGER",
            ):
                column_name = column_sql.split()[0]
                if column_name not in package_columns:
                    connection.execute(
                        f"ALTER TABLE channel_packages ADD COLUMN {column_sql}"
                    )
            batch_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(channel_download_batches)"
                )
            }
            if "download_mode" not in batch_columns:
                connection.execute(
                    """
                    ALTER TABLE channel_download_batches
                    ADD COLUMN download_mode TEXT NOT NULL DEFAULT 'full'
                        CHECK (download_mode IN ('full', 'incremental'))
                    """
                )
                connection.execute(
                    "INSERT OR IGNORE INTO schema_meta (version, applied_at) VALUES (9, ?)",
                    (time.time(),),
                )
            if "source_chat_id" not in batch_columns:
                connection.execute(
                    "ALTER TABLE channel_download_batches ADD COLUMN source_chat_id INTEGER"
                )
            # 只下指定文件的批次。download_mode 的 CHECK 约束改不了，所以单独记一列，
            # 这类批次的 download_mode 仍写 incremental。
            if "item_scoped" not in batch_columns:
                connection.execute(
                    "ALTER TABLE channel_download_batches "
                    "ADD COLUMN item_scoped INTEGER NOT NULL DEFAULT 0"
                )
            batch_package_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(channel_download_batch_packages)"
                )
            }
            for column_sql in (
                "package_kind TEXT NOT NULL DEFAULT 'channel'",
                "source_chat_id INTEGER",
                "source_post_id INTEGER",
                # 这次下载落在保存根目录下的哪个子目录、各有多少文件成功/已上传/失败；
                # 任务历史被清理后仍能回答「存到哪、传到哪」。旧记录为 NULL。
                "saved_dir TEXT",
                "success_file_count INTEGER",
                "uploaded_file_count INTEGER",
                "failed_file_count INTEGER",
                # 排队前包的 current_download_status，补下没补齐时恢复用
                "previous_status TEXT",
            ):
                column_name = column_sql.split()[0]
                if column_name not in batch_package_columns:
                    connection.execute(
                        "ALTER TABLE channel_download_batch_packages "
                        f"ADD COLUMN {column_sql}"
                    )
            # 频道级错误（如频道被封、不可访问），供外部集成判断频道是否失效
            library_columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(channel_libraries)")
            }
            for column_sql in ("last_error TEXT", "last_error_at REAL"):
                column_name = column_sql.split()[0]
                if column_name not in library_columns:
                    connection.execute(
                        f"ALTER TABLE channel_libraries ADD COLUMN {column_sql}"
                    )
            batch_item_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(channel_download_batch_items)"
                )
            }
            for column_sql in (
                "source_chat_id INTEGER",
                "source_message_id INTEGER",
                # downloaded / not_found / failed；没结束或旧记录为 NULL
                "outcome TEXT",
            ):
                column_name = column_sql.split()[0]
                if column_name not in batch_item_columns:
                    connection.execute(
                        f"ALTER TABLE channel_download_batch_items ADD COLUMN {column_sql}"
                    )
            connection.execute(
                """
                UPDATE channel_media_messages
                SET source_kind = COALESCE(source_kind, 'channel'),
                    source_chat_id = COALESCE(
                        source_chat_id,
                        (SELECT chat_id FROM channel_libraries AS library
                         WHERE library.id = channel_media_messages.library_id)
                    ),
                    source_message_id = COALESCE(source_message_id, message_id)
                """
            )
            connection.execute(
                """
                UPDATE channel_packages
                SET package_kind = COALESCE(package_kind, 'channel'),
                    source_chat_id = COALESCE(
                        source_chat_id,
                        (SELECT chat_id FROM channel_libraries AS library
                         WHERE library.id = channel_packages.library_id)
                    )
                """
            )
            connection.execute(
                """
                UPDATE channel_download_batches
                SET source_chat_id = COALESCE(
                    source_chat_id,
                    (SELECT chat_id FROM channel_libraries AS library
                     WHERE library.id = channel_download_batches.library_id)
                )
                """
            )
            connection.execute(
                """
                UPDATE channel_download_batch_packages AS package
                SET package_kind = COALESCE(
                        package_kind,
                        (SELECT source.package_kind
                         FROM channel_packages AS source
                         WHERE source.id = package.package_id)
                    ),
                    source_chat_id = COALESCE(
                        source_chat_id,
                        (SELECT source.source_chat_id
                         FROM channel_packages AS source
                         WHERE source.id = package.package_id)
                    ),
                    source_post_id = COALESCE(
                        source_post_id,
                        (SELECT source.source_post_id
                         FROM channel_packages AS source
                         WHERE source.id = package.package_id)
                    )
                """
            )
            connection.execute(
                """
                UPDATE channel_download_batch_items AS item
                SET source_chat_id = COALESCE(
                        source_chat_id,
                        (SELECT media.source_chat_id
                         FROM channel_media_messages AS media
                         WHERE media.library_id = item.library_id
                           AND media.message_id = item.message_id)
                    ),
                    source_message_id = COALESCE(
                        source_message_id,
                        (SELECT media.source_message_id
                         FROM channel_media_messages AS media
                         WHERE media.library_id = item.library_id
                           AND media.message_id = item.message_id),
                        message_id
                    )
                """
            )
            connection.execute(
                "INSERT OR IGNORE INTO schema_meta (version, applied_at) VALUES (?, ?)",
                (SCHEMA_VERSION, time.time()),
            )
        os.chmod(self.path, 0o600)

    @staticmethod
    def _incremental_scan_settings_row(row: sqlite3.Row) -> dict:
        return {
            "enabled": bool(row["incremental_scan_enabled"]),
            "cron": str(row["incremental_scan_cron"]),
            "timezone": str(row["incremental_scan_timezone"]),
            "last_triggered_at": row["incremental_scan_last_triggered_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _validate_incremental_scan_settings(
        enabled: bool, expression: str, timezone: str
    ) -> tuple[bool, str, str]:
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        if not isinstance(expression, str):
            raise ValueError("cron must be a string")
        expression = expression.strip()
        if enabled and not expression:
            raise ValueError("cron is required when automatic scanning is enabled")
        if expression and (
            len(expression.split()) != 5 or not croniter.is_valid(expression)
        ):
            raise ValueError("cron must be a valid five-field expression")
        if not isinstance(timezone, str) or not timezone.strip():
            raise ValueError("timezone must be a non-empty string")
        timezone = timezone.strip()
        try:
            pytz.timezone(timezone)
        except pytz.UnknownTimeZoneError as error:
            raise ValueError("timezone must be a valid IANA timezone") from error
        return enabled, expression, timezone

    def get_incremental_scan_settings(self) -> dict:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM channel_library_settings WHERE id = 1"
            ).fetchone()
        if row is None:
            raise RuntimeError("Channel library settings are not initialized")
        return self._incremental_scan_settings_row(row)

    def save_incremental_scan_settings(
        self,
        enabled: bool,
        expression: str,
        timezone: str,
        now: Optional[float] = None,
    ) -> dict:
        enabled, expression, timezone = self._validate_incremental_scan_settings(
            enabled, expression, timezone
        )
        now = time.time() if now is None else now
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE channel_library_settings
                SET incremental_scan_enabled = ?,
                    incremental_scan_cron = ?,
                    incremental_scan_timezone = ?,
                    updated_at = ?
                WHERE id = 1
                """,
                (int(enabled), expression, timezone, now),
            )
            row = connection.execute(
                "SELECT * FROM channel_library_settings WHERE id = 1"
            ).fetchone()
        if row is None:
            raise RuntimeError("Channel library settings are not initialized")
        return self._incremental_scan_settings_row(row)

    def mark_incremental_scan_triggered(self, now: Optional[float] = None) -> dict:
        now = time.time() if now is None else now
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE channel_library_settings
                SET incremental_scan_last_triggered_at = ?, updated_at = ?
                WHERE id = 1
                """,
                (now, now),
            )
            row = connection.execute(
                "SELECT * FROM channel_library_settings WHERE id = 1"
            ).fetchone()
        if row is None:
            raise RuntimeError("Channel library settings are not initialized")
        return self._incremental_scan_settings_row(row)

    def create_or_get_library(
        self,
        chat_id: int,
        chat_type: str,
        username: Optional[str],
        title: str,
        source_link: str,
        scan_mode: str = "messages",
    ) -> tuple[dict, bool]:
        scan_mode = self.validate_scan_mode(scan_mode)
        now = time.time()
        with self.connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO channel_libraries (
                    chat_id, chat_type, scan_mode, username, title, source_link,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO NOTHING
                """,
                (
                    chat_id,
                    chat_type,
                    scan_mode,
                    username,
                    title,
                    source_link,
                    now,
                    now,
                ),
            )
            created = cursor.rowcount == 1
            if not created:
                connection.execute(
                    """
                    UPDATE channel_libraries
                    SET chat_type = ?, username = ?, title = ?, source_link = ?,
                        updated_at = ?
                    WHERE chat_id = ?
                    """,
                    (chat_type, username, title, source_link, now, chat_id),
                )
            row = connection.execute(
                "SELECT * FROM channel_libraries WHERE chat_id = ?", (chat_id,)
            ).fetchone()
        return dict(row), created

    def create_or_get_library_with_full_job(
        self,
        chat_id: int,
        chat_type: str,
        username: Optional[str],
        title: str,
        source_link: str,
        snapshot_max_message_id: int,
        scan_mode: str = "messages",
        now: Optional[float] = None,
    ) -> tuple[dict, dict, bool]:
        """Atomically create/deduplicate a library and its initial full job."""

        if snapshot_max_message_id < 0:
            raise ValueError("Invalid scan message range")
        scan_mode = self.validate_scan_mode(scan_mode)
        now = time.time() if now is None else now
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                INSERT INTO channel_libraries (
                    chat_id, chat_type, scan_mode, username, title, source_link,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO NOTHING
                """,
                (
                    chat_id,
                    chat_type,
                    scan_mode,
                    username,
                    title,
                    source_link,
                    now,
                    now,
                ),
            )
            created = cursor.rowcount == 1
            mode_changed = False
            if not created:
                existing = connection.execute(
                    "SELECT * FROM channel_libraries WHERE chat_id = ?", (chat_id,)
                ).fetchone()
                mode_changed = existing["scan_mode"] != scan_mode
                if mode_changed:
                    active = connection.execute(
                        """
                        SELECT 1 FROM channel_scan_jobs
                        WHERE library_id = ? AND status IN (
                            'queued', 'running', 'paused_user',
                            'auto_paused_download', 'waiting_rate_limit', 'stopped'
                        )
                        LIMIT 1
                        """,
                        (existing["id"],),
                    ).fetchone()
                    if active is not None:
                        raise ValueError(
                            "Cannot change scan mode while a scan is recoverable"
                        )
                connection.execute(
                    """
                    UPDATE channel_libraries
                    SET chat_type = ?, scan_mode = ?, username = ?, title = ?,
                        source_link = ?, updated_at = ?
                    WHERE chat_id = ?
                    """,
                    (
                        chat_type,
                        scan_mode,
                        username,
                        title,
                        source_link,
                        now,
                        chat_id,
                    ),
                )
            library = connection.execute(
                "SELECT * FROM channel_libraries WHERE chat_id = ?", (chat_id,)
            ).fetchone()
            job = connection.execute(
                """
                SELECT * FROM channel_scan_jobs
                WHERE library_id = ?
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
                (library["id"],),
            ).fetchone()
            if job is None or (not created and mode_changed):
                if not created and library["status"] != "new":
                    if not mode_changed:
                        raise ValueError(
                            f"Library {library['id']} has no initial scan job"
                        )
                job_id = self._insert_scan_job(
                    connection,
                    library,
                    "full",
                    1,
                    snapshot_max_message_id,
                    now,
                )
                if mode_changed:
                    connection.execute(
                        """
                        UPDATE channel_scan_jobs
                        SET next_message_id = 1,
                            fetched_through_message_id = 0,
                            indexed_through_message_id = 0
                        WHERE id = ?
                        """,
                        (job_id,),
                    )
                    excluded_kind = "comment" if scan_mode == "messages" else "channel"
                    if scan_mode != "both":
                        connection.execute(
                            """
                            UPDATE channel_packages
                            SET boundary_status = 'superseded', updated_at = ?
                            WHERE library_id = ? AND package_kind = ?
                              AND boundary_status != 'superseded'
                            """,
                            (now, library["id"], excluded_kind),
                        )
                connection.execute(
                    """
                    UPDATE channel_libraries
                    SET status = 'indexing', updated_at = ?
                    WHERE id = ?
                    """,
                    (now, library["id"]),
                )
                library = connection.execute(
                    "SELECT * FROM channel_libraries WHERE id = ?",
                    (library["id"],),
                ).fetchone()
                job = connection.execute(
                    "SELECT * FROM channel_scan_jobs WHERE id = ?", (job_id,)
                ).fetchone()
        return dict(library), dict(job), created

    def get_library(self, library_id: int) -> Optional[dict]:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM channel_libraries WHERE id = ?", (library_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    @staticmethod
    def library_version(library: Mapping[str, object]) -> str:
        """Return an opaque version covering library state and derived packages."""

        return f"{library['updated_at']!r}:{int(library['index_revision'])}"

    def get_library_overview(
        self,
        library_id: int,
        *,
        include_keyword_distribution: bool = True,
        include_resource_distribution: bool = True,
    ) -> Optional[dict]:
        """Return one library with its latest scan, counts, and failure summaries."""

        with self.connect() as connection:
            connection.execute("BEGIN")
            library = connection.execute(
                "SELECT * FROM channel_libraries WHERE id = ?", (library_id,)
            ).fetchone()
            if library is None:
                return None
            scan = connection.execute(
                """
                SELECT * FROM channel_scan_jobs
                WHERE library_id = ?
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
                (library_id,),
            ).fetchone()
            counts = connection.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM channel_packages
                     WHERE library_id = ? AND boundary_status != 'superseded')
                        AS package_count,
                    (SELECT COUNT(*) FROM channel_packages
                     WHERE library_id = ? AND boundary_status = 'stable')
                        AS stable_package_count,
                    (SELECT COUNT(*) FROM channel_media_messages
                     WHERE library_id = ?) AS media_count,
                    (SELECT COUNT(*) FROM channel_scan_failures
                     WHERE library_id = ? AND status != 'resolved')
                        AS open_failure_count,
                    (SELECT COUNT(*) FROM channel_package_selections AS s
                     JOIN channel_packages AS p
                       ON p.library_id = s.library_id AND p.id = s.package_id
                     WHERE s.library_id = ? AND s.selected = 1
                       AND s.package_revision = p.index_revision
                       AND p.boundary_status = 'stable') AS selected_count,
                    (SELECT COUNT(*) FROM channel_packages
                     WHERE library_id = ? AND boundary_status = 'stable')
                        AS available_package_count,
                    (SELECT COUNT(*) FROM channel_packages
                     WHERE library_id = ? AND boundary_status = 'stable'
                       AND has_successful_attempt = 1)
                        AS downloaded_package_count,
                    (SELECT COUNT(*) FROM channel_packages
                     WHERE library_id = ? AND boundary_status = 'stable'
                       AND has_successful_attempt = 0)
                        AS pending_download_package_count,
                    (SELECT COALESCE(SUM(known_total_size), 0)
                     FROM channel_packages
                     WHERE library_id = ? AND boundary_status = 'stable')
                        AS known_total_size,
                    (SELECT COUNT(*) FROM channel_packages
                     WHERE library_id = ? AND boundary_status = 'stable'
                       AND unknown_size_count > 0)
                        AS unknown_size_package_count
                """,
                (
                    library_id,
                    library_id,
                    library_id,
                    library_id,
                    library_id,
                    library_id,
                    library_id,
                    library_id,
                    library_id,
                    library_id,
                ),
            ).fetchone()
            actionable = ", ".join(f"'{name}'" for name in PACKAGE_ACTIONABLE_RESULTS)
            needs_action_count = connection.execute(
                f"""
                SELECT COUNT(*) FROM channel_packages AS p
                WHERE p.library_id = ? AND p.boundary_status != 'superseded'
                  AND p.current_download_status = 'failed'
                  AND ({PACKAGE_RESULT_SQL}) IN ({actionable})
                """,
                (library_id,),
            ).fetchone()[0]
            keyword_distribution = (
                self._cached_keyword_distribution(
                    connection, library_id, int(library["index_revision"])
                )
                if include_keyword_distribution
                else None
            )
            resource_distribution = (
                self._cached_resource_distribution(
                    connection, library_id, int(library["index_revision"])
                )
                if include_resource_distribution
                else None
            )
            failures = connection.execute(
                """
                SELECT * FROM channel_scan_failures
                WHERE library_id = ? AND status != 'resolved'
                ORDER BY start_message_id, id
                """,
                (library_id,),
            ).fetchall()
        library_dict = dict(library)
        result = {
            "library": library_dict,
            "library_version": self.library_version(library_dict),
            "scan": dict(scan) if scan is not None else None,
            "counts": {
                **dict(counts),
                "needs_action_package_count": int(needs_action_count),
            },
            "failures": [dict(row) for row in failures],
        }
        if keyword_distribution is not None:
            result["keyword_distribution"] = keyword_distribution
        if resource_distribution is not None:
            result["resource_distribution"] = resource_distribution
        return result

    def _cached_resource_distribution(
        self,
        connection: sqlite3.Connection,
        library_id: int,
        index_revision: int,
    ) -> dict:
        cached = self._resource_distribution_cache.get(int(library_id))
        if cached is not None and cached[0] == int(index_revision):
            return cached[1]
        distribution = self._resource_distribution_from_connection(
            connection, library_id
        )
        self._resource_distribution_cache[int(library_id)] = (
            int(index_revision),
            distribution,
        )
        return distribution

    @staticmethod
    def _resource_distribution_from_connection(
        connection: sqlite3.Connection, library_id: int
    ) -> dict:
        package_kinds = connection.execute(
            """
            SELECT package_kind, COUNT(*) AS package_count
            FROM channel_packages
            WHERE library_id = ? AND boundary_status = 'stable'
            GROUP BY package_kind
            ORDER BY package_kind
            """,
            (library_id,),
        ).fetchall()
        media_types = connection.execute(
            """
            SELECT i.media_type, COUNT(*) AS media_count
            FROM channel_package_items AS i
            JOIN channel_packages AS p
              ON p.library_id = i.library_id AND p.id = i.package_id
            WHERE p.library_id = ? AND p.boundary_status = 'stable'
            GROUP BY i.media_type
            ORDER BY i.media_type
            """,
            (library_id,),
        ).fetchall()
        published_at = connection.execute(
            """
            SELECT MIN(published_at) AS first, MAX(published_at) AS last
            FROM channel_packages
            WHERE library_id = ? AND boundary_status = 'stable'
            """,
            (library_id,),
        ).fetchone()
        return {
            "package_kinds": [dict(row) for row in package_kinds],
            "media_types": [dict(row) for row in media_types],
            "published_at": dict(published_at),
        }

    def _cached_keyword_distribution(
        self,
        connection: sqlite3.Connection,
        library_id: int,
        index_revision: int,
    ) -> list[dict]:
        monitor_revision = connection.execute(
            """
            SELECT COUNT(*) AS group_count,
                   COALESCE(MAX(updated_at), 0) AS latest_update
            FROM keyword_monitor_groups
            WHERE enabled = 1
            """
        ).fetchone()
        cache_key = (
            int(index_revision),
            int(monitor_revision["group_count"]),
            float(monitor_revision["latest_update"]),
        )
        cached = self._keyword_distribution_cache.get(int(library_id))
        if cached is not None and cached[0] == cache_key:
            return cached[1]
        distribution = self._keyword_distribution_from_connection(
            connection, library_id
        )
        self._keyword_distribution_cache[int(library_id)] = (
            cache_key,
            distribution,
        )
        return distribution

    @staticmethod
    def _keyword_distribution_from_connection(
        connection: sqlite3.Connection, library_id: int
    ) -> list[dict]:
        """Count stable packages matching each enabled monitor group and term."""

        matching_cte = """
            WITH matching_packages AS (
                SELECT DISTINCT g.id AS group_id, g.name AS group_name,
                                p.id AS package_id
                FROM keyword_monitor_groups AS g
                JOIN channel_packages AS p
                  ON p.library_id = ? AND p.boundary_status = 'stable'
                WHERE g.enabled = 1
                  AND EXISTS (
                      SELECT 1 FROM keyword_monitor_terms AS term
                      WHERE term.group_id = g.id AND term.term_type = 'match'
                        AND instr(
                            unicode_nfkc_casefold(p.title),
                            term.normalized_keyword
                        ) > 0
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM keyword_monitor_terms AS term
                      WHERE term.group_id = g.id AND term.term_type = 'required'
                        AND instr(
                            unicode_nfkc_casefold(p.title),
                            term.normalized_keyword
                        ) = 0
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM keyword_monitor_terms AS term
                      WHERE term.group_id = g.id AND term.term_type = 'blacklist'
                        AND instr(
                            unicode_nfkc_casefold(p.title),
                            term.normalized_keyword
                        ) > 0
                  )
            )
        """
        group_rows = connection.execute(
            f"""
            {matching_cte}
            SELECT group_id, group_name, COUNT(*) AS package_count
            FROM matching_packages
            GROUP BY group_id, group_name
            ORDER BY group_id
            """,
            (int(library_id),),
        ).fetchall()
        keyword_rows = connection.execute(
            f"""
            {matching_cte}
            SELECT matched.group_id, term.keyword, term.ordinal,
                   COUNT(DISTINCT matched.package_id) AS package_count
            FROM matching_packages AS matched
            JOIN channel_packages AS package
              ON package.id = matched.package_id
            JOIN keyword_monitor_terms AS term
              ON term.group_id = matched.group_id
             AND term.term_type = 'match'
             AND instr(
                 unicode_nfkc_casefold(package.title),
                 term.normalized_keyword
             ) > 0
            GROUP BY matched.group_id, term.keyword, term.ordinal
            ORDER BY matched.group_id, term.ordinal
            """,
            (int(library_id),),
        ).fetchall()
        keywords_by_group: dict[int, list[dict]] = {}
        for row in keyword_rows:
            keywords_by_group.setdefault(int(row["group_id"]), []).append(
                {
                    "keyword": row["keyword"],
                    "package_count": int(row["package_count"]),
                }
            )
        return [
            {
                "group_id": int(row["group_id"]),
                "group_name": row["group_name"],
                "package_count": int(row["package_count"]),
                "keywords": keywords_by_group.get(int(row["group_id"]), []),
            }
            for row in group_rows
        ]

    def delete_library(
        self,
        library_id: int,
        confirm_library_id: int,
        library_version: str,
    ) -> dict:
        """Atomically version-check and delete an inactive channel library."""

        if type(confirm_library_id) is not int or confirm_library_id != library_id:
            raise ValueError("Library confirmation does not match")
        if not isinstance(library_version, str) or not library_version:
            raise ValueError("Library version is required")
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            library = connection.execute(
                "SELECT * FROM channel_libraries WHERE id = ?", (library_id,)
            ).fetchone()
            if library is None:
                raise KeyError(f"Channel library {library_id} does not exist")
            library_dict = dict(library)
            if self.library_version(library_dict) != library_version:
                raise ValueError("Channel library version changed")
            active_scan = connection.execute(
                """
                SELECT 1 FROM channel_scan_jobs
                WHERE library_id = ? AND status IN (
                    'queued', 'running', 'paused_user',
                    'auto_paused_download', 'waiting_rate_limit'
                )
                LIMIT 1
                """,
                (library_id,),
            ).fetchone()
            if active_scan is not None:
                raise ValueError("Channel library has active scan work")
            active_download = connection.execute(
                """
                SELECT 1 FROM channel_download_batch_packages
                WHERE library_id = ? AND status IN ('queued', 'downloading')
                LIMIT 1
                """,
                (library_id,),
            ).fetchone()
            if active_download is not None:
                raise ValueError("Channel library has active download work")
            connection.execute(
                "DELETE FROM channel_libraries WHERE id = ?", (library_id,)
            )
        self._keyword_distribution_cache.pop(int(library_id), None)
        self._resource_distribution_cache.pop(int(library_id), None)
        return library_dict

    def cleanup_invalid_packages(
        self, library_ids: Sequence[int] = ()
    ) -> dict[str, int]:
        """Remove packages proven unavailable while preserving download history.

        Packages with no historical batch reference are deleted. Packages that
        are referenced by a download batch are retired as ``superseded`` so
        foreign-key history remains readable and the package leaves the normal
        resource listing.
        """

        normalized_ids = tuple(dict.fromkeys(int(value) for value in library_ids))
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            parameters: list[object] = []
            scope_sql = ""
            if normalized_ids:
                placeholders = ", ".join("?" for _ in normalized_ids)
                scope_sql = f" AND p.library_id IN ({placeholders})"
                parameters.extend(normalized_ids)
            rows = connection.execute(
                f"""
                SELECT p.id, p.library_id,
                       ({PACKAGE_SOURCE_ERROR_SQL.format(column="last_error")})
                           AS channel_last_error,
                       (
                           SELECT bp.status
                           FROM channel_download_batch_packages AS bp
                           WHERE bp.library_id = p.library_id
                             AND bp.package_id = p.id
                           ORDER BY bp.updated_at DESC, bp.batch_id DESC
                           LIMIT 1
                       ) AS latest_attempt_status,
                       (
                           SELECT bp.last_error
                           FROM channel_download_batch_packages AS bp
                           WHERE bp.library_id = p.library_id
                             AND bp.package_id = p.id
                           ORDER BY bp.updated_at DESC, bp.batch_id DESC
                           LIMIT 1
                       ) AS latest_attempt_error
                FROM channel_packages AS p
                JOIN channel_libraries AS l ON l.id = p.library_id
                {PACKAGE_SOURCE_JOIN_SQL}
                WHERE p.boundary_status != 'superseded'{scope_sql}
                """,
                parameters,
            ).fetchall()
            deleted_count = 0
            retired_count = 0
            skipped_active_count = 0
            for row in rows:
                invalid = row["channel_last_error"] == "channel_unavailable"
                invalid = invalid or row["latest_attempt_status"] == "not_found"
                invalid = invalid or row["latest_attempt_error"] in {
                    "not_found",
                    "channel_unavailable",
                }
                if not invalid:
                    continue
                package_key = (int(row["library_id"]), int(row["id"]))
                active = connection.execute(
                    """
                    SELECT 1
                    FROM channel_download_batch_packages
                    WHERE library_id = ? AND package_id = ?
                      AND status IN ('queued', 'downloading')
                    LIMIT 1
                    """,
                    package_key,
                ).fetchone()
                if active is not None:
                    skipped_active_count += 1
                    continue
                referenced = connection.execute(
                    """
                    SELECT 1
                    FROM channel_download_batch_packages
                    WHERE library_id = ? AND package_id = ?
                    LIMIT 1
                    """,
                    package_key,
                ).fetchone()
                referenced_by_revision = connection.execute(
                    """
                    SELECT 1
                    FROM channel_packages
                    WHERE library_id = ? AND superseded_by_package_id = ?
                    LIMIT 1
                    """,
                    package_key,
                ).fetchone()
                if referenced is None and referenced_by_revision is None:
                    connection.execute(
                        """
                        DELETE FROM channel_packages
                        WHERE library_id = ? AND id = ?
                        """,
                        package_key,
                    )
                    deleted_count += 1
                else:
                    connection.execute(
                        """
                        UPDATE channel_packages
                        SET boundary_status = 'superseded',
                            superseded_by_package_id = NULL,
                            updated_at = ?
                        WHERE library_id = ? AND id = ?
                        """,
                        (time.time(), *package_key),
                    )
                    retired_count += 1
                connection.execute(
                    """
                    UPDATE channel_package_selections
                    SET selected = 0,
                        invalidation_reason = 'package_not_stable',
                        updated_at = ?
                    WHERE library_id = ? AND package_id = ?
                    """,
                    (time.time(), *package_key),
                )
        return {
            "removed_count": deleted_count + retired_count,
            "deleted_count": deleted_count,
            "retired_count": retired_count,
            "skipped_active_count": skipped_active_count,
        }

    @staticmethod
    def _page_size(limit: int) -> int:
        if type(limit) is not int or limit < 1:
            raise ValueError("Page size must be a positive integer")
        return min(limit, MAX_PAGE_SIZE)

    @staticmethod
    def _package_predicate(
        library_id: int, package_filter: PackageFilter
    ) -> tuple[str, list[object]]:
        if not isinstance(package_filter, PackageFilter):
            raise TypeError("package_filter must be a PackageFilter")
        if package_filter.q is not None and not isinstance(package_filter.q, str):
            raise ValueError("q must be a string")
        if type(package_filter.include_unknown_size) is not bool:
            raise ValueError("include_unknown_size must be a boolean")

        numeric_fields = (
            "message_id_min",
            "message_id_max",
            "media_count_min",
            "media_count_max",
            "size_min",
            "size_max",
        )
        numeric_values = {}
        for field_name in numeric_fields:
            value = getattr(package_filter, field_name)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"{field_name} must be a non-negative integer")
            numeric_values[field_name] = value
        for lower_name, upper_name in (
            ("message_id_min", "message_id_max"),
            ("media_count_min", "media_count_max"),
            ("size_min", "size_max"),
        ):
            lower = numeric_values[lower_name]
            upper = numeric_values[upper_name]
            if lower is not None and upper is not None and lower > upper:
                raise ValueError(f"{lower_name} must not exceed {upper_name}")

        if (
            package_filter.download_status is not None
            and package_filter.download_status not in PACKAGE_DOWNLOAD_STATUSES
        ):
            raise ValueError("Unsupported package download status")
        if (
            package_filter.download_result is not None
            and package_filter.download_result not in PACKAGE_RESULT_FILTERS
        ):
            raise ValueError("Unsupported package download result")
        if package_filter.package_id is not None and (
            type(package_filter.package_id) is not int
            or package_filter.package_id < 1
        ):
            raise ValueError("package_id must be a positive integer")
        date_from = (
            _normalize_utc_boundary(package_filter.date_from, "date_from")
            if package_filter.date_from is not None
            else None
        )
        date_to = (
            _normalize_utc_boundary(package_filter.date_to, "date_to")
            if package_filter.date_to is not None
            else None
        )
        if date_from is not None and date_to is not None and date_from >= date_to:
            raise ValueError("date_from must be before date_to")

        predicates = [
            "p.library_id = ?",
            "p.boundary_status != 'superseded'",
        ]
        parameters: list[object] = [library_id]
        if package_filter.q is not None:
            normalized_query = _normalize_title(package_filter.q)
            if normalized_query:
                predicates.append("instr(unicode_nfkc_casefold(p.title), ?) > 0")
                parameters.append(normalized_query)
        if date_from is not None:
            predicates.append("p.published_at >= ?")
            parameters.append(date_from)
        if date_to is not None:
            predicates.append("p.published_at < ?")
            parameters.append(date_to)
        if package_filter.message_id_min is not None:
            predicates.append("COALESCE(p.source_post_id, p.end_message_id) >= ?")
            parameters.append(package_filter.message_id_min)
        if package_filter.message_id_max is not None:
            predicates.append("COALESCE(p.source_post_id, p.start_message_id) <= ?")
            parameters.append(package_filter.message_id_max)
        if package_filter.media_count_min is not None:
            predicates.append("p.media_count >= ?")
            parameters.append(package_filter.media_count_min)
        if package_filter.media_count_max is not None:
            predicates.append("p.media_count <= ?")
            parameters.append(package_filter.media_count_max)
        size_filter_active = (
            package_filter.size_min is not None or package_filter.size_max is not None
        )
        if package_filter.size_min is not None:
            predicates.append("p.known_total_size >= ?")
            parameters.append(package_filter.size_min)
        if package_filter.size_max is not None:
            predicates.append("p.known_total_size <= ?")
            parameters.append(package_filter.size_max)
        if size_filter_active and not package_filter.include_unknown_size:
            predicates.append("p.unknown_size_count = 0")
        if package_filter.download_status is not None:
            predicates.append("p.current_download_status = ?")
            parameters.append(package_filter.download_status)
        result = package_filter.download_result
        if result == PACKAGE_RESULT_NEEDS_ACTION:
            actionable = ", ".join(f"'{name}'" for name in PACKAGE_ACTIONABLE_RESULTS)
            predicates.append(
                "p.current_download_status = 'failed' "
                f"AND ({PACKAGE_RESULT_SQL}) IN ({actionable})"
            )
        elif result in PACKAGE_FAILED_RESULTS:
            predicates.append(
                f"p.current_download_status = 'failed' AND ({PACKAGE_RESULT_SQL}) = ?"
            )
            parameters.append(result)
        elif result is not None:
            predicates.append("p.current_download_status = ?")
            parameters.append(result)
        if package_filter.package_id is not None:
            predicates.append("p.id = ?")
            parameters.append(package_filter.package_id)
        return " AND ".join(predicates), parameters

    @classmethod
    def _aggregate_package_predicate(
        cls,
        library_ids: Sequence[int],
        package_filter: PackageFilter,
    ) -> tuple[str, list[object]]:
        predicate, parameters = cls._package_predicate(0, package_filter)
        predicate = predicate.replace("p.library_id = ? AND ", "", 1)
        parameters = parameters[1:]
        normalized_ids = tuple(dict.fromkeys(int(value) for value in library_ids))
        if normalized_ids:
            placeholders = ", ".join("?" for _ in normalized_ids)
            predicate = f"p.library_id IN ({placeholders}) AND {predicate}"
            parameters = [*normalized_ids, *parameters]
        return predicate, parameters

    def list_libraries(
        self,
        cursor: Optional[str] = None,
        limit: int = DEFAULT_PAGE_SIZE,
    ) -> QueryPage:
        """List libraries in stable descending-ID order without offsets."""

        page_size = self._page_size(limit)
        parameters: list[object] = []
        cursor_sql = ""
        if cursor is not None:
            decoded = _decode_cursor(cursor, frozenset({"id"}))
            cursor_sql = "WHERE id < ?"
            parameters.append(decoded["id"])
        parameters.append(page_size + 1)
        with self.connect() as connection:
            connection.execute("BEGIN")
            rows = connection.execute(
                f"""
                SELECT * FROM channel_libraries
                {cursor_sql}
                ORDER BY id DESC
                LIMIT ?
                """,
                parameters,
            ).fetchall()
        has_more = len(rows) > page_size
        page_rows = rows[:page_size]
        next_cursor = (
            _encode_cursor({"id": int(page_rows[-1]["id"])}) if has_more else None
        )
        return QueryPage([dict(row) for row in page_rows], next_cursor)

    @staticmethod
    def _validated_monitor_terms(values: Sequence[object]) -> list[tuple[str, str]]:
        terms = []
        seen = set()
        for value in values:
            keyword = str(value).strip()
            normalized = _normalize_title(keyword)
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            terms.append((keyword, normalized))
        return terms

    @staticmethod
    def _monitor_group_from_connection(
        connection: sqlite3.Connection, group_id: int
    ) -> Optional[dict]:
        row = connection.execute(
            """
            SELECT g.*,
                   COUNT(DISTINCT h.id) AS history_count,
                   MAX(h.created_at) AS last_triggered_at
            FROM keyword_monitor_groups AS g
            LEFT JOIN keyword_monitor_history AS h ON h.group_id = g.id
            WHERE g.id = ?
            GROUP BY g.id
            """,
            (group_id,),
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        term_rows = connection.execute(
            """
            SELECT term_type, keyword
            FROM keyword_monitor_terms
            WHERE group_id = ?
            ORDER BY term_type, ordinal
            """,
            (group_id,),
        ).fetchall()
        result["enabled"] = bool(result["enabled"])
        result["required_keywords"] = [
            item["keyword"] for item in term_rows if item["term_type"] == "required"
        ]
        result["match_keywords"] = [
            item["keyword"] for item in term_rows if item["term_type"] == "match"
        ]
        result["blacklist_keywords"] = [
            item["keyword"] for item in term_rows if item["term_type"] == "blacklist"
        ]
        return result

    def list_keyword_monitor_groups(self) -> list[dict]:
        """List monitor groups with compact trigger summaries."""

        with self.connect() as connection:
            group_ids = [
                int(row["id"])
                for row in connection.execute(
                    "SELECT id FROM keyword_monitor_groups ORDER BY updated_at DESC, id DESC"
                )
            ]
            return [
                self._monitor_group_from_connection(connection, group_id)
                for group_id in group_ids
            ]

    def get_keyword_monitor_group(self, group_id: int) -> Optional[dict]:
        with self.connect() as connection:
            return self._monitor_group_from_connection(connection, int(group_id))

    def save_keyword_monitor_group(
        self,
        name: str,
        required_keywords: Sequence[object],
        match_keywords: Sequence[object],
        blacklist_keywords: Sequence[object],
        enabled: bool = True,
        group_id: Optional[int] = None,
        now: Optional[float] = None,
    ) -> dict:
        """Create or replace one database-owned keyword monitor group."""

        group_name = str(name).strip()
        if not group_name:
            raise ValueError("Monitor group name is required")
        if len(group_name) > 120:
            raise ValueError("Monitor group name is too long")
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        terms = {
            "required": self._validated_monitor_terms(required_keywords),
            "match": self._validated_monitor_terms(match_keywords),
            "blacklist": self._validated_monitor_terms(blacklist_keywords),
        }
        if not terms["match"]:
            raise ValueError("At least one match keyword is required")
        if sum(len(items) for items in terms.values()) > 500:
            raise ValueError("Monitor group has too many keywords")

        now = time.time() if now is None else now
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if group_id is None:
                group_id = int(
                    connection.execute(
                        """
                        INSERT INTO keyword_monitor_groups (
                            name, enabled, created_at, updated_at
                        ) VALUES (?, ?, ?, ?)
                        """,
                        (group_name, int(enabled), now, now),
                    ).lastrowid
                )
            else:
                cursor = connection.execute(
                    """
                    UPDATE keyword_monitor_groups
                    SET name = ?, enabled = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (group_name, int(enabled), now, int(group_id)),
                )
                if cursor.rowcount != 1:
                    raise KeyError(f"Keyword monitor group {group_id} does not exist")
                connection.execute(
                    "DELETE FROM keyword_monitor_terms WHERE group_id = ?",
                    (int(group_id),),
                )
            connection.executemany(
                """
                INSERT INTO keyword_monitor_terms (
                    group_id, term_type, keyword, normalized_keyword, ordinal
                ) VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (int(group_id), term_type, keyword, normalized, ordinal)
                    for term_type, values in terms.items()
                    for ordinal, (keyword, normalized) in enumerate(values, start=1)
                ],
            )
            result = self._monitor_group_from_connection(connection, int(group_id))
        return result

    def delete_keyword_monitor_group(self, group_id: int) -> bool:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "DELETE FROM keyword_monitor_groups WHERE id = ?", (int(group_id),)
            )
        return cursor.rowcount == 1

    def list_keyword_monitor_history(
        self,
        group_id: int,
        cursor: Optional[str] = None,
        limit: int = DEFAULT_PAGE_SIZE,
    ) -> QueryPage:
        """List one group's trigger and live download status history."""

        page_size = self._page_size(limit)
        parameters: list[object] = [int(group_id)]
        cursor_sql = ""
        if cursor is not None:
            decoded = _decode_cursor(cursor, frozenset({"id"}))
            cursor_sql = "AND h.id < ?"
            parameters.append(decoded["id"])
        parameters.append(page_size + 1)
        with self.connect() as connection:
            if (
                connection.execute(
                    "SELECT 1 FROM keyword_monitor_groups WHERE id = ?",
                    (int(group_id),),
                ).fetchone()
                is None
            ):
                raise KeyError(f"Keyword monitor group {group_id} does not exist")
            rows = connection.execute(
                f"""
                SELECT h.*, l.title AS channel_title, l.chat_id,
                       b.status AS batch_status,
                       bp.status AS package_download_status,
                       bp.last_error,
                       CASE WHEN b.status = 'queued' THEN (
                           SELECT COUNT(*)
                           FROM channel_download_batches AS queued_batch
                           WHERE queued_batch.dispatch_status = 'dispatched'
                             AND queued_batch.status = 'queued'
                             AND (
                                 queued_batch.created_at < b.created_at
                                 OR (
                                     queued_batch.created_at = b.created_at
                                     AND queued_batch.id <= b.id
                                 )
                             )
                       ) END AS queue_position
                FROM keyword_monitor_history AS h
                JOIN channel_libraries AS l ON l.id = h.library_id
                JOIN channel_download_batches AS b ON b.id = h.batch_id
                JOIN channel_download_batch_packages AS bp
                  ON bp.batch_id = h.batch_id AND bp.package_id = h.package_id
                WHERE h.group_id = ? {cursor_sql}
                ORDER BY h.id DESC
                LIMIT ?
                """,
                parameters,
            ).fetchall()
        has_more = len(rows) > page_size
        page_rows = rows[:page_size]
        items = []
        for row in page_rows:
            item = dict(row)
            item["matched_keywords"] = json.loads(item["matched_keywords"])
            items.append(item)
        next_cursor = (
            _encode_cursor({"id": int(page_rows[-1]["id"])}) if has_more else None
        )
        return QueryPage(items, next_cursor)

    def get_keyword_monitor_summary(self, group_id: int) -> dict:
        """Return durable package-level progress for one monitor group."""

        with self.connect() as connection:
            if (
                connection.execute(
                    "SELECT 1 FROM keyword_monitor_groups WHERE id = ?",
                    (int(group_id),),
                ).fetchone()
                is None
            ):
                raise KeyError(f"Keyword monitor group {group_id} does not exist")
            row = connection.execute(
                """
                SELECT COUNT(*) AS total_count,
                       SUM(CASE WHEN bp.status = 'queued' THEN 1 ELSE 0 END)
                           AS queued_count,
                       SUM(CASE WHEN bp.status = 'downloading' THEN 1 ELSE 0 END)
                           AS downloading_count,
                       SUM(CASE WHEN bp.status = 'completed' THEN 1 ELSE 0 END)
                           AS completed_count,
                       SUM(CASE WHEN bp.status IN (
                           'completed_with_errors', 'failed',
                           'upload_failed', 'not_found'
                       ) THEN 1 ELSE 0 END) AS failed_count,
                       SUM(CASE WHEN bp.status = 'cancelled' THEN 1 ELSE 0 END)
                           AS cancelled_count,
                       MAX(bp.updated_at) AS updated_at
                FROM keyword_monitor_history AS h
                JOIN channel_download_batch_packages AS bp
                  ON bp.batch_id = h.batch_id AND bp.package_id = h.package_id
                WHERE h.group_id = ?
                """,
                (int(group_id),),
            ).fetchone()
        result = {key: row[key] for key in row.keys()}
        for key in (
            "total_count",
            "queued_count",
            "downloading_count",
            "completed_count",
            "failed_count",
            "cancelled_count",
        ):
            result[key] = int(result[key] or 0)
        result["processed_count"] = (
            result["completed_count"]
            + result["failed_count"]
            + result["cancelled_count"]
        )
        return result

    def list_keyword_monitor_retry_task_ids(self, group_id: int) -> list[str]:
        """List each failed monitor batch once in chronological order."""

        with self.connect() as connection:
            if (
                connection.execute(
                    "SELECT 1 FROM keyword_monitor_groups WHERE id = ?",
                    (int(group_id),),
                ).fetchone()
                is None
            ):
                raise KeyError(f"Keyword monitor group {group_id} does not exist")
            rows = connection.execute(
                """
                SELECT h.task_id, MIN(h.id) AS first_history_id
                FROM keyword_monitor_history AS h
                JOIN channel_download_batches AS b ON b.id = h.batch_id
                JOIN channel_download_batch_packages AS bp
                  ON bp.batch_id = h.batch_id AND bp.package_id = h.package_id
                WHERE h.group_id = ?
                  AND b.status IN ('completed_with_errors', 'failed')
                  AND bp.status IN (
                      'completed_with_errors', 'failed',
                      'upload_failed', 'not_found'
                  )
                GROUP BY h.task_id
                ORDER BY first_history_id
                """,
                (int(group_id),),
            ).fetchall()
        return [str(row["task_id"]) for row in rows]

    def plan_monitor_retry(
        self, batch_id: int, delays: Sequence[float], now: Optional[float] = None
    ) -> Optional[float]:
        """给失败的监控批次记下一次重试，返回到点时间；已排着或次数用完返回 None。"""

        now = time.time() if now is None else now
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            attempts = connection.execute(
                "SELECT matched_keywords FROM channel_package_auto_download_triggers "
                "WHERE batch_id = ? AND rule_key LIKE ?",
                (batch_id, f"{MONITOR_RETRY_PREFIX}%"),
            ).fetchall()
            if len(attempts) >= len(delays) or any(
                row["matched_keywords"] == MONITOR_RETRY_PENDING for row in attempts
            ):
                return None
            package = connection.execute(
                "SELECT library_id, package_id, package_revision "
                "FROM channel_download_batch_packages WHERE batch_id = ? "
                "ORDER BY ordinal LIMIT 1",
                (batch_id,),
            ).fetchone()
            if package is None:
                return None
            due = now + delays[len(attempts)]
            connection.execute(
                """
                INSERT INTO channel_package_auto_download_triggers (
                    library_id, package_id, package_revision, rule_key,
                    matched_keywords, batch_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    package["library_id"],
                    package["package_id"],
                    package["package_revision"],
                    f"{MONITOR_RETRY_PREFIX}{batch_id}:{len(attempts) + 1}",
                    MONITOR_RETRY_PENDING,
                    batch_id,
                    due,
                ),
            )
        return due

    def list_pending_monitor_retries(self) -> list[tuple[int, float]]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT batch_id, created_at "
                "FROM channel_package_auto_download_triggers "
                "WHERE rule_key LIKE ? AND matched_keywords = ? ORDER BY created_at",
                (f"{MONITOR_RETRY_PREFIX}%", MONITOR_RETRY_PENDING),
            ).fetchall()
        return [(int(row["batch_id"]), float(row["created_at"])) for row in rows]

    def finish_monitor_retry(self, batch_id: int) -> None:
        with self.connect() as connection:
            connection.execute(
                "UPDATE channel_package_auto_download_triggers "
                "SET matched_keywords = ? "
                "WHERE batch_id = ? AND rule_key LIKE ? AND matched_keywords = ?",
                (
                    MONITOR_RETRY_DONE,
                    batch_id,
                    f"{MONITOR_RETRY_PREFIX}%",
                    MONITOR_RETRY_PENDING,
                ),
            )

    def monitor_batch_still_wanted(self, batch_id: int) -> bool:
        """命中它的监控组还启用、关键词还匹配，且之后没有别的下载接手这个包。"""

        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT h.group_id, p.title
                FROM keyword_monitor_history AS h
                JOIN channel_download_batches AS b ON b.id = h.batch_id
                JOIN channel_packages AS p ON p.id = h.package_id
                WHERE h.batch_id = ?
                  AND p.boundary_status != 'superseded'
                  AND p.last_download_task_id = b.task_id
                """,
                (batch_id,),
            ).fetchall()
        for row in rows:
            group = self.get_keyword_monitor_group(int(row["group_id"]))
            if (
                group is not None
                and group["enabled"]
                and _monitor_matches(group, row["title"])
            ):
                return True
        return False

    def list_keyword_monitor_candidates(self, group_id: int) -> list[dict]:
        """Return cross-channel stable packages matching one monitor group."""

        group = self.get_keyword_monitor_group(group_id)
        if group is None:
            raise KeyError(f"Keyword monitor group {group_id} does not exist")
        if not group["enabled"]:
            return []
        if not group["match_keywords"]:
            return []
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT p.*, l.chat_id, l.title AS channel_title
                FROM channel_packages AS p
                JOIN channel_libraries AS l ON l.id = p.library_id
                WHERE p.boundary_status = 'stable'
                  AND (
                      (p.current_download_status = 'never'
                       AND p.has_successful_attempt = 0)
                      -- 下载过但内容已更新的包：由调用方按增量方式补下新增
                      OR (p.current_download_status = 'outdated'
                          AND p.has_successful_attempt = 1)
                  )
                  AND NOT EXISTS (
                      SELECT 1
                      FROM keyword_monitor_history AS h
                      WHERE h.group_id = ?
                        AND h.package_id = p.id
                        AND h.package_revision = p.index_revision
                  )
                ORDER BY COALESCE(p.published_at, ''), p.library_id,
                         p.start_message_id, p.id
                """,
                (int(group_id),),
            ).fetchall()
        candidates = []
        for row in rows:
            matched = _monitor_matches(group, row["title"])
            if not matched:
                continue
            item = dict(row)
            item["matched_keywords"] = matched
            candidates.append(item)
        return candidates

    def list_packages(
        self,
        library_id: int,
        package_filter: PackageFilter,
        cursor: Optional[str] = None,
        limit: int = DEFAULT_PAGE_SIZE,
    ) -> QueryPage:
        """List filtered packages using a descending composite keyset."""

        page_size = self._page_size(limit)
        predicate, parameters = self._package_predicate(library_id, package_filter)
        if cursor is not None:
            decoded = _decode_cursor(cursor, frozenset({"start_message_id", "id"}))
            predicate = (
                f"{predicate} AND "
                "(p.start_message_id < ? OR "
                "(p.start_message_id = ? AND p.id < ?))"
            )
            parameters.extend(
                [
                    decoded["start_message_id"],
                    decoded["start_message_id"],
                    decoded["id"],
                ]
            )
        parameters.append(page_size + 1)
        with self.connect() as connection:
            connection.execute("BEGIN")
            library = connection.execute(
                "SELECT index_revision FROM channel_libraries WHERE id = ?",
                (library_id,),
            ).fetchone()
            if library is None:
                raise KeyError(f"Channel library {library_id} does not exist")
            rows = connection.execute(
                f"""
                SELECT p.*,
                       ({PACKAGE_RESULT_SQL}) AS download_result,
                       s.package_revision AS selection_revision,
                       s.selected AS stored_selected,
                       s.invalidation_reason AS stored_invalidation_reason
                FROM channel_packages AS p
                LEFT JOIN channel_package_selections AS s
                  ON s.library_id = p.library_id AND s.package_id = p.id
                WHERE {predicate}
                ORDER BY p.start_message_id DESC, p.id DESC
                LIMIT ?
                """,
                parameters,
            ).fetchall()
        has_more = len(rows) > page_size
        page_rows = rows[:page_size]
        items = []
        for row in page_rows:
            item = dict(row)
            selected = (
                item["stored_selected"] == 1
                and item["selection_revision"] == item["index_revision"]
                and item["boundary_status"] == "stable"
            )
            invalidation_reason = item.pop("stored_invalidation_reason")
            if invalidation_reason is None and item["stored_selected"] == 1:
                if item["selection_revision"] != item["index_revision"]:
                    invalidation_reason = "package_revision_changed"
                elif item["boundary_status"] != "stable":
                    invalidation_reason = "package_not_stable"
            item.pop("stored_selected")
            item["selected"] = selected
            item["selection_invalidation_reason"] = invalidation_reason
            item["selectable"] = item["boundary_status"] == "stable"
            item["unselectable_reason"] = (
                None if item["selectable"] else "package_not_stable"
            )
            item["size_is_exact"] = item["unknown_size_count"] == 0
            items.append(item)
        next_cursor = (
            _encode_cursor(
                {
                    "start_message_id": int(page_rows[-1]["start_message_id"]),
                    "id": int(page_rows[-1]["id"]),
                }
            )
            if has_more
            else None
        )
        return QueryPage(items, next_cursor, int(library["index_revision"]))

    def list_packages_aggregate(
        self,
        library_ids: Sequence[int],
        package_filter: PackageFilter,
        cursor: Optional[str] = None,
        limit: int = DEFAULT_PAGE_SIZE,
    ) -> QueryPage:
        """List packages across all or selected channel libraries."""

        page_size = self._page_size(limit)
        predicate, parameters = self._aggregate_package_predicate(
            library_ids, package_filter
        )
        if cursor is not None:
            decoded = _decode_cursor(cursor, frozenset({"id"}))
            predicate = f"{predicate} AND p.id < ?"
            parameters.append(decoded["id"])
        parameters.append(page_size + 1)
        with self.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT p.*, l.chat_id, l.title AS channel_title,
                       l.username AS channel_username,
                       ({PACKAGE_SOURCE_ERROR_SQL.format(column="last_error")})
                           AS channel_last_error,
                       ({PACKAGE_SOURCE_ERROR_SQL.format(column="last_error_at")})
                           AS channel_last_error_at,
                       (SELECT bp.last_error
                        FROM channel_download_batch_packages AS bp
                        JOIN channel_download_batches AS b ON b.id = bp.batch_id
                        WHERE b.task_id = p.last_download_task_id
                          AND bp.package_id = p.id) AS last_download_error,
                       ({PACKAGE_RESULT_SQL}) AS download_result,
                       -- 最近一次还没落盘或一个都没下到时，沿用之前的保存位置
                       CASE WHEN p.last_download_task_id IS NOT NULL
                            THEN COALESCE(lbp.saved_dir, (
                                SELECT earlier.saved_dir
                                FROM channel_download_batch_packages AS earlier
                                WHERE earlier.library_id = p.library_id
                                  AND earlier.package_id = p.id
                                  AND earlier.saved_dir IS NOT NULL
                                ORDER BY earlier.batch_id DESC LIMIT 1
                            )) END AS last_saved_dir,
                       lbp.success_file_count AS last_success_file_count,
                       lbp.uploaded_file_count AS last_uploaded_file_count,
                       lbp.failed_file_count AS last_failed_file_count,
                       s.package_revision AS selection_revision,
                       s.selected AS stored_selected,
                       s.invalidation_reason AS stored_invalidation_reason
                FROM channel_packages AS p
                JOIN channel_libraries AS l ON l.id = p.library_id
                {PACKAGE_SOURCE_JOIN_SQL}
                LEFT JOIN channel_download_batches AS lb
                  ON lb.task_id = p.last_download_task_id
                LEFT JOIN channel_download_batch_packages AS lbp
                  ON lbp.batch_id = lb.id AND lbp.package_id = p.id
                LEFT JOIN channel_package_selections AS s
                  ON s.library_id = p.library_id AND s.package_id = p.id
                WHERE {predicate}
                ORDER BY p.id DESC
                LIMIT ?
                """,
                parameters,
            ).fetchall()
        has_more = len(rows) > page_size
        page_rows = rows[:page_size]
        items = []
        for row in page_rows:
            item = dict(row)
            item["selected"] = (
                item.pop("stored_selected") == 1
                and item["selection_revision"] == item["index_revision"]
                and item["boundary_status"] == "stable"
            )
            invalidation_reason = item.pop("stored_invalidation_reason")
            if invalidation_reason is None and item["selection_revision"] is not None:
                if item["selection_revision"] != item["index_revision"]:
                    invalidation_reason = "package_revision_changed"
                elif item["boundary_status"] != "stable":
                    invalidation_reason = "package_not_stable"
            item["selection_invalidation_reason"] = invalidation_reason
            item["selectable"] = item["boundary_status"] == "stable"
            item["unselectable_reason"] = (
                None if item["selectable"] else "package_not_stable"
            )
            item["size_is_exact"] = item["unknown_size_count"] == 0
            items.append(item)
        next_cursor = (
            _encode_cursor({"id": int(page_rows[-1]["id"])}) if has_more else None
        )
        return QueryPage(items, next_cursor)

    def count_packages_by_result(
        self,
        library_ids: Sequence[int],
        package_filter: PackageFilter,
    ) -> dict:
        """Count packages per fine-grained result, ignoring any status filter."""

        base_filter = dataclass_replace(
            package_filter,
            download_status=None,
            download_result=None,
            package_id=None,
        )
        predicate, parameters = self._aggregate_package_predicate(
            library_ids, base_filter
        )
        with self.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT ({PACKAGE_RESULT_SQL}) AS download_result, COUNT(*) AS total
                FROM channel_packages AS p
                WHERE {predicate}
                GROUP BY download_result
                """,
                parameters,
            ).fetchall()
        counts = {row["download_result"]: int(row["total"]) for row in rows}
        return {
            "total": sum(counts.values()),
            PACKAGE_RESULT_NEEDS_ACTION: sum(
                counts.get(name, 0) for name in PACKAGE_ACTIONABLE_RESULTS
            ),
            "by_result": counts,
        }

    def get_package(self, package_id: int) -> Optional[dict]:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT p.*, l.chat_id, l.title AS channel_title
                FROM channel_packages AS p
                JOIN channel_libraries AS l ON l.id = p.library_id
                WHERE p.id = ?
                """,
                (int(package_id),),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_package_items_aggregate(
        self,
        package_id: int,
        cursor: Optional[str] = None,
        limit: int = DEFAULT_PAGE_SIZE,
    ) -> QueryPage:
        package = self.get_package(package_id)
        if package is None:
            raise KeyError(f"Channel package {package_id} does not exist")
        return self.list_package_items(
            int(package["library_id"]), int(package_id), cursor=cursor, limit=limit
        )

    def list_package_items(
        self,
        library_id: int,
        package_id: int,
        cursor: Optional[str] = None,
        limit: int = DEFAULT_PAGE_SIZE,
    ) -> QueryPage:
        """List one package's media details using an ascending item keyset."""

        page_size = self._page_size(limit)
        cursor_sql = ""
        parameters: list[object] = [library_id, package_id]
        if cursor is not None:
            decoded = _decode_cursor(cursor, frozenset({"ordinal", "message_id"}))
            cursor_sql = (
                "AND (i.ordinal > ? OR " "(i.ordinal = ? AND i.message_id > ?))"
            )
            parameters.extend(
                [decoded["ordinal"], decoded["ordinal"], decoded["message_id"]]
            )
        parameters.append(page_size + 1)
        with self.connect() as connection:
            connection.execute("BEGIN")
            library = connection.execute(
                "SELECT index_revision FROM channel_libraries WHERE id = ?",
                (library_id,),
            ).fetchone()
            if library is None:
                raise KeyError(f"Channel library {library_id} does not exist")
            package = connection.execute(
                """
                SELECT id FROM channel_packages
                WHERE library_id = ? AND id = ?
                """,
                (library_id, package_id),
            ).fetchone()
            if package is None:
                raise KeyError(f"Channel package {package_id} does not exist")
            rows = connection.execute(
                f"""
                SELECT i.*, m.message_date, m.media_group_id, m.caption,
                       m.file_name, m.file_size, m.mime_type, m.duration,
                       m.width, m.height, m.source_kind, m.source_chat_id,
                       m.source_message_id, m.source_post_id
                FROM channel_package_items AS i
                JOIN channel_media_messages AS m
                  ON m.library_id = i.library_id AND m.message_id = i.message_id
                WHERE i.library_id = ? AND i.package_id = ?
                  {cursor_sql}
                ORDER BY i.ordinal, i.message_id
                LIMIT ?
                """,
                parameters,
            ).fetchall()
        has_more = len(rows) > page_size
        page_rows = rows[:page_size]
        next_cursor = (
            _encode_cursor(
                {
                    "ordinal": int(page_rows[-1]["ordinal"]),
                    "message_id": int(page_rows[-1]["message_id"]),
                }
            )
            if has_more
            else None
        )
        return QueryPage(
            [dict(row) for row in page_rows],
            next_cursor,
            int(library["index_revision"]),
        )

    def set_package_selected(
        self,
        library_id: int,
        package_id: int,
        selected: bool,
        now: Optional[float] = None,
    ) -> dict:
        """Persist one package selection bound to its current revision."""

        if type(selected) is not bool:
            raise ValueError("selected must be a boolean")
        now = time.time() if now is None else now
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            package = connection.execute(
                """
                SELECT * FROM channel_packages
                WHERE library_id = ? AND id = ?
                """,
                (library_id, package_id),
            ).fetchone()
            if package is None:
                library = connection.execute(
                    "SELECT id FROM channel_libraries WHERE id = ?", (library_id,)
                ).fetchone()
                if library is None:
                    raise KeyError(f"Channel library {library_id} does not exist")
                raise KeyError(f"Channel package {package_id} does not exist")
            if selected and package["boundary_status"] != "stable":
                raise ValueError("Package is not stable and cannot be selected")
            if selected:
                connection.execute(
                    """
                    INSERT INTO channel_package_selections (
                        library_id, package_id, package_revision, selected,
                        invalidation_reason, created_at, updated_at
                    ) VALUES (?, ?, ?, 1, NULL, ?, ?)
                    ON CONFLICT(library_id, package_id) DO UPDATE SET
                        package_revision = excluded.package_revision,
                        selected = 1, invalidation_reason = NULL,
                        updated_at = excluded.updated_at
                    """,
                    (
                        library_id,
                        package_id,
                        package["index_revision"],
                        now,
                        now,
                    ),
                )
            else:
                connection.execute(
                    """
                    DELETE FROM channel_package_selections
                    WHERE library_id = ? AND package_id = ?
                    """,
                    (library_id, package_id),
                )
        return {
            "library_id": library_id,
            "package_id": package_id,
            "package_revision": int(package["index_revision"]),
            "selected": selected,
            "invalidation_reason": None,
        }

    def select_filtered(
        self,
        library_id: int,
        package_filter: PackageFilter,
        now: Optional[float] = None,
    ) -> dict[str, int]:
        """Select every matching stable package with one INSERT-SELECT."""

        predicate, parameters = self._package_predicate(library_id, package_filter)
        now = time.time() if now is None else now
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            library = connection.execute(
                "SELECT id FROM channel_libraries WHERE id = ?", (library_id,)
            ).fetchone()
            if library is None:
                raise KeyError(f"Channel library {library_id} does not exist")
            counts = connection.execute(
                f"""
                SELECT COUNT(*) AS matching_count,
                       COALESCE(SUM(
                           CASE WHEN p.boundary_status = 'stable' THEN 1 ELSE 0 END
                       ), 0) AS stable_count
                FROM channel_packages AS p
                WHERE {predicate}
                """,
                parameters,
            ).fetchone()
            connection.execute(
                f"""
                INSERT INTO channel_package_selections (
                    library_id, package_id, package_revision, selected,
                    invalidation_reason, created_at, updated_at
                )
                SELECT p.library_id, p.id, p.index_revision, 1, NULL, ?, ?
                FROM channel_packages AS p
                WHERE {predicate} AND p.boundary_status = 'stable'
                ON CONFLICT(library_id, package_id) DO UPDATE SET
                    package_revision = excluded.package_revision,
                    selected = 1, invalidation_reason = NULL,
                    updated_at = excluded.updated_at
                """,
                [now, now, *parameters],
            )
        selected_count = int(counts["stable_count"])
        return {
            "selected_count": selected_count,
            "skipped_count": int(counts["matching_count"]) - selected_count,
        }

    def clear_selection(self, library_id: int) -> int:
        """Remove all valid and invalidated selection records for a library."""

        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            library = connection.execute(
                "SELECT id FROM channel_libraries WHERE id = ?", (library_id,)
            ).fetchone()
            if library is None:
                raise KeyError(f"Channel library {library_id} does not exist")
            cursor = connection.execute(
                "DELETE FROM channel_package_selections WHERE library_id = ?",
                (library_id,),
            )
        return cursor.rowcount

    def selection_summary(self, library_id: int) -> dict:
        """Summarize valid selections separately from invalidated records."""

        with self.connect() as connection:
            connection.execute("BEGIN")
            library = connection.execute(
                "SELECT id FROM channel_libraries WHERE id = ?", (library_id,)
            ).fetchone()
            if library is None:
                raise KeyError(f"Channel library {library_id} does not exist")
            totals = connection.execute(
                """
                SELECT
                    COALESCE(SUM(CASE
                        WHEN s.selected = 1
                         AND s.package_revision = p.index_revision
                         AND p.boundary_status = 'stable'
                        THEN 1 ELSE 0 END), 0) AS selected_count,
                    COALESCE(SUM(CASE
                        WHEN s.selected = 1
                         AND s.package_revision = p.index_revision
                         AND p.boundary_status = 'stable'
                        THEN p.media_count ELSE 0 END), 0) AS media_count,
                    COALESCE(SUM(CASE
                        WHEN s.selected = 1
                         AND s.package_revision = p.index_revision
                         AND p.boundary_status = 'stable'
                        THEN p.known_total_size ELSE 0 END), 0) AS known_total_size,
                    COALESCE(SUM(CASE
                        WHEN s.selected = 1
                         AND s.package_revision = p.index_revision
                         AND p.boundary_status = 'stable'
                        THEN p.unknown_size_count ELSE 0 END), 0)
                        AS unknown_size_count
                FROM channel_package_selections AS s
                JOIN channel_packages AS p
                  ON p.library_id = s.library_id AND p.id = s.package_id
                WHERE s.library_id = ?
                """,
                (library_id,),
            ).fetchone()
            invalidation_rows = connection.execute(
                """
                SELECT s.package_id,
                       CASE
                         WHEN s.invalidation_reason IS NOT NULL
                         THEN s.invalidation_reason
                         WHEN s.package_revision != p.index_revision
                         THEN 'package_revision_changed'
                         WHEN p.boundary_status != 'stable'
                         THEN 'package_not_stable'
                       END AS reason
                FROM channel_package_selections AS s
                JOIN channel_packages AS p
                  ON p.library_id = s.library_id AND p.id = s.package_id
                WHERE s.library_id = ?
                  AND (
                    s.invalidation_reason IS NOT NULL
                    OR (s.selected = 1 AND (
                        s.package_revision != p.index_revision
                        OR p.boundary_status != 'stable'
                    ))
                  )
                ORDER BY s.package_id
                """,
                (library_id,),
            ).fetchall()
        unknown_size_count = int(totals["unknown_size_count"])
        invalidations = [
            {"package_id": int(row["package_id"]), "reason": row["reason"]}
            for row in invalidation_rows
        ]
        return {
            "selected_count": int(totals["selected_count"]),
            "media_count": int(totals["media_count"]),
            "known_total_size": int(totals["known_total_size"]),
            "unknown_size_count": unknown_size_count,
            "size_is_exact": unknown_size_count == 0,
            "invalidated_count": len(invalidations),
            "invalidations": invalidations,
        }

    def set_package_selected_aggregate(self, package_id: int, selected: bool) -> dict:
        package = self.get_package(package_id)
        if package is None:
            raise KeyError(f"Channel package {package_id} does not exist")
        return self.set_package_selected(
            int(package["library_id"]), int(package_id), selected
        )

    def select_filtered_aggregate(
        self,
        library_ids: Sequence[int],
        package_filter: PackageFilter,
        now: Optional[float] = None,
    ) -> dict[str, int]:
        predicate, parameters = self._aggregate_package_predicate(
            library_ids, package_filter
        )
        now = time.time() if now is None else now
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            counts = connection.execute(
                f"""
                SELECT COUNT(*) AS matching_count,
                       COALESCE(SUM(
                           CASE WHEN p.boundary_status = 'stable' THEN 1 ELSE 0 END
                       ), 0) AS stable_count
                FROM channel_packages AS p
                WHERE {predicate}
                """,
                parameters,
            ).fetchone()
            connection.execute(
                f"""
                INSERT INTO channel_package_selections (
                    library_id, package_id, package_revision, selected,
                    invalidation_reason, created_at, updated_at
                )
                SELECT p.library_id, p.id, p.index_revision, 1, NULL, ?, ?
                FROM channel_packages AS p
                WHERE {predicate} AND p.boundary_status = 'stable'
                ON CONFLICT(library_id, package_id) DO UPDATE SET
                    package_revision = excluded.package_revision,
                    selected = 1, invalidation_reason = NULL,
                    updated_at = excluded.updated_at
                """,
                [now, now, *parameters],
            )
        selected_count = int(counts["stable_count"])
        return {
            "selected_count": selected_count,
            "skipped_count": int(counts["matching_count"]) - selected_count,
        }

    def clear_selection_aggregate(self, library_ids: Sequence[int] = ()) -> int:
        normalized_ids = tuple(dict.fromkeys(int(value) for value in library_ids))
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if normalized_ids:
                placeholders = ", ".join("?" for _ in normalized_ids)
                cursor = connection.execute(
                    f"""
                    DELETE FROM channel_package_selections
                    WHERE library_id IN ({placeholders})
                    """,
                    normalized_ids,
                )
            else:
                cursor = connection.execute("DELETE FROM channel_package_selections")
        return cursor.rowcount

    def selection_summary_aggregate(self, library_ids: Sequence[int] = ()) -> dict:
        normalized_ids = tuple(dict.fromkeys(int(value) for value in library_ids))
        scope_sql = ""
        parameters: list[object] = []
        if normalized_ids:
            placeholders = ", ".join("?" for _ in normalized_ids)
            scope_sql = f"AND s.library_id IN ({placeholders})"
            parameters.extend(normalized_ids)
        with self.connect() as connection:
            totals = connection.execute(
                f"""
                SELECT COUNT(*) AS selected_count,
                       COALESCE(SUM(p.media_count), 0) AS media_count,
                       COALESCE(SUM(p.known_total_size), 0) AS known_total_size,
                       COALESCE(SUM(p.unknown_size_count), 0)
                           AS unknown_size_count,
                       COUNT(DISTINCT p.library_id) AS channel_count,
                       COALESCE(SUM(CASE
                           WHEN p.has_successful_attempt = 1
                             OR p.current_download_status = 'outdated'
                           THEN 1 ELSE 0 END), 0) AS redownload_count
                FROM channel_package_selections AS s
                JOIN channel_packages AS p
                  ON p.library_id = s.library_id AND p.id = s.package_id
                WHERE s.selected = 1
                  AND s.package_revision = p.index_revision
                  AND p.boundary_status = 'stable'
                  {scope_sql}
                """,
                parameters,
            ).fetchone()
        unknown_size_count = int(totals["unknown_size_count"])
        return {
            "selected_count": int(totals["selected_count"]),
            "channel_count": int(totals["channel_count"]),
            "media_count": int(totals["media_count"]),
            "known_total_size": int(totals["known_total_size"]),
            "unknown_size_count": unknown_size_count,
            "size_is_exact": unknown_size_count == 0,
            "redownload_count": int(totals["redownload_count"]),
            "requires_redownload": int(totals["redownload_count"]) > 0,
        }

    def selected_library_ids(self) -> list[int]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT s.library_id
                FROM channel_package_selections AS s
                JOIN channel_packages AS p
                  ON p.library_id = s.library_id AND p.id = s.package_id
                WHERE s.selected = 1
                  AND s.package_revision = p.index_revision
                  AND p.boundary_status = 'stable'
                ORDER BY s.library_id
                """
            ).fetchall()
        return [int(row["library_id"]) for row in rows]

    def selected_download_groups(self) -> list[dict]:
        """Group selected packages by library and actual Telegram source chat."""

        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT s.library_id,
                       COALESCE(p.source_chat_id, l.chat_id) AS source_chat_id,
                       p.id AS package_id
                FROM channel_package_selections AS s
                JOIN channel_packages AS p
                  ON p.library_id = s.library_id AND p.id = s.package_id
                JOIN channel_libraries AS l ON l.id = p.library_id
                WHERE s.selected = 1
                  AND s.package_revision = p.index_revision
                  AND p.boundary_status = 'stable'
                ORDER BY s.library_id, source_chat_id, p.start_message_id, p.id
                """
            ).fetchall()
        groups: dict[tuple[int, int], list[int]] = {}
        for row in rows:
            key = (int(row["library_id"]), int(row["source_chat_id"]))
            groups.setdefault(key, []).append(int(row["package_id"]))
        return [
            {
                "library_id": library_id,
                "source_chat_id": source_chat_id,
                "package_ids": package_ids,
            }
            for (library_id, source_chat_id), package_ids in groups.items()
        ]

    def create_download_batch(
        self,
        library_id: int,
        idempotency_key: str,
        task_id: str,
        allow_redownload: bool = False,
        download_mode: str = "full",
        package_ids: Optional[Sequence[int]] = None,
        auto_download_rule_key: Optional[str] = None,
        matched_keywords: Sequence[str] = (),
        keyword_monitor_hits: Sequence[Mapping[str, object]] = (),
        now: Optional[float] = None,
    ) -> dict:
        """Return the created or replayed immutable outbox batch."""

        batch, _created = self.create_download_batch_result(
            library_id,
            idempotency_key,
            task_id,
            allow_redownload=allow_redownload,
            download_mode=download_mode,
            package_ids=package_ids,
            auto_download_rule_key=auto_download_rule_key,
            matched_keywords=matched_keywords,
            keyword_monitor_hits=keyword_monitor_hits,
            now=now,
        )
        return batch

    def create_download_batch_result(
        self,
        library_id: int,
        idempotency_key: str,
        task_id: str,
        allow_redownload: bool = False,
        download_mode: str = "full",
        package_ids: Optional[Sequence[int]] = None,
        auto_download_rule_key: Optional[str] = None,
        matched_keywords: Sequence[str] = (),
        keyword_monitor_hits: Sequence[Mapping[str, object]] = (),
        item_message_ids: Optional[Sequence[int]] = None,
        now: Optional[float] = None,
    ) -> tuple[dict, bool]:
        """Atomically validate selections and persist one immutable outbox batch."""

        key = str(idempotency_key or "").strip()
        if not key:
            raise ValueError("Idempotency key is required")
        if download_mode not in {"full", "incremental", "items"}:
            raise ValueError("Invalid download mode")
        item_scoped = download_mode == "items"
        requested_item_ids = {int(value) for value in item_message_ids or ()}
        if item_scoped != bool(requested_item_ids):
            raise ValueError("Items mode requires message IDs, other modes forbid them")
        requested_package_ids = None
        monitor_hits: dict[tuple[int, int], list[str]] = {}
        for value in keyword_monitor_hits:
            if not isinstance(value, Mapping):
                raise ValueError("Keyword monitor hits must be objects")
            try:
                group_id = int(value["group_id"])
                package_id = int(value["package_id"])
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError(
                    "Keyword monitor hit requires group_id and package_id"
                ) from error
            raw_keywords = value.get("matched_keywords", ())
            if isinstance(raw_keywords, (str, bytes)) or not isinstance(
                raw_keywords, Sequence
            ):
                raise ValueError("matched_keywords must be a list")
            keywords = [
                keyword
                for keyword, _normalized in self._validated_monitor_terms(raw_keywords)
            ]
            if not keywords:
                raise ValueError(
                    "Keyword monitor hit requires at least one matched keyword"
                )
            monitor_hits[(group_id, package_id)] = keywords
        if package_ids is not None:
            requested_package_ids = tuple(
                dict.fromkeys(int(value) for value in package_ids)
            )
            if not requested_package_ids:
                raise ValueError("At least one channel package is required")
        if item_scoped and len(requested_package_ids or ()) != 1:
            raise ValueError("Items mode requires exactly one package")
        if auto_download_rule_key is not None and requested_package_ids is None:
            raise ValueError("Auto-download rule requires explicit packages")
        if monitor_hits and requested_package_ids is None:
            raise ValueError("Keyword monitor hits require explicit packages")
        if monitor_hits and any(
            package_id not in requested_package_ids
            for _group_id, package_id in monitor_hits
        ):
            raise ValueError("Keyword monitor hit references an unrequested package")
        now = time.time() if now is None else now
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                """
                SELECT id FROM channel_download_batches
                WHERE library_id = ? AND idempotency_key = ?
                """,
                (library_id, key),
            ).fetchone()
            created = existing is None
            if existing is not None:
                batch_id = int(existing["id"])
            else:
                library = connection.execute(
                    "SELECT * FROM channel_libraries WHERE id = ?", (library_id,)
                ).fetchone()
                if library is None:
                    raise KeyError(f"Channel library {library_id} does not exist")
                if library["status"] not in {"ready", "partial"}:
                    raise ValueError("Channel library is not ready for download")

                if requested_package_ids is None:
                    selected = connection.execute(
                        """
                        SELECT p.*, s.package_revision AS selected_revision
                        FROM channel_package_selections AS s
                        JOIN channel_packages AS p
                          ON p.library_id = s.library_id AND p.id = s.package_id
                        WHERE s.library_id = ? AND s.selected = 1
                        ORDER BY p.start_message_id, p.id
                        """,
                        (library_id,),
                    ).fetchall()
                else:
                    placeholders = ", ".join("?" for _ in requested_package_ids)
                    selected = connection.execute(
                        f"""
                        SELECT p.*, p.index_revision AS selected_revision
                        FROM channel_packages AS p
                        WHERE p.library_id = ? AND p.id IN ({placeholders})
                        ORDER BY p.start_message_id, p.id
                        """,
                        (library_id, *requested_package_ids),
                    ).fetchall()
                    if len(selected) != len(requested_package_ids):
                        raise ValueError("Channel package does not exist")
                if not selected:
                    raise ValueError("No channel packages are selected")
                excluded_ids = self.excluded_among(
                    [dict(package) for package in selected]
                )
                if excluded_ids:
                    raise PackageExcludedError(excluded_ids)
                source_chat_ids = {
                    int(package["source_chat_id"] or library["chat_id"])
                    for package in selected
                }
                if len(source_chat_ids) != 1:
                    raise ValueError(
                        "A download batch cannot mix Telegram source chats"
                    )
                source_chat_id = next(iter(source_chat_ids))
                for package in selected:
                    if int(package["selected_revision"]) != int(
                        package["index_revision"]
                    ):
                        raise ValueError("Selected package revision changed")
                    if package["boundary_status"] != "stable":
                        raise ValueError("Selected package is not stable")
                    active_attempt = connection.execute(
                        """
                        SELECT 1
                        FROM channel_download_batch_packages AS attempt
                        JOIN channel_download_batches AS batch
                          ON batch.id = attempt.batch_id
                         AND batch.library_id = attempt.library_id
                        WHERE attempt.library_id = ?
                          AND attempt.package_id = ?
                          AND attempt.status IN ('queued', 'downloading')
                          AND batch.status IN ('queued', 'downloading')
                        LIMIT 1
                        """,
                        (library_id, int(package["id"])),
                    ).fetchone()
                    if active_attempt is not None:
                        raise ValueError(
                            "Selected package is in an active download batch"
                        )
                    if package["current_download_status"] in {
                        "queued",
                        "downloading",
                    }:
                        raise ValueError(
                            "Selected package is in an active download batch"
                        )
                    if download_mode == "full" and (
                        package["has_successful_attempt"] == 1
                        or package["current_download_status"] == "outdated"
                    ) and not allow_redownload:
                        raise RedownloadRequiredError(
                            "Explicit redownload confirmation is required"
                        )

                item_rows_by_package = {}
                for package in selected:
                    package_id = int(package["id"])
                    item_rows = connection.execute(
                        """
                        SELECT i.*, m.source_chat_id, m.source_message_id,
                               m.file_size
                        FROM channel_package_items AS i
                        JOIN channel_media_messages AS m
                          ON m.library_id = i.library_id
                         AND m.message_id = i.message_id
                        WHERE i.library_id = ? AND i.package_id = ?
                        ORDER BY i.ordinal, i.message_id
                        """,
                        (library_id, package_id),
                    ).fetchall()
                    if download_mode == "incremental":
                        completed_rows = connection.execute(
                            """
                            SELECT DISTINCT item.message_id
                            FROM channel_download_batch_items AS item
                            JOIN channel_download_batch_packages AS previous
                              ON previous.batch_id = item.batch_id
                             AND previous.package_id = item.package_id
                             AND previous.library_id = item.library_id
                            WHERE item.library_id = ?
                              AND item.package_id = ?
                              AND previous.status = 'completed'
                              AND previous.package_revision < ?
                            """,
                            (library_id, package_id, int(package["index_revision"])),
                        ).fetchall()
                        completed_ids = {int(row[0]) for row in completed_rows}
                        item_rows = [
                            row
                            for row in item_rows
                            if int(row["message_id"]) not in completed_ids
                        ]
                        if not item_rows:
                            raise NoIncrementalItemsError(
                                f"Package {package_id} has no new media items"
                            )
                    if item_scoped:
                        item_rows = [
                            row
                            for row in item_rows
                            if int(row["message_id"]) in requested_item_ids
                        ]
                        if len(item_rows) != len(requested_item_ids):
                            raise PackageItemsChangedError(
                                f"Package {package_id} no longer has every item"
                            )
                    if not item_rows:
                        raise ValueError("Selected package has no media items")
                    item_rows_by_package[package_id] = item_rows

                cursor = connection.execute(
                    """
                    INSERT INTO channel_download_batches (
                        library_id, source_chat_id, task_id, idempotency_key,
                        channel_title, download_mode, item_scoped,
                        allow_redownload, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        library_id,
                        source_chat_id,
                        task_id,
                        key,
                        library["title"],
                        "incremental" if item_scoped else download_mode,
                        1 if item_scoped else 0,
                        1 if allow_redownload else 0,
                        now,
                        now,
                    ),
                )
                batch_id = int(cursor.lastrowid)
                for package_ordinal, package in enumerate(selected, start=1):
                    package_id = int(package["id"])
                    item_rows = item_rows_by_package[package_id]
                    known_total_size = int(package["known_total_size"])
                    unknown_size_count = int(package["unknown_size_count"])
                    if item_scoped:
                        # 磁盘预留只按要下的这几个文件算
                        sizes = [item["file_size"] for item in item_rows]
                        known_total_size = sum(int(size or 0) for size in sizes)
                        unknown_size_count = sum((size or 0) <= 0 for size in sizes)
                    connection.execute(
                        """
                        INSERT INTO channel_download_batch_packages (
                            batch_id, library_id, package_id, package_kind,
                            source_chat_id, source_post_id, package_revision,
                            title, start_message_id, end_message_id,
                            known_total_size, unknown_size_count, ordinal,
                            previous_status, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            batch_id,
                            library_id,
                            package_id,
                            package["package_kind"],
                            int(package["source_chat_id"] or library["chat_id"]),
                            package["source_post_id"],
                            int(package["index_revision"]),
                            package["title"],
                            int(package["start_message_id"]),
                            int(package["end_message_id"]),
                            known_total_size,
                            unknown_size_count,
                            package_ordinal,
                            package["current_download_status"],
                            now,
                            now,
                        ),
                    )
                    # Insert this package's items in one round-trip: for a large
                    # selection a per-row loop holds the write lock long enough to
                    # time out a concurrent scan commit.
                    connection.executemany(
                        """
                        INSERT INTO channel_download_batch_items (
                            batch_id, package_id, library_id, message_id,
                            source_chat_id, source_message_id, ordinal,
                            media_type, caption_for_naming,
                            original_caption, inherited_caption
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (
                                batch_id,
                                package_id,
                                library_id,
                                int(item["message_id"]),
                                int(
                                    item["source_chat_id"]
                                    or package["source_chat_id"]
                                    or library["chat_id"]
                                ),
                                int(item["source_message_id"] or item["message_id"]),
                                int(item["ordinal"]),
                                item["media_type"],
                                item["caption_for_naming"],
                                item["original_caption"],
                                item["inherited_caption"],
                            )
                            for item in item_rows
                        ],
                    )
                    connection.execute(
                        """
                        UPDATE channel_packages
                        SET current_download_status = 'queued',
                            last_download_task_id = ?,
                            download_attempt_count = download_attempt_count + 1,
                            updated_at = ?
                        WHERE library_id = ? AND id = ?
                        """,
                        (task_id, now, library_id, package_id),
                    )
                if requested_package_ids is None:
                    connection.execute(
                        "DELETE FROM channel_package_selections WHERE library_id = ?",
                        (library_id,),
                    )
                elif auto_download_rule_key is not None:
                    for package in selected:
                        package_id = int(package["id"])
                        connection.execute(
                            """
                            INSERT INTO channel_package_auto_download_triggers (
                                library_id, package_id, package_revision, rule_key,
                                matched_keywords, batch_id, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                library_id,
                                package_id,
                                int(package["index_revision"]),
                                auto_download_rule_key,
                                json.dumps(list(matched_keywords), ensure_ascii=False),
                                batch_id,
                                now,
                            ),
                        )
                if monitor_hits:
                    selected_by_id = {
                        int(package["id"]): package for package in selected
                    }
                    group_ids = tuple(
                        dict.fromkeys(
                            group_id for group_id, _package_id in monitor_hits
                        )
                    )
                    placeholders = ", ".join("?" for _ in group_ids)
                    existing_group_count = int(
                        connection.execute(
                            f"""
                            SELECT COUNT(*)
                            FROM keyword_monitor_groups
                            WHERE id IN ({placeholders})
                            """,
                            group_ids,
                        ).fetchone()[0]
                    )
                    if existing_group_count != len(group_ids):
                        raise KeyError("Keyword monitor group does not exist")
                    connection.executemany(
                        """
                        INSERT INTO keyword_monitor_history (
                            group_id, library_id, package_id, package_revision,
                            package_title, matched_keywords, batch_id, task_id,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (
                                group_id,
                                library_id,
                                package_id,
                                int(selected_by_id[package_id]["index_revision"]),
                                selected_by_id[package_id]["title"],
                                json.dumps(keywords, ensure_ascii=False),
                                batch_id,
                                task_id,
                                now,
                                now,
                            )
                            for (group_id, package_id), keywords in monitor_hits.items()
                        ],
                    )
        return self.get_download_batch(batch_id), created

    def list_auto_download_candidates(
        self,
        library_id: int,
        rule_key: str,
        keywords: Sequence[str],
    ) -> list[dict]:
        """Return stable, never-downloaded packages matching a configured title rule."""

        normalized_keywords = tuple(
            dict.fromkeys(
                _normalize_title(keyword)
                for keyword in keywords
                if str(keyword).strip()
            )
        )
        if not normalized_keywords:
            return []
        title_predicate = " OR ".join(
            "unicode_nfkc_casefold(p.title) LIKE ?" for _ in normalized_keywords
        )
        with self.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT p.*
                FROM channel_packages AS p
                WHERE p.library_id = ?
                  AND p.boundary_status = 'stable'
                  AND p.current_download_status = 'never'
                  AND p.has_successful_attempt = 0
                  AND ({title_predicate})
                  AND NOT EXISTS (
                      SELECT 1
                      FROM channel_package_auto_download_triggers AS trigger
                      WHERE trigger.library_id = p.library_id
                        AND trigger.package_id = p.id
                        AND trigger.package_revision = p.index_revision
                        AND trigger.rule_key = ?
                  )
                ORDER BY p.start_message_id, p.id
                """,
                (
                    library_id,
                    *(f"%{keyword}%" for keyword in normalized_keywords),
                    rule_key,
                ),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_download_batch(self, batch_id: int) -> Optional[dict]:
        with self.connect() as connection:
            batch = connection.execute(
                "SELECT * FROM channel_download_batches WHERE id = ?", (batch_id,)
            ).fetchone()
            if batch is None:
                return None
            package_rows = connection.execute(
                """
                SELECT * FROM channel_download_batch_packages
                WHERE batch_id = ? ORDER BY ordinal, package_id
                """,
                (batch_id,),
            ).fetchall()
            packages = []
            for package_row in package_rows:
                package = dict(package_row)
                item_rows = connection.execute(
                    """
                    SELECT * FROM channel_download_batch_items
                    WHERE batch_id = ? AND package_id = ?
                    ORDER BY ordinal, message_id
                    """,
                    (batch_id, package_row["package_id"]),
                ).fetchall()
                package["items"] = [dict(item) for item in item_rows]
                packages.append(package)
        result = dict(batch)
        result["packages"] = packages
        return result

    def record_download_batch_package_files(
        self,
        batch_id: int,
        package_id: int,
        *,
        saved_dir: Optional[str],
        success_file_count: int,
        uploaded_file_count: int,
        failed_file_count: int,
    ) -> None:
        """Persist where one package attempt landed and how its files ended."""

        with self.connect() as connection:
            connection.execute(
                """
                UPDATE channel_download_batch_packages
                SET saved_dir = ?, success_file_count = ?,
                    uploaded_file_count = ?, failed_file_count = ?
                WHERE batch_id = ? AND package_id = ?
                """,
                (
                    saved_dir,
                    int(success_file_count),
                    int(uploaded_file_count),
                    int(failed_file_count),
                    int(batch_id),
                    int(package_id),
                ),
            )

    def record_download_batch_item_outcomes(
        self, batch_id: int, package_id: int, outcomes: Mapping[int, str]
    ) -> None:
        """Persist each file's result, keyed by its source message ID.

        A file that already arrived stays ``downloaded`` even when a later
        retry of the same batch fails to fetch it again.
        """

        if any(value not in DOWNLOAD_ITEM_OUTCOMES for value in outcomes.values()):
            raise ValueError("Invalid download item outcome")
        with self.connect() as connection:
            connection.executemany(
                """
                UPDATE channel_download_batch_items SET outcome = ?
                WHERE batch_id = ? AND package_id = ?
                  AND COALESCE(source_message_id, message_id) = ?
                  AND outcome IS NOT 'downloaded'
                """,
                [
                    (outcome, int(batch_id), int(package_id), int(message_id))
                    for message_id, outcome in outcomes.items()
                ],
            )

    def get_download_overview(self, since: float) -> dict:
        """统计 since 之后结束的资源包下载。

        同一个包多次下载只按最后一次算；下载量只算真正下到的文件，
        没有逐文件结果的旧记录，下完的按整包算。
        """

        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT attempt.library_id, library.title, attempt.package_id,
                       attempt.status, MAX(attempt.batch_id)
                FROM channel_download_batch_packages AS attempt
                JOIN channel_libraries AS library ON library.id = attempt.library_id
                WHERE attempt.completed_at >= ?
                GROUP BY attempt.library_id, attempt.package_id
                """,
                (float(since),),
            ).fetchall()
            downloaded_bytes = connection.execute(
                """
                SELECT COALESCE(SUM(media.file_size), 0)
                FROM channel_download_batch_packages AS attempt
                JOIN channel_download_batch_items AS item
                  ON item.batch_id = attempt.batch_id
                 AND item.package_id = attempt.package_id
                JOIN channel_media_messages AS media
                  ON media.library_id = item.library_id
                 AND media.message_id = item.message_id
                WHERE attempt.completed_at >= ?
                  AND (item.outcome = 'downloaded'
                       OR (item.outcome IS NULL AND attempt.status = 'completed'))
                """,
                (float(since),),
            ).fetchone()[0]
        sources: dict[int, dict] = {}
        completed = failed = 0
        for row in rows:
            if row["status"] == "completed":
                completed += 1
                source = sources.setdefault(
                    int(row["library_id"]),
                    {
                        "library_id": int(row["library_id"]),
                        "title": row["title"],
                        "package_count": 0,
                    },
                )
                source["package_count"] += 1
            elif row["status"] != "cancelled":
                failed += 1
        return {
            "completed_package_count": completed,
            "failed_package_count": failed,
            "downloaded_bytes": int(downloaded_bytes),
            "sources": sorted(
                sources.values(),
                key=lambda item: (-item["package_count"], item["library_id"]),
            ),
        }

    def get_download_batch_results(self, batch_id: int) -> Optional[dict]:
        """Return one batch's per-file outcomes without any file metadata."""

        batch = self.get_download_batch(batch_id)
        if batch is None:
            return None
        package_ids = [package["package_id"] for package in batch["packages"]]
        with self.connect() as connection:
            current_statuses = dict(
                connection.execute(
                    "SELECT id, current_download_status FROM channel_packages "
                    f"WHERE id IN ({', '.join('?' for _ in package_ids)})",
                    package_ids,
                ).fetchall()
            )
        return {
            "id": batch["id"],
            "status": batch["status"],
            "packages": [
                {
                    "package_id": package["package_id"],
                    "status": package["status"],
                    "last_error": package["last_error"],
                    "current_download_status": current_statuses.get(
                        package["package_id"]
                    ),
                    "items": [
                        {
                            "message_id": item["message_id"],
                            # 重试排队期间，上一次的结果不能当成这次的
                            "outcome": (
                                item["outcome"]
                                if package["status"]
                                in DOWNLOAD_ATTEMPT_TERMINAL_STATUSES
                                else None
                            ),
                        }
                        for item in package["items"]
                    ],
                }
                for package in batch["packages"]
            ],
        }

    def list_download_batch_packages_missing_files(self) -> list[dict]:
        """List finished package attempts whose file outcome was never recorded."""

        placeholders = ", ".join("?" for _ in DOWNLOAD_ATTEMPT_TERMINAL_STATUSES)
        with self.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT bp.batch_id, bp.package_id, b.task_id
                FROM channel_download_batch_packages AS bp
                JOIN channel_download_batches AS b ON b.id = bp.batch_id
                WHERE bp.success_file_count IS NULL
                  AND bp.status IN ({placeholders})
                ORDER BY bp.batch_id, bp.ordinal
                """,
                tuple(sorted(DOWNLOAD_ATTEMPT_TERMINAL_STATUSES)),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_download_batch_header(self, batch_id: int) -> Optional[dict]:
        """Return one batch row without its (potentially huge) package snapshot."""

        with self.connect() as connection:
            batch = connection.execute(
                "SELECT * FROM channel_download_batches WHERE id = ?", (batch_id,)
            ).fetchone()
        return dict(batch) if batch is not None else None

    def get_download_batch_by_task_id(self, task_id: str) -> Optional[dict]:
        """Return one persisted download batch by its deterministic Web task ID."""

        header = self.get_download_batch_header_by_task_id(task_id)
        return (
            self.get_download_batch(int(header["id"])) if header is not None else None
        )

    def get_download_batch_header_by_task_id(self, task_id: str) -> Optional[dict]:
        """Return one lightweight persisted batch row by deterministic task ID."""

        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT id, task_id, library_id, status, last_error
                FROM channel_download_batches WHERE task_id = ?
                """,
                (task_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_download_batch_package_summaries(self, batch_id: int) -> list[dict]:
        """Return batch package rows in order, without their item snapshots."""

        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT pkg.*, COALESCE(
                    (SELECT MAX(media.file_size)
                     FROM channel_download_batch_items AS item
                     JOIN channel_media_messages AS media
                       ON media.library_id = item.library_id
                      AND media.message_id = item.message_id
                     WHERE item.batch_id = pkg.batch_id
                       AND item.package_id = pkg.package_id),
                    0
                ) AS max_item_size
                FROM channel_download_batch_packages AS pkg
                WHERE pkg.batch_id = ? ORDER BY pkg.ordinal, pkg.package_id
                """,
                (batch_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def paginate_download_batch_package_summaries(
        self, batch_id: int, page: int, page_size: int
    ) -> dict:
        """Return one bounded offset page of package summaries."""

        safe_page = max(int(page), 1)
        safe_page_size = max(int(page_size), 1)
        offset = (safe_page - 1) * safe_page_size
        with self.connect() as connection:
            total = int(
                connection.execute(
                    """
                    SELECT COUNT(*) FROM channel_download_batch_packages
                    WHERE batch_id = ?
                    """,
                    (int(batch_id),),
                ).fetchone()[0]
            )
            rows = connection.execute(
                """
                SELECT * FROM channel_download_batch_packages
                WHERE batch_id = ? ORDER BY ordinal, package_id
                LIMIT ? OFFSET ?
                """,
                (int(batch_id), safe_page_size, offset),
            ).fetchall()
        return {
            "page": safe_page,
            "page_size": safe_page_size,
            "total": total,
            "items": [dict(row) for row in rows],
        }

    def get_download_batch_package_items(
        self, batch_id: int, package_id: int
    ) -> list[dict]:
        """Return one package's immutable item snapshots for streamed download."""

        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM channel_download_batch_items
                WHERE batch_id = ? AND package_id = ?
                ORDER BY ordinal, message_id
                """,
                (batch_id, package_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_download_batch_package_item_keys(
        self, batch_id: int, package_ids: Sequence[int]
    ) -> dict[int, list[str]]:
        """Return task-file keys for a bounded page of batch packages."""

        normalized_ids = tuple(dict.fromkeys(int(value) for value in package_ids))
        result = {package_id: [] for package_id in normalized_ids}
        if not normalized_ids:
            return result
        placeholders = ",".join("?" for _ in normalized_ids)
        with self.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT package_id, COALESCE(source_message_id, message_id) AS task_key
                FROM channel_download_batch_items
                WHERE batch_id = ? AND package_id IN ({placeholders})
                ORDER BY package_id, ordinal, message_id
                """,
                (int(batch_id), *normalized_ids),
            ).fetchall()
        for row in rows:
            result[int(row["package_id"])].append(str(row["task_key"]))
        return result

    def get_download_batch_by_idempotency_key(
        self, library_id: int, idempotency_key: str
    ) -> Optional[dict]:
        """Return the immutable batch previously created for one client key."""

        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT id FROM channel_download_batches
                WHERE library_id = ? AND idempotency_key = ?
                """,
                (library_id, idempotency_key),
            ).fetchone()
        return self.get_download_batch(int(row["id"])) if row is not None else None

    def list_download_batches(self, library_id: Optional[int] = None) -> list[dict]:
        predicate = "" if library_id is None else "WHERE library_id = ?"
        parameters = () if library_id is None else (library_id,)
        with self.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT id FROM channel_download_batches
                {predicate}
                ORDER BY created_at, id
                """,
                parameters,
            ).fetchall()
        return [self.get_download_batch(int(row["id"])) for row in rows]

    def list_download_batches_by_idempotency_prefix(self, prefix: str) -> list[dict]:
        """Return batches created by one aggregate Web submission key."""

        value = str(prefix)
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT id
                FROM channel_download_batches
                WHERE substr(idempotency_key, 1, ?) = ?
                ORDER BY library_id, id
                """,
                (len(value), value),
            ).fetchall()
        return [self.get_download_batch(int(row["id"])) for row in rows]

    def list_pending_download_batches(self) -> list[dict]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT id FROM channel_download_batches
                WHERE dispatch_status = 'pending_dispatch'
                ORDER BY created_at, id
                """
            ).fetchall()
        return [self.get_download_batch(int(row["id"])) for row in rows]

    def list_active_download_batches(self) -> list[dict]:
        """Materialize only dispatched batches still queued or downloading.

        Schedule and reconcile only ever act on this subset; filtering in SQL
        keeps terminal history (which grows unbounded over time) out of memory.
        """

        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT id FROM channel_download_batches
                WHERE dispatch_status = 'dispatched'
                  AND status IN ('queued', 'downloading')
                ORDER BY created_at, id
                """
            ).fetchall()
        return [self.get_download_batch(int(row["id"])) for row in rows]

    def mark_download_batch_dispatched(
        self, batch_id: int, now: Optional[float] = None
    ) -> dict:
        now = time.time() if now is None else now
        with self.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE channel_download_batches
                SET dispatch_status = 'dispatched', dispatched_at = COALESCE(dispatched_at, ?),
                    updated_at = ?, last_error = NULL
                WHERE id = ?
                """,
                (now, now, batch_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"Download batch {batch_id} does not exist")
        return self.get_download_batch(batch_id)

    def mark_download_batch_dispatch_error(
        self, batch_id: int, error_code: str, now: Optional[float] = None
    ) -> dict:
        now = time.time() if now is None else now
        safe_code = _safe_download_error_code(error_code)
        with self.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE channel_download_batches
                SET last_error = ?, updated_at = ?
                WHERE id = ? AND dispatch_status = 'pending_dispatch'
                """,
                (safe_code, now, batch_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"Pending download batch {batch_id} does not exist")
        return self.get_download_batch(batch_id)

    def mark_download_batch_package_started(
        self, batch_id: int, package_id: int, now: Optional[float] = None
    ) -> dict:
        now = time.time() if now is None else now
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            batch = connection.execute(
                "SELECT task_id, library_id FROM channel_download_batches WHERE id = ?",
                (batch_id,),
            ).fetchone()
            if batch is None:
                raise KeyError(f"Download batch {batch_id} does not exist")
            cursor = connection.execute(
                """
                UPDATE channel_download_batch_packages
                SET status = 'downloading', updated_at = ?
                WHERE batch_id = ? AND package_id = ? AND status = 'queued'
                """,
                (now, batch_id, package_id),
            )
            if cursor.rowcount == 0:
                attempt = connection.execute(
                    """
                    SELECT status FROM channel_download_batch_packages
                    WHERE batch_id = ? AND package_id = ?
                    """,
                    (batch_id, package_id),
                ).fetchone()
                if attempt is None:
                    raise KeyError(
                        f"Package {package_id} is not in download batch {batch_id}"
                    )
                raise ValueError(
                    f"Package download attempt is not queued: {attempt['status']}"
                )
            if cursor.rowcount != 1:
                raise RuntimeError("Unexpected package attempt update count")
            connection.execute(
                """
                UPDATE channel_packages
                SET current_download_status = 'downloading', updated_at = ?
                WHERE library_id = ? AND id = ? AND last_download_task_id = ?
                """,
                (now, batch["library_id"], package_id, batch["task_id"]),
            )
            connection.execute(
                """
                UPDATE channel_download_batches
                SET status = 'downloading', updated_at = ? WHERE id = ?
                """,
                (now, batch_id),
            )
        return self.get_download_batch(batch_id)

    def prepare_download_batch_for_run(
        self, batch_id: int, now: Optional[float] = None
    ) -> dict:
        """Normalize stale single-process work before a fresh runner claims it."""

        now = time.time() if now is None else now
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            batch = connection.execute(
                "SELECT * FROM channel_download_batches WHERE id = ?", (batch_id,)
            ).fetchone()
            if batch is None:
                raise KeyError(f"Download batch {batch_id} does not exist")
            if batch["status"] not in {"queued", "downloading"}:
                raise ValueError(f"Download batch is not resumable: {batch['status']}")
            connection.execute(
                """
                UPDATE channel_packages
                SET current_download_status = 'queued', updated_at = ?
                WHERE library_id = ? AND last_download_task_id = ?
                  AND id IN (
                      SELECT package_id FROM channel_download_batch_packages
                      WHERE batch_id = ? AND status = 'downloading'
                  )
                """,
                (now, batch["library_id"], batch["task_id"], batch_id),
            )
            connection.execute(
                """
                UPDATE channel_download_batch_packages
                SET status = 'queued', updated_at = ?
                WHERE batch_id = ? AND status = 'downloading'
                """,
                (now, batch_id),
            )
            connection.execute(
                """
                UPDATE channel_download_batches
                SET status = 'queued', updated_at = ?
                WHERE id = ? AND status = 'downloading'
                """,
                (now, batch_id),
            )
        return self.get_download_batch(batch_id)

    def retry_download_batch(
        self, batch_id: int, now: Optional[float] = None
    ) -> Optional[dict]:
        """Requeue only failed package attempts from one terminal batch."""

        now = time.time() if now is None else now
        retryable_statuses = tuple(sorted(RETRYABLE_DOWNLOAD_ATTEMPT_STATUSES))
        placeholders = ", ".join("?" for _ in retryable_statuses)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            batch = connection.execute(
                "SELECT * FROM channel_download_batches WHERE id = ?", (batch_id,)
            ).fetchone()
            if batch is None:
                raise KeyError(f"Download batch {batch_id} does not exist")
            if batch["status"] not in RETRYABLE_DOWNLOAD_BATCH_STATUSES:
                return None
            package_rows = connection.execute(
                f"""
                SELECT package_id FROM channel_download_batch_packages
                WHERE batch_id = ? AND status IN ({placeholders})
                ORDER BY ordinal, package_id
                """,
                (batch_id, *retryable_statuses),
            ).fetchall()
            package_ids = tuple(int(row["package_id"]) for row in package_rows)
            # 失败后才标了「不要」的包不再重试，保持失败状态
            package_ids = self.without_excluded_packages(batch_id, package_ids)
            if not package_ids:
                return None
            package_placeholders = ", ".join("?" for _ in package_ids)
            competing_attempt = connection.execute(
                f"""
                SELECT 1
                FROM channel_download_batch_packages AS attempt
                JOIN channel_download_batches AS competing
                  ON competing.id = attempt.batch_id
                 AND competing.library_id = attempt.library_id
                WHERE attempt.library_id = ?
                  AND attempt.package_id IN ({package_placeholders})
                  AND attempt.batch_id != ?
                  AND attempt.status IN ('queued', 'downloading')
                  AND competing.status IN ('queued', 'downloading')
                LIMIT 1
                """,
                (int(batch["library_id"]), *package_ids, batch_id),
            ).fetchone()
            if competing_attempt is not None:
                return None
            connection.execute(
                f"""
                UPDATE channel_download_batch_packages
                SET status = 'queued', last_error = NULL,
                    previous_status = (
                        SELECT current_download_status FROM channel_packages
                        WHERE id = channel_download_batch_packages.package_id
                    ),
                    updated_at = ?, completed_at = NULL
                WHERE batch_id = ? AND package_id IN ({package_placeholders})
                """,
                (now, batch_id, *package_ids),
            )
            connection.execute(
                f"""
                UPDATE channel_packages
                SET current_download_status = 'queued',
                    download_attempt_count = download_attempt_count + 1,
                    updated_at = ?
                WHERE library_id = ? AND last_download_task_id = ?
                  AND id IN ({package_placeholders})
                """,
                (
                    now,
                    int(batch["library_id"]),
                    batch["task_id"],
                    *package_ids,
                ),
            )
            connection.execute(
                """
                UPDATE channel_download_batches
                SET status = 'queued', last_error = NULL,
                    updated_at = ?, completed_at = NULL
                WHERE id = ?
                """,
                (now, batch_id),
            )
        return self.get_download_batch(batch_id)

    def finish_download_batch_package(
        self,
        batch_id: int,
        package_id: int,
        status: str,
        last_error: Optional[str] = None,
        now: Optional[float] = None,
    ) -> dict:
        if status not in DOWNLOAD_ATTEMPT_TERMINAL_STATUSES:
            raise ValueError(f"Invalid package download status: {status}")
        last_error = _safe_download_error_code(last_error, status)
        now = time.time() if now is None else now
        summary_status = (
            "completed"
            if status == "completed"
            else "cancelled" if status == "cancelled" else "failed"
        )
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            batch = connection.execute(
                "SELECT task_id, library_id, item_scoped "
                "FROM channel_download_batches WHERE id = ?",
                (batch_id,),
            ).fetchone()
            if batch is None:
                raise KeyError(f"Download batch {batch_id} does not exist")
            cursor = connection.execute(
                """
                UPDATE channel_download_batch_packages
                SET status = ?, last_error = ?, updated_at = ?, completed_at = ?
                WHERE batch_id = ? AND package_id = ?
                """,
                (status, last_error, now, now, batch_id, package_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(
                    f"Package {package_id} is not in download batch {batch_id}"
                )
            if batch["item_scoped"]:
                self._finish_item_scoped_package(
                    connection, batch, batch_id, package_id, now
                )
            else:
                connection.execute(
                    """
                    UPDATE channel_packages
                    SET current_download_status = ?,
                        has_successful_attempt = CASE
                            WHEN ? = 'completed' THEN 1 ELSE has_successful_attempt END,
                        completed_revision = CASE
                            WHEN ? = 'completed' THEN (
                                SELECT package_revision
                                FROM channel_download_batch_packages
                                WHERE batch_id = ? AND package_id = ?
                            ) ELSE completed_revision END,
                        last_successful_at = CASE
                            WHEN ? = 'completed' THEN ? ELSE last_successful_at END,
                        last_downloaded_at = ?, updated_at = ?
                    WHERE library_id = ? AND id = ? AND last_download_task_id = ?
                    """,
                    (
                        summary_status,
                        status,
                        status,
                        batch_id,
                        package_id,
                        status,
                        now,
                        now,
                        now,
                        batch["library_id"],
                        package_id,
                        batch["task_id"],
                    ),
                )
            unfinished = connection.execute(
                """
                SELECT COUNT(*) FROM channel_download_batch_packages
                WHERE batch_id = ? AND status IN ('queued', 'downloading')
                """,
                (batch_id,),
            ).fetchone()[0]
            if unfinished == 0:
                statuses = {
                    row[0]
                    for row in connection.execute(
                        "SELECT status FROM channel_download_batch_packages WHERE batch_id = ?",
                        (batch_id,),
                    )
                }
                if statuses == {"completed"}:
                    batch_status = "completed"
                elif statuses <= {"completed", "cancelled"}:
                    batch_status = "cancelled"
                elif "completed" in statuses or "completed_with_errors" in statuses:
                    batch_status = "completed_with_errors"
                else:
                    batch_status = "failed"
                connection.execute(
                    """
                    UPDATE channel_download_batches
                    SET status = ?, updated_at = ?, completed_at = ? WHERE id = ?
                    """,
                    (batch_status, now, now, batch_id),
                )
        return self.get_download_batch(batch_id)

    @staticmethod
    def _finish_item_scoped_package(
        connection: sqlite3.Connection,
        batch: sqlite3.Row,
        batch_id: int,
        package_id: int,
        now: float,
    ) -> None:
        """只下了几个文件时决定整个包的状态：齐了才算完成，否则恢复原样。

        ``last_downloaded_at`` 说的是整个包，补几个文件不改它：18x 靠它判断
        「下完还没整理」，改了会让包里其余缺的文件也要多等一次整理。
        """

        library_id = int(batch["library_id"])
        wanted = {
            int(row[0])
            for row in connection.execute(
                """
                SELECT message_id FROM channel_package_items
                WHERE library_id = ? AND package_id = ?
                """,
                (library_id, package_id),
            )
        }
        # 没有逐个结果的旧批次，整包完成就算每个文件都下过
        arrived = connection.execute(
            """
            SELECT item.message_id, item.batch_id
            FROM channel_download_batch_packages AS attempt
            JOIN channel_download_batch_items AS item
              ON item.batch_id = attempt.batch_id
             AND item.package_id = attempt.package_id
            WHERE attempt.library_id = ? AND attempt.package_id = ?
              AND (item.outcome = 'downloaded'
                   OR (item.outcome IS NULL AND attempt.status = 'completed'))
            """,
            (library_id, package_id),
        ).fetchall()
        previous = connection.execute(
            """
            SELECT previous_status FROM channel_download_batch_packages
            WHERE batch_id = ? AND package_id = ?
            """,
            (batch_id, package_id),
        ).fetchone()[0]
        if wanted and wanted <= {int(row[0]) for row in arrived}:
            connection.execute(
                """
                UPDATE channel_packages
                SET current_download_status = 'completed',
                    has_successful_attempt = 1,
                    completed_revision = index_revision,
                    last_successful_at = ?,
                    last_downloaded_at = CASE
                        WHEN ? = 'completed' THEN last_downloaded_at ELSE ? END,
                    updated_at = ?
                WHERE library_id = ? AND id = ? AND last_download_task_id = ?
                """,
                (
                    now,
                    previous,
                    now,
                    now,
                    library_id,
                    package_id,
                    batch["task_id"],
                ),
            )
            return
        if previous == "never" and any(int(row[1]) == batch_id for row in arrived):
            previous = "failed"
        connection.execute(
            """
            UPDATE channel_packages
            SET current_download_status = CASE
                    WHEN ? = 'completed' AND completed_revision < index_revision
                    THEN 'outdated' ELSE ? END,
                updated_at = ?
            WHERE library_id = ? AND id = ? AND last_download_task_id = ?
            """,
            (
                previous,
                previous,
                now,
                library_id,
                package_id,
                batch["task_id"],
            ),
        )

    @staticmethod
    def _insert_scan_job(
        connection: sqlite3.Connection,
        library: sqlite3.Row,
        kind: str,
        start_message_id: int,
        snapshot_max_message_id: int,
        now: float,
    ) -> int:
        fetched = int(library["fetched_through_message_id"])
        indexed = int(library["indexed_through_message_id"])
        cursor = max(start_message_id, fetched + 1)
        return connection.execute(
            """
            INSERT INTO channel_scan_jobs (
                library_id, kind, snapshot_max_message_id, start_message_id,
                next_message_id, fetched_through_message_id,
                indexed_through_message_id, index_revision,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                library["id"],
                kind,
                snapshot_max_message_id,
                start_message_id,
                cursor,
                fetched,
                indexed,
                library["index_revision"],
                now,
                now,
            ),
        ).lastrowid

    def create_scan_job(
        self,
        library_id: int,
        kind: str,
        start_message_id: int,
        snapshot_max_message_id: int,
        now: Optional[float] = None,
    ) -> dict:
        if kind not in SCAN_JOB_KINDS:
            raise ValueError(f"Unsupported scan job kind: {kind}")
        if start_message_id < 1 or snapshot_max_message_id < start_message_id - 1:
            raise ValueError("Invalid scan message range")
        now = time.time() if now is None else now
        with self.connect() as connection:
            library = connection.execute(
                "SELECT * FROM channel_libraries WHERE id = ?", (library_id,)
            ).fetchone()
            if library is None:
                raise KeyError(f"Channel library {library_id} does not exist")
            active = connection.execute(
                """
                SELECT id FROM channel_scan_jobs
                WHERE library_id = ? AND status IN (
                    'queued', 'running', 'paused_user',
                    'auto_paused_download', 'waiting_rate_limit', 'stopped'
                )
                LIMIT 1
                """,
                (library_id,),
            ).fetchone()
            if active is not None:
                raise ValueError(
                    f"Library {library_id} already has a recoverable scan job"
                )
            if kind == "incremental":
                finished_full = connection.execute(
                    """
                    SELECT id FROM channel_scan_jobs
                    WHERE library_id = ? AND kind = 'full'
                      AND status IN ('completed', 'partial')
                    LIMIT 1
                    """,
                    (library_id,),
                ).fetchone()
                if finished_full is None:
                    raise ValueError("Incremental scan requires a finished full scan")
            job_id = self._insert_scan_job(
                connection,
                library,
                kind,
                start_message_id,
                snapshot_max_message_id,
                now,
            )
            connection.execute(
                """
                UPDATE channel_libraries
                SET status = 'indexing', updated_at = ?
                WHERE id = ?
                """,
                (now, library_id),
            )
            row = connection.execute(
                "SELECT * FROM channel_scan_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        return dict(row)

    def get_job(self, job_id: int) -> Optional[dict]:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM channel_scan_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    def get_latest_job(self, library_id: int) -> Optional[dict]:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM channel_scan_jobs
                WHERE library_id = ?
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
                (int(library_id),),
            ).fetchone()
        return dict(row) if row is not None else None

    def set_library_error(self, library_id: int, code: str) -> None:
        """记录频道级错误码；同一错误重复出现时只刷新时间。"""

        with self.connect() as connection:
            connection.execute(
                """
                UPDATE channel_libraries
                SET last_error = ?, last_error_at = ?
                WHERE id = ?
                """,
                (str(code), time.time(), int(library_id)),
            )

    def _is_library_chat(self, library_id: int, source_chat_id: int) -> bool:
        library = self.get_library(int(library_id))
        return library is not None and int(library["chat_id"]) == int(source_chat_id)

    def set_source_error(
        self, library_id: int, source_chat_id: int, code: str
    ) -> None:
        """记录一个来源进不去：频道本身记在频道上，讨论组单独记。"""

        if self._is_library_chat(library_id, source_chat_id):
            self.set_library_error(library_id, code)
            return
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO channel_source_errors (
                    library_id, source_chat_id, last_error, last_error_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT (library_id, source_chat_id) DO UPDATE SET
                    last_error = excluded.last_error,
                    last_error_at = excluded.last_error_at
                """,
                (int(library_id), int(source_chat_id), str(code), time.time()),
            )

    def clear_source_error(self, library_id: int, source_chat_id: int) -> None:
        """这个来源又能访问了。"""

        if self._is_library_chat(library_id, source_chat_id):
            self.clear_library_error(library_id)
            return
        with self.connect() as connection:
            connection.execute(
                """
                DELETE FROM channel_source_errors
                WHERE library_id = ? AND source_chat_id = ?
                """,
                (int(library_id), int(source_chat_id)),
            )

    def list_discussion_sources(self) -> list[dict]:
        """列出还有包的讨论组，各带一条已知的最新消息编号，供检查能否访问。"""

        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT p.library_id, p.source_chat_id,
                       MAX(m.source_message_id) AS message_id
                FROM channel_packages AS p
                JOIN channel_libraries AS l ON l.id = p.library_id
                JOIN channel_package_items AS i
                  ON i.library_id = p.library_id AND i.package_id = p.id
                JOIN channel_media_messages AS m
                  ON m.library_id = i.library_id AND m.message_id = i.message_id
                WHERE p.source_chat_id IS NOT NULL
                  AND p.source_chat_id != l.chat_id
                  AND p.boundary_status != 'superseded'
                  AND m.source_message_id IS NOT NULL
                GROUP BY p.library_id, p.source_chat_id
                ORDER BY p.library_id, p.source_chat_id
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def clear_library_error(self, library_id: int) -> None:
        """频道恢复可访问后清除频道级错误。"""

        with self.connect() as connection:
            connection.execute(
                """
                UPDATE channel_libraries
                SET last_error = NULL, last_error_at = NULL
                WHERE id = ? AND last_error IS NOT NULL
                """,
                (int(library_id),),
            )

    def list_scheduled_incremental_libraries(self) -> list[dict]:
        """Return full-scanned libraries without recoverable scan work."""

        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT library.*
                FROM channel_libraries AS library
                WHERE EXISTS (
                    SELECT 1 FROM channel_scan_jobs AS finished
                    WHERE finished.library_id = library.id
                      AND finished.kind = 'full'
                      AND finished.status IN ('completed', 'partial')
                )
                  AND NOT EXISTS (
                    SELECT 1 FROM channel_scan_jobs AS active
                    WHERE active.library_id = library.id
                      AND active.status IN (
                          'queued', 'running', 'paused_user',
                          'auto_paused_download', 'waiting_rate_limit', 'stopped'
                      )
                )
                ORDER BY library.id
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def request_job_control(
        self,
        job_id: int,
        action: str,
        now: Optional[float] = None,
    ) -> dict:
        """Persist pause/stop intent without interrupting a running batch."""

        if action not in {"pause", "stop"}:
            raise ValueError(f"Unsupported scan control action: {action}")
        now = time.time() if now is None else now
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute(
                "SELECT * FROM channel_scan_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if job is None:
                raise KeyError(f"Scan job {job_id} does not exist")
            if job["status"] != "running":
                raise ValueError("Boundary control requests require a running scan job")
            requested = (
                "stop"
                if action == "stop" or job["control_requested"] == "stop"
                else "pause"
            )
            connection.execute(
                """
                UPDATE channel_scan_jobs
                SET control_requested = ?, updated_at = ?
                WHERE id = ? AND status = 'running'
                """,
                (requested, now, job_id),
            )
            updated = connection.execute(
                "SELECT * FROM channel_scan_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        return dict(updated)

    def consume_job_control(
        self, job_id: int, now: Optional[float] = None
    ) -> Optional[dict]:
        """Atomically apply a pending control request at a batch boundary."""

        now = time.time() if now is None else now
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute(
                "SELECT * FROM channel_scan_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if job is None:
                raise KeyError(f"Scan job {job_id} does not exist")
            action = job["control_requested"]
            if action is None:
                return None
            if job["status"] != "running":
                raise ValueError("Boundary control can only be consumed while running")
            new_status = "paused_user" if action == "pause" else "stopped"
            connection.execute(
                """
                UPDATE channel_scan_jobs
                SET status = ?, control_requested = NULL, updated_at = ?
                WHERE id = ? AND status = 'running'
                """,
                (new_status, now, job_id),
            )
            connection.execute(
                """
                UPDATE channel_libraries
                SET status = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    "paused" if new_status == "paused_user" else "stopped",
                    now,
                    job["library_id"],
                ),
            )
            updated = connection.execute(
                "SELECT * FROM channel_scan_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        return dict(updated)

    def next_rate_limit_deadline(self) -> Optional[float]:
        """Return the earliest persisted rate-limit deadline."""

        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT MIN(wait_until) FROM channel_scan_jobs
                WHERE status = 'waiting_rate_limit' AND wait_until IS NOT NULL
                """
            ).fetchone()
        return float(row[0]) if row[0] is not None else None

    def has_open_failures(self, library_id: int) -> bool:
        """Return whether a library still has an unresolved scan range."""

        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT 1 FROM channel_scan_failures
                WHERE library_id = ? AND status != 'resolved'
                LIMIT 1
                """,
                (library_id,),
            ).fetchone()
        return row is not None

    def has_finished_full_scan(self, library_id: int) -> bool:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT id FROM channel_scan_jobs
                WHERE library_id = ? AND kind = 'full'
                  AND status IN ('completed', 'partial')
                LIMIT 1
                """,
                (library_id,),
            ).fetchone()
        return row is not None

    def reindex_anchor_for_message(self, library_id: int, message_id: int) -> int:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT start_message_id FROM channel_packages
                WHERE library_id = ? AND boundary_status != 'superseded'
                  AND start_message_id <= ?
                ORDER BY start_message_id DESC, id DESC
                LIMIT 1
                """,
                (library_id, message_id),
            ).fetchone()
        return int(row["start_message_id"]) if row is not None else 1

    def record_job_retry(
        self,
        job_id: int,
        last_error: str,
        now: Optional[float] = None,
    ) -> dict:
        """Persist one ordinary retry without advancing scan checkpoints."""

        now = time.time() if now is None else now
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute(
                "SELECT * FROM channel_scan_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if job is None:
                raise KeyError(f"Scan job {job_id} does not exist")
            if job["status"] != "running":
                raise ValueError("Retry updates require a running scan job")
            connection.execute(
                """
                UPDATE channel_scan_jobs
                SET retry_count = retry_count + 1,
                    last_error = ?, updated_at = ?
                WHERE id = ? AND status = 'running'
                """,
                (last_error, now, job_id),
            )
            updated = connection.execute(
                "SELECT * FROM channel_scan_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        return dict(updated)

    def has_queued_priority_job(self, exclude_ids: Sequence[int] = ()) -> bool:
        """Return whether an incremental or repair job is waiting to run."""

        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT id FROM channel_scan_jobs
                WHERE status = 'queued' AND kind != 'full'
                """
            ).fetchall()
        return any(row["id"] not in exclude_ids for row in rows)

    def claim_next_job(
        self, now: Optional[float] = None, exclude_ids: Sequence[int] = ()
    ) -> Optional[dict]:
        """Claim the next queued job; incremental and repair go before full scans."""

        now = time.time() if now is None else now
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            running = connection.execute(
                """
                SELECT id FROM channel_scan_jobs
                WHERE status = 'running'
                LIMIT 1
                """
            ).fetchone()
            if running is not None:
                return None
            rows = connection.execute(
                """
                SELECT * FROM channel_scan_jobs
                WHERE status = 'queued'
                ORDER BY kind = 'full', created_at, id
                """
            ).fetchall()
            row = next((item for item in rows if item["id"] not in exclude_ids), None)
            if row is None:
                return None
            connection.execute(
                """
                UPDATE channel_scan_jobs
                SET status = 'running', started_at = COALESCE(started_at, ?),
                    updated_at = ?
                WHERE id = ? AND status = 'queued'
                """,
                (now, now, row["id"]),
            )
            connection.execute(
                """
                UPDATE channel_libraries
                SET status = 'indexing', updated_at = ?
                WHERE id = ?
                """,
                (now, row["library_id"]),
            )
            claimed = connection.execute(
                "SELECT * FROM channel_scan_jobs WHERE id = ?", (row["id"],)
            ).fetchone()
        return dict(claimed)

    def transition_job(
        self,
        job_id: int,
        new_status: str,
        *,
        now: Optional[float] = None,
        wait_until: Optional[float] = None,
        wait_reason: Optional[str] = None,
        last_error: Optional[str] = None,
    ) -> dict:
        if new_status not in SCAN_JOB_STATUSES:
            raise ValueError(f"Unsupported scan job status: {new_status}")
        now = time.time() if now is None else now
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute(
                "SELECT * FROM channel_scan_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if job is None:
                raise KeyError(f"Scan job {job_id} does not exist")
            current_status = job["status"]
            if new_status not in ALLOWED_SCAN_TRANSITIONS[current_status]:
                raise ValueError(
                    f"Illegal scan transition: {current_status} -> {new_status}"
                )
            if new_status == "running":
                other_runner = connection.execute(
                    """
                    SELECT id FROM channel_scan_jobs
                    WHERE status = 'running' AND id != ?
                    LIMIT 1
                    """,
                    (job_id,),
                ).fetchone()
                if other_runner is not None:
                    raise ValueError("Another scan job is already running")
            deadline = job["wait_until"]
            if (
                new_status in {"queued", "running"}
                and deadline is not None
                and now < deadline
            ):
                raise ValueError("Cannot resume before the rate-limit deadline")
            if new_status == "waiting_rate_limit" and wait_until is None:
                raise ValueError("Rate-limited jobs require an absolute wait_until")
            if new_status in {"completed", "partial"} and (
                job["fetched_through_message_id"] < job["snapshot_max_message_id"]
                or job["indexed_through_message_id"] < job["snapshot_max_message_id"]
            ):
                raise ValueError(
                    "Cannot finish scan before fetch and index watermarks reach snapshot"
                )
            if new_status in {"completed", "partial"} and job["kind"] == "repair":
                incomplete_target = connection.execute(
                    """
                    SELECT id FROM channel_scan_repair_targets
                    WHERE job_id = ? AND status != 'completed'
                    LIMIT 1
                    """,
                    (job_id,),
                ).fetchone()
                if incomplete_target is not None:
                    raise ValueError(
                        "Cannot finish repair before all repair targets complete"
                    )
            if new_status == "completed":
                unresolved_failure = connection.execute(
                    """
                    SELECT id FROM channel_scan_failures
                    WHERE library_id = ? AND status != 'resolved'
                    LIMIT 1
                    """,
                    (job["library_id"],),
                ).fetchone()
                if unresolved_failure is not None:
                    raise ValueError(
                        "Cannot complete library while unresolved failures remain"
                    )

            next_wait_until = job["wait_until"]
            next_wait_reason = job["wait_reason"]
            if new_status == "waiting_rate_limit":
                next_wait_until = wait_until
                next_wait_reason = wait_reason
            elif new_status == "queued":
                next_wait_until = None
                next_wait_reason = None
            started_at = job["started_at"]
            if new_status == "running" and started_at is None:
                started_at = now
            completed_at = (
                now if new_status in {"completed", "partial", "failed"} else None
            )
            connection.execute(
                """
                UPDATE channel_scan_jobs
                SET status = ?, started_at = ?, updated_at = ?,
                    completed_at = ?, wait_until = ?, wait_reason = ?,
                    last_error = ?,
                    control_requested = CASE
                        WHEN ? = 'running' THEN control_requested ELSE NULL END
                WHERE id = ?
                """,
                (
                    new_status,
                    started_at,
                    now,
                    completed_at,
                    next_wait_until,
                    next_wait_reason,
                    job["last_error"] if last_error is None else last_error,
                    new_status,
                    job_id,
                ),
            )
            library_status = {
                "paused_user": "paused",
                "stopped": "stopped",
                "completed": "ready",
                "partial": "partial",
                "failed": "failed",
            }.get(new_status, "indexing")
            connection.execute(
                """
                UPDATE channel_libraries
                SET status = ?,
                    last_full_scan_at = CASE
                        WHEN ? = 'full' AND ? IN ('completed', 'partial')
                        THEN ? ELSE last_full_scan_at END,
                    last_incremental_scan_at = CASE
                        WHEN ? = 'incremental' AND ? IN ('completed', 'partial')
                        THEN ? ELSE last_incremental_scan_at END,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    library_status,
                    job["kind"],
                    new_status,
                    now,
                    job["kind"],
                    new_status,
                    now,
                    now,
                    job["library_id"],
                ),
            )
            updated = connection.execute(
                "SELECT * FROM channel_scan_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        return dict(updated)

    def commit_fetched_batch(
        self,
        job_id: int,
        media_rows: Sequence[Mapping[str, object]],
        end_id: int,
        source_posts: Sequence[Mapping[str, object]] = (),
        repair_failure_id: Optional[int] = None,
        now: Optional[float] = None,
    ) -> dict:
        now = time.time() if now is None else now
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute(
                "SELECT * FROM channel_scan_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if job is None:
                raise KeyError(f"Scan job {job_id} does not exist")
            if job["status"] != "running":
                raise ValueError("Checkpoint writes require a running scan job")
            if end_id < job["start_message_id"] - 1:
                raise ValueError("Fetch checkpoint precedes the scan range")
            if end_id > job["snapshot_max_message_id"]:
                raise ValueError("Fetch checkpoint exceeds the scan snapshot")
            repair_target = None
            if repair_failure_id is not None:
                if job["kind"] != "repair":
                    raise ValueError("Only repair jobs have repair target cursors")
                repair_target = connection.execute(
                    """
                    SELECT t.*, f.end_message_id
                    FROM channel_scan_repair_targets AS t
                    JOIN channel_scan_failures AS f
                      ON f.id = t.failure_id AND f.library_id = t.library_id
                    WHERE t.job_id = ? AND t.failure_id = ?
                    """,
                    (job_id, repair_failure_id),
                ).fetchone()
                if repair_target is None:
                    raise KeyError(
                        f"Repair target {job_id}/{repair_failure_id} does not exist"
                    )
                if end_id < repair_target["next_message_id"]:
                    raise ValueError("Repair target cursor cannot move backwards")
                if end_id > repair_target["end_message_id"]:
                    raise ValueError("Repair fetch checkpoint exceeds its target")
            for media in media_rows:
                connection.execute(
                    """
                    INSERT INTO channel_media_messages (
                        library_id, message_id, source_kind, source_chat_id,
                        source_message_id, source_post_id,
                        message_date, media_type,
                        media_group_id, caption, file_name, file_size, mime_type,
                        duration, width, height, raw_fingerprint,
                        first_seen_at, updated_at
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                    )
                    ON CONFLICT(library_id, message_id) DO UPDATE SET
                        source_kind = excluded.source_kind,
                        source_chat_id = excluded.source_chat_id,
                        source_message_id = excluded.source_message_id,
                        source_post_id = excluded.source_post_id,
                        message_date = excluded.message_date,
                        media_type = excluded.media_type,
                        media_group_id = excluded.media_group_id,
                        caption = excluded.caption,
                        file_name = excluded.file_name,
                        file_size = excluded.file_size,
                        mime_type = excluded.mime_type,
                        duration = excluded.duration,
                        width = excluded.width,
                        height = excluded.height,
                        raw_fingerprint = excluded.raw_fingerprint,
                        updated_at = excluded.updated_at
                    """,
                    (
                        job["library_id"],
                        media["message_id"],
                        media.get("source_kind", "channel"),
                        media.get("source_chat_id"),
                        media.get("source_message_id", media["message_id"]),
                        media.get("source_post_id"),
                        media.get("message_date"),
                        media["media_type"],
                        media.get("media_group_id"),
                        media.get("caption"),
                        media.get("file_name"),
                        media.get("file_size"),
                        media.get("mime_type"),
                        media.get("duration"),
                        media.get("width"),
                        media.get("height"),
                        media["raw_fingerprint"],
                        media.get("first_seen_at", now),
                        now,
                    ),
                )
            for post in source_posts:
                connection.execute(
                    """
                    INSERT INTO channel_source_posts (
                        library_id, post_id, message_date, title,
                        observed_comment_count, first_seen_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(library_id, post_id) DO UPDATE SET
                        message_date = excluded.message_date,
                        title = excluded.title,
                        observed_comment_count = excluded.observed_comment_count,
                        updated_at = excluded.updated_at
                    """,
                    (
                        job["library_id"],
                        int(post["post_id"]),
                        post.get("message_date"),
                        str(post["title"]),
                        post.get("observed_comment_count"),
                        now,
                        now,
                    ),
                )
            fetched = max(job["fetched_through_message_id"], end_id)
            scanned_delta = max(0, end_id - job["fetched_through_message_id"])
            media_count = connection.execute(
                """
                SELECT COUNT(*) FROM channel_media_messages
                WHERE library_id = ?
                """,
                (job["library_id"],),
            ).fetchone()[0]
            connection.execute(
                """
                UPDATE channel_scan_jobs
                SET next_message_id = MAX(next_message_id, ?),
                    fetched_through_message_id = ?,
                    scanned_id_count = scanned_id_count + ?,
                    visible_message_count = MAX(visible_message_count, ?),
                    media_count = ?, retry_count = 0, updated_at = ?
                WHERE id = ?
                """,
                (
                    end_id + 1,
                    fetched,
                    scanned_delta,
                    media_count,
                    media_count,
                    now,
                    job_id,
                ),
            )
            if repair_target is not None:
                connection.execute(
                    """
                    UPDATE channel_scan_repair_targets
                    SET next_message_id = ?, status = 'running',
                        updated_at = ?, completed_at = NULL
                    WHERE job_id = ? AND failure_id = ?
                    """,
                    (end_id + 1, now, job_id, repair_failure_id),
                )
            connection.execute(
                """
                UPDATE channel_libraries
                SET fetched_through_message_id = MAX(
                        fetched_through_message_id, ?
                    ),
                    updated_at = ?
                WHERE id = ?
                """,
                (fetched, now, job["library_id"]),
            )
            updated = connection.execute(
                "SELECT * FROM channel_scan_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        return dict(updated)

    def get_media(self, library_id: int, message_id: int) -> Optional[dict]:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM channel_media_messages
                WHERE library_id = ? AND message_id = ?
                """,
                (library_id, message_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def get_source_post(self, library_id: int, post_id: int) -> Optional[dict]:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM channel_source_posts
                WHERE library_id = ? AND post_id = ?
                """,
                (int(library_id), int(post_id)),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_source_posts_to_refresh(
        self,
        library_id: int,
        *,
        checked_before: float,
        recent_after: float,
        stale_before: float,
        stale_limit: int,
    ) -> list[int]:
        """列出这次扫描要重查评论数的主帖：近期的全部，老的只取最久没查的一批。

        checked_before 传任务创建时间：被下载打断后接着扫时，本任务查过的不再查。
        """

        recent_date = datetime.datetime.fromtimestamp(
            recent_after, datetime.timezone.utc
        ).isoformat()
        with self.connect() as connection:
            recent = connection.execute(
                """
                SELECT post_id FROM channel_source_posts
                WHERE library_id = ? AND updated_at < ? AND message_date >= ?
                """,
                (int(library_id), checked_before, recent_date),
            ).fetchall()
            stale = connection.execute(
                """
                SELECT post_id FROM channel_source_posts
                WHERE library_id = ? AND updated_at < ?
                  AND (message_date IS NULL OR message_date < ?)
                ORDER BY updated_at, post_id
                LIMIT ?
                """,
                (
                    int(library_id),
                    min(checked_before, stale_before),
                    recent_date,
                    int(stale_limit),
                ),
            ).fetchall()
        return sorted(int(row["post_id"]) for row in (*recent, *stale))

    def mark_source_posts_checked(
        self, library_id: int, post_ids: Sequence[int], now: Optional[float] = None
    ) -> None:
        """记下这些主帖刚查过；已删除的主帖取不到内容，也要记，否则每次都会重查。"""

        now = time.time() if now is None else now
        with self.connect() as connection:
            connection.executemany(
                """
                UPDATE channel_source_posts SET updated_at = ?
                WHERE library_id = ? AND post_id = ?
                """,
                [(now, int(library_id), int(post_id)) for post_id in post_ids],
            )

    def upsert_source_posts(
        self,
        library_id: int,
        source_posts: Sequence[Mapping[str, object]],
        now: Optional[float] = None,
    ) -> None:
        now = time.time() if now is None else now
        with self.connect() as connection:
            connection.executemany(
                """
                INSERT INTO channel_source_posts (
                    library_id, post_id, message_date, title,
                    observed_comment_count, first_seen_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(library_id, post_id) DO UPDATE SET
                    message_date = excluded.message_date,
                    title = excluded.title,
                    observed_comment_count = excluded.observed_comment_count,
                    updated_at = excluded.updated_at
                """,
                [
                    (
                        int(library_id),
                        int(post["post_id"]),
                        post.get("message_date"),
                        str(post["title"]),
                        post.get("observed_comment_count"),
                        now,
                        now,
                    )
                    for post in source_posts
                ],
            )

    def advance_index_checkpoint(
        self,
        job_id: int,
        through_message_id: int,
        now: Optional[float] = None,
    ) -> dict:
        """Advance a comments-only job without deriving channel-message packages."""

        now = time.time() if now is None else now
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute(
                "SELECT * FROM channel_scan_jobs WHERE id = ?", (int(job_id),)
            ).fetchone()
            if job is None:
                raise KeyError(f"Scan job {job_id} does not exist")
            if job["status"] != "running":
                raise ValueError("Package indexing requires a running scan job")
            if through_message_id > int(job["fetched_through_message_id"]):
                raise ValueError("Index checkpoint exceeds the fetched watermark")
            indexed = max(
                int(job["indexed_through_message_id"]), int(through_message_id)
            )
            stable_count = connection.execute(
                """
                SELECT COUNT(*) FROM channel_packages
                WHERE library_id = ? AND boundary_status = 'stable'
                """,
                (int(job["library_id"]),),
            ).fetchone()[0]
            connection.execute(
                """
                UPDATE channel_scan_jobs
                SET indexed_through_message_id = ?, stable_package_count = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (indexed, stable_count, now, int(job_id)),
            )
            connection.execute(
                """
                UPDATE channel_libraries
                SET indexed_through_message_id = MAX(
                        indexed_through_message_id, ?
                    ),
                    updated_at = ?
                WHERE id = ?
                """,
                (indexed, now, int(job["library_id"])),
            )
            updated = connection.execute(
                "SELECT * FROM channel_scan_jobs WHERE id = ?", (int(job_id),)
            ).fetchone()
        return dict(updated)

    def publish_comment_package(
        self,
        job_id: int,
        source_post: Mapping[str, object],
        discussion_group_id: Optional[int],
        media_rows: Sequence[Mapping[str, object]],
        now: Optional[float] = None,
    ) -> dict:
        """Replace one post's comment-media package and update its scan count."""

        now = time.time() if now is None else now
        post_id = int(source_post["post_id"])
        package_start = -post_id
        desired_media = [dict(row) for row in media_rows]
        desired_ids = [int(row["message_id"]) for row in desired_media]
        if len(desired_ids) != len(set(desired_ids)):
            raise ValueError("Comment package item IDs must be unique")

        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute(
                "SELECT * FROM channel_scan_jobs WHERE id = ?", (int(job_id),)
            ).fetchone()
            if job is None:
                raise KeyError(f"Scan job {job_id} does not exist")
            if job["status"] != "running":
                raise ValueError("Comment publication requires a running scan job")
            library_id = int(job["library_id"])
            library = connection.execute(
                "SELECT * FROM channel_libraries WHERE id = ?", (library_id,)
            ).fetchone()
            existing = connection.execute(
                """
                SELECT * FROM channel_packages
                WHERE library_id = ? AND start_message_id = ?
                """,
                (library_id, package_start),
            ).fetchone()
            existing_items = []
            if existing is not None:
                existing_items = connection.execute(
                    """
                    SELECT i.*, m.raw_fingerprint
                    FROM channel_package_items AS i
                    JOIN channel_media_messages AS m
                      ON m.library_id = i.library_id
                     AND m.message_id = i.message_id
                    WHERE i.library_id = ? AND i.package_id = ?
                    ORDER BY i.ordinal
                    """,
                    (library_id, int(existing["id"])),
                ).fetchall()
            old_signature = (
                None
                if existing is None
                else (
                    str(existing["title"]),
                    existing["published_at"],
                    tuple(
                        (
                            int(item["message_id"]),
                            str(item["media_type"]),
                            item["caption_for_naming"],
                            item["original_caption"],
                            item["raw_fingerprint"],
                        )
                        for item in existing_items
                    ),
                )
            )
            new_signature = (
                str(source_post["title"]),
                source_post.get("message_date"),
                tuple(
                    (
                        int(row["message_id"]),
                        str(row["media_type"]),
                        row.get("caption"),
                        row.get("caption"),
                        row["raw_fingerprint"],
                    )
                    for row in desired_media
                ),
            )
            changed = (existing is not None or bool(desired_media)) and (
                old_signature != new_signature
                or (existing is not None and existing["boundary_status"] != "stable")
            )
            if (
                changed
                and existing is not None
                and existing["current_download_status"] == "downloading"
            ):
                return {"publication_deferred": True}

            old_revision = max(
                int(job["index_revision"]), int(library["index_revision"])
            )
            revision = old_revision + 1 if changed else old_revision
            package_id = int(existing["id"]) if existing is not None else None
            if changed and existing is not None:
                connection.execute(
                    """
                    DELETE FROM channel_package_items
                    WHERE library_id = ? AND package_id = ?
                    """,
                    (library_id, package_id),
                )
            if changed:
                connection.execute(
                    """
                    DELETE FROM channel_media_messages
                    WHERE library_id = ? AND source_kind = 'comment'
                      AND source_post_id = ?
                    """,
                    (library_id, post_id),
                )
                for media in desired_media:
                    connection.execute(
                        """
                        INSERT INTO channel_media_messages (
                            library_id, message_id, source_kind, source_chat_id,
                            source_message_id, source_post_id, message_date,
                            media_type, media_group_id, caption, file_name,
                            file_size, mime_type, duration, width, height,
                            raw_fingerprint, first_seen_at, updated_at
                        ) VALUES (
                            ?, ?, 'comment', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                            ?, ?, ?, ?
                        )
                        """,
                        (
                            library_id,
                            int(media["message_id"]),
                            media.get("source_chat_id"),
                            media.get("source_message_id"),
                            post_id,
                            media.get("message_date"),
                            str(media["media_type"]),
                            media.get("media_group_id"),
                            media.get("caption"),
                            media.get("file_name"),
                            media.get("file_size"),
                            media.get("mime_type"),
                            media.get("duration"),
                            media.get("width"),
                            media.get("height"),
                            media["raw_fingerprint"],
                            now,
                            now,
                        ),
                    )

                if desired_media:
                    known_total = sum(
                        int(row["file_size"])
                        for row in desired_media
                        if isinstance(row.get("file_size"), int)
                        and int(row["file_size"]) > 0
                    )
                    unknown_count = sum(
                        1
                        for row in desired_media
                        if not isinstance(row.get("file_size"), int)
                        or int(row["file_size"]) <= 0
                    )
                    connection.execute(
                        """
                        INSERT INTO channel_packages (
                            library_id, package_kind, source_chat_id,
                            source_post_id, source_comment_count,
                            start_message_id, end_message_id, title,
                            published_at, boundary_status, media_count,
                            known_total_size, unknown_size_count, index_revision,
                            created_at, updated_at
                        ) VALUES (
                            ?, 'comment', ?, ?, ?, ?, ?, ?, ?, 'stable', ?, ?, ?,
                            ?, ?, ?
                        )
                        ON CONFLICT(library_id, start_message_id) DO UPDATE SET
                            package_kind = 'comment',
                            source_chat_id = excluded.source_chat_id,
                            source_post_id = excluded.source_post_id,
                            source_comment_count = excluded.source_comment_count,
                            end_message_id = excluded.end_message_id,
                            title = excluded.title,
                            published_at = excluded.published_at,
                            boundary_status = 'stable',
                            media_count = excluded.media_count,
                            known_total_size = excluded.known_total_size,
                            unknown_size_count = excluded.unknown_size_count,
                            current_download_status = CASE
                                WHEN channel_packages.has_successful_attempt = 1
                                THEN 'outdated'
                                ELSE channel_packages.current_download_status
                            END,
                            superseded_by_package_id = NULL,
                            index_revision = excluded.index_revision,
                            updated_at = excluded.updated_at
                        """,
                        (
                            library_id,
                            discussion_group_id,
                            post_id,
                            int(source_post.get("observed_comment_count") or 0),
                            package_start,
                            package_start,
                            str(source_post["title"]),
                            source_post.get("message_date"),
                            len(desired_media),
                            known_total,
                            unknown_count,
                            revision,
                            now,
                            now,
                        ),
                    )
                    package_id = int(
                        connection.execute(
                            """
                            SELECT id FROM channel_packages
                            WHERE library_id = ? AND start_message_id = ?
                            """,
                            (library_id, package_start),
                        ).fetchone()[0]
                    )
                    connection.executemany(
                        """
                        INSERT INTO channel_package_items (
                            library_id, package_id, message_id, ordinal,
                            media_type, caption_for_naming, original_caption,
                            inherited_caption
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0)
                        """,
                        [
                            (
                                library_id,
                                package_id,
                                int(media["message_id"]),
                                ordinal,
                                str(media["media_type"]),
                                media.get("caption"),
                                media.get("caption"),
                            )
                            for ordinal, media in enumerate(desired_media)
                        ],
                    )
                elif existing is not None:
                    connection.execute(
                        """
                        UPDATE channel_packages
                        SET boundary_status = 'superseded',
                            index_revision = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (revision, now, package_id),
                    )
                if package_id is not None:
                    connection.execute(
                        """
                        UPDATE channel_package_selections
                        SET selected = 0,
                            invalidation_reason = 'package_revision_changed',
                            updated_at = ?
                        WHERE library_id = ? AND package_id = ? AND selected = 1
                        """,
                        (now, library_id, package_id),
                    )
            elif existing is not None:
                connection.execute(
                    """
                    UPDATE channel_packages
                    SET source_chat_id = ?, source_comment_count = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        discussion_group_id,
                        int(source_post.get("observed_comment_count") or 0),
                        now,
                        int(existing["id"]),
                    ),
                )

            connection.execute(
                """
                INSERT INTO channel_source_posts (
                    library_id, post_id, message_date, title,
                    observed_comment_count, scanned_comment_count,
                    discussion_group_id, last_error, first_seen_at, updated_at,
                    last_scanned_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
                ON CONFLICT(library_id, post_id) DO UPDATE SET
                    message_date = excluded.message_date,
                    title = excluded.title,
                    observed_comment_count = excluded.observed_comment_count,
                    scanned_comment_count = excluded.scanned_comment_count,
                    discussion_group_id = excluded.discussion_group_id,
                    last_error = NULL,
                    updated_at = excluded.updated_at,
                    last_scanned_at = excluded.last_scanned_at
                """,
                (
                    library_id,
                    post_id,
                    source_post.get("message_date"),
                    str(source_post["title"]),
                    source_post.get("observed_comment_count"),
                    source_post.get(
                        "scanned_comment_count",
                        source_post.get("observed_comment_count"),
                    ),
                    discussion_group_id,
                    now,
                    now,
                    now,
                ),
            )
            stable_count = connection.execute(
                """
                SELECT COUNT(*) FROM channel_packages
                WHERE library_id = ? AND boundary_status = 'stable'
                """,
                (library_id,),
            ).fetchone()[0]
            connection.execute(
                """
                UPDATE channel_scan_jobs
                SET index_revision = ?, stable_package_count = ?, updated_at = ?
                WHERE id = ?
                """,
                (revision, stable_count, now, int(job_id)),
            )
            connection.execute(
                """
                UPDATE channel_libraries
                SET index_revision = ?, updated_at = ?
                WHERE id = ?
                """,
                (revision, now, library_id),
            )
        return {
            "publication_deferred": False,
            "changed": changed,
            "package_id": package_id,
            "index_revision": revision,
        }

    def load_package_index_context(
        self,
        job_id: int,
        library_id: int,
        through_message_id: int,
    ) -> dict:
        """Load the persisted tail and unresolved failures for one index pass."""

        with self.connect() as connection:
            job = connection.execute(
                "SELECT * FROM channel_scan_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if job is None:
                raise KeyError(f"Scan job {job_id} does not exist")
            if job["library_id"] != library_id:
                raise ValueError("Scan job does not belong to the requested library")
            if job["status"] != "running":
                raise ValueError("Package indexing requires a running scan job")
            if through_message_id > job["fetched_through_message_id"]:
                raise ValueError("Index checkpoint exceeds the fetched watermark")
            if through_message_id > job["snapshot_max_message_id"]:
                raise ValueError("Index checkpoint exceeds the scan snapshot")

            tail = connection.execute(
                """
                SELECT start_message_id FROM channel_packages
                WHERE library_id = ? AND boundary_status != 'superseded'
                  AND start_message_id <= ?
                ORDER BY start_message_id DESC, id DESC
                LIMIT 1
                """,
                (library_id, through_message_id),
            ).fetchone()
            failures = connection.execute(
                """
                SELECT * FROM channel_scan_failures
                WHERE library_id = ? AND status != 'resolved'
                  AND reindex_anchor_start <= ?
                ORDER BY reindex_anchor_start, id
                """,
                (library_id, through_message_id),
            ).fetchall()
            repair_anchors = connection.execute(
                """
                SELECT f.reindex_anchor_start
                FROM channel_scan_repair_targets AS t
                JOIN channel_scan_failures AS f
                  ON f.id = t.failure_id AND f.library_id = t.library_id
                WHERE t.job_id = ? AND t.library_id = ?
                  AND f.reindex_anchor_start <= ?
                ORDER BY f.reindex_anchor_start
                """,
                (job_id, library_id, through_message_id),
            ).fetchall()

            anchors = []
            if tail is not None:
                anchors.append(int(tail["start_message_id"]))
            anchors.extend(int(row["reindex_anchor_start"]) for row in failures)
            anchors.extend(int(row["reindex_anchor_start"]) for row in repair_anchors)
            if anchors:
                reindex_anchor_start = min(anchors)
            else:
                first_media = connection.execute(
                    """
                    SELECT MIN(message_id) FROM channel_media_messages
                    WHERE library_id = ? AND message_id <= ?
                    """,
                    (library_id, through_message_id),
                ).fetchone()[0]
                reindex_anchor_start = (
                    int(first_media)
                    if first_media is not None
                    else max(1, int(job["start_message_id"]))
                )

            media_rows = connection.execute(
                """
                SELECT * FROM channel_media_messages
                WHERE library_id = ? AND message_id BETWEEN ? AND ?
                ORDER BY message_id
                """,
                (library_id, reindex_anchor_start, through_message_id),
            ).fetchall()
        return {
            "job": dict(job),
            "reindex_anchor_start": reindex_anchor_start,
            "media_rows": [dict(row) for row in media_rows],
            "failures": [dict(row) for row in failures],
        }

    def publish_indexed_packages(
        self,
        job_id: int,
        through_message_id: int,
        reindex_anchor_start: int,
        packages: Sequence[Mapping[str, object]],
        failure_updates: Sequence[Mapping[str, object]] = (),
        resolved_failure_ids: Sequence[int] = (),
        repair_failure_id: Optional[int] = None,
        now: Optional[float] = None,
    ) -> dict:
        """Atomically publish derived packages, items, revision, and watermark."""

        now = time.time() if now is None else now
        desired_packages = [dict(package) for package in packages]
        resolved_ids = list(dict.fromkeys(int(value) for value in resolved_failure_ids))
        desired_starts = [
            int(package["start_message_id"]) for package in desired_packages
        ]
        if len(desired_starts) != len(set(desired_starts)):
            raise ValueError("Package start message IDs must be unique")
        if any(
            start < reindex_anchor_start or start > through_message_id
            for start in desired_starts
        ):
            raise ValueError("Package starts outside the reindex range")

        def normalize_inherited(value: object) -> bool:
            if isinstance(value, str):
                return value not in {"", "0", "false", "False"}
            return bool(value)

        def item_signature(item: Mapping[str, object]) -> tuple:
            return (
                int(item["message_id"]),
                int(item["ordinal"]),
                str(item["media_type"]),
                item["caption_for_naming"],
                item["original_caption"],
                normalize_inherited(item["inherited_caption"]),
            )

        def package_content_signature(
            package: Mapping[str, object], package_items: Sequence[Mapping[str, object]]
        ) -> tuple:
            return (
                int(package["end_message_id"]),
                str(package["title"]),
                package["published_at"],
                int(package["media_count"]),
                int(package["known_total_size"]),
                int(package["unknown_size_count"]),
                tuple(item_signature(item) for item in package_items),
            )

        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute(
                "SELECT * FROM channel_scan_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if job is None:
                raise KeyError(f"Scan job {job_id} does not exist")
            if job["status"] != "running":
                raise ValueError("Package indexing requires a running scan job")
            if through_message_id > job["fetched_through_message_id"]:
                raise ValueError("Index checkpoint exceeds the fetched watermark")
            if through_message_id > job["snapshot_max_message_id"]:
                raise ValueError("Index checkpoint exceeds the scan snapshot")
            library_id = int(job["library_id"])
            library = connection.execute(
                "SELECT * FROM channel_libraries WHERE id = ?", (library_id,)
            ).fetchone()
            if job["kind"] == "repair" and (failure_updates or resolved_ids):
                target_failure_ids = {
                    int(row["failure_id"])
                    for row in connection.execute(
                        """
                        SELECT failure_id FROM channel_scan_repair_targets
                        WHERE job_id = ?
                        """,
                        (job_id,),
                    ).fetchall()
                }
                if (
                    repair_failure_id not in target_failure_ids
                    or any(
                        int(update["failure_id"]) != repair_failure_id
                        for update in failure_updates
                    )
                    or any(
                        failure_id != repair_failure_id for failure_id in resolved_ids
                    )
                ):
                    raise ValueError(
                        "Repair index updates must be scoped to the active target"
                    )
            for failure_id in resolved_ids:
                target = connection.execute(
                    """
                    SELECT t.next_message_id, t.status AS target_status,
                           f.end_message_id, f.status AS failure_status
                    FROM channel_scan_repair_targets AS t
                    JOIN channel_scan_failures AS f
                      ON f.id = t.failure_id AND f.library_id = t.library_id
                    WHERE t.job_id = ? AND t.failure_id = ?
                    """,
                    (job_id, failure_id),
                ).fetchone()
                if target is None:
                    raise ValueError("Resolved failure is not a target of this repair")
                if target["next_message_id"] <= target["end_message_id"]:
                    raise ValueError(
                        "Cannot resolve an incompletely fetched repair target"
                    )
                if (
                    target["target_status"] == "completed"
                    or target["failure_status"] == "resolved"
                ):
                    raise ValueError("Repair target is already resolved")

            existing_rows = connection.execute(
                """
                SELECT * FROM channel_packages
                WHERE library_id = ? AND start_message_id BETWEEN ? AND ?
                ORDER BY start_message_id, id
                """,
                (library_id, reindex_anchor_start, through_message_id),
            ).fetchall()
            existing_by_start = {
                int(row["start_message_id"]): row for row in existing_rows
            }
            existing_items = {}
            for row in existing_rows:
                item_rows = connection.execute(
                    """
                    SELECT * FROM channel_package_items
                    WHERE library_id = ? AND package_id = ?
                    ORDER BY ordinal
                    """,
                    (library_id, row["id"]),
                ).fetchall()
                existing_items[int(row["id"])] = item_rows

            desired_by_start = {
                int(package["start_message_id"]): package
                for package in desired_packages
            }
            changed_desired = {}
            content_changed = {}
            for start, package in desired_by_start.items():
                items = list(package.get("items") or ())
                if not items:
                    raise ValueError("Cannot publish an empty package")
                item_ids = [int(item["message_id"]) for item in items]
                if len(item_ids) != len(set(item_ids)):
                    raise ValueError("Package item message IDs must be unique")
                existing = existing_by_start.get(start)
                if existing is None:
                    content_changed[start] = True
                    changed_desired[start] = True
                    continue
                old_content = package_content_signature(
                    existing, existing_items[int(existing["id"])]
                )
                new_content = package_content_signature(package, items)
                content_changed[start] = old_content != new_content
                changed_desired[start] = content_changed[start] or (
                    existing["boundary_status"] != package["boundary_status"]
                    or existing["superseded_by_package_id"] is not None
                )

            removed_rows = [
                row
                for row in existing_rows
                if row["boundary_status"] != "superseded"
                and int(row["start_message_id"]) not in desired_by_start
            ]
            changed_count = sum(changed_desired.values()) + len(removed_rows)
            changed_existing_ids = {
                int(existing_by_start[start]["id"])
                for start, changed in changed_desired.items()
                if changed and start in existing_by_start
            }
            changed_existing_ids.update(int(row["id"]) for row in removed_rows)
            if any(
                int(row["id"]) in changed_existing_ids
                and row["current_download_status"] == "downloading"
                for row in existing_rows
            ):
                result = dict(job)
                result.update(
                    {
                        "changed_package_count": changed_count,
                        "superseded_package_count": len(removed_rows),
                        "invalidated_selection_count": 0,
                        "publication_deferred": True,
                    }
                )
                return result
            old_revision = max(
                int(job["index_revision"]), int(library["index_revision"])
            )
            index_revision = old_revision + 1 if changed_count else old_revision
            invalidated_selection_count = 0
            desired_ids = {}

            for start in sorted(desired_by_start):
                if not changed_desired[start]:
                    desired_ids[start] = int(existing_by_start[start]["id"])
                    continue
                package = desired_by_start[start]
                changed_content = content_changed[start]
                connection.execute(
                    """
                    INSERT INTO channel_packages (
                        library_id, package_kind, source_chat_id,
                        start_message_id, end_message_id, title,
                        published_at, boundary_status, media_count,
                        known_total_size, unknown_size_count, index_revision,
                        created_at, updated_at
                    ) VALUES (?, 'channel', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(library_id, start_message_id) DO UPDATE SET
                        package_kind = 'channel',
                        source_chat_id = excluded.source_chat_id,
                        end_message_id = excluded.end_message_id,
                        title = excluded.title,
                        published_at = excluded.published_at,
                        boundary_status = excluded.boundary_status,
                        media_count = excluded.media_count,
                        known_total_size = excluded.known_total_size,
                        unknown_size_count = excluded.unknown_size_count,
                        current_download_status = CASE
                            WHEN channel_packages.has_successful_attempt = 1
                                 AND ? = 1
                            THEN 'outdated'
                            ELSE channel_packages.current_download_status
                        END,
                        superseded_by_package_id = NULL,
                        index_revision = excluded.index_revision,
                        updated_at = excluded.updated_at
                    """,
                    (
                        library_id,
                        int(library["chat_id"]),
                        start,
                        int(package["end_message_id"]),
                        str(package["title"]),
                        package.get("published_at"),
                        str(package["boundary_status"]),
                        int(package["media_count"]),
                        int(package["known_total_size"]),
                        int(package["unknown_size_count"]),
                        index_revision,
                        now,
                        now,
                        int(changed_content),
                    ),
                )
                package_id = connection.execute(
                    """
                    SELECT id FROM channel_packages
                    WHERE library_id = ? AND start_message_id = ?
                    """,
                    (library_id, start),
                ).fetchone()[0]
                desired_ids[start] = int(package_id)
                connection.execute(
                    """
                    DELETE FROM channel_package_items
                    WHERE library_id = ? AND package_id = ?
                    """,
                    (library_id, package_id),
                )
                for item in package.get("items") or ():
                    connection.execute(
                        """
                        INSERT INTO channel_package_items (
                            library_id, package_id, message_id, ordinal,
                            media_type, caption_for_naming, original_caption,
                            inherited_caption
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            library_id,
                            package_id,
                            int(item["message_id"]),
                            int(item["ordinal"]),
                            str(item["media_type"]),
                            item.get("caption_for_naming"),
                            item.get("original_caption"),
                            int(
                                normalize_inherited(
                                    item.get("inherited_caption", False)
                                )
                            ),
                        ),
                    )
                selection = connection.execute(
                    """
                    UPDATE channel_package_selections
                    SET selected = 0,
                        invalidation_reason = 'package_revision_changed',
                        updated_at = ?
                    WHERE library_id = ? AND package_id = ? AND selected = 1
                    """,
                    (now, library_id, package_id),
                )
                invalidated_selection_count += selection.rowcount

            desired_ranges = [
                (
                    int(package["start_message_id"]),
                    int(package["end_message_id"]),
                    desired_ids[int(package["start_message_id"])],
                )
                for package in desired_packages
            ]
            for removed in removed_rows:
                removed_start = int(removed["start_message_id"])
                superseded_by = next(
                    (
                        package_id
                        for start, end, package_id in desired_ranges
                        if start <= removed_start <= end
                    ),
                    None,
                )
                if superseded_by is None and desired_ranges:
                    earlier = [row for row in desired_ranges if row[0] <= removed_start]
                    superseded_by = (earlier[-1] if earlier else desired_ranges[0])[2]
                connection.execute(
                    """
                    UPDATE channel_packages
                    SET boundary_status = 'superseded',
                        superseded_by_package_id = ?, index_revision = ?,
                        updated_at = ?
                    WHERE id = ? AND library_id = ?
                    """,
                    (
                        superseded_by,
                        index_revision,
                        now,
                        removed["id"],
                        library_id,
                    ),
                )
                selection = connection.execute(
                    """
                    UPDATE channel_package_selections
                    SET selected = 0,
                        invalidation_reason = 'package_revision_changed',
                        updated_at = ?
                    WHERE library_id = ? AND package_id = ? AND selected = 1
                    """,
                    (now, library_id, removed["id"]),
                )
                invalidated_selection_count += selection.rowcount

            for failure_update in failure_updates:
                cursor = connection.execute(
                    """
                    UPDATE channel_scan_failures
                    SET uncertain_through_message_id = MAX(
                            uncertain_through_message_id, ?
                        ),
                        updated_at = ?
                    WHERE id = ? AND library_id = ? AND status != 'resolved'
                    """,
                    (
                        int(failure_update["uncertain_through_message_id"]),
                        now,
                        int(failure_update["failure_id"]),
                        library_id,
                    ),
                )
                if cursor.rowcount != 1:
                    raise ValueError("Failure does not belong to the indexing library")

            for failure_id in resolved_ids:
                connection.execute(
                    """
                    UPDATE channel_scan_repair_targets
                    SET status = 'completed', updated_at = ?, completed_at = ?
                    WHERE job_id = ? AND failure_id = ?
                    """,
                    (now, now, job_id, failure_id),
                )
                connection.execute(
                    """
                    UPDATE channel_scan_failures
                    SET status = 'resolved', updated_at = ?, resolved_at = ?
                    WHERE id = ? AND library_id = ?
                    """,
                    (now, now, failure_id, library_id),
                )

            stable_package_count = connection.execute(
                """
                SELECT COUNT(*) FROM channel_packages
                WHERE library_id = ? AND boundary_status = 'stable'
                """,
                (library_id,),
            ).fetchone()[0]
            indexed = max(
                int(job["indexed_through_message_id"]), int(through_message_id)
            )
            connection.execute(
                """
                UPDATE channel_scan_jobs
                SET indexed_through_message_id = ?, index_revision = ?,
                    stable_package_count = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    indexed,
                    index_revision,
                    stable_package_count,
                    now,
                    job_id,
                ),
            )
            connection.execute(
                """
                UPDATE channel_libraries
                SET indexed_through_message_id = MAX(
                        indexed_through_message_id, ?
                    ),
                    index_revision = ?, updated_at = ?
                WHERE id = ?
                """,
                (indexed, index_revision, now, library_id),
            )
            updated_job = connection.execute(
                "SELECT * FROM channel_scan_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        result = dict(updated_job)
        result.update(
            {
                "changed_package_count": changed_count,
                "superseded_package_count": len(removed_rows),
                "invalidated_selection_count": invalidated_selection_count,
                "publication_deferred": False,
            }
        )
        return result

    def commit_indexed_revision(
        self,
        job_id: int,
        through_message_id: int,
        index_revision: Optional[int] = None,
        stable_package_count: Optional[int] = None,
        now: Optional[float] = None,
    ) -> dict:
        now = time.time() if now is None else now
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute(
                "SELECT * FROM channel_scan_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if job is None:
                raise KeyError(f"Scan job {job_id} does not exist")
            if job["status"] != "running":
                raise ValueError("Checkpoint writes require a running scan job")
            if through_message_id > job["fetched_through_message_id"]:
                raise ValueError("Index checkpoint exceeds the fetched watermark")
            if through_message_id > job["snapshot_max_message_id"]:
                raise ValueError("Index checkpoint exceeds the scan snapshot")
            revision = (
                job["index_revision"] + 1 if index_revision is None else index_revision
            )
            if revision < job["index_revision"]:
                raise ValueError("Index revision cannot move backwards")
            indexed = max(job["indexed_through_message_id"], through_message_id)
            packages = (
                job["stable_package_count"]
                if stable_package_count is None
                else stable_package_count
            )
            connection.execute(
                """
                UPDATE channel_scan_jobs
                SET indexed_through_message_id = ?, index_revision = ?,
                    stable_package_count = ?, updated_at = ?
                WHERE id = ?
                """,
                (indexed, revision, packages, now, job_id),
            )
            connection.execute(
                """
                UPDATE channel_libraries
                SET indexed_through_message_id = MAX(
                        indexed_through_message_id, ?
                    ),
                    index_revision = MAX(index_revision, ?), updated_at = ?
                WHERE id = ?
                """,
                (indexed, revision, now, job["library_id"]),
            )
            updated = connection.execute(
                "SELECT * FROM channel_scan_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        return dict(updated)

    def record_failed_range(
        self,
        job_id: int,
        start_message_id: int,
        end_message_id: int,
        last_error: str,
        *,
        reindex_anchor_start: int,
        uncertain_through_message_id: int,
        now: Optional[float] = None,
    ) -> dict:
        if start_message_id < 1 or end_message_id < start_message_id:
            raise ValueError("Invalid failed message range")
        now = time.time() if now is None else now
        with self.connect() as connection:
            job = connection.execute(
                "SELECT * FROM channel_scan_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if job is None:
                raise KeyError(f"Scan job {job_id} does not exist")
            adjacent = connection.execute(
                """
                SELECT * FROM channel_scan_failures
                WHERE job_id = ? AND status = 'open'
                  AND start_message_id <= ? AND end_message_id >= ?
                ORDER BY id
                """,
                (job_id, end_message_id + 1, start_message_id - 1),
            ).fetchall()
            if adjacent:
                keeper = adjacent[0]
                merged_start = min(
                    start_message_id,
                    *(row["start_message_id"] for row in adjacent),
                )
                merged_end = max(
                    end_message_id,
                    *(row["end_message_id"] for row in adjacent),
                )
                merged_anchor = min(
                    reindex_anchor_start,
                    *(row["reindex_anchor_start"] for row in adjacent),
                )
                merged_uncertain = max(
                    uncertain_through_message_id,
                    *(row["uncertain_through_message_id"] for row in adjacent),
                )
                attempts = 1 + sum(row["attempt_count"] for row in adjacent)
                connection.execute(
                    """
                    UPDATE channel_scan_failures
                    SET start_message_id = ?, end_message_id = ?,
                        attempt_count = ?, last_error = ?,
                        reindex_anchor_start = ?,
                        uncertain_through_message_id = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        merged_start,
                        merged_end,
                        attempts,
                        last_error,
                        merged_anchor,
                        merged_uncertain,
                        now,
                        keeper["id"],
                    ),
                )
                for redundant in adjacent[1:]:
                    connection.execute(
                        "DELETE FROM channel_scan_failures WHERE id = ?",
                        (redundant["id"],),
                    )
                failure_id = keeper["id"]
            else:
                failure_id = connection.execute(
                    """
                    INSERT INTO channel_scan_failures (
                        job_id, library_id, start_message_id, end_message_id,
                        last_error, reindex_anchor_start,
                        uncertain_through_message_id, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        job["library_id"],
                        start_message_id,
                        end_message_id,
                        last_error,
                        reindex_anchor_start,
                        uncertain_through_message_id,
                        now,
                        now,
                    ),
                ).lastrowid
            failure = connection.execute(
                "SELECT * FROM channel_scan_failures WHERE id = ?", (failure_id,)
            ).fetchone()
        return dict(failure)

    def create_repair_job(
        self,
        library_id: int,
        failure_ids: Optional[Sequence[int]] = None,
        now: Optional[float] = None,
    ) -> dict:
        now = time.time() if now is None else now
        with self.connect() as connection:
            library = connection.execute(
                "SELECT * FROM channel_libraries WHERE id = ?", (library_id,)
            ).fetchone()
            if library is None:
                raise KeyError(f"Channel library {library_id} does not exist")
            if library["status"] != "partial":
                raise ValueError("Repair scans require a partial library")
            active = connection.execute(
                """
                SELECT id FROM channel_scan_jobs
                WHERE library_id = ? AND status IN (
                    'queued', 'running', 'paused_user',
                    'auto_paused_download', 'waiting_rate_limit', 'stopped'
                )
                LIMIT 1
                """,
                (library_id,),
            ).fetchone()
            if active is not None:
                raise ValueError(
                    f"Library {library_id} already has a recoverable scan job"
                )

            failures = []
            if failure_ids is None:
                failures = connection.execute(
                    """
                    SELECT * FROM channel_scan_failures
                    WHERE library_id = ? AND status = 'open'
                    ORDER BY start_message_id, id
                    """,
                    (library_id,),
                ).fetchall()
            else:
                for failure_id in dict.fromkeys(failure_ids):
                    failure = connection.execute(
                        """
                        SELECT * FROM channel_scan_failures
                        WHERE id = ? AND library_id = ? AND status = 'open'
                        """,
                        (failure_id, library_id),
                    ).fetchone()
                    if failure is None:
                        raise ValueError(
                            f"Failure {failure_id} is not open for this library"
                        )
                    failures.append(failure)
                failures.sort(key=lambda row: (row["start_message_id"], row["id"]))
            if not failures:
                raise ValueError("Repair scans require at least one open failure")

            start_message_id = min(row["start_message_id"] for row in failures)
            snapshot_max_message_id = max(
                row["uncertain_through_message_id"] for row in failures
            )
            job_id = self._insert_scan_job(
                connection,
                library,
                "repair",
                start_message_id,
                snapshot_max_message_id,
                now,
            )
            for failure in failures:
                connection.execute(
                    """
                    UPDATE channel_scan_failures
                    SET status = 'repairing', updated_at = ?
                    WHERE id = ?
                    """,
                    (now, failure["id"]),
                )
                connection.execute(
                    """
                    INSERT INTO channel_scan_repair_targets (
                        job_id, failure_id, library_id, next_message_id,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        failure["id"],
                        library_id,
                        failure["start_message_id"],
                        now,
                        now,
                    ),
                )
            connection.execute(
                """
                UPDATE channel_libraries
                SET status = 'indexing', updated_at = ?
                WHERE id = ?
                """,
                (now, library_id),
            )
            job = connection.execute(
                "SELECT * FROM channel_scan_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        return dict(job)

    def list_repair_targets(self, job_id: int) -> list[dict]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT t.*, f.start_message_id, f.end_message_id,
                       f.reindex_anchor_start,
                       f.uncertain_through_message_id,
                       f.status AS failure_status
                FROM channel_scan_repair_targets AS t
                JOIN channel_scan_failures AS f
                  ON f.id = t.failure_id AND f.library_id = t.library_id
                WHERE t.job_id = ?
                ORDER BY f.start_message_id, t.id
                """,
                (job_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def retry_failed_repair_job(
        self, failed_job_id: int, now: Optional[float] = None
    ) -> dict:
        """Clone unfinished targets from a failed repair without losing cursors."""

        now = time.time() if now is None else now
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            failed = connection.execute(
                "SELECT * FROM channel_scan_jobs WHERE id = ?", (failed_job_id,)
            ).fetchone()
            if failed is None:
                raise KeyError(f"Scan job {failed_job_id} does not exist")
            if failed["kind"] != "repair" or failed["status"] != "failed":
                raise ValueError("Only failed repair jobs can be retried here")
            active = connection.execute(
                """
                SELECT id FROM channel_scan_jobs
                WHERE library_id = ? AND status IN (
                    'queued', 'running', 'paused_user',
                    'auto_paused_download', 'waiting_rate_limit', 'stopped'
                )
                LIMIT 1
                """,
                (failed["library_id"],),
            ).fetchone()
            if active is not None:
                raise ValueError(
                    f"Library {failed['library_id']} already has a recoverable scan job"
                )
            targets = connection.execute(
                """
                SELECT t.* FROM channel_scan_repair_targets AS t
                JOIN channel_scan_failures AS f
                  ON f.id = t.failure_id AND f.library_id = t.library_id
                WHERE t.job_id = ? AND t.status != 'completed'
                  AND f.status != 'resolved'
                ORDER BY t.id
                """,
                (failed_job_id,),
            ).fetchall()
            if not targets:
                raise ValueError("Failed repair has no unfinished targets")
            library = connection.execute(
                "SELECT * FROM channel_libraries WHERE id = ?",
                (failed["library_id"],),
            ).fetchone()
            job_id = self._insert_scan_job(
                connection,
                library,
                "repair",
                int(failed["start_message_id"]),
                int(failed["snapshot_max_message_id"]),
                now,
            )
            for target in targets:
                connection.execute(
                    """
                    INSERT INTO channel_scan_repair_targets (
                        job_id, failure_id, library_id, next_message_id,
                        status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'queued', ?, ?)
                    """,
                    (
                        job_id,
                        target["failure_id"],
                        target["library_id"],
                        target["next_message_id"],
                        now,
                        now,
                    ),
                )
            connection.execute(
                """
                UPDATE channel_libraries
                SET status = 'indexing', updated_at = ?
                WHERE id = ?
                """,
                (now, failed["library_id"]),
            )
            job = connection.execute(
                "SELECT * FROM channel_scan_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        return dict(job)

    def resolve_repair_target(
        self,
        job_id: int,
        failure_id: int,
        next_message_id: Optional[int] = None,
        now: Optional[float] = None,
    ) -> dict:
        now = time.time() if now is None else now
        with self.connect() as connection:
            target = connection.execute(
                """
                SELECT t.*, f.start_message_id, f.end_message_id
                FROM channel_scan_repair_targets AS t
                JOIN channel_scan_failures AS f
                  ON f.id = t.failure_id AND f.library_id = t.library_id
                WHERE t.job_id = ? AND t.failure_id = ?
                """,
                (job_id, failure_id),
            ).fetchone()
            if target is None:
                raise KeyError(f"Repair target {job_id}/{failure_id} does not exist")
            cursor = (
                target["end_message_id"] + 1
                if next_message_id is None
                else next_message_id
            )
            if cursor < target["next_message_id"]:
                raise ValueError("Repair target cursor cannot move backwards")
            completed = cursor > target["end_message_id"]
            status = "completed" if completed else "running"
            connection.execute(
                """
                UPDATE channel_scan_repair_targets
                SET next_message_id = ?, status = ?, updated_at = ?,
                    completed_at = ?
                WHERE job_id = ? AND failure_id = ?
                """,
                (
                    cursor,
                    status,
                    now,
                    now if completed else None,
                    job_id,
                    failure_id,
                ),
            )
            if completed:
                connection.execute(
                    """
                    UPDATE channel_scan_failures
                    SET status = 'resolved', updated_at = ?, resolved_at = ?
                    WHERE id = ?
                    """,
                    (now, now, failure_id),
                )
            updated = connection.execute(
                """
                SELECT * FROM channel_scan_repair_targets
                WHERE job_id = ? AND failure_id = ?
                """,
                (job_id, failure_id),
            ).fetchone()
        return dict(updated)

    def recover_interrupted_jobs(self, now: Optional[float] = None) -> int:
        now = time.time() if now is None else now
        with self.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE channel_scan_jobs
                SET status = CASE control_requested
                        WHEN 'pause' THEN 'paused_user'
                        WHEN 'stop' THEN 'stopped'
                        ELSE 'queued' END,
                    control_requested = NULL,
                    wait_until = CASE
                        WHEN status = 'waiting_rate_limit' THEN NULL
                        ELSE wait_until END,
                    wait_reason = CASE
                        WHEN status = 'waiting_rate_limit' THEN NULL
                        ELSE wait_reason END,
                    updated_at = ?
                WHERE status IN ('running', 'auto_paused_download')
                   OR (status = 'waiting_rate_limit'
                       AND (wait_until IS NULL OR wait_until <= ?))
                """,
                (now, now),
            )
            recovered = cursor.rowcount
            connection.execute(
                """
                UPDATE channel_libraries
                SET status = 'indexing', updated_at = ?
                WHERE id IN (
                    SELECT library_id FROM channel_scan_jobs
                    WHERE status = 'queued'
                )
                """,
                (now,),
            )
            connection.execute(
                """
                UPDATE channel_libraries
                SET status = 'paused', updated_at = ?
                WHERE id IN (
                    SELECT library_id FROM channel_scan_jobs
                    WHERE status = 'paused_user'
                )
                """,
                (now,),
            )
            connection.execute(
                """
                UPDATE channel_libraries
                SET status = 'stopped', updated_at = ?
                WHERE id IN (
                    SELECT library_id FROM channel_scan_jobs
                    WHERE status = 'stopped'
                )
                """,
                (now,),
            )
        return recovered
