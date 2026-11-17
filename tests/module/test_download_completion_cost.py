"""完成路径的性能契约：单个文件完成、任务结束时都不再把全部文件重写一遍。"""

import asyncio
import contextvars
import unittest
from types import SimpleNamespace

from module import download_stat
from module.app import DownloadStatus, TaskNode
from module.download_lifecycle import FileLifecycleRuntime, run_file_lifecycle
from module.task_state import (
    FileStatus,
    TaskStateStore,
    TaskStatus,
    reset_task_store_for_tests,
    snapshot_node,
)


class _Logger:
    def __init__(self):
        self.errors = []

    def error(self, message, *_args, **_kwargs):
        self.errors.append(message)

    def __getattr__(self, _name):
        return lambda *_args, **_kwargs: None


class _CountingStore(TaskStateStore):
    """记录真正发生了多少次文件级写入。"""

    def __init__(self):
        super().__init__()
        self.file_writes = 0

    def transition_file(self, *args, **kwargs):
        self.file_writes += 1
        return super().transition_file(*args, **kwargs)


def _runtime(store, logger):
    async def download_media(*_args, **_kwargs):
        return DownloadStatus.SuccessDownload, None

    async def ignore_async(*_args, **_kwargs):
        return None

    return FileLifecycleRuntime(
        app=SimpleNamespace(
            media_types=[],
            file_formats={},
            enable_download_txt=False,
            cloud_drive_config=SimpleNamespace(enable_upload_file=False),
            hide_file_name=False,
            set_download_id=lambda *_args: None,
        ),
        logger=logger,
        download_media=download_media,
        save_msg_to_file=ignore_async,
        upload_telegram_chat=ignore_async,
        update_cloud_upload_stat=lambda *_args, **_kwargs: None,
        report_bot_download_status=ignore_async,
        task_store=store,
        snapshot_node=snapshot_node,
        naming_snapshot_context=contextvars.ContextVar("naming", default=None),
        queue_entry_times={},
        task_start_times={},
        performance_stats={
            "total_download_time": 0,
            "download_task_count": 0,
            "successful_downloads": 0,
            "failed_downloads": 0,
            "skipped_downloads": 0,
            "avg_download_time": 0,
            "avg_queue_time": 0,
            "total_queue_time": 0,
        },
        remove_download_result=lambda *_args: None,
    )


def _node_with_history(store, task_id: str, history: int) -> TaskNode:
    """任务里已有 history 个文件，且每个文件都已由自己的生命周期落库。"""

    node = TaskNode(chat_id=-1007, task_id=task_id, bot=object())
    node.is_running = True
    node.download_status = {
        index: DownloadStatus.SuccessDownload for index in range(1, history + 1)
    }
    for index in range(1, history + 1):
        node.stat(DownloadStatus.SuccessDownload, node.chat_id, index, None)
    # 预留两个名额，保证完成一个文件后任务仍在运行，不会被收尾逻辑重算计数
    node.total_task = history + 2
    node.total_download_task = history + 2
    snapshot_node(node, sync_files=False)
    for index in range(1, history + 1):
        store.transition_file(
            task_id, index, file_updates={"status": FileStatus.DOWNLOADED}
        )
    return node


def _complete_one_file(store, node, message_id):
    node.download_status[message_id] = DownloadStatus.Downloading
    logger = _Logger()
    asyncio.run(
        run_file_lifecycle(
            client=object(),
            message=SimpleNamespace(id=message_id, media=object(), text=None),
            node=node,
            telegram_permit=None,
            naming_snapshot=None,
            runtime=_runtime(store, logger),
        )
    )
    # 完成快照的异常会被生命周期吞掉只记日志，这里必须确认它没出错
    assert logger.errors == []


class CompletionCostTestCase(unittest.TestCase):
    def setUp(self):
        self.store = _CountingStore()
        self.previous_store = reset_task_store_for_tests(self.store)
        self.addCleanup(reset_task_store_for_tests, self.previous_store)

    def test_file_completion_cost_does_not_grow_with_task_size(self):
        """一个文件完成只写它自己的阶段转换，与任务里已有多少文件无关。

        以前每完成一个文件都会回写任务下的全部文件（每次一次 SQLite 写），
        单次完成 O(N)，整个任务退化成 O(N²)。
        """

        small_node = _node_with_history(self.store, "small", 5)
        self.store.file_writes = 0
        _complete_one_file(self.store, small_node, 1000)
        small_writes = self.store.file_writes

        large_node = _node_with_history(self.store, "large", 500)
        self.store.file_writes = 0
        _complete_one_file(self.store, large_node, 2000)
        large_writes = self.store.file_writes

        # 下载阶段自己的两次转换：DOWNLOADING、DOWNLOADED
        self.assertEqual(small_writes, 2)
        self.assertEqual(large_writes, 2)
        task = self.store.get_task("large")
        self.assertEqual(task.files["2000"].status, FileStatus.DOWNLOADED)
        self.assertEqual(task.success_count, 501)

    def test_file_completion_does_not_rewrite_queued_files(self):
        """整批入队后（库里 QUEUED、node 上是 Downloading），完成一个文件不能把排队文件全写一遍。"""

        node = _node_with_history(self.store, "queued", 0)
        for index in range(1, 501):
            node.download_status[index] = DownloadStatus.Downloading
            self.store.transition_file(
                "queued", index, file_updates={"status": FileStatus.QUEUED}
            )
        node.total_task = node.total_download_task = 501
        self.store.file_writes = 0

        _complete_one_file(self.store, node, 1000)

        self.assertEqual(self.store.file_writes, 2)
        task = self.store.get_task("queued")
        self.assertEqual(task.files["1"].status, FileStatus.QUEUED)
        self.assertEqual(task.files["1000"].status, FileStatus.DOWNLOADED)

    def test_task_end_does_not_rewrite_already_persisted_files(self):
        node = _node_with_history(self.store, "ending", 300)
        node.total_task = node.total_download_task = 300
        node.is_running = False
        download_stat.add_active_task_node(node, publish_snapshot=False)
        self.store.file_writes = 0

        download_stat.remove_active_task_node("ending")

        self.assertEqual(self.store.file_writes, 0)
        task = self.store.get_task("ending")
        self.assertEqual(task.status, TaskStatus.COMPLETED)
        self.assertEqual(task.success_count, 300)
        self.assertEqual(len(task.files), 300)

    def test_status_only_recorded_on_node_is_still_persisted(self):
        """入口层直接记在 node 上、没有自己落库的终态（如取消息失败）仍要写进库。"""

        node = _node_with_history(self.store, "orphan", 3)
        node.download_status[77] = DownloadStatus.FailedDownload
        node.stat(DownloadStatus.FailedDownload, node.chat_id, 77, None)

        _complete_one_file(self.store, node, 1000)

        task = self.store.get_task("orphan")
        self.assertEqual(task.files["77"].status, FileStatus.FAILED)
        self.assertEqual(task.failed_count, 1)
        self.assertEqual(task.success_count, 4)

    def test_counts_still_follow_file_statuses_after_completion_snapshot(self):
        """上传失败的文件在 node 上记为下载成功，但任务计数要以文件状态为准。"""

        node = _node_with_history(self.store, "upload-failed", 3)
        self.store.transition_file(
            "upload-failed", 1, file_updates={"status": FileStatus.UPLOAD_FAILED}
        )

        _complete_one_file(self.store, node, 1000)

        task = self.store.get_task("upload-failed")
        self.assertEqual(task.files["1"].status, FileStatus.UPLOAD_FAILED)
        self.assertEqual(task.failed_count, 1)
        self.assertEqual(task.success_count, 3)


if __name__ == "__main__":
    unittest.main()
