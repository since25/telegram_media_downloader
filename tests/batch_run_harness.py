"""跑真实批次执行、队列、worker 和文件生命周期，只把单文件下载和上传换成假的。"""

import asyncio
from types import SimpleNamespace

import media_downloader
import module.task_state as task_state_module
from module.app import DownloadStatus
from module.download_admission import DiskSpaceAdmission
from module.download_stat import get_active_task_nodes, remove_active_task_node
from tests.test_channel_library_download import make_download_service

GIB = 1024**3


class Client:
    async def get_messages(self, _chat_id, message_ids):
        return [
            SimpleNamespace(
                id=message_id,
                empty=False,
                text=None,
                caption=f"live-{message_id}",
                media="video",
                media_group_id=None,
                video=SimpleNamespace(
                    file_name=f"{message_id}.mp4",
                    file_size=4,
                    mime_type="video/mp4",
                ),
            )
            for message_id in message_ids
        ]


class BatchEnv:
    """downloads[id] / uploads[id] 可以换成协程函数来模拟卡住、慢或失败。"""

    def __init__(self, tmp_path, monkeypatch, workers=1):
        self.tmp_path = tmp_path
        self.workers = workers
        self.downloads = {}
        self.uploads = {}
        self.downloaded = []
        self.uploaded = []
        service, library, loop = make_download_service(tmp_path, client=Client())
        self.service, self.library_id, self.loop = service, library["id"], loop
        self.store, self.tasks = service.store, service.task_store

        app = media_downloader.app
        monkeypatch.setattr(app, "save_path", str(tmp_path / "save"))
        monkeypatch.setattr(app, "upload_file", self._upload)
        monkeypatch.setattr(app.cloud_drive_config, "enable_upload_file", True)
        monkeypatch.setattr(app.cloud_drive_config, "after_upload_file_delete", True)
        monkeypatch.setattr(app, "enable_download_txt", False)
        service.app = SimpleNamespace(
            loop=loop,
            save_path=str(tmp_path / "save"),
            max_download_task=workers,
            cloud_drive_config=app.cloud_drive_config,
        )
        service.disk_admission = DiskSpaceAdmission(
            tmp_path, disk_free_bytes=lambda _path: 100 * GIB
        )
        service.owner_loop = loop
        monkeypatch.setattr(task_state_module, "_TASK_STORE", self.tasks)
        monkeypatch.setattr(media_downloader, "download_media", self._download)
        monkeypatch.setattr(media_downloader, "queue", asyncio.Queue())
        real_sleep = asyncio.sleep
        self.real_sleep = real_sleep

        async def fast_sleep(seconds, result=None):
            return await real_sleep(min(seconds, 0.01), result)

        monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    async def _download(self, _client, message, _types, _formats, _node):
        self.downloaded.append(message.id)
        if message.id in self.downloads:
            await self.downloads[message.id](message.id)
        path = self.tmp_path / "save" / f"{message.id}.mp4"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"data")
        return DownloadStatus.SuccessDownload, str(path)

    async def _upload(self, path, _callback, args):
        node, message_id, _name = args
        if message_id in self.uploads:
            if not await self.uploads[message_id](node, message_id):
                return False
        self.uploaded.append(message_id)
        return True

    def run(self, scenario):
        async def main():
            workers = [
                asyncio.create_task(media_downloader.worker(None))
                for _ in range(self.workers)
            ]
            self.worker_tasks = workers
            try:
                return await asyncio.wait_for(scenario(), timeout=20)
            finally:
                for task in (
                    *workers,
                    *self.service._download_batch_tasks.values(),
                ):
                    task.cancel()
                await asyncio.gather(*workers, return_exceptions=True)

        return self.loop.run_until_complete(main())

    def batch(self, key, package_ids):
        batch, _ = self.service.create_download_batch_result(
            self.library_id, key, package_ids=package_ids
        )
        return batch

    async def drain(self):
        while self.service._download_batch_tasks:
            await asyncio.sleep(0.01)

    def statuses(self, batch_id):
        batch = self.store.get_download_batch(batch_id)
        return batch["status"], [
            (package["package_id"], package["status"], package.get("last_error"))
            for package in batch["packages"]
        ]

    def files(self, task_id):
        return {
            key: (value.status, value.error)
            for key, value in sorted(self.tasks.get_task(task_id).files.items())
        }

    def close(self):
        for task_id in list(get_active_task_nodes()):
            remove_active_task_node(task_id)
        self.loop.close()


async def hang(*_args):
    await asyncio.Event().wait()
