"""provide upload cloud drive"""

import asyncio
import contextlib
import contextvars
import hashlib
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
        # 连续多久没有新增传输量才算卡住；只要还在传，总时长不设上限
        self.upload_timeout_sec = 600.0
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
    def rclone_remote_file_state(
        drive_config: CloudDriveConfig, remote_file_path: str, local_file_path: str
    ) -> str:
        """远端同名文件的情况：match / mismatch / absent / unknown。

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
            return "unknown"
        # rclone 退出码：3 目录不存在，4 文件不存在
        if completed.returncode in (3, 4):
            return "absent"
        if completed.returncode != 0:
            logger.error(
                f"rclone 远端校验失败（lsjson 退出码 {completed.returncode}，"
                f"无法读取），按上传失败处理: {file_name}"
            )
            return "unknown"
        try:
            items = json.loads(completed.stdout)
        except ValueError:
            items = None
        if not isinstance(items, list):
            logger.error(f"rclone 远端校验输出无法解析，按上传失败处理: {file_name}")
            return "unknown"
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
            if not items:
                return "absent"
            logger.error(f"rclone 远端同名位置不是文件，按上传失败处理: {file_name}")
            return "unknown"
        remote_size = item.get("Size")
        if remote_size != local_size:
            logger.error(
                f"rclone 远端同名文件与本地大小不一致（远端 {remote_size}，"
                f"本地 {local_size}），未覆盖远端，按上传失败处理: {file_name}"
            )
            return "mismatch"
        return "match"

    @staticmethod
    def rclone_remote_file_matches(
        drive_config: CloudDriveConfig, remote_file_path: str, local_file_path: str
    ) -> bool:
        """确认远端文件存在、不是目录且大小与本地一致；任何不确定都按失败处理。"""
        state = CloudDrive.rclone_remote_file_state(
            drive_config, remote_file_path, local_file_path
        )
        if state == "absent":
            logger.error(
                "rclone 远端未找到同名文件，按上传失败处理: "
                f"{os.path.basename(remote_file_path)}"
            )
        return state == "match"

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
        """读取 rclone 输出；连续 timeout_sec 秒没有新增传输量才算卡住并杀掉进程。"""

        loop = asyncio.get_running_loop()
        last_transferred = None
        last_progress_at = loop.time()

        async def consume_output() -> None:
            nonlocal last_transferred, last_progress_at
            if not proc.stdout:
                return
            async for output in proc.stdout:
                s = output.decode(errors="replace")
                match = re.search(
                    r"Transferred: (.*?) / (.*?), (.*?)%, (.*?/s)?, ETA (.*?)$", s
                )
                if not match:
                    continue
                # rclone 卡住时仍会每秒重复打印同一行，所以看传输量变没变，不看有没有输出
                transferred = match.group(1).strip()
                if transferred != last_transferred:
                    last_transferred = transferred
                    last_progress_at = loop.time()
                if progress_callback:
                    callback_result = progress_callback(
                        match.group(1), match.group(2), match.group(3),
                        match.group(4), match.group(5), *progress_args
                    )
                    if inspect.isawaitable(callback_result):
                        await callback_result

        consumer = asyncio.create_task(consume_output())
        try:
            while not consumer.done():
                remaining = last_progress_at + timeout_sec - loop.time()
                if remaining <= 0:
                    raise asyncio.TimeoutError
                await asyncio.wait({consumer}, timeout=remaining)
            await consumer
            return await asyncio.wait_for(proc.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            logger.error(f"rclone upload stalled: no progress for {timeout_sec}s")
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
        finally:
            consumer.cancel()

    @staticmethod
    def rclone_partial_path(remote_file_path: str) -> str:
        """上传中的临时名：由正式文件名固定算出，重启后重传会覆盖同一个半成品。"""
        remote_dir, file_name = remote_file_path.rsplit("/", 1)
        digest = hashlib.sha256(file_name.encode("utf-8")).hexdigest()[:16]
        return f"{remote_dir}/.tgmd-{digest}.part"

    @staticmethod
    def rclone_finish_partial(
        drive_config: CloudDriveConfig, partial_path: str, remote_file_path: str
    ) -> None:
        """把传完的临时文件改成正式名；正式名已被占用时不覆盖。成没成由调用方核对。"""
        completed = subprocess.run(
            [
                drive_config.rclone_path,
                "moveto",
                partial_path,
                remote_file_path,
                "--ignore-existing",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
            timeout=max(float(getattr(drive_config, "mkdir_timeout_sec", 120.0)), 1.0),
        )
        if completed.returncode != 0:
            logger.error(
                f"rclone 远端改名失败（退出码 {completed.returncode}）: "
                f"{os.path.basename(remote_file_path)}"
            )

    @staticmethod
    def rclone_remove_partial(
        drive_config: CloudDriveConfig, partial_path: str
    ) -> None:
        """只删本程序自己的临时文件；删不掉记日志，下次重传会覆盖它。"""
        name = os.path.basename(partial_path)
        try:
            completed = subprocess.run(
                [drive_config.rclone_path, "deletefile", partial_path],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                check=False,
                timeout=30.0,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            logger.warning(f"远端临时文件清理失败: {name} {type(error).__name__}")
            return
        if completed.returncode not in (0, 3, 4):
            logger.warning(
                f"远端临时文件清理失败（退出码 {completed.returncode}）: {name}"
            )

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
        """先传成临时名，核对后再改成正式名，正式名下不会出现半个文件。"""
        upload_status: bool = False
        zip_file_path: str = ""
        partial_path: str = ""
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

            remote_file_path = remote_dir + os.path.basename(file_path)
            state = await asyncio.to_thread(
                CloudDrive.rclone_remote_file_state,
                drive_config,
                remote_file_path,
                file_path,
            )
            if state in ("mismatch", "unknown"):
                return False

            if state == "absent":
                partial_path = CloudDrive.rclone_partial_path(remote_file_path)
                proc = await asyncio.create_subprocess_exec(
                    drive_config.rclone_path,
                    "copyto",
                    file_path,
                    partial_path,
                    "--ignore-times",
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
                    max(
                        float(getattr(drive_config, "upload_timeout_sec", 600.0)), 1.0
                    ),
                )
                if return_code != 0:
                    return False

                await asyncio.to_thread(
                    CloudDrive.rclone_finish_partial,
                    drive_config,
                    partial_path,
                    remote_file_path,
                )
                # 改名遇到同名文件会跳过并返回 0，
                # 必须在任何删除动作之前确认远端文件存在且大小与实际上传的文件一致。
                verified = await asyncio.to_thread(
                    CloudDrive.rclone_remote_file_matches,
                    drive_config,
                    remote_file_path,
                    file_path,
                )
                if not verified:
                    return False
                partial_path = ""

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
            if partial_path:
                await asyncio.to_thread(
                    CloudDrive.rclone_remove_partial, drive_config, partial_path
                )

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
