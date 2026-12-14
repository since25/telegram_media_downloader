#!/usr/bin/env python3
"""一次性修正：频道库里标成 UTC 的美东时间，改成真正的 UTC。

    python scripts/fix_published_time.py channel_library.sqlite3          # 只预演
    python scripts/fix_published_time.py channel_library.sqlite3 --apply  # 写入

写入前必须停服务、做好备份，并且和新代码一起上线，见 docs/deployment-rn.md。

只改三个时间列，以及由消息时间算出来的 raw_fingerprint（不跟着改，下次重扫评论时
资源包会被当成内容有更新）。全部在一个事务里，失败整体退回。改过的库把
PRAGMA user_version 记成 FIXED_MARK，再跑什么都不改；频道库的表结构版本另记在
schema_meta，没有用到 user_version。
"""

import argparse
import collections
import datetime
import hashlib
import json
import re
import sqlite3
import sys
from pathlib import Path
from zoneinfo import ZoneInfo


SERVER_ZONE = ZoneInfo("America/New_York")
UTC = datetime.timezone.utc
FIXED_MARK = 20261214
CHUNK = 2000
# 换算后比入库时间还晚这么多秒，说明这条本来就是对的
FUTURE_TOLERANCE_SEC = 60
STORED_DATE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00")

BASE_FIELDS = (
    "message_id",
    "message_date",
    "media_type",
    "media_group_id",
    "caption",
    "file_name",
    "file_size",
    "mime_type",
    "duration",
    "width",
    "height",
)
SOURCE_FIELDS = ("source_kind", "source_chat_id", "source_message_id", "source_post_id")
# 指纹先后有过的写法：加评论功能前没有来源字段；视频时长有时是 10，有时是 10.0
FINGERPRINT_FORMS = tuple(
    (fields, float_duration)
    for fields in (BASE_FIELDS + SOURCE_FIELDS, BASE_FIELDS)
    for float_duration in (False, True)
)


class Refused(Exception):
    """数据和预想的不一样，一条都不改。"""


def local_time(stored):
    if not STORED_DATE.fullmatch(stored):
        raise Refused(f"有认不出格式的时间：{stored}")
    return datetime.datetime.fromisoformat(stored).replace(tzinfo=None)


def to_utc(local, fold=0):
    aware = local.replace(tzinfo=SERVER_ZONE, fold=fold)
    real = aware.astimezone(UTC)
    if real.astimezone(SERVER_ZONE).replace(tzinfo=None) != local:
        raise Refused(f"{local} 在美东不存在，这个库不全是美东时间")
    return real


def is_repeated(local):
    """夏令时换冬令时，同一个本地时间会出现两次的那一小时。"""

    early, late = (
        local.replace(tzinfo=SERVER_ZONE, fold=fold).utcoffset() for fold in (0, 1)
    )
    return early > late


def message_key(row):
    """换时判断用的身份：频道消息和主帖共用频道编号，评论用讨论组里的编号。"""

    if row["source_kind"] == "comment":
        return (row["library_id"], row["source_chat_id"]), row["source_message_id"]
    return (row["library_id"], None), row["message_id"]


def resolve_repeated_hour(connection):
    """按消息编号定换时那一小时的先后，返回 {身份: fold} 和定不了的身份。

    编号越大发得越晚；本地时间忽然变小的那条起，就是拨回之后的第二遍。
    """

    groups = collections.defaultdict(dict)
    rows = connection.execute(
        """
        SELECT library_id, source_kind, source_chat_id, source_message_id,
               message_id, message_date
        FROM channel_media_messages
        WHERE substr(message_date, 6, 2) = '11' AND substr(message_date, 12, 2) = '01'
        UNION ALL
        SELECT library_id, 'channel', NULL, NULL, post_id, message_date
        FROM channel_source_posts
        WHERE substr(message_date, 6, 2) = '11' AND substr(message_date, 12, 2) = '01'
        """
    )
    for row in rows:
        local = local_time(row["message_date"])
        if is_repeated(local):
            series, number = message_key(row)
            groups[series, local.date()][number] = local
    folds, undecided = {}, set()
    for (series, _day), messages in groups.items():
        fold, previous = 0, None
        for number, local in sorted(messages.items()):
            if previous is not None and local < previous:
                fold = 1
            folds[series, number] = fold
            previous = local
        if not fold:
            # 没有倒退，看不出是第几遍；统一取第一遍（夏令时）
            undecided.update((series, number) for number in messages)
    return folds, undecided


def fingerprint(row, form, message_date):
    """和 module/channel_library_workflow.py 的 extract_media_row 写法一致。"""

    fields, float_duration = form
    payload = {field: row[field] for field in fields}
    payload["message_date"] = message_date
    if float_duration and payload["duration"] is not None:
        payload["duration"] = float(payload["duration"])
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_chunks(connection, sql):
    """按 rowid 一小批一小批读，内存里最多留 CHUNK 行。"""

    last = -(2**63)
    while True:
        rows = connection.execute(sql, (last, CHUNK)).fetchall()
        if not rows:
            return
        yield rows
        last = rows[-1]["row_key"]


class Fixer:
    def __init__(self, connection, write):
        self.connection = connection
        self.write = write
        self.folds, self.undecided = resolve_repeated_hour(connection)
        self.hours = collections.Counter()

    def convert(self, stored, key):
        local = local_time(stored)
        real = to_utc(local, self.folds.get(key, 0))
        self.hours[real.replace(tzinfo=None) - local] += 1
        return real

    def update(self, sql, rows):
        if not self.write:
            return
        cursor = self.connection.executemany(sql, rows)
        if cursor.rowcount != len(rows):
            raise Refused("实际改到的行数和预期不一样")

    def check_not_future(self, real, first_seen_at):
        if real.timestamp() > first_seen_at + FUTURE_TOLERANCE_SEC:
            raise Refused("换算后晚于入库时间：这个库可能已经改过，或新代码已经写过数据")

    def fix_messages(self):
        count = 0
        forms = list(FINGERPRINT_FORMS)
        for rows in read_chunks(
            self.connection,
            """
            SELECT rowid AS row_key, * FROM channel_media_messages
            WHERE rowid > ? AND message_date IS NOT NULL ORDER BY rowid LIMIT ?
            """,
        ):
            updates = []
            for row in rows:
                for form in forms:
                    stored = fingerprint(row, form, row["message_date"])
                    if stored == row["raw_fingerprint"]:
                        break
                else:
                    raise Refused("有消息的指纹认不出写法，不能保证改完不触发更新")
                if form is not forms[0]:
                    forms.remove(form)
                    forms.insert(0, form)
                real = self.convert(row["message_date"], message_key(row))
                self.check_not_future(real, row["first_seen_at"])
                date = real.isoformat()
                updates.append((date, fingerprint(row, form, date), row["row_key"]))
            self.update(
                """
                UPDATE channel_media_messages
                SET message_date = ?, raw_fingerprint = ? WHERE rowid = ?
                """,
                updates,
            )
            count += len(updates)
        return count

    def fix_posts(self):
        count = 0
        for rows in read_chunks(
            self.connection,
            """
            SELECT rowid AS row_key, library_id, post_id, message_date, first_seen_at
            FROM channel_source_posts
            WHERE rowid > ? AND message_date IS NOT NULL ORDER BY rowid LIMIT ?
            """,
        ):
            updates = []
            for row in rows:
                key = ((row["library_id"], None), row["post_id"])
                real = self.convert(row["message_date"], key)
                self.check_not_future(real, row["first_seen_at"])
                updates.append((real.isoformat(), row["row_key"]))
            self.update(
                "UPDATE channel_source_posts SET message_date = ? WHERE rowid = ?",
                updates,
            )
            count += len(updates)
        return count

    def fix_packages(self):
        """频道包的时间取自第一条消息，评论包取自主帖，所以换时那一小时也用它们的判断。"""

        count = 0
        for rows in read_chunks(
            self.connection,
            """
            SELECT id AS row_key, library_id, published_at,
                   COALESCE(source_post_id, start_message_id) AS first_id
            FROM channel_packages
            WHERE id > ? AND published_at IS NOT NULL ORDER BY id LIMIT ?
            """,
        ):
            updates = [
                (
                    self.convert(
                        row["published_at"],
                        ((row["library_id"], None), row["first_id"]),
                    ).isoformat(),
                    row["row_key"],
                )
                for row in rows
            ]
            self.update(
                "UPDATE channel_packages SET published_at = ? WHERE id = ?", updates
            )
            count += len(updates)
        return count


def run(connection, write):
    mark = connection.execute("PRAGMA user_version").fetchone()[0]
    if mark == FIXED_MARK:
        return "这个库已经修正过，什么都没改。"
    if mark != 0:
        raise Refused(f"user_version 是没见过的值 {mark}")
    fixer = Fixer(connection, write)
    print(f"消息 {fixer.fix_messages()} 行（时间和指纹）")
    print(f"主帖 {fixer.fix_posts()} 行")
    print(f"资源包 {fixer.fix_packages()} 行")
    for shift, count in sorted(fixer.hours.items()):
        print(f"往后挪 {shift}：{count} 行")
    print(
        f"换时那一小时 {len(fixer.folds)} 条，按编号定了 "
        f"{len(fixer.folds) - len(fixer.undecided)} 条，"
        f"定不了 {len(fixer.undecided)} 条（取第一遍，即夏令时）"
    )
    if not write:
        return "以上是预演，没有写入；加 --apply 才会改。"
    connection.execute(f"PRAGMA user_version = {FIXED_MARK}")
    return "已写入。"


def main(argv=None):
    parser = argparse.ArgumentParser(description="修正频道库里早了 4 到 5 小时的时间")
    parser.add_argument("database", type=Path, help="频道库文件")
    parser.add_argument("--apply", action="store_true", help="真正写入；不加只预演")
    args = parser.parse_args(argv)

    mode = "rw" if args.apply else "ro"
    connection = sqlite3.connect(
        f"{args.database.resolve().as_uri()}?mode={mode}",
        uri=True,
        isolation_level=None,
    )
    connection.row_factory = sqlite3.Row
    try:
        if args.apply:
            connection.execute("BEGIN IMMEDIATE")
        try:
            result = run(connection, args.apply)
            if args.apply:
                connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        if args.apply:
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except Refused as error:
        print(f"没有修改任何数据：{error}", file=sys.stderr)
        return 1
    finally:
        connection.close()
    print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
