"""provide upload cloud drive"""

import asyncio
import contextlib
import contextvars
import importlib
import inspect
import json
import os
import re
import subprocess
import unicodedata
from typing import Callable, Optional
from zipfile import ZipFile

from loguru import logger

from utils import platform


_DEFER_LOCAL_FILE_DELETE = contextvars.ContextVar(
    "defer_local_file_delete", default=False
)


@contextlib.contextmanager
def defer_local_file_delete():
    """Defer source deletion until the caller persists upload success."""

    token = _DEFER_LOCAL_FILE_DELETE.set(True)
    try:
        yield
    finally:
        _DEFER_LOCAL_FILE_DELETE.reset(token)


# pylint: disable = R0902
class CloudDriveConfig:
    """Rclone Config"""

    def __init__(
        self,
        enable_upload_file: bool = False,
        before_upload_file_zip: bool = False,
        after_upload_file_delete: bool = True,
        rclone_path: str = os.path.join(
            os.path.abspath("."), "rclone", f"rclone{platform.get_exe_ext()}"
        ),
        remote_dir: str = "",
        upload_adapter: str = "rclone",
        rclone_transfers: int = 1,
        max_upload_concurrency: int = 2,
    ):
        self.enable_upload_file = enable_upload_file
        self.before_upload_file_zip = before_upload_file_zip
        self.after_upload_file_delete = after_upload_file_delete
        self.rclone_path = rclone_path
        self.remote_dir = remote_dir
        self.upload_adapter = upload_adapter
        self.rclone_transfers = max(1, int(rclone_transfers))
        self.max_upload_concurrency = max(1, int(max_upload_concurrency))
        self.dir_cache: dict = {}  # for remote mkdir
        self.total_upload_success_file_count = 0
        self.aligo = None
        self.upload_timeout_sec = 3600.0
        self.mkdir_timeout_sec = 120.0
        self._upload_semaphore: Optional[asyncio.Semaphore] = None

    def upload_semaphore(self) -> asyncio.Semaphore:
        """Bounded global gate for concurrent cloud uploads.

        Every rclone upload (both normal downloads and upload-only retries)
        acquires this gate so at most max_upload_concurrency transfers run at
        once; combined with --transfers this keeps the remote endpoint from
        being flooded by parallel connections.
        """

        if self._upload_semaphore is None:
            self._upload_semaphore = asyncio.Semaphore(self.max_upload_concurrency)
        return self._upload_semaphore

    def pre_run(self):
        """pre run init aligo"""
        if self.enable_upload_file and self.upload_adapter == "aligo":
            CloudDrive.init_upload_adapter(self)


class CloudDrive:
    """rclone support"""

    @staticmethod
    def init_upload_adapter(drive_config: CloudDriveConfig):
        """Initialize the upload adapter."""
        if drive_config.upload_adapter == "aligo":
            try:
                Aligo = importlib.import_module("aligo").Aligo
            except ModuleNotFoundError as error:
                if error.name != "aligo":
                    raise
                raise RuntimeError(
                    "Aligo upload adapter requires optional dependency 'aligo'; "
                    "install the reviewed pinned version before restarting"
                ) from error
            drive_config.aligo = Aligo()

    @staticmethod
    def rclone_mkdir(drive_config: CloudDriveConfig, remote_dir: str):
        """mkdir in remote"""
        completed = subprocess.run(
            [drive_config.rclone_path, "mkdir", remote_dir],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
            timeout=max(float(getattr(drive_config, "mkdir_timeout_sec", 120.0)), 1.0),
        )
        return completed.returncode == 0

    @staticmethod
    def rclone_remote_file_matches(
        drive_config: CloudDriveConfig, remote_file_path: str, local_file_path: str
    ) -> bool:
        """确认远端文件存在、不是目录且大小与本地一致；任何不确定都按失败处理。

        不用 lsjson --stat（旧版 rclone 不支持）：路径是文件时 lsjson 返回只含该项的数组。
        日志只记文件名，不记远端路径（remote_dir 可能是带凭证的连接串）。
        """
        file_name = os.path.basename(remote_file_path)
        local_size = os.path.getsize(local_file_path)
        try:
            completed = subprocess.run(
                [drive_config.rclone_path, "lsjson", remote_file_path],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
                timeout=max(
                    float(getattr(drive_config, "mkdir_timeout_sec", 120.0)), 1.0
                ),
            )
        except subprocess.TimeoutExpired:
            logger.error(f"rclone 远端校验超时，按上传失败处理: {file_name}")
            return False
        if completed.returncode != 0:
            logger.error(
                f"rclone 远端校验失败（lsjson 退出码 {completed.returncode}，"
                f"远端文件不存在或无法读取），按上传失败处理: {file_name}"
            )
            return False
        try:
            items = json.loads(completed.stdout)
        except ValueError:
            items = None
        if not isinstance(items, list):
            logger.error(f"rclone 远端校验输出无法解析，按上传失败处理: {file_name}")
            return False
        # 路径是同名目录时返回 [] 或目录内容，只认 Name 相同且不是目录的那一项。
        # 部分后端会做 NFC/NFD 互转，两边按 NFC 归一化后比较；大小写不同仍算不匹配。
        normalized_name = unicodedata.normalize("NFC", file_name)
        item = next(
            (
                entry
                for entry in items
                if isinstance(entry, dict)
                and isinstance(entry.get("Name"), str)
                and unicodedata.normalize("NFC", entry["Name"]) == normalized_name
                and not entry.get("IsDir")
            ),
            None,
        )
        if item is None:
            logger.error(f"rclone 远端未找到同名文件，按上传失败处理: {file_name}")
            return False
        remote_size = item.get("Size")
        if remote_size != local_size:
            logger.error(
                f"rclone 远端同名文件与本地大小不一致（远端 {remote_size}，"
                f"本地 {local_size}），未覆盖远端，按上传失败处理: {file_name}"
            )
            return False
        return True

    @staticmethod
    def aligo_mkdir(drive_config: CloudDriveConfig, remote_dir: str):
        """mkdir in remote by aligo"""
        if drive_config.aligo and not drive_config.aligo.get_folder_by_path(remote_dir):
            drive_config.aligo.create_folder(name=remote_dir, check_name_mode="refuse")

    @staticmethod
    def zip_file(local_file_path: str) -> str:
        """
        Zip local file
        """

        file_path_without_extension, extension = os.path.splitext(local_file_path)
        # 源文件本身已是 .zip 时不再二次压缩：输出路径会与源文件相同，
        # ZipFile(..., "w") 会先把源文件截断。直接返回源路径，由调用方原样上传。
        if extension.lower() == ".zip":
            return local_file_path
        zip_file_name = file_path_without_extension + ".zip"

        # "x" 模式独占创建：目标已存在（例如同目录另一个下载好的 a.zip）时不打开写句柄
        try:
            zip_writer = ZipFile(zip_file_name, "x")
        except FileExistsError as error:
            raise FileExistsError(
                f"压缩目标已存在，拒绝覆盖，按上传失败处理: {zip_file_name}"
            ) from error
        try:
            with zip_writer:
                zip_writer.write(local_file_path)
        except Exception:
            # 写入中途失败：只删除本次刚创建的半成品
            CloudDrive._remove_temp_zip(zip_file_name, local_file_path)
            raise

        return zip_file_name

    @staticmethod
    def _remove_temp_zip(zip_file_path: str, local_file_path: str) -> None:
        """删除本次生成的临时压缩包；绝不删源文件，删除失败记日志不吞掉。"""
        if not zip_file_path or zip_file_path == local_file_path:
            return
        try:
            os.remove(zip_file_path)
        except FileNotFoundError:
            pass
        except OSError as error:
            logger.error(f"临时压缩包清理失败，需人工处理: {zip_file_path} {error}")

    @staticmethod
    async def _consume_rclone_process(
        proc,
        progress_callback: Optional[Callable],
        progress_args: tuple,
        timeout_sec: float,
    ) -> int:
        """Drain rclone output with a hard deadline and kill stuck processes."""

        async def consume_output() -> None:
            if not proc.stdout:
                return
            async for output in proc.stdout:
                s = output.decode(errors="replace")
                match = re.search(
                    r"Transferred: (.*?) / (.*?), (.*?)%, (.*?/s)?, ETA (.*?)$", s
                )
                if match and progress_callback:
                    callback_result = progress_callback(
                        match.group(1), match.group(2), match.group(3),
                        match.group(4), match.group(5), *progress_args
                    )
                    if inspect.isawaitable(callback_result):
                        await callback_result

        try:
            await asyncio.wait_for(consume_output(), timeout=timeout_sec)
            return await asyncio.wait_for(proc.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            logger.error(f"rclone upload timed out after {timeout_sec}s")
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            return -1
        except (asyncio.CancelledError, Exception):
            # 被取消（CancelledError）或其他异常退出时同样要杀掉并回收子进程，
            # 然后原样抛出，不吞掉取消。GeneratorExit 等不在此 await。
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            raise

    # pylint: disable = R0914
    @staticmethod
    async def rclone_upload_file(
        drive_config: CloudDriveConfig,
        save_path: str,
        local_file_path: str,
        progress_callback: Optional[Callable] = None,
        progress_args: tuple = (),
    ) -> bool:
        """Use Rclone upload file"""
        async with drive_config.upload_semaphore():
            return await CloudDrive._rclone_upload_owned(
                drive_config, save_path, local_file_path, progress_callback, progress_args
            )

    @staticmethod
    async def _rclone_upload_owned(
        drive_config: CloudDriveConfig,
        save_path: str,
        local_file_path: str,
        progress_callback: Optional[Callable] = None,
        progress_args: tuple = (),
    ) -> bool:
        """Run one rclone copy under the global upload gate."""
        upload_status: bool = False
        zip_file_path: str = ""
        try:
            remote_dir = (
                drive_config.remote_dir
                + "/"
                + os.path.dirname(local_file_path).replace(save_path, "")
                + "/"
            ).replace("\\", "/").rstrip("/") + "/"

            if not drive_config.dir_cache.get(remote_dir):
                created = await asyncio.to_thread(
                    CloudDrive.rclone_mkdir, drive_config, remote_dir
                )
                if not created:
                    return False
                drive_config.dir_cache[remote_dir] = True

            file_path = local_file_path
            if drive_config.before_upload_file_zip:
                zip_file_path = CloudDrive.zip_file(local_file_path)
                file_path = zip_file_path
            else:
                file_path = local_file_path

            proc = await asyncio.create_subprocess_exec(
                drive_config.rclone_path,
                "copy",
                file_path,
                remote_dir,
                "--create-empty-src-dirs",
                "--ignore-existing",
                "--progress",
                "--transfers",
                str(drive_config.rclone_transfers),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
            return_code = await CloudDrive._consume_rclone_process(
                proc,
                progress_callback,
                progress_args,
                max(float(getattr(drive_config, "upload_timeout_sec", 3600.0)), 1.0),
            )
            if return_code != 0:
                return False

            # --ignore-existing 遇到远端同名文件会跳过并返回 0，
            # 必须在任何删除动作之前确认远端文件存在且大小与实际上传的文件一致。
            verified = await asyncio.to_thread(
                CloudDrive.rclone_remote_file_matches,
                drive_config,
                remote_dir + os.path.basename(file_path),
                file_path,
            )
            if not verified:
                return False

            logger.info(f"upload file {local_file_path} success")
            drive_config.total_upload_success_file_count += 1
            if (
                drive_config.after_upload_file_delete
                and not _DEFER_LOCAL_FILE_DELETE.get()
            ):
                os.remove(local_file_path)
            upload_status = True
            if progress_args:
                node, message_id, *_ = progress_args
                node.cloud_drive_upload_stat_dict.pop(message_id, None)
        except Exception as e:
            logger.error(f"{e.__class__} {e}")
            return False
        finally:
            # 成功、失败、超时、取消任何退出路径都清掉本次生成的临时压缩包
            CloudDrive._remove_temp_zip(zip_file_path, local_file_path)

        return upload_status

    @staticmethod
    def aligo_upload_file(
        drive_config: CloudDriveConfig, save_path: str, local_file_path: str
    ):
        """aliyun upload file"""
        upload_status: bool = False
        if not drive_config.aligo:
            logger.warning("please config aligo! see README.md")
            return False

        zip_file_path: str = ""
        try:
            remote_dir = (
                drive_config.remote_dir
                + "/"
                + os.path.dirname(local_file_path).replace(save_path, "")
                + "/"
            ).replace("\\", "/")

            if not drive_config.dir_cache.get(remote_dir):
                CloudDrive.aligo_mkdir(drive_config, remote_dir)
                aligo_dir = drive_config.aligo.get_folder_by_path(remote_dir)
                if aligo_dir:
                    drive_config.dir_cache[remote_dir] = aligo_dir.file_id

            file_paths = []
            if drive_config.before_upload_file_zip:
                zip_file_path = CloudDrive.zip_file(local_file_path)
                file_paths.append(zip_file_path)
            else:
                file_paths.append(local_file_path)

            res = drive_config.aligo.upload_files(
                file_paths=file_paths,
                parent_file_id=drive_config.dir_cache[remote_dir],
                check_name_mode="refuse",
            )

            if len(res) > 0:
                drive_config.total_upload_success_file_count += len(res)
                if (
                    drive_config.after_upload_file_delete
                    and not _DEFER_LOCAL_FILE_DELETE.get()
                ):
                    os.remove(local_file_path)

                upload_status = True

        except Exception as e:
            logger.error(f"{e.__class__} {e}")
            return False
        finally:
            # 任何退出路径都清掉本次生成的临时压缩包；源文件本身是 .zip 时不会被当成临时包
            CloudDrive._remove_temp_zip(zip_file_path, local_file_path)

        return upload_status

    @staticmethod
    async def upload_file(
        drive_config: CloudDriveConfig, save_path: str, local_file_path: str
    ) -> bool:
        """Upload file
        Parameters
        ----------
        drive_config: CloudDriveConfig
            see @CloudDriveConfig

        save_path: str
            Local file save path config

        local_file_path: str
            Local file path

        Returns
        -------
        bool
            True or False
        """
        if not drive_config.enable_upload_file:
            return False

        ret: bool = False
        if drive_config.upload_adapter == "rclone":
            ret = await CloudDrive.rclone_upload_file(
                drive_config, save_path, local_file_path
            )
        elif drive_config.upload_adapter == "aligo":
            ret = await asyncio.to_thread(
                CloudDrive.aligo_upload_file,
                drive_config,
                save_path,
                local_file_path,
            )

        return ret
