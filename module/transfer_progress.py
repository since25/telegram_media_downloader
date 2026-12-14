"""Process-local progress state shared by transfer callbacks and watchdogs."""

import time
from collections.abc import Callable
from typing import Any, Optional

TransferKey = tuple[str, str, str]


def transfer_key(node: Any, message_id: Any) -> TransferKey:
    """Return the process-unique identity used for one active transfer."""

    return (
        str(getattr(node, "task_id", "") or ""),
        str(getattr(node, "chat_id", "") or ""),
        str(message_id),
    )


class TransferProgressTracker:
    """Track byte progress and watchdog cancellation for active transfers."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._last_progress_at: dict[TransferKey, float] = {}
        self._downloaded_size: dict[TransferKey, int] = {}
        self._stalled: set[TransferKey] = set()
        self._flood_since: dict[TransferKey, float] = {}
        self._flood_given_up: set[TransferKey] = set()

    def start(self, key: TransferKey) -> None:
        self._last_progress_at[key] = self._clock()
        self._downloaded_size[key] = 0
        self._stalled.discard(key)

    def observe(self, key: TransferKey, downloaded_size: int) -> None:
        previous_size = self._downloaded_size.get(key, -1)
        if downloaded_size > previous_size:
            self._downloaded_size[key] = downloaded_size
            self._last_progress_at[key] = self._clock()
            self._flood_since.pop(key, None)

    def touch(self, key: TransferKey) -> None:
        """只刷新心跳时间、不改字节数；用于全局暂停等待期间，避免被看门狗误判卡死。"""
        if key in self._last_progress_at:
            self._last_progress_at[key] = self._clock()

    def note_flood_wait(self, key: TransferKey) -> None:
        """Telegram 刚要求这个文件等待：对方有回应，不算卡死，同时开始累计等待时长。"""
        if key in self._last_progress_at:
            self._flood_since.setdefault(key, self._clock())
            self.touch(key)

    def flood_waited(self, key: TransferKey) -> Optional[float]:
        """从限流开始、一直没有新字节的秒数；没有被限流时返回 None。"""
        since = self._flood_since.get(key)
        return None if since is None else self._clock() - since

    def mark_flood_given_up(self, key: TransferKey) -> None:
        self._flood_given_up.add(key)

    def flood_given_up(self, key: TransferKey) -> bool:
        return key in self._flood_given_up

    def downloaded_total(self, task_id: str) -> int:
        """一个任务正在下载的字节数之和，用来判断它还在不在推进。"""
        return sum(
            size for key, size in self._downloaded_size.items() if key[0] == task_id
        )

    def downloaded_size(self, key: TransferKey) -> int:
        return self._downloaded_size.get(key, 0)

    def last_progress_at(self, key: TransferKey) -> Optional[float]:
        return self._last_progress_at.get(key)

    def mark_stalled(self, key: TransferKey) -> None:
        self._stalled.add(key)

    def consume_stalled(self, key: TransferKey) -> bool:
        if key not in self._stalled:
            return False
        self._stalled.remove(key)
        return True

    def clear(self, key: TransferKey) -> None:
        self._last_progress_at.pop(key, None)
        self._downloaded_size.pop(key, None)
        self._stalled.discard(key)
        self._flood_since.pop(key, None)
        self._flood_given_up.discard(key)
