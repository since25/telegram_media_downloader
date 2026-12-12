import asyncio
import json
import subprocess
import unicodedata
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest


class _FakeStdout:
    def __init__(self, lines):
        self._lines = tuple(lines)

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        for line in self._lines:
            yield line.encode()


class _FakeProcess:
    def __init__(self, lines=(), returncode=0):
        self.stdout = _FakeStdout(lines)
        self.returncode = returncode

    async def wait(self):
        return self.returncode


def _lsjson_output(payload):
    return SimpleNamespace(returncode=0, stdout=json.dumps(payload).encode(), stderr=b"")


def _stat_ok(size, is_dir=False):
    """模拟 lsjson <文件路径>：返回只含该文件一项的数组，Name 取自请求的路径。"""

    def run(args):
        name = Path(args[-1]).name
        return _lsjson_output(
            [{"Path": name, "Name": name, "Size": size, "IsDir": is_dir}]
        )

    return run


def _patch_lsjson(monkeypatch, cloud_drive, result, before=None, others=None):
    """把远端命令替换成假的子进程结果，绝不触达真实网盘。

    第一次 lsjson 是上传前的检查，默认远端还没有这个文件；之后的 lsjson 返回 result。
    moveto / deletefile 记进 others，默认成功。
    """

    calls = []
    absent = SimpleNamespace(returncode=4, stdout=b"", stderr=b"")

    def fake_run(args, **kwargs):
        if args[1] in {"moveto", "deletefile"}:
            if others is not None:
                others.append(list(args))
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        assert args[1] == "lsjson"
        calls.append((args, kwargs))
        if len(calls) == 1 and before != "same":
            return before or absent
        if isinstance(result, BaseException):
            raise result
        if callable(result):
            return result(args)
        return result

    monkeypatch.setattr(cloud_drive.subprocess, "run", fake_run, raising=False)
    return calls


def _patch_copy_ok(monkeypatch, cloud_drive):
    calls = []

    async def fake_exec(*args, **kwargs):
        calls.append(args)
        return _FakeProcess(["Transferred: 1 / 1, 100%, 1 MiB/s, ETA 0s\n"], 0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(
        cloud_drive.CloudDrive,
        "rclone_mkdir",
        lambda *_args, **_kwargs: True,
    )
    return calls


def test_rclone_mkdir_uses_argument_array_and_return_code(monkeypatch):
    import module.cloud_drive as cloud_drive

    calls = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(cloud_drive.subprocess, "run", fake_run, raising=False)
    config = cloud_drive.CloudDriveConfig(rclone_path="/opt/rclone binary")

    assert cloud_drive.CloudDrive.rclone_mkdir(
        config, "remote:/folder with spaces;$(touch nope)"
    )
    assert calls[0][0] == [
        "/opt/rclone binary",
        "mkdir",
        "remote:/folder with spaces;$(touch nope)",
    ]
    assert calls[0][1]["check"] is False


def test_rclone_upload_uses_exec_and_return_code_success(monkeypatch, tmp_path):
    import module.cloud_drive as cloud_drive

    local_file = tmp_path / "odd name 'quoted';$(touch nope).txt"
    local_file.write_text("payload", encoding="utf-8")
    calls = []

    async def fake_exec(*args, **kwargs):
        calls.append((args, kwargs))
        return _FakeProcess(["Transferred: 7 / 9, 77%, 1 MiB/s, ETA 1s\n"], 0)

    async def reject_shell(*_args, **_kwargs):
        raise AssertionError("shell execution is forbidden")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", reject_shell)
    monkeypatch.setattr(
        cloud_drive.CloudDrive,
        "rclone_mkdir",
        lambda *_args, **_kwargs: True,
    )
    stat_calls = _patch_lsjson(monkeypatch, cloud_drive, _stat_ok(len("payload")))
    config = cloud_drive.CloudDriveConfig(
        rclone_path="/opt/rclone binary",
        remote_dir="remote:/folder with spaces",
        after_upload_file_delete=True,
    )
    progress = []

    async def record_progress(*args):
        progress.append(args)

    result = asyncio.run(
        cloud_drive.CloudDrive.rclone_upload_file(
            config,
            str(tmp_path),
            str(local_file),
            progress_callback=record_progress,
        )
    )

    assert result is True
    assert local_file.exists() is False
    assert config.total_upload_success_file_count == 1
    assert calls[0][0] == (
        "/opt/rclone binary",
        "copyto",
        str(local_file),
        cloud_drive.CloudDrive.rclone_partial_path(
            "remote:/folder with spaces/" + local_file.name
        ),
        "--ignore-times",
        "--progress",
        "--transfers",
        "1",
    )
    assert progress
    # 远端校验同样走参数列表，恶意文件名原样作为单个参数
    assert stat_calls[0][0] == [
        "/opt/rclone binary",
        "lsjson",
        "remote:/folder with spaces/" + local_file.name,
    ]
    assert stat_calls[0][1]["check"] is False
    assert stat_calls[0][1]["timeout"] > 0


def test_rclone_failure_keeps_source_and_does_not_cache_directory(
    monkeypatch, tmp_path
):
    import module.cloud_drive as cloud_drive

    local_file = tmp_path / "source.bin"
    local_file.write_bytes(b"payload")
    config = cloud_drive.CloudDriveConfig(
        remote_dir="remote:/target",
        after_upload_file_delete=True,
    )
    monkeypatch.setattr(
        cloud_drive.CloudDrive,
        "rclone_mkdir",
        lambda *_args, **_kwargs: False,
    )

    result = asyncio.run(
        cloud_drive.CloudDrive.rclone_upload_file(
            config,
            str(tmp_path),
            str(local_file),
        )
    )

    assert result is False
    assert local_file.exists()
    assert config.dir_cache == {}


def test_nonzero_copy_exit_keeps_source_even_with_success_text(monkeypatch, tmp_path):
    import module.cloud_drive as cloud_drive

    local_file = tmp_path / "source.bin"
    local_file.write_bytes(b"payload")

    async def fake_exec(*_args, **_kwargs):
        return _FakeProcess(["Transferred: 1 / 1, 100%, 1 MiB/s, ETA 0s\n"], 7)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(
        cloud_drive.CloudDrive,
        "rclone_mkdir",
        lambda *_args, **_kwargs: True,
    )
    config = cloud_drive.CloudDriveConfig(
        remote_dir="remote:/target",
        after_upload_file_delete=True,
    )

    result = asyncio.run(
        cloud_drive.CloudDrive.rclone_upload_file(
            config,
            str(tmp_path),
            str(local_file),
        )
    )

    assert result is False
    assert local_file.exists()
    assert config.total_upload_success_file_count == 0


def test_async_aligo_upload_runs_blocking_adapter_in_thread(monkeypatch, tmp_path):
    import module.cloud_drive as cloud_drive

    config = cloud_drive.CloudDriveConfig(
        enable_upload_file=True,
        upload_adapter="aligo",
    )
    calls = []
    to_thread_calls = []

    def fake_aligo_upload(*args):
        calls.append(args)
        return True

    async def fake_to_thread(function, *args):
        assert callable(function)
        to_thread_calls.append((function, args))
        return function(*args)

    monkeypatch.setattr(
        cloud_drive.CloudDrive,
        "aligo_upload_file",
        fake_aligo_upload,
    )
    monkeypatch.setattr(asyncio, "to_thread", fake_to_thread)

    result = asyncio.run(
        cloud_drive.CloudDrive.upload_file(
            config,
            str(tmp_path),
            str(tmp_path / "source.bin"),
        )
    )

    assert result is True
    assert len(to_thread_calls) == 1
    assert calls == [(config, str(tmp_path), str(tmp_path / "source.bin"))]


def test_aligo_missing_optional_dependency_has_clear_startup_error(monkeypatch):
    import module.cloud_drive as cloud_drive

    config = cloud_drive.CloudDriveConfig(
        enable_upload_file=True,
        upload_adapter="aligo",
    )

    def fake_import_module(name):
        assert name == "aligo"
        raise ModuleNotFoundError("No module named 'aligo'", name="aligo")

    monkeypatch.setattr(cloud_drive.importlib, "import_module", fake_import_module)

    with pytest.raises(RuntimeError, match="optional dependency 'aligo'"):
        config.pre_run()


# ---- L1：源文件本身是 .zip 时不能被“上传前压缩”覆盖 ----


def _make_zip_source(path: Path) -> bytes:
    with zipfile.ZipFile(path, "w") as writer:
        writer.writestr("inner.txt", "x" * 4096)
    return path.read_bytes()


def test_zip_file_never_rewrites_zip_source(tmp_path):
    import module.cloud_drive as cloud_drive

    source = tmp_path / "bundle.zip"
    original = _make_zip_source(source)

    result = cloud_drive.CloudDrive.zip_file(str(source))

    assert result == str(source)
    assert source.read_bytes() == original


def test_zip_file_keeps_existing_naming_for_other_files(tmp_path):
    import module.cloud_drive as cloud_drive

    source = tmp_path / "video.mp4"
    source.write_bytes(b"payload")

    result = cloud_drive.CloudDrive.zip_file(str(source))

    assert result == str(tmp_path / "video.zip")
    assert source.read_bytes() == b"payload"
    assert zipfile.is_zipfile(result)


@pytest.mark.parametrize("after_delete", [False, True])
def test_rclone_zip_source_uploads_source_without_treating_it_as_temp(
    monkeypatch, tmp_path, after_delete
):
    import module.cloud_drive as cloud_drive

    source = tmp_path / "bundle.zip"
    original = _make_zip_source(source)
    copy_calls = _patch_copy_ok(monkeypatch, cloud_drive)
    _patch_lsjson(monkeypatch, cloud_drive, _stat_ok(len(original)))
    config = cloud_drive.CloudDriveConfig(
        remote_dir="remote:/target",
        before_upload_file_zip=True,
        after_upload_file_delete=after_delete,
    )

    result = asyncio.run(
        cloud_drive.CloudDrive.rclone_upload_file(config, str(tmp_path), str(source))
    )

    assert result is True
    assert copy_calls[0][2] == str(source)
    if after_delete:
        # 源文件的删除只由 after_upload_file_delete 决定，且只删一次
        assert source.exists() is False
    else:
        assert source.read_bytes() == original


def test_aligo_zip_source_uploads_source_and_keeps_it(tmp_path):
    import module.cloud_drive as cloud_drive

    source = tmp_path / "bundle.zip"
    original = _make_zip_source(source)
    uploaded = []

    class FakeAligo:
        def upload_files(self, file_paths, **_kwargs):
            uploaded.append(list(file_paths))
            return [object()]

    config = cloud_drive.CloudDriveConfig(
        remote_dir="/target",
        upload_adapter="aligo",
        before_upload_file_zip=True,
        after_upload_file_delete=False,
    )
    config.aligo = FakeAligo()
    config.dir_cache["/target//"] = "folder-id"

    result = cloud_drive.CloudDrive.aligo_upload_file(config, str(tmp_path), str(source))

    assert result is True
    assert uploaded == [[str(source)]]
    assert source.read_bytes() == original


# ---- L3：删除本地文件前必须确认远端同名文件大小一致 ----


@pytest.mark.parametrize(
    "lsjson_result",
    [
        pytest.param(_stat_ok(3), id="size-mismatch"),
        pytest.param(_stat_ok(7, is_dir=True), id="same-name-directory-entry"),
        pytest.param(_lsjson_output([]), id="empty-array"),
        pytest.param(
            _lsjson_output(
                [{"Path": "other.bin", "Name": "other.bin", "Size": 7, "IsDir": False}]
            ),
            id="directory-contents-without-file",
        ),
        pytest.param(
            SimpleNamespace(returncode=3, stdout=b"", stderr=b"object not found"),
            id="not-found",
        ),
        pytest.param(
            SimpleNamespace(returncode=0, stdout=b"not json", stderr=b""),
            id="unparseable",
        ),
        pytest.param(
            _lsjson_output({"Name": "source.bin", "Size": 7, "IsDir": False}),
            id="not-an-array",
        ),
        pytest.param(subprocess.TimeoutExpired(["rclone"], 1), id="timeout"),
    ],
)
def test_rclone_copy_ok_but_remote_not_verified_keeps_source(
    monkeypatch, tmp_path, lsjson_result
):
    import module.cloud_drive as cloud_drive

    local_file = tmp_path / "source.bin"
    local_file.write_bytes(b"payload")
    _patch_copy_ok(monkeypatch, cloud_drive)
    stat_calls = _patch_lsjson(monkeypatch, cloud_drive, lsjson_result)
    config = cloud_drive.CloudDriveConfig(
        remote_dir="remote:/target",
        after_upload_file_delete=True,
    )

    result = asyncio.run(
        cloud_drive.CloudDrive.rclone_upload_file(config, str(tmp_path), str(local_file))
    )

    assert result is False
    assert stat_calls
    assert local_file.read_bytes() == b"payload"
    assert config.total_upload_success_file_count == 0


_NFC_NAME = unicodedata.normalize("NFC", "が.mp4")
_NFD_NAME = unicodedata.normalize("NFD", "が.mp4")


@pytest.mark.parametrize(
    "remote_name, remote_size, expected",
    [
        pytest.param(_NFD_NAME, 7, True, id="nfd-remote-same-size"),
        pytest.param(_NFD_NAME, 3, False, id="nfd-remote-size-mismatch"),
        pytest.param("ガ.MP4", 7, False, id="case-differs"),
        pytest.param(None, 7, False, id="name-not-string"),
    ],
)
def test_rclone_verify_normalizes_unicode_names(
    monkeypatch, tmp_path, remote_name, remote_size, expected
):
    import module.cloud_drive as cloud_drive

    assert _NFC_NAME != _NFD_NAME
    local_file = tmp_path / _NFC_NAME
    local_file.write_bytes(b"payload")
    _patch_lsjson(
        monkeypatch,
        cloud_drive,
        _lsjson_output(
            [
                {
                    "Path": remote_name,
                    "Name": remote_name,
                    "Size": remote_size,
                    "IsDir": False,
                }
            ]
        ),
        before="same",
    )
    config = cloud_drive.CloudDriveConfig(remote_dir="remote:/target")

    result = cloud_drive.CloudDrive.rclone_remote_file_matches(
        config, "remote:/target/" + _NFC_NAME, str(local_file)
    )

    assert result is expected


def test_rclone_verify_checks_zip_actually_uploaded(monkeypatch, tmp_path):
    import module.cloud_drive as cloud_drive

    local_file = tmp_path / "video.mp4"
    local_file.write_bytes(b"payload")
    zip_path = tmp_path / "video.zip"
    copy_calls = _patch_copy_ok(monkeypatch, cloud_drive)
    stat_calls = _patch_lsjson(
        monkeypatch, cloud_drive, lambda args: _stat_ok(zip_path.stat().st_size)(args)
    )
    config = cloud_drive.CloudDriveConfig(
        remote_dir="remote:/target",
        before_upload_file_zip=True,
        after_upload_file_delete=False,
    )

    result = asyncio.run(
        cloud_drive.CloudDrive.rclone_upload_file(config, str(tmp_path), str(local_file))
    )

    assert result is True
    assert copy_calls[0][2] == str(zip_path)
    assert stat_calls[0][0][-1] == "remote:/target/video.zip"
    # 临时压缩包上传成功后被清理，源文件按配置保留
    assert zip_path.exists() is False
    assert local_file.read_bytes() == b"payload"


# ---- L1 补完：压缩不覆盖已有文件；临时压缩包任何退出路径都清理 ----


def test_zip_file_refuses_to_overwrite_existing_zip(tmp_path):
    import module.cloud_drive as cloud_drive

    source = tmp_path / "a.mp4"
    source.write_bytes(b"payload")
    other = tmp_path / "a.zip"
    other_bytes = _make_zip_source(other)

    with pytest.raises(FileExistsError, match="拒绝覆盖"):
        cloud_drive.CloudDrive.zip_file(str(source))

    assert other.read_bytes() == other_bytes
    assert source.read_bytes() == b"payload"


def test_zip_file_write_failure_removes_partial_zip(monkeypatch, tmp_path):
    import module.cloud_drive as cloud_drive

    source = tmp_path / "a.mp4"
    source.write_bytes(b"payload")

    def broken_write(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(cloud_drive.ZipFile, "write", broken_write)

    with pytest.raises(OSError, match="disk full"):
        cloud_drive.CloudDrive.zip_file(str(source))

    assert not (tmp_path / "a.zip").exists()
    assert source.read_bytes() == b"payload"


def test_rclone_existing_other_zip_is_untouched_and_upload_fails(
    monkeypatch, tmp_path
):
    import module.cloud_drive as cloud_drive

    source = tmp_path / "a.mp4"
    source.write_bytes(b"payload")
    other = tmp_path / "a.zip"
    other_bytes = _make_zip_source(other)
    copy_calls = _patch_copy_ok(monkeypatch, cloud_drive)
    _patch_lsjson(monkeypatch, cloud_drive, _stat_ok(len(other_bytes)))
    config = cloud_drive.CloudDriveConfig(
        remote_dir="remote:/target",
        before_upload_file_zip=True,
        after_upload_file_delete=True,
    )

    result = asyncio.run(
        cloud_drive.CloudDrive.rclone_upload_file(config, str(tmp_path), str(source))
    )

    assert result is False
    assert copy_calls == []
    assert other.read_bytes() == other_bytes
    assert source.read_bytes() == b"payload"


def test_aligo_existing_other_zip_is_untouched_and_upload_fails(tmp_path):
    import module.cloud_drive as cloud_drive

    source = tmp_path / "a.mp4"
    source.write_bytes(b"payload")
    other = tmp_path / "a.zip"
    other_bytes = _make_zip_source(other)
    config = cloud_drive.CloudDriveConfig(
        remote_dir="/target",
        upload_adapter="aligo",
        before_upload_file_zip=True,
        after_upload_file_delete=True,
    )
    config.aligo = SimpleNamespace(
        upload_files=lambda **_kwargs: pytest.fail("must not upload")
    )
    config.dir_cache["/target//"] = "folder-id"

    result = cloud_drive.CloudDrive.aligo_upload_file(config, str(tmp_path), str(source))

    assert result is False
    assert other.read_bytes() == other_bytes
    assert source.read_bytes() == b"payload"


def _upload_with_zip(monkeypatch, tmp_path, fake_exec, lsjson_result):
    import module.cloud_drive as cloud_drive

    source = tmp_path / "video.mp4"
    source.write_bytes(b"payload")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(
        cloud_drive.CloudDrive, "rclone_mkdir", lambda *_args, **_kwargs: True
    )
    _patch_lsjson(monkeypatch, cloud_drive, lsjson_result)
    config = cloud_drive.CloudDriveConfig(
        remote_dir="remote:/target",
        before_upload_file_zip=True,
        after_upload_file_delete=True,
    )
    return source, config, cloud_drive.CloudDrive.rclone_upload_file(
        config, str(tmp_path), str(source)
    )


def test_rclone_copy_failure_removes_temp_zip(monkeypatch, tmp_path):
    async def fake_exec(*_args, **_kwargs):
        return _FakeProcess([], 1)

    source, _config, upload = _upload_with_zip(
        monkeypatch, tmp_path, fake_exec, _stat_ok(0)
    )

    assert asyncio.run(upload) is False
    assert not (tmp_path / "video.zip").exists()
    assert source.read_bytes() == b"payload"


def test_rclone_verify_failure_removes_temp_zip(monkeypatch, tmp_path):
    async def fake_exec(*_args, **_kwargs):
        return _FakeProcess([], 0)

    source, _config, upload = _upload_with_zip(
        monkeypatch, tmp_path, fake_exec, _stat_ok(1)
    )

    assert asyncio.run(upload) is False
    assert not (tmp_path / "video.zip").exists()
    assert source.read_bytes() == b"payload"


def test_rclone_cancel_removes_temp_zip_and_propagates(monkeypatch, tmp_path):
    procs = []

    async def scenario():
        first_line_read = asyncio.Event()

        async def fake_exec(*_args, **_kwargs):
            proc = _KillableProcess(first_line_read)
            procs.append(proc)
            return proc

        source, _config, upload = _upload_with_zip(
            monkeypatch, tmp_path, fake_exec, _stat_ok(0)
        )
        task = asyncio.create_task(upload)
        await first_line_read.wait()
        assert (tmp_path / "video.zip").exists()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return source

    source = asyncio.run(scenario())

    assert procs[0].kill_calls == 1
    assert not (tmp_path / "video.zip").exists()
    assert source.read_bytes() == b"payload"


def test_aligo_upload_failure_removes_temp_zip(tmp_path):
    import module.cloud_drive as cloud_drive

    source = tmp_path / "video.mp4"
    source.write_bytes(b"payload")

    def broken_upload(**_kwargs):
        raise RuntimeError("network down")

    config = cloud_drive.CloudDriveConfig(
        remote_dir="/target",
        upload_adapter="aligo",
        before_upload_file_zip=True,
        after_upload_file_delete=True,
    )
    config.aligo = SimpleNamespace(upload_files=broken_upload)
    config.dir_cache["/target//"] = "folder-id"

    result = cloud_drive.CloudDrive.aligo_upload_file(config, str(tmp_path), str(source))

    assert result is False
    assert not (tmp_path / "video.zip").exists()
    assert source.read_bytes() == b"payload"


# ---- L4：取消时必须回收 rclone 子进程 ----


class _BlockingStdout:
    def __init__(self, first_line_read: asyncio.Event):
        self._first_line_read = first_line_read

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        yield b"Transferred: 1 / 9, 11%, 1 MiB/s, ETA 9s\n"
        self._first_line_read.set()
        await asyncio.Event().wait()  # 模拟 rclone 卡住不再输出
        yield b""


class _KillableProcess:
    def __init__(self, first_line_read):
        self.stdout = _BlockingStdout(first_line_read)
        self.returncode = None
        self.kill_calls = 0
        self.wait_awaited = 0

    def kill(self):
        self.kill_calls += 1
        self.returncode = -9

    async def wait(self):
        self.wait_awaited += 1
        return self.returncode


def test_consume_rclone_process_kills_and_reaps_on_cancel():
    import module.cloud_drive as cloud_drive

    async def scenario():
        first_line_read = asyncio.Event()
        proc = _KillableProcess(first_line_read)
        task = asyncio.create_task(
            cloud_drive.CloudDrive._consume_rclone_process(proc, None, (), 3600.0)
        )
        await first_line_read.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return proc

    proc = asyncio.run(scenario())

    assert proc.kill_calls == 1
    assert proc.wait_awaited == 1


def test_consume_rclone_process_timeout_logs_seconds():
    import module.cloud_drive as cloud_drive

    messages = []
    sink_id = cloud_drive.logger.add(lambda m: messages.append(str(m)), level="ERROR")
    try:

        async def scenario():
            proc = _KillableProcess(asyncio.Event())
            code = await cloud_drive.CloudDrive._consume_rclone_process(
                proc, None, (), 0.05
            )
            return proc, code

        proc, code = asyncio.run(scenario())
    finally:
        cloud_drive.logger.remove(sink_id)

    assert code == -1
    assert proc.kill_calls == 1
    assert any("no progress for 0.05s" in message for message in messages)
    assert not any("%s" in message for message in messages)


# ---- 只要还在传就不中断；半个文件只会以临时名出现，且只清理自己的 ----


class _TickingStdout:
    """每 0.02 秒打印一行进度；lines 用完后一直重复最后一行。"""

    def __init__(self, lines, repeat_last):
        self._lines = lines
        self._repeat_last = repeat_last

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        for line in self._lines:
            await asyncio.sleep(0.02)
            yield line.encode()
        while self._repeat_last:
            await asyncio.sleep(0.02)
            yield self._lines[-1].encode()


class _TickingProcess:
    def __init__(self, lines, repeat_last=False):
        self.stdout = _TickingStdout(lines, repeat_last)
        self.returncode = None if repeat_last else 0
        self.kill_calls = 0

    def kill(self):
        self.kill_calls += 1
        self.returncode = -9

    async def wait(self):
        return self.returncode


def _progress_line(done):
    return f"Transferred: {done} MiB / 99 MiB, 1%, 1 MiB/s, ETA 9s\n"


def test_slow_upload_is_not_interrupted_while_bytes_keep_moving():
    import module.cloud_drive as cloud_drive

    # 总时长约 0.6 秒，是判定时间 0.2 秒的三倍
    proc = _TickingProcess([_progress_line(index) for index in range(30)])

    code = asyncio.run(
        cloud_drive.CloudDrive._consume_rclone_process(proc, None, (), 0.2)
    )

    assert code == 0
    assert proc.kill_calls == 0


def test_stalled_upload_is_killed_even_if_rclone_keeps_printing():
    import module.cloud_drive as cloud_drive

    proc = _TickingProcess([_progress_line(1)], repeat_last=True)

    code = asyncio.run(
        asyncio.wait_for(
            cloud_drive.CloudDrive._consume_rclone_process(proc, None, (), 0.2), 5
        )
    )

    assert code == -1
    assert proc.kill_calls == 1


def _upload_once(monkeypatch, tmp_path, returncode=0, **lsjson):
    import module.cloud_drive as cloud_drive

    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    copies = []

    async def fake_exec(*args, **_kwargs):
        copies.append(args)
        return _FakeProcess([], returncode)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(
        cloud_drive.CloudDrive, "rclone_mkdir", lambda *_args, **_kwargs: True
    )
    others = []
    _patch_lsjson(monkeypatch, cloud_drive, _stat_ok(7), others=others, **lsjson)
    config = cloud_drive.CloudDriveConfig(
        remote_dir="remote:/target", after_upload_file_delete=True
    )
    result = asyncio.run(
        cloud_drive.CloudDrive.rclone_upload_file(config, str(tmp_path), str(source))
    )
    partial = cloud_drive.CloudDrive.rclone_partial_path("remote:/target/source.bin")
    return SimpleNamespace(
        result=result, source=source, copies=copies, others=others, partial=partial
    )


def test_upload_uses_partial_name_then_renames(monkeypatch, tmp_path):
    run = _upload_once(monkeypatch, tmp_path)

    assert run.result is True
    assert run.partial.startswith("remote:/target/.tgmd-")
    assert run.copies[0][3] == run.partial
    assert [call[1:] for call in run.others] == [
        ["moveto", run.partial, "remote:/target/source.bin", "--ignore-existing"]
    ]


def test_failed_upload_removes_only_its_own_partial(monkeypatch, tmp_path):
    run = _upload_once(monkeypatch, tmp_path, returncode=1)

    assert run.result is False
    assert run.source.exists()
    assert [call[1:] for call in run.others] == [["deletefile", run.partial]]


def test_remote_file_already_complete_is_not_uploaded_again(monkeypatch, tmp_path):
    run = _upload_once(monkeypatch, tmp_path, before="same")

    assert run.result is True
    assert run.copies == []
    assert run.others == []


@pytest.mark.parametrize(
    "before",
    [
        pytest.param(
            _lsjson_output([{"Name": "source.bin", "Size": 3, "IsDir": False}]),
            id="different-file",
        ),
        pytest.param(
            SimpleNamespace(returncode=1, stdout=b"", stderr=b""), id="cannot-check"
        ),
    ],
)
def test_remote_file_that_is_not_ours_is_never_touched(monkeypatch, tmp_path, before):
    run = _upload_once(monkeypatch, tmp_path, before=before)

    assert run.result is False
    assert run.source.exists()
    assert run.copies == []
    assert run.others == []


def test_cancelled_upload_removes_partial(monkeypatch, tmp_path):
    import module.cloud_drive as cloud_drive

    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    others = []
    monkeypatch.setattr(
        cloud_drive.CloudDrive, "rclone_mkdir", lambda *_args, **_kwargs: True
    )
    _patch_lsjson(monkeypatch, cloud_drive, _stat_ok(7), others=others)
    config = cloud_drive.CloudDriveConfig(remote_dir="remote:/target")

    async def scenario():
        started = asyncio.Event()

        async def fake_exec(*_args, **_kwargs):
            return _KillableProcess(started)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
        task = asyncio.create_task(
            cloud_drive.CloudDrive.rclone_upload_file(
                config, str(tmp_path), str(source)
            )
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())

    assert [call[1] for call in others] == ["deletefile"]
    assert source.exists()
