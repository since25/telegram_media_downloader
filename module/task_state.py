"""In-memory Web task state snapshots."""

import copy
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from module.app import DownloadStatus
from utils.format import format_byte


class TaskStatus:
    """Task status values exposed to the Web UI."""

    CREATED = "created"
    SCANNING = "scanning"
    WAITING_CONFIRMATION = "waiting_confirmation"
    QUEUED = "queued"
    DOWNLOADING = "downloading"
    UPLOADING = "uploading"
    COMPLETED = "completed"
    COMPLETED_WITH_ERRORS = "completed_with_errors"
    CANCELLED = "cancelled"
    FAILED = "failed"


class FileStatus:
    """File status values exposed to the Web UI."""

    QUEUED = "queued"
    DOWNLOADING = "downloading"
    DOWNLOADED = "downloaded"
    UPLOADING = "uploading"
    UPLOADED = "uploaded"
    UPLOAD_FAILED = "upload_failed"
    SKIPPED = "skipped"
    FAILED = "failed"


TERMINAL_TASK_STATUSES = {
    TaskStatus.COMPLETED,
    TaskStatus.COMPLETED_WITH_ERRORS,
    TaskStatus.CANCELLED,
    TaskStatus.FAILED,
}
TASK_STATUSES = {
    TaskStatus.CREATED,
    TaskStatus.SCANNING,
    TaskStatus.WAITING_CONFIRMATION,
    TaskStatus.QUEUED,
    TaskStatus.DOWNLOADING,
    TaskStatus.UPLOADING,
    *TERMINAL_TASK_STATUSES,
}
ALLOWED_TASK_TRANSITIONS = {
    TaskStatus.CREATED: TASK_STATUSES,
    TaskStatus.SCANNING: {
        TaskStatus.SCANNING,
        TaskStatus.WAITING_CONFIRMATION,
        TaskStatus.QUEUED,
        TaskStatus.CANCELLED,
        TaskStatus.FAILED,
    },
    TaskStatus.WAITING_CONFIRMATION: {
        TaskStatus.WAITING_CONFIRMATION,
        TaskStatus.QUEUED,
        TaskStatus.CANCELLED,
        TaskStatus.FAILED,
    },
    TaskStatus.QUEUED: {
        TaskStatus.QUEUED,
        TaskStatus.DOWNLOADING,
        TaskStatus.UPLOADING,
        TaskStatus.COMPLETED,
        TaskStatus.COMPLETED_WITH_ERRORS,
        TaskStatus.CANCELLED,
        TaskStatus.FAILED,
    },
    TaskStatus.DOWNLOADING: {
        TaskStatus.QUEUED,
        TaskStatus.DOWNLOADING,
        TaskStatus.UPLOADING,
        TaskStatus.COMPLETED,
        TaskStatus.COMPLETED_WITH_ERRORS,
        TaskStatus.CANCELLED,
        TaskStatus.FAILED,
    },
    TaskStatus.UPLOADING: {
        TaskStatus.QUEUED,
        TaskStatus.DOWNLOADING,
        TaskStatus.UPLOADING,
        TaskStatus.COMPLETED,
        TaskStatus.COMPLETED_WITH_ERRORS,
        TaskStatus.CANCELLED,
        TaskStatus.FAILED,
    },
    **{status: {status} for status in TERMINAL_TASK_STATUSES},
}
RETRYABLE_TASK_STATUSES = {
    TaskStatus.COMPLETED_WITH_ERRORS,
    TaskStatus.FAILED,
}
TASK_STATE_SCHEMA_VERSION = 1
RESTART_INTERRUPTED_ERROR = "restart_interrupted"


class TaskIdentityConflictError(ValueError):
    """A deterministic task ID already belongs to different immutable data."""

    code = "task_identity_conflict"

    def __init__(self, task_id: Any):
        super().__init__(self.code)
        self.task_id = str(task_id)


class TaskTransitionError(ValueError):
    """A task status change violates the public lifecycle contract."""

    code = "invalid_task_transition"

    def __init__(self, task_id: Any, current_status: str, requested_status: str):
        super().__init__(
            f"{self.code}: {current_status!r} -> {requested_status!r}"
        )
        self.task_id = str(task_id)
        self.current_status = current_status
        self.requested_status = requested_status


SUCCESS_FILE_STATUSES = {FileStatus.DOWNLOADED, FileStatus.UPLOADED}
FAILED_FILE_STATUSES = {FileStatus.FAILED, FileStatus.UPLOAD_FAILED}
SKIPPED_FILE_STATUSES = {FileStatus.SKIPPED}


def _has_upload_failure(task: "TaskSnapshot") -> bool:
    return any(
        item.status == FileStatus.UPLOAD_FAILED for item in task.files.values()
    )


def _settle_completed_status(task: "TaskSnapshot") -> None:
    """有文件上传失败的任务不能记成「已完成」。

    任务的下载计数不含上传结果，而且最后一个下载完成时别的文件可能还在上传，
    所以凡是写入终态或文件状态时都在这里核对一次。
    """

    if task.status == TaskStatus.COMPLETED and _has_upload_failure(task):
        task.status = TaskStatus.COMPLETED_WITH_ERRORS


def _now() -> float:
    return time.time()


def _sql_placeholders(values) -> str:
    return ",".join("?" for _ in values)


def mask_display_name(name: str, hide: bool) -> str:
    """Return a safe display name, respecting hidden filename config."""

    if not name:
        return ""
    basename = os.path.basename(str(name))
    if not hide:
        return basename
    _, extension = os.path.splitext(basename)
    return f"****{extension}"


@dataclass
class FileSnapshot:
    """Web-safe status for one media file/message."""

    message_id: str
    status: str = FileStatus.QUEUED
    filename: str = ""
    total_size: int = 0
    downloaded_size: int = 0
    download_speed: int = 0
    save_path: str = ""
    error: str = ""
    updated_at: float = field(default_factory=_now)
    uploaded_size: int = 0
    upload_speed: int = 0

    def clone(self) -> "FileSnapshot":
        """浅拷贝即可：所有字段都是不可变标量。"""

        return copy.copy(self)

    @property
    def download_progress(self) -> float:
        if self.total_size <= 0:
            return 0.0
        return round(min(self.downloaded_size / self.total_size * 100, 100.0), 1)

    @property
    def upload_progress(self) -> float:
        if self.total_size <= 0:
            return 0.0
        return round(min(self.uploaded_size / self.total_size * 100, 100.0), 1)

    def to_dict(self, hide_file_name: bool = False) -> dict:
        return {
            "message_id": self.message_id,
            "status": self.status,
            "filename": mask_display_name(self.filename, hide_file_name),
            "total_size": format_byte(self.total_size),
            "total_size_bytes": self.total_size,
            "downloaded_size": format_byte(self.downloaded_size),
            "downloaded_size_bytes": self.downloaded_size,
            "download_progress": self.download_progress,
            "download_speed": format_byte(int(self.download_speed)) + "/s",
            "download_speed_bytes": int(self.download_speed),
            "save_path": "" if hide_file_name else self.save_path.replace("\\", "/"),
            "error": self.error,
            "updated_at": self.updated_at,
            "uploaded_size_bytes": self.uploaded_size,
            "upload_progress": self.upload_progress,
            "upload_speed": format_byte(int(self.upload_speed)) + "/s",
            "upload_speed_bytes": int(self.upload_speed),
        }


@dataclass
class WorkflowSnapshot:
    """Web-safe scan/workflow summary."""

    workflow_type: str = ""
    status: str = ""
    scan_count: int = 0
    media_count: int = 0
    selected_count: int = 0
    summary: str = ""
    error: str = ""

    def clone(self) -> "WorkflowSnapshot":
        """浅拷贝即可：所有字段都是不可变标量。"""

        return copy.copy(self)

    def to_dict(self) -> dict:
        return {
            "workflow_type": self.workflow_type,
            "status": self.status,
            "scan_count": self.scan_count,
            "media_count": self.media_count,
            "selected_count": self.selected_count,
            "summary": self.summary,
            "error": self.error,
        }


@dataclass
class TaskSnapshot:
    """Web-safe status for one user-visible task."""

    task_id: str
    source: str = "bot"
    task_type: str = "unknown"
    chat_id: Optional[int] = None
    title: str = ""
    status: str = TaskStatus.CREATED
    created_at: float = field(default_factory=_now)
    updated_at: float = field(default_factory=_now)
    total_count: int = 0
    success_count: int = 0
    failed_count: int = 0
    skipped_count: int = 0
    upload_success_count: int = 0
    current_file: Optional[FileSnapshot] = None
    workflow: Optional[WorkflowSnapshot] = None
    error: str = ""
    needs_confirmation: bool = False
    files: dict[str, FileSnapshot] = field(default_factory=dict)

    def clone(self) -> "TaskSnapshot":
        """按字段克隆整个任务快照。

        等价于 deepcopy，但避开了它的通用递归开销：大任务动辄上千个文件，
        deepcopy 会成为下载主循环里的性能瓶颈。
        """

        cloned = copy.copy(self)
        cloned.files = {key: item.clone() for key, item in self.files.items()}
        cloned.workflow = self.workflow.clone() if self.workflow else None
        if self.current_file is not None:
            # current_file 与 files 里的条目是同一个对象，克隆后要保持这层别名关系
            cloned.current_file = cloned.files.get(
                str(self.current_file.message_id)
            ) or self.current_file.clone()
        return cloned

    def refresh_counts_from_files(self) -> None:
        if self.files:
            self.total_count = max(self.total_count, len(self.files))
            self.success_count = sum(
                1
                for item in self.files.values()
                if item.status in SUCCESS_FILE_STATUSES
            )
            self.failed_count = sum(
                1 for item in self.files.values() if item.status in FAILED_FILE_STATUSES
            )
            self.skipped_count = sum(
                1
                for item in self.files.values()
                if item.status in SKIPPED_FILE_STATUSES
            )
            self.upload_success_count = max(
                self.upload_success_count,
                sum(
                    1
                    for item in self.files.values()
                    if item.status == FileStatus.UPLOADED
                ),
            )

    def to_dict(
        self, hide_file_name: bool = False, include_files: bool = False
    ) -> dict:
        self.refresh_counts_from_files()
        if self.files:
            processed_count = sum(
                1
                for item in self.files.values()
                if item.status
                in {
                    FileStatus.DOWNLOADED,
                    FileStatus.UPLOADED,
                    FileStatus.UPLOAD_FAILED,
                    FileStatus.SKIPPED,
                    FileStatus.FAILED,
                }
            )
            download_completed_count = sum(
                1
                for item in self.files.values()
                if item.status
                in {
                    FileStatus.DOWNLOADED,
                    FileStatus.UPLOADING,
                    FileStatus.UPLOADED,
                    FileStatus.UPLOAD_FAILED,
                    FileStatus.SKIPPED,
                }
            )
            upload_attempt_count = sum(
                1
                for item in self.files.values()
                if item.status
                in {
                    FileStatus.UPLOADING,
                    FileStatus.UPLOADED,
                    FileStatus.UPLOAD_FAILED,
                }
            )
            upload_completed_count = sum(
                1
                for item in self.files.values()
                if item.status in {FileStatus.UPLOADED, FileStatus.UPLOAD_FAILED}
            )
        else:
            processed_count = (
                self.success_count + self.failed_count + self.skipped_count
            )
            download_completed_count = processed_count
            upload_attempt_count = self.upload_success_count
            upload_completed_count = self.upload_success_count
        current_file = self.current_file
        if not current_file and self.files:
            current_file = sorted(
                self.files.values(), key=lambda item: item.updated_at, reverse=True
            )[0]
        payload = {
            "task_id": self.task_id,
            "source": self.source,
            "task_type": self.task_type,
            "chat_id": self.chat_id,
            "title": self.title,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "total_count": self.total_count,
            "success_count": self.success_count,
            "failed_count": self.failed_count,
            "skipped_count": self.skipped_count,
            "upload_success_count": self.upload_success_count,
            "processed_count": processed_count,
            "download_completed_count": download_completed_count,
            "upload_attempt_count": upload_attempt_count,
            "upload_completed_count": upload_completed_count,
            "current_file": (
                current_file.to_dict(hide_file_name) if current_file else None
            ),
            "workflow": self.workflow.to_dict() if self.workflow else None,
            "error": self.error,
            "needs_confirmation": self.needs_confirmation,
            "upload_progress": self._upload_progress(),
            "upload_speed": format_byte(self._upload_speed_bytes()) + "/s",
        }
        if include_files:
            payload["files"] = [
                item.to_dict(hide_file_name)
                for item in sorted(
                    self.files.values(), key=lambda file: file.message_id
                )
            ]
        return payload

    def _upload_progress(self) -> float:
        uploading = [
            f
            for f in self.files.values()
            if f.status in (FileStatus.UPLOADING, FileStatus.UPLOADED)
        ]
        if not uploading:
            return 0.0
        done = sum(1 for f in uploading if f.status == FileStatus.UPLOADED)
        active = [
            f.upload_progress for f in uploading if f.status == FileStatus.UPLOADING
        ]
        partial = sum(active) / 100.0
        return round((done + partial) / len(uploading) * 100, 1)

    def _upload_speed_bytes(self) -> int:
        return int(
            sum(
                f.upload_speed
                for f in self.files.values()
                if f.status == FileStatus.UPLOADING
            )
        )


class TaskStateStore:
    """Process-local store for task snapshots."""

    def __init__(
        self,
        recent_limit: int = 200,
        storage_path: Optional[Path] = None,
        recover_interrupted: bool = False,
    ):
        self.recent_limit = recent_limit
        self._lock = threading.RLock()
        self._active: dict[str, TaskSnapshot] = {}
        self._completed: dict[str, TaskSnapshot] = {}
        self.storage_path = Path(storage_path) if storage_path else None
        if self.storage_path:
            self._init_storage()
            if recover_interrupted:
                self._recover_interrupted_storage()
            self._prune_completed_storage()
            self._load_storage()

    def clear(self) -> None:
        with self._lock:
            self._active.clear()
            self._completed.clear()
            if self.storage_path:
                with self._connect() as connection:
                    connection.execute("DELETE FROM task_files")
                    connection.execute("DELETE FROM tasks")

    def create_task(
        self,
        task_id: Any,
        source: str = "bot",
        task_type: str = "unknown",
        chat_id: Optional[int] = None,
        title: str = "",
        status: str = TaskStatus.CREATED,
        **updates,
    ) -> TaskSnapshot:
        task_key = str(task_id)
        with self._lock:
            existing = self._active.get(task_key) or self._completed.get(task_key)
            if existing is None:
                self._validate_status(task_key, status)
                task = TaskSnapshot(
                    task_id=task_key,
                    source=source,
                    task_type=task_type,
                    chat_id=chat_id,
                    title=title,
                    status=status,
                )
            else:
                task = existing.clone()
                self._validate_updates(task, {"status": status})
            self._apply_updates(
                task,
                source=source,
                task_type=task_type,
                chat_id=chat_id,
                title=title,
                status=status,
                **updates,
            )
            self._store_task(task_key, task)
            return task.clone()

    def ensure_task(
        self,
        task_id: Any,
        source: str = "bot",
        task_type: str = "unknown",
        chat_id: Optional[int] = None,
        title: str = "",
        status: str = TaskStatus.CREATED,
        **updates,
    ) -> TaskSnapshot:
        """Create a deterministic task once without resetting an existing task."""

        task_key = str(task_id)
        with self._lock:
            existing = self._active.get(task_key) or self._completed.get(task_key)
            if existing is not None:
                expected_identity = {
                    "source": source,
                    "task_type": str(task_type),
                    "chat_id": chat_id,
                    "title": title,
                }
                for count_field in (
                    "total_count",
                    "success_count",
                    "failed_count",
                    "skipped_count",
                    "upload_success_count",
                ):
                    if count_field in updates:
                        expected_identity[count_field] = int(updates[count_field])
                if any(
                    getattr(existing, field_name) != expected_value
                    for field_name, expected_value in expected_identity.items()
                ):
                    raise TaskIdentityConflictError(task_key)
                return existing.clone()
            return self.create_task(
                task_key,
                source=source,
                task_type=task_type,
                chat_id=chat_id,
                title=title,
                status=status,
                **updates,
            )

    def update_task(self, task_id: Any, **updates) -> Optional[TaskSnapshot]:
        task_key = str(task_id)
        with self._lock:
            existing = self._active.get(task_key) or self._completed.get(task_key)
            if not existing:
                return None
            self._validate_updates(existing, updates)
            task = existing.clone()
            self._apply_updates(task, **updates)
            self._store_task(task_key, task)
            return task.clone()

    def retry_task(self, task_id: Any, **updates) -> Optional[TaskSnapshot]:
        """Explicitly reactivate a retryable terminal task."""

        task_key = str(task_id)
        with self._lock:
            existing = self._active.get(task_key) or self._completed.get(task_key)
            if existing is None:
                return None
            # 旧版本把上传失败的任务记成了 completed，不迁移数据，但允许重传
            if existing.status not in RETRYABLE_TASK_STATUSES and not (
                existing.status == TaskStatus.COMPLETED
                and _has_upload_failure(existing)
            ):
                raise TaskTransitionError(
                    task_key,
                    existing.status,
                    TaskStatus.QUEUED,
                )
            task = existing.clone()
            self._apply_updates(
                task,
                status=TaskStatus.QUEUED,
                error="",
                needs_confirmation=False,
                **updates,
            )
            self._store_task(task_key, task)
            return task.clone()

    def reconcile_task(
        self,
        task_id: Any,
        *,
        status: str,
        **updates,
    ) -> Optional[TaskSnapshot]:
        """Apply an explicit transition backed by durable reconciliation evidence."""

        task_key = str(task_id)
        with self._lock:
            existing = self._active.get(task_key) or self._completed.get(task_key)
            if existing is None:
                return None
            self._validate_status(task_key, status)
            task = existing.clone()
            self._apply_updates(task, status=status, **updates)
            self._store_task(task_key, task)
            return task.clone()

    def update_workflow(
        self,
        task_id: Any,
        **updates,
    ) -> Optional[TaskSnapshot]:
        """Update workflow fields without exposing the stored mutable object."""

        task_key = str(task_id)
        with self._lock:
            existing = self._active.get(task_key) or self._completed.get(task_key)
            if existing is None:
                return None
            task = existing.clone()
            workflow = (task.workflow or WorkflowSnapshot()).clone()
            for key, value in updates.items():
                if value is not None and hasattr(workflow, key):
                    setattr(workflow, key, value)
            self._apply_updates(task, workflow=workflow)
            self._store_task(task_key, task)
            return task.clone()

    def transition_file(
        self,
        task_id: Any,
        message_id: Any,
        *,
        task_updates: Optional[dict] = None,
        file_updates: Optional[dict] = None,
    ) -> tuple[TaskSnapshot, FileSnapshot]:
        """Atomically apply one task/file lifecycle transition."""

        task_key = str(task_id)
        message_key = str(message_id)
        with self._lock:
            existing = self._active.get(task_key) or self._completed.get(task_key)
            task = (
                existing.clone()
                if existing is not None
                else TaskSnapshot(task_id=task_key)
            )
            if task_updates:
                self._validate_updates(task, task_updates)
                self._apply_updates(task, **task_updates)

            file_snapshot = task.files.get(message_key)
            if file_snapshot is None:
                file_snapshot = FileSnapshot(message_id=message_key)
                task.files[message_key] = file_snapshot
            for key, value in (file_updates or {}).items():
                if value is not None and hasattr(file_snapshot, key):
                    setattr(file_snapshot, key, value)

            transition_time = _now()
            file_snapshot.updated_at = transition_time
            task.current_file = file_snapshot
            task.updated_at = transition_time
            task.refresh_counts_from_files()
            _settle_completed_status(task)

            if self.storage_path:
                with self._connect() as connection:
                    self._write_task(connection, task)
                    self._write_file(connection, task_key, file_snapshot)

            evicted_keys = []
            if task.status in TERMINAL_TASK_STATUSES:
                self._active.pop(task_key, None)
                self._completed[task_key] = task
                while len(self._completed) > self.recent_limit:
                    oldest_key = min(
                        self._completed,
                        key=lambda key: self._completed[key].updated_at,
                    )
                    self._completed.pop(oldest_key, None)
                    evicted_keys.append(oldest_key)
            else:
                self._completed.pop(task_key, None)
                self._active[task_key] = task

            if self.storage_path and evicted_keys:
                with self._connect() as connection:
                    self._delete_task_storage(connection, evicted_keys)
            returned_task = task.clone()
            return returned_task, returned_task.files[message_key]

    def upsert_file(self, task_id: Any, message_id: Any, **updates) -> FileSnapshot:
        _, file_snapshot = self.transition_file(
            task_id,
            message_id,
            file_updates=updates,
        )
        return file_snapshot

    def refresh_task_counts(self, task_id: Any) -> Optional[TaskSnapshot]:
        """按文件状态重算任务计数，只写任务行，不写任何文件行。"""

        task_key = str(task_id)
        with self._lock:
            existing = self._active.get(task_key) or self._completed.get(task_key)
            if not existing:
                return None
            task = existing.clone()
            task.refresh_counts_from_files()
            task.updated_at = _now()
            self._store_task(task_key, task)
            return task.clone()

    def complete_task(self, task_id: Any) -> Optional[TaskSnapshot]:
        task_key = str(task_id)
        with self._lock:
            existing = self._active.get(task_key) or self._completed.get(task_key)
            if not existing:
                return None
            task = existing.clone()
            task.refresh_counts_from_files()
            if task.status in TERMINAL_TASK_STATUSES:
                target_status = task.status
            elif task.failed_count:
                target_status = TaskStatus.COMPLETED_WITH_ERRORS
            else:
                target_status = TaskStatus.COMPLETED
            self._validate_updates(task, {"status": target_status})
            task.status = target_status
            task.updated_at = _now()
            self._move_completed(task_key, task)
            return task.clone()

    def get_task(self, task_id: Any) -> Optional[TaskSnapshot]:
        task_key = str(task_id)
        with self._lock:
            task = self._active.get(task_key) or self._completed.get(task_key)
            return task.clone() if task is not None else None

    def has_task(self, task_id: Any) -> bool:
        """Return whether a task is still retained, without cloning its files."""

        task_key = str(task_id)
        with self._lock:
            return task_key in self._active or task_key in self._completed

    def get_files(self, task_id: Any, message_ids) -> dict:
        """Return snapshots of selected files only, never the whole task."""

        task_key = str(task_id)
        with self._lock:
            task = self._active.get(task_key) or self._completed.get(task_key)
            if task is None:
                return {}
            return {
                str(message_id): task.files[str(message_id)].clone()
                for message_id in message_ids
                if str(message_id) in task.files
            }

    def latest_file_status(self, save_path: str) -> Optional[str]:
        """任务历史里最近一次处理这个本地路径的文件状态；没有记录返回 None。"""

        with self._lock:
            matches = [
                item
                for task in (*self._active.values(), *self._completed.values())
                for item in task.files.values()
                if item.save_path == save_path
            ]
            if not matches:
                return None
            return max(matches, key=lambda item: item.updated_at).status

    def remove_task(self, task_id: Any) -> bool:
        task_key = str(task_id)
        with self._lock:
            removed = self._active.pop(task_key, None) or self._completed.pop(
                task_key, None
            )
            if self.storage_path:
                with self._connect() as connection:
                    connection.execute("DELETE FROM task_files WHERE task_id = ?", (task_key,))
                    connection.execute("DELETE FROM tasks WHERE task_id = ?", (task_key,))
            return removed is not None

    def clear_completed(self) -> int:
        with self._lock:
            completed_keys = set(self._completed)
            self._completed.clear()
            if self.storage_path:
                with self._connect() as connection:
                    stored_keys = {
                        row["task_id"]
                        for row in connection.execute(
                            f"""
                            SELECT task_id FROM tasks
                            WHERE status IN ({_sql_placeholders(TERMINAL_TASK_STATUSES)})
                            """,
                            tuple(TERMINAL_TASK_STATUSES),
                        )
                    }
                    completed_keys.update(stored_keys)
                    self._delete_task_storage(connection, completed_keys)
            return len(completed_keys)

    def tasks(self) -> list[TaskSnapshot]:
        with self._lock:
            return [
                task.clone()
                for task in list(self._active.values())
                + list(self._completed.values())
            ]

    def serialize_tasks(
        self,
        hide_file_name: bool = False,
        include_files: bool = False,
        limit: Optional[int] = None,
    ) -> list[dict]:
        tasks = sorted(self.tasks(), key=lambda item: item.updated_at, reverse=True)
        if limit is not None:
            tasks = tasks[: max(int(limit), 0)]
        return [
            task.to_dict(hide_file_name=hide_file_name, include_files=include_files)
            for task in tasks
        ]

    def paginate_files(
        self,
        task_id: Any,
        page: int = 1,
        page_size: int = 50,
        max_page_size: int = 200,
        hide_file_name: bool = False,
    ) -> dict:
        task = self.get_task(task_id)
        safe_page = max(int(page or 1), 1)
        safe_page_size = min(max(int(page_size or 50), 1), max_page_size)
        if not task:
            return {
                "task_id": str(task_id),
                "page": safe_page,
                "page_size": safe_page_size,
                "total": 0,
                "items": [],
            }
        files = sorted(task.files.values(), key=lambda file: _sort_message_key(file.message_id))
        total = len(files)
        start = (safe_page - 1) * safe_page_size
        end = start + safe_page_size
        return {
            "task_id": task.task_id,
            "page": safe_page,
            "page_size": safe_page_size,
            "total": total,
            "items": [
                item.to_dict(hide_file_name=hide_file_name) for item in files[start:end]
            ],
        }

    def dashboard(self, hide_file_name: bool = False, limit: int = 100) -> dict:
        with self._lock:
            tasks = self.serialize_tasks(hide_file_name=hide_file_name, limit=limit)
            return {
                "active_task_count": len(self._active),
                "completed_task_count": len(self._completed),
                "tasks": tasks,
            }

    def _move_completed(self, task_key: str, task: TaskSnapshot) -> None:
        _settle_completed_status(task)
        self._active.pop(task_key, None)
        self._completed[task_key] = task
        evicted_keys = []
        while len(self._completed) > self.recent_limit:
            oldest_key = sorted(
                self._completed,
                key=lambda key: self._completed[key].updated_at,
            )[0]
            self._completed.pop(oldest_key, None)
            evicted_keys.append(oldest_key)
        self._persist_task(task)
        if self.storage_path and evicted_keys:
            with self._connect() as connection:
                self._delete_task_storage(connection, evicted_keys)

    def _store_task(self, task_key: str, task: TaskSnapshot) -> None:
        if task.status in TERMINAL_TASK_STATUSES:
            self._move_completed(task_key, task)
            return
        self._completed.pop(task_key, None)
        self._active[task_key] = task
        self._persist_task(task)

    @staticmethod
    def _validate_status(task_id: str, status: str) -> None:
        if status not in TASK_STATUSES:
            raise TaskTransitionError(task_id, "<unknown>", status)

    @classmethod
    def _validate_updates(cls, task: TaskSnapshot, updates: dict) -> None:
        requested_status = updates.get("status")
        if requested_status is None:
            return
        cls._validate_status(task.task_id, requested_status)
        if requested_status not in ALLOWED_TASK_TRANSITIONS.get(task.status, set()):
            raise TaskTransitionError(
                task.task_id,
                task.status,
                requested_status,
            )

    @staticmethod
    def _apply_updates(task: TaskSnapshot, **updates) -> None:
        for key, value in updates.items():
            if value is None:
                continue
            if hasattr(task, key):
                setattr(task, key, value)
        task.updated_at = _now()

    def _connect(self):
        connection = sqlite3.connect(self.storage_path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    def _init_storage(self) -> None:
        storage_path = self.storage_path
        if storage_path is None:
            return
        storage_path.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            descriptor = os.open(
                storage_path,
                os.O_CREAT | os.O_WRONLY,
                0o600,
            )
            os.close(descriptor)
            os.chmod(storage_path, 0o600)
        with self._connect() as connection:
            schema_version = int(
                connection.execute("PRAGMA user_version").fetchone()[0]
            )
            if schema_version > TASK_STATE_SCHEMA_VERSION:
                raise RuntimeError(
                    "newer task database schema is not supported: "
                    f"{schema_version} > {TASK_STATE_SCHEMA_VERSION}"
                )
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    source TEXT,
                    task_type TEXT,
                    chat_id INTEGER,
                    title TEXT,
                    status TEXT,
                    created_at REAL,
                    updated_at REAL,
                    total_count INTEGER,
                    success_count INTEGER,
                    failed_count INTEGER,
                    skipped_count INTEGER,
                    upload_success_count INTEGER,
                    workflow_type TEXT,
                    workflow_status TEXT,
                    workflow_scan_count INTEGER,
                    workflow_media_count INTEGER,
                    workflow_selected_count INTEGER,
                    workflow_summary TEXT,
                    workflow_error TEXT,
                    error TEXT,
                    needs_confirmation INTEGER
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS task_files (
                    task_id TEXT,
                    message_id TEXT,
                    status TEXT,
                    filename TEXT,
                    total_size INTEGER,
                    downloaded_size INTEGER,
                    download_speed INTEGER,
                    save_path TEXT,
                    error TEXT,
                    updated_at REAL,
                    uploaded_size INTEGER DEFAULT 0,
                    upload_speed INTEGER DEFAULT 0,
                    PRIMARY KEY (task_id, message_id)
                )
                """
            )
            file_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(task_files)")
            }
            if "uploaded_size" not in file_columns:
                connection.execute(
                    "ALTER TABLE task_files ADD COLUMN uploaded_size INTEGER DEFAULT 0"
                )
            if "upload_speed" not in file_columns:
                connection.execute(
                    "ALTER TABLE task_files ADD COLUMN upload_speed INTEGER DEFAULT 0"
                )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_updated_at ON tasks(updated_at)"
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_task_files_task_updated_at
                ON task_files(task_id, updated_at)
                """
            )
            connection.execute(f"PRAGMA user_version = {TASK_STATE_SCHEMA_VERSION}")

    def _recover_interrupted_storage(self) -> None:
        """Close non-resumable active tasks left by a prior process."""

        with self._connect() as connection:
            now = _now()
            terminal_placeholders = _sql_placeholders(TERMINAL_TASK_STATUSES)
            connection.execute(
                f"""
                UPDATE task_files
                SET status = ?, error = ?, updated_at = ?
                WHERE status IN (?, ?, ?)
                  AND task_id IN (
                      SELECT task_id FROM tasks
                      WHERE status NOT IN ({terminal_placeholders})
                        AND COALESCE(task_type, '') != 'channel_library'
                  )
                """,
                (
                    FileStatus.FAILED,
                    RESTART_INTERRUPTED_ERROR,
                    now,
                    FileStatus.QUEUED,
                    FileStatus.DOWNLOADING,
                    FileStatus.UPLOADING,
                    *tuple(TERMINAL_TASK_STATUSES),
                ),
            )
            connection.execute(
                f"""
                UPDATE tasks
                SET status = ?, error = ?, needs_confirmation = 0, updated_at = ?
                WHERE status NOT IN ({terminal_placeholders})
                  AND COALESCE(task_type, '') != 'channel_library'
                """,
                (
                    TaskStatus.FAILED,
                    RESTART_INTERRUPTED_ERROR,
                    now,
                    *tuple(TERMINAL_TASK_STATUSES),
                ),
            )

    def _prune_completed_storage(self) -> None:
        """Keep persistent terminal history within the configured recent limit."""

        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT task_id FROM tasks
                WHERE status IN ({_sql_placeholders(TERMINAL_TASK_STATUSES)})
                ORDER BY updated_at DESC, task_id DESC
                """,
                tuple(TERMINAL_TASK_STATUSES),
            ).fetchall()
            stale_keys = [
                row["task_id"] for row in rows[max(int(self.recent_limit), 0) :]
            ]
            self._delete_task_storage(connection, stale_keys)

    @staticmethod
    def _delete_task_storage(connection, task_ids) -> None:
        normalized_ids = tuple(dict.fromkeys(str(task_id) for task_id in task_ids))
        if not normalized_ids:
            return
        connection.executemany(
            "DELETE FROM task_files WHERE task_id = ?",
            [(task_id,) for task_id in normalized_ids],
        )
        connection.executemany(
            "DELETE FROM tasks WHERE task_id = ?",
            [(task_id,) for task_id in normalized_ids],
        )

    def _load_storage(self) -> None:
        with self._connect() as connection:
            task_rows = connection.execute("SELECT * FROM tasks").fetchall()
            file_rows = connection.execute("SELECT * FROM task_files").fetchall()

        files_by_task: dict[str, dict[str, FileSnapshot]] = {}
        for row in file_rows:
            task_files = files_by_task.setdefault(row["task_id"], {})
            task_files[row["message_id"]] = FileSnapshot(
                message_id=row["message_id"],
                status=row["status"],
                filename=row["filename"] or "",
                total_size=int(row["total_size"] or 0),
                downloaded_size=int(row["downloaded_size"] or 0),
                download_speed=int(row["download_speed"] or 0),
                save_path=row["save_path"] or "",
                error=row["error"] or "",
                updated_at=float(row["updated_at"] or _now()),
                uploaded_size=int(row["uploaded_size"] or 0),
                upload_speed=int(row["upload_speed"] or 0),
            )

        for row in task_rows:
            workflow = None
            if row["workflow_type"] or row["workflow_status"]:
                workflow = WorkflowSnapshot(
                    workflow_type=row["workflow_type"] or "",
                    status=row["workflow_status"] or "",
                    scan_count=int(row["workflow_scan_count"] or 0),
                    media_count=int(row["workflow_media_count"] or 0),
                    selected_count=int(row["workflow_selected_count"] or 0),
                    summary=row["workflow_summary"] or "",
                    error=row["workflow_error"] or "",
                )
            task = TaskSnapshot(
                task_id=row["task_id"],
                source=row["source"] or "bot",
                task_type=row["task_type"] or "unknown",
                chat_id=row["chat_id"],
                title=row["title"] or "",
                status=row["status"] or TaskStatus.CREATED,
                created_at=float(row["created_at"] or _now()),
                updated_at=float(row["updated_at"] or _now()),
                total_count=int(row["total_count"] or 0),
                success_count=int(row["success_count"] or 0),
                failed_count=int(row["failed_count"] or 0),
                skipped_count=int(row["skipped_count"] or 0),
                upload_success_count=int(row["upload_success_count"] or 0),
                workflow=workflow,
                error=row["error"] or "",
                needs_confirmation=bool(row["needs_confirmation"]),
                files=files_by_task.get(row["task_id"], {}),
            )
            if task.files:
                task.current_file = sorted(
                    task.files.values(), key=lambda item: item.updated_at, reverse=True
                )[0]
            if task.status in TERMINAL_TASK_STATUSES:
                self._completed[task.task_id] = task
            else:
                self._active[task.task_id] = task

    def _persist_task(self, task: TaskSnapshot) -> None:
        if not self.storage_path:
            return
        with self._connect() as connection:
            self._write_task(connection, task)

    @staticmethod
    def _write_task(connection, task: TaskSnapshot) -> None:
        workflow = task.workflow or WorkflowSnapshot()
        connection.execute(
            """
            INSERT INTO tasks (
                task_id, source, task_type, chat_id, title, status,
                created_at, updated_at, total_count, success_count,
                failed_count, skipped_count, upload_success_count,
                workflow_type, workflow_status, workflow_scan_count,
                workflow_media_count, workflow_selected_count,
                workflow_summary, workflow_error, error, needs_confirmation
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                source=excluded.source,
                task_type=excluded.task_type,
                chat_id=excluded.chat_id,
                title=excluded.title,
                status=excluded.status,
                updated_at=excluded.updated_at,
                total_count=excluded.total_count,
                success_count=excluded.success_count,
                failed_count=excluded.failed_count,
                skipped_count=excluded.skipped_count,
                upload_success_count=excluded.upload_success_count,
                workflow_type=excluded.workflow_type,
                workflow_status=excluded.workflow_status,
                workflow_scan_count=excluded.workflow_scan_count,
                workflow_media_count=excluded.workflow_media_count,
                workflow_selected_count=excluded.workflow_selected_count,
                workflow_summary=excluded.workflow_summary,
                workflow_error=excluded.workflow_error,
                error=excluded.error,
                needs_confirmation=excluded.needs_confirmation
            """,
            (
                task.task_id,
                task.source,
                str(task.task_type),
                task.chat_id,
                task.title,
                task.status,
                task.created_at,
                task.updated_at,
                task.total_count,
                task.success_count,
                task.failed_count,
                task.skipped_count,
                task.upload_success_count,
                workflow.workflow_type,
                workflow.status,
                workflow.scan_count,
                workflow.media_count,
                workflow.selected_count,
                workflow.summary,
                workflow.error,
                task.error,
                1 if task.needs_confirmation else 0,
            ),
        )

    def _persist_file(self, task_id: str, file_snapshot: FileSnapshot) -> None:
        if not self.storage_path:
            return
        with self._connect() as connection:
            self._write_file(connection, task_id, file_snapshot)

    @staticmethod
    def _write_file(connection, task_id: str, file_snapshot: FileSnapshot) -> None:
        connection.execute(
            """
            INSERT INTO task_files (
                task_id, message_id, status, filename, total_size,
                downloaded_size, download_speed, save_path, error, updated_at,
                uploaded_size, upload_speed
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(task_id, message_id) DO UPDATE SET
                status=excluded.status,
                filename=excluded.filename,
                total_size=excluded.total_size,
                downloaded_size=excluded.downloaded_size,
                download_speed=excluded.download_speed,
                save_path=excluded.save_path,
                error=excluded.error,
                updated_at=excluded.updated_at,
                uploaded_size=excluded.uploaded_size,
                upload_speed=excluded.upload_speed
            """,
            (
                task_id,
                file_snapshot.message_id,
                file_snapshot.status,
                file_snapshot.filename,
                file_snapshot.total_size,
                file_snapshot.downloaded_size,
                file_snapshot.download_speed,
                file_snapshot.save_path,
                file_snapshot.error,
                file_snapshot.updated_at,
                file_snapshot.uploaded_size,
                file_snapshot.upload_speed,
            ),
        )


def _default_storage_path() -> Optional[Path]:
    configured = os.environ.get("TMD_TASK_DB_PATH")
    if configured:
        return Path(configured)
    return Path(os.path.abspath(".")) / "web_tasks.sqlite3"


_TASK_STORE: Optional[TaskStateStore] = None
_TASK_STORE_INIT_LOCK = threading.RLock()


def _sort_message_key(message_id: str):
    try:
        return (0, int(message_id))
    except (TypeError, ValueError):
        return (1, str(message_id))


def initialize_task_store(
    storage_path: Optional[Path] = None,
    recover_interrupted: bool = True,
) -> TaskStateStore:
    """Initialize the process task store from the application lifecycle."""

    global _TASK_STORE
    with _TASK_STORE_INIT_LOCK:
        if _TASK_STORE is None:
            _TASK_STORE = TaskStateStore(
                storage_path=storage_path or _default_storage_path(),
                recover_interrupted=recover_interrupted,
            )
        return _TASK_STORE


def reset_task_store_for_tests(
    store: Optional[TaskStateStore] = None,
) -> Optional[TaskStateStore]:
    """Install a test-owned store and return the previously installed value."""

    global _TASK_STORE
    with _TASK_STORE_INIT_LOCK:
        previous_store = _TASK_STORE
        _TASK_STORE = store
        return previous_store


def get_task_store() -> TaskStateStore:
    if _TASK_STORE is None:
        raise RuntimeError("task store is not initialized")
    return _TASK_STORE


def _status_from_node(node) -> str:
    failed = int(getattr(node, "failed_download_task", 0) or 0)
    total = int(
        getattr(node, "total_download_task", 0)
        or getattr(node, "total_task", 0)
        or len(getattr(node, "download_status", {}) or {})
    )
    success = int(getattr(node, "success_download_task", 0) or 0)
    skipped = int(getattr(node, "skip_download_task", 0) or 0)
    if total and success + failed + skipped >= total:
        # A multi-package prescan batch keeps appending files to the same
        # parent task between packages, so the current counters are not final
        # yet. Mirror TaskNode.is_finish(): never finalize while the batch
        # runs, otherwise the next package cannot enqueue (a terminal task
        # refuses 'completed' -> 'queued').
        if not getattr(node, "prescan_batch_in_progress", False):
            return TaskStatus.COMPLETED_WITH_ERRORS if failed else TaskStatus.COMPLETED
    if getattr(node, "is_stop_transmission", False):
        return TaskStatus.CANCELLED
    if getattr(node, "is_running", False):
        return TaskStatus.DOWNLOADING
    return TaskStatus.QUEUED


def terminal_safe_task_updates(store, task_id: Any, updates: dict) -> dict:
    """剔除会把终态任务重新拉回运行态的 status 字段，其余更新原样保留。

    已完成/已取消/已失败的任务不该被后续的文件级进度重新打开：状态机会抛
    TaskTransitionError，而这个异常会一路冒泡把该文件的下载整个丢掉。
    """

    safe_updates = dict(updates or {})
    if "status" not in safe_updates:
        return safe_updates
    task = store.get_task(task_id)
    if task is not None and task.status in TERMINAL_TASK_STATUSES:
        safe_updates.pop("status", None)
    return safe_updates


def snapshot_node(
    node,
    source: Optional[str] = None,
    task_type: Optional[str] = None,
    title: Optional[str] = None,
    sync_files: bool = True,
) -> TaskSnapshot:
    """把 TaskNode 的整体状态写入任务存储。

    sync_files=False 时只写任务本身，不再逐个回写该任务下的所有文件状态。
    入队路径必须用这个模式：每个文件的状态都由它自己的生命周期转换负责持久化，
    在入队时全量回写会让单次入队的开销随任务规模线性增长，整体退化成平方级。

    sync_files=True 时只回写库里状态与 node 不一致的文件（例如入口层直接记在
    node 上、没走生命周期转换的失败/跳过），已一致的文件不再重复写库；
    最后按文件状态重算一次任务计数，与逐个回写时的计数结果保持一致。
    """

    task_id = getattr(node, "task_id", None) or f"{getattr(node, 'chat_id', 'unknown')}"
    existing = get_task_store().get_task(task_id)
    preserved_identity = (
        existing
        if existing is not None and getattr(node, "preserve_task_identity", False)
        else None
    )
    resolved_source = (
        (preserved_identity.source if preserved_identity else None)
        or source
        or getattr(node, "task_source", None)
        or (existing.source if existing else None)
        or "bot"
    )
    resolved_type = (
        (preserved_identity.task_type if preserved_identity else None)
        or task_type
        or getattr(node, "task_display_type", None)
        or (existing.task_type if existing else None)
        or "unknown"
    )
    resolved_total_count = int(
        getattr(node, "total_download_task", 0)
        or getattr(node, "total_task", 0)
        or len(getattr(node, "download_status", {}) or {})
    )
    resolved_status = _status_from_node(node)
    if existing is not None and existing.status in TERMINAL_TASK_STATUSES:
        resolved_status = existing.status
    task = get_task_store().create_task(
        task_id=task_id,
        source=resolved_source,
        task_type=resolved_type,
        chat_id=(
            preserved_identity.chat_id
            if preserved_identity
            else getattr(node, "chat_id", None)
        ),
        title=(
            preserved_identity.title
            if preserved_identity
            else title
            or getattr(node, "replay_message", "")
            or getattr(node, "file_name_tag", "")
            or ""
        ),
        status=resolved_status,
        total_count=(
            preserved_identity.total_count
            if preserved_identity
            else resolved_total_count
        ),
        success_count=int(getattr(node, "success_download_task", 0) or 0),
        failed_count=int(getattr(node, "failed_download_task", 0) or 0),
        skipped_count=int(getattr(node, "skip_download_task", 0) or 0),
        upload_success_count=int(getattr(node, "upload_success_count", 0) or 0),
    )
    for message_id, status in (
        (getattr(node, "download_status", {}) or {}).items() if sync_files else ()
    ):
        existing_file = task.files.get(str(message_id))
        mapped_status = _file_status_from_download_status(status)
        if (
            existing_file is not None
            and existing_file.status
            in {
                FileStatus.UPLOADING,
                FileStatus.UPLOADED,
                FileStatus.UPLOAD_FAILED,
            }
            and mapped_status == FileStatus.DOWNLOADED
        ):
            continue
        # 库里状态已一致就不再写；node 上的 Downloading 在入队时就写了，
        # 对应库里的 QUEUED（尚未开始）同样视为一致，由该文件自己的生命周期推进
        if existing_file is not None and (
            existing_file.status == mapped_status
            or (
                mapped_status == FileStatus.DOWNLOADING
                and existing_file.status == FileStatus.QUEUED
            )
        ):
            continue
        get_task_store().upsert_file(
            task.task_id,
            message_id,
            status=mapped_status,
        )
    if sync_files:
        get_task_store().refresh_task_counts(task.task_id)
    if task.status in TERMINAL_TASK_STATUSES:
        get_task_store().complete_task(task.task_id)
    stored_task = get_task_store().get_task(task.task_id)
    assert stored_task is not None
    return stored_task


def _file_status_from_download_status(status) -> str:
    if status is DownloadStatus.SuccessDownload:
        return FileStatus.DOWNLOADED
    if status is DownloadStatus.FailedDownload:
        return FileStatus.FAILED
    if status is DownloadStatus.SkipDownload:
        return FileStatus.SKIPPED
    if (
        getattr(DownloadStatus, "Downloading", None) is not None
        and status is DownloadStatus.Downloading
    ):
        return FileStatus.DOWNLOADING
    return FileStatus.QUEUED
