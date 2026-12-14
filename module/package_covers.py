"""资源包封面与「不要下载」名单。

封面：扫描资源包时，把包里第一条视频（没有视频就取第一张图片）的 Telegram 缩略图存进库，
供 18x 按资源包编号取用。封面按「封面所在消息」存，资源包重新划分、编号变化时不用重新取。

不要下载：18x 把标了「不要」的包编号（对不上编号的才发文件夹名）告诉 RN；名单里的包，
RN 不再为它创建下载批次，失败后也不再重试。规则见 docs/web-control-console.md。
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Iterable, Mapping, Optional, Sequence

from module.comment_workflow import clean_segment

COVER_STATUS_OK = "ok"
COVER_STATUS_NONE = "none"  # 消息还在，但没有缩略图
COVER_STATUS_GONE = "gone"  # 来源消息已被删除
COVER_STATUS_ERROR = "error"  # 暂时取不到，过一阵再试

COVER_MAX_BYTES = 2 * 1024 * 1024
COVER_MAX_ATTEMPTS = 3
COVER_RETRY_AFTER_SEC = 24 * 3600

EXCLUSION_MAX_ENTRIES = 5000
EXCLUSION_KIND_FOLDER = "folder"
EXCLUSION_KIND_PACKAGE = "package"
_NUMBERED_FOLDER = re.compile(r"^(\d+)-.")

LOGGER = logging.getLogger(__name__)

COVER_SCHEMA = """
CREATE TABLE IF NOT EXISTS package_covers (
    library_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    status TEXT NOT NULL
        CHECK (status IN ('ok', 'none', 'gone', 'error')),
    image BLOB,
    mime_type TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    fetched_at REAL NOT NULL,
    PRIMARY KEY (library_id, message_id),
    FOREIGN KEY (library_id) REFERENCES channel_libraries(id)
        ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS package_exclusions (
    source TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('folder', 'package')),
    value TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (source, kind, value)
);
"""


class PackageExcludedError(ValueError):
    """请求里有被标记为「不要」的包。"""

    def __init__(self, package_ids: Sequence[int]):
        self.package_ids = [int(value) for value in package_ids]
        super().__init__(
            "Packages are excluded from download: "
            + ",".join(str(value) for value in self.package_ids)
        )


def sniff_image_mime(data: bytes) -> Optional[str]:
    """只认常见图片格式，防止把错误页当封面存。"""

    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def package_folder_names(package: Mapping[str, Any]) -> set[str]:
    """RN 为这个包建的下载文件夹名（含整理脚本去掉编号前缀后的写法）。"""

    start = int(package["start_message_id"])
    title = clean_segment(package.get("title"), f"message-{start}", 60)
    names = {title, f"{start}-{title}"}
    post_id = package.get("source_post_id")
    if post_id is not None:
        names.add(f"{int(post_id)}-{title}")
    return names


class PackageCoverMixin:
    """封面与排除名单的存取，混入 ChannelLibraryStore。"""

    # ---- 封面 ----

    def cover_item_for_package(self, package_id: int) -> Optional[dict]:
        """包里第一条视频；没有视频取第一张图片。返回封面消息及其 Telegram 位置。"""

        with self.connect() as connection:
            return self._cover_item(connection, int(package_id))

    @staticmethod
    def _cover_item(connection, package_id: int) -> Optional[dict]:
        row = connection.execute(
            """
            SELECT i.library_id, i.message_id, i.media_type,
                   m.source_chat_id, m.source_message_id,
                   COALESCE(m.source_chat_id, p.source_chat_id, l.chat_id)
                       AS chat_id
            FROM channel_package_items AS i
            JOIN channel_packages AS p
              ON p.library_id = i.library_id AND p.id = i.package_id
            JOIN channel_libraries AS l ON l.id = p.library_id
            JOIN channel_media_messages AS m
              ON m.library_id = i.library_id AND m.message_id = i.message_id
            WHERE i.package_id = ? AND i.media_type IN ('video', 'photo')
            ORDER BY CASE i.media_type WHEN 'video' THEN 0 ELSE 1 END,
                     i.ordinal
            LIMIT 1
            """,
            (package_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    def list_packages_needing_cover(
        self, limit: int, now: Optional[float] = None
    ) -> list[dict]:
        """还没取过封面（或暂时失败、该重试）的稳定包，每个封面消息只出现一次。"""

        now = time.time() if now is None else now
        retry_before = now - COVER_RETRY_AFTER_SEC
        with self.connect() as connection:
            rows = connection.execute(
                """
                WITH first_items AS (
                    SELECT p.id AS package_id, p.library_id,
                           (SELECT i.message_id
                            FROM channel_package_items AS i
                            WHERE i.library_id = p.library_id
                              AND i.package_id = p.id
                              AND i.media_type IN ('video', 'photo')
                            ORDER BY CASE i.media_type
                                         WHEN 'video' THEN 0 ELSE 1 END,
                                     i.ordinal
                            LIMIT 1) AS message_id
                    FROM channel_packages AS p
                    WHERE p.boundary_status = 'stable'
                )
                SELECT f.package_id, f.library_id, f.message_id,
                       m.source_message_id,
                       COALESCE(m.source_chat_id, p.source_chat_id, l.chat_id)
                           AS chat_id,
                       m.media_type
                FROM first_items AS f
                JOIN channel_packages AS p
                  ON p.library_id = f.library_id AND p.id = f.package_id
                JOIN channel_libraries AS l ON l.id = f.library_id
                JOIN channel_media_messages AS m
                  ON m.library_id = f.library_id AND m.message_id = f.message_id
                LEFT JOIN package_covers AS c
                  ON c.library_id = f.library_id AND c.message_id = f.message_id
                WHERE f.message_id IS NOT NULL
                  AND m.source_message_id IS NOT NULL
                  AND (c.message_id IS NULL
                       OR (c.status = 'error'
                           AND c.attempts < ?
                           AND c.fetched_at < ?))
                GROUP BY f.library_id, f.message_id
                ORDER BY f.package_id DESC
                LIMIT ?
                """,
                (COVER_MAX_ATTEMPTS, retry_before, int(limit)),
            ).fetchall()
        return [dict(row) for row in rows]

    def save_cover(
        self,
        library_id: int,
        message_id: int,
        status: str,
        image: Optional[bytes] = None,
        mime_type: Optional[str] = None,
        error: Optional[str] = None,
        now: Optional[float] = None,
    ) -> None:
        if status not in {
            COVER_STATUS_OK,
            COVER_STATUS_NONE,
            COVER_STATUS_GONE,
            COVER_STATUS_ERROR,
        }:
            raise ValueError("Invalid cover status")
        if status == COVER_STATUS_OK and not image:
            raise ValueError("An ok cover needs image bytes")
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO package_covers (
                    library_id, message_id, status, image, mime_type,
                    attempts, last_error, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (library_id, message_id) DO UPDATE SET
                    status = excluded.status,
                    image = excluded.image,
                    mime_type = excluded.mime_type,
                    attempts = CASE
                        WHEN excluded.status = 'error'
                        THEN package_covers.attempts + 1 ELSE 0 END,
                    last_error = excluded.last_error,
                    fetched_at = excluded.fetched_at
                """,
                (
                    int(library_id),
                    int(message_id),
                    status,
                    image if status == COVER_STATUS_OK else None,
                    mime_type if status == COVER_STATUS_OK else None,
                    1 if status == COVER_STATUS_ERROR else 0,
                    (str(error)[:200] if error else None),
                    time.time() if now is None else now,
                ),
            )

    def get_package_cover(self, package_id: int) -> dict:
        """返回 {available, reason, image, mime_type, fetched_at}。

        reason：package_missing / not_collected / no_thumbnail / source_deleted /
        fetch_failed。available 为真时带图片字节。
        """

        with self.connect() as connection:
            return self._package_cover(connection, int(package_id))

    def _package_cover(self, connection, package_id: int) -> dict:
        package = connection.execute(
            "SELECT id FROM channel_packages WHERE id = ?", (package_id,)
        ).fetchone()
        if package is None:
            return {"available": False, "reason": "package_missing"}
        item = self._cover_item(connection, package_id)
        if item is None:
            return {"available": False, "reason": "no_thumbnail"}
        row = connection.execute(
            """
            SELECT status, image, mime_type, fetched_at
            FROM package_covers WHERE library_id = ? AND message_id = ?
            """,
            (item["library_id"], item["message_id"]),
        ).fetchone()
        if row is None:
            return {"available": False, "reason": "not_collected"}
        if row["status"] == COVER_STATUS_OK:
            return {
                "available": True,
                "reason": None,
                "image": bytes(row["image"]),
                "mime_type": row["mime_type"],
                "fetched_at": row["fetched_at"],
            }
        reason = {
            COVER_STATUS_NONE: "no_thumbnail",
            COVER_STATUS_GONE: "source_deleted",
        }.get(row["status"], "fetch_failed")
        return {"available": False, "reason": reason}

    def cover_availability(self, package_ids: Iterable[int]) -> dict[int, dict]:
        """批量看这些包有没有封面（不返回图片本身）。"""

        result: dict[int, dict] = {}
        with self.connect() as connection:
            for package_id in dict.fromkeys(int(value) for value in package_ids):
                cover = self._package_cover(connection, package_id)
                info: dict[str, Any] = {"available": bool(cover["available"])}
                if cover["available"]:
                    info["bytes"] = len(cover["image"])
                    info["fetched_at"] = cover["fetched_at"]
                else:
                    info["reason"] = cover["reason"]
                result[package_id] = info
        return result

    def cover_stats(self) -> dict:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT status, COUNT(*) AS n FROM package_covers GROUP BY status"
            ).fetchall()
        counts = {status: 0 for status in (
            COVER_STATUS_OK, COVER_STATUS_NONE, COVER_STATUS_GONE, COVER_STATUS_ERROR
        )}
        counts.update({row["status"]: int(row["n"]) for row in rows})
        pending = len(self.list_packages_needing_cover(1_000_000))
        return {**counts, "pending_packages": pending}

    def find_package_covers_by_folder(self, folder: str) -> list[dict]:
        """按 RN 下载文件夹名找有封面的包，新包在前。"""

        name = str(folder or "").strip()
        if not name:
            return []
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT p.id, p.title, p.start_message_id, p.source_post_id
                FROM channel_packages AS p
                WHERE p.boundary_status = 'stable'
                ORDER BY p.id DESC
                """
            ).fetchall()
            matched = [
                int(row["id"])
                for row in rows
                if name in package_folder_names(dict(row))
            ]
            found = []
            for package_id in matched:
                cover = self._package_cover(connection, package_id)
                found.append({"package_id": package_id, **cover})
        return found

    # ---- 不要下载名单 ----

    def replace_package_exclusions(
        self,
        source: str,
        folders: Sequence[str],
        package_ids: Sequence[int],
        now: Optional[float] = None,
    ) -> dict:
        """整体替换某个来源的名单（幂等）；空名单即清空。"""

        source = str(source or "").strip()
        if not source or len(source) > 40:
            raise ValueError("source is required (max 40 chars)")
        clean_folders = list(
            dict.fromkeys(str(value).strip() for value in folders if str(value).strip())
        )
        clean_ids = list(dict.fromkeys(int(value) for value in package_ids))
        if len(clean_folders) + len(clean_ids) > EXCLUSION_MAX_ENTRIES:
            raise ValueError("Too many exclusion entries")
        if any(len(value) > 300 for value in clean_folders):
            raise ValueError("Folder name too long")
        stamp = time.time() if now is None else now
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM package_exclusions WHERE source = ?", (source,)
            )
            connection.executemany(
                """
                INSERT INTO package_exclusions (source, kind, value, created_at)
                VALUES (?, ?, ?, ?)
                """,
                [(source, EXCLUSION_KIND_FOLDER, value, stamp) for value in clean_folders]
                + [(source, EXCLUSION_KIND_PACKAGE, str(value), stamp) for value in clean_ids],
            )
        return {
            "source": source,
            "folders": len(clean_folders),
            "package_ids": len(clean_ids),
            "matched_package_ids": sorted(self.excluded_package_ids_for_source(source)),
        }

    def list_package_exclusions(self) -> list[dict]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT source, kind, value, created_at FROM package_exclusions
                ORDER BY source, kind, value
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def _exclusion_index(self, connection, source: Optional[str] = None):
        """返回（只能按名字比的文件夹名，名单里的包编号）。

        带编号前缀、能对上某个包的文件夹名在这里换成那个包的编号。
        编号已作废的包换成真正接替它的包（见 _replacement_ids）；找不到接替包的
        不进结果：编号等于没对上，文件夹名退回按名字比。
        """

        sql = "SELECT kind, value FROM package_exclusions"
        params: tuple = ()
        if source is not None:
            sql += " WHERE source = ?"
            params = (source,)
        folders: set[str] = set()
        listed: set[int] = set()
        for row in connection.execute(sql, params).fetchall():
            if row["kind"] == EXCLUSION_KIND_FOLDER:
                folders.add(row["value"])
            else:
                listed.add(int(row["value"]))
        if not folders and not listed:
            return folders, listed

        numbered: dict[int, set[str]] = {}
        for folder in folders:
            match = _NUMBERED_FOLDER.match(folder)
            if match:
                numbered.setdefault(int(match.group(1)), set()).add(folder)
        rows = connection.execute(
            "SELECT id, library_id, package_kind, title, start_message_id, "
            "end_message_id, source_post_id, boundary_status FROM channel_packages"
        ).fetchall()
        by_id = {int(row["id"]): row for row in rows}
        named: dict[int, set[str]] = {}
        for row in rows:
            for number in (row["start_message_id"], row["source_post_id"]):
                names = numbered.get(number) if number is not None else None
                if not names:
                    continue
                title = clean_segment(
                    row["title"], f"message-{int(row['start_message_id'])}", 60
                )
                name = f"{int(number)}-{title}"
                if name in names:
                    named.setdefault(int(row["id"]), set()).add(name)

        ids: set[int] = set()
        recognized: set[str] = set()
        for package_id in listed | set(named):
            row = by_id.get(package_id)
            if row is None:
                continue
            if row["boundary_status"] == "superseded":
                blocked = self._replacement_ids(row, rows)
                if not blocked:
                    continue
                blocked.add(package_id)
            else:
                blocked = {package_id}
            ids |= blocked
            recognized |= named.get(package_id, set())
        return folders - recognized, ids

    @staticmethod
    def _replacement_ids(old, rows) -> set[int]:
        """编号已作废的频道包，现在由同一个频道库里的哪些包接替。

        按消息范围认，不看 superseded_by_package_id（它在包消失或第一条消息被删时
        指向前面不相干的包）：
        - 新包的起点落在旧包范围内：算接替，拆成几段的各段都算；
        - 旧包被并进起点更靠前的包：标题相同才算；
        - 范围不重叠：不算。
        评论区的包按帖子定编号，帖子不会换，没有接替一说。
        """

        if old["package_kind"] != "channel":
            return set()
        old_start = int(old["start_message_id"])
        old_end = int(old["end_message_id"])
        old_title = clean_segment(old["title"], "", 60)
        found: set[int] = set()
        for row in rows:
            if (
                row["library_id"] != old["library_id"]
                or row["package_kind"] != "channel"
                or row["boundary_status"] == "superseded"
            ):
                continue
            start = int(row["start_message_id"])
            if old_start <= start <= old_end or (
                start < old_start <= int(row["end_message_id"])
                and clean_segment(row["title"], "", 60) == old_title
            ):
                found.add(int(row["id"]))
        return found

    def excluded_among(
        self, packages: Iterable[Mapping[str, Any]]
    ) -> list[int]:
        """这些包（需含 id/title/start_message_id/source_post_id）里被排除的编号。"""

        packages = list(packages)
        if not packages:
            return []
        with self.connect() as connection:
            folders, ids = self._exclusion_index(connection)
        if not folders and not ids:
            return []
        excluded = []
        for package in packages:
            if int(package["id"]) in ids or (
                folders and folders & package_folder_names(package)
            ):
                excluded.append(int(package["id"]))
        return excluded

    def without_excluded_packages(
        self, batch_id: int, package_ids: Sequence[int]
    ) -> tuple[int, ...]:
        """重试前去掉已标「不要」的包，并在日志里留痕。"""

        if not package_ids:
            return ()
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT id, title, start_message_id, source_post_id "
                "FROM channel_packages WHERE id IN "
                f"({', '.join('?' for _ in package_ids)})",
                tuple(package_ids),
            ).fetchall()
        excluded = set(self.excluded_among(dict(row) for row in rows))
        if excluded:
            LOGGER.warning(
                "Download batch %s retry skips not-wanted packages: %s",
                batch_id,
                sorted(excluded),
            )
        return tuple(value for value in package_ids if value not in excluded)

    def excluded_package_ids_for_source(self, source: str) -> set[int]:
        with self.connect() as connection:
            folders, ids = self._exclusion_index(connection, source)
            if not folders:
                return {
                    value
                    for value in ids
                    if connection.execute(
                        "SELECT 1 FROM channel_packages WHERE id = ?", (value,)
                    ).fetchone()
                }
            rows = connection.execute(
                "SELECT id, title, start_message_id, source_post_id "
                "FROM channel_packages"
            ).fetchall()
        return {
            int(row["id"])
            for row in rows
            if int(row["id"]) in ids or folders & package_folder_names(dict(row))
        }
