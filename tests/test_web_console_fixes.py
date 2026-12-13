"""网页控制台问题清单（WF-01、02、06、14）的回归测试。"""

from types import SimpleNamespace

import pytest

from module import web
from module.app import DownloadStatus, TaskNode
from module.download_stat import add_active_task_node, remove_active_task_node
from module.task_state import (
    FileStatus,
    TaskStateStore,
    TaskStatus,
    get_task_store,
    reset_task_store_for_tests,
    snapshot_node,
)


def run_node(task_id, files, *, batch=False):
    """按真实顺序走一遍：逐个文件下载、上传，最后移出活跃列表。

    files 是 {消息编号: 文件终态}。
    """

    node = TaskNode(chat_id=-100, task_id=task_id)
    node.is_running = True
    node.total_download_task = len(files)
    node.prescan_batch_in_progress = batch
    add_active_task_node(node)
    store = get_task_store()
    for message_id, final in files.items():
        failed = final == FileStatus.FAILED
        download = (
            DownloadStatus.FailedDownload if failed else DownloadStatus.SuccessDownload
        )
        store.upsert_file(
            task_id,
            message_id,
            status=FileStatus.FAILED if failed else FileStatus.DOWNLOADED,
        )
        node.download_status[message_id] = download
        node.stat(download, node.chat_id, message_id)
        if not failed:
            store.upsert_file(task_id, message_id, status=final)
        snapshot_node(node)
    node.prescan_batch_in_progress = False
    remove_active_task_node(task_id)
    return store.get_task(task_id)


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize(
    "files,expected",
    [
        ((FileStatus.UPLOADED, FileStatus.UPLOADED), TaskStatus.COMPLETED),
        (
            (FileStatus.UPLOADED, FileStatus.FAILED),
            TaskStatus.COMPLETED_WITH_ERRORS,
        ),
        (
            (FileStatus.UPLOADED, FileStatus.UPLOAD_FAILED),
            TaskStatus.COMPLETED_WITH_ERRORS,
        ),
        (
            (FileStatus.UPLOAD_FAILED, FileStatus.UPLOADED),
            TaskStatus.COMPLETED_WITH_ERRORS,
        ),
        (
            (FileStatus.UPLOAD_FAILED, FileStatus.UPLOAD_FAILED),
            TaskStatus.COMPLETED_WITH_ERRORS,
        ),
    ],
)
def test_task_final_status_counts_upload_failures(batch, files, expected):
    task = run_node(1, dict(enumerate(files, start=1)), batch=batch)

    assert task.status == expected


def test_upload_failure_arriving_after_completion_still_marks_errors():
    """并发下载时，最后一个下载完成后别的文件可能还在上传。"""

    store = get_task_store()
    store.create_task("late", status=TaskStatus.UPLOADING)
    store.upsert_file("late", 1, status=FileStatus.UPLOADING)
    store.complete_task("late")

    store.upsert_file("late", 1, status=FileStatus.UPLOAD_FAILED)

    assert store.get_task("late").status == TaskStatus.COMPLETED_WITH_ERRORS


def test_cancelled_task_with_upload_failure_stays_cancelled():
    store = get_task_store()
    store.create_task("stop", status=TaskStatus.UPLOADING)
    store.update_task("stop", status=TaskStatus.CANCELLED)

    store.upsert_file("stop", 1, status=FileStatus.UPLOAD_FAILED)

    assert store.get_task("stop").status == TaskStatus.CANCELLED


def legacy_completed_store(path):
    """造一条旧版本写下的记录：任务 completed，但文件是 upload_failed。"""

    store = TaskStateStore(storage_path=path)
    store.create_task("old", status=TaskStatus.UPLOADING)
    store.upsert_file("old", 1, status=FileStatus.UPLOAD_FAILED)
    store.complete_task("old")
    with store._connect() as connection:
        connection.execute("UPDATE tasks SET status = 'completed'")
    return TaskStateStore(storage_path=path, recover_interrupted=True)


def test_legacy_completed_task_is_not_migrated_but_can_retry_upload(tmp_path):
    store = legacy_completed_store(tmp_path / "tasks.sqlite3")
    assert store.get_task("old").status == TaskStatus.COMPLETED

    retried = store.retry_task("old")

    assert retried.status == TaskStatus.QUEUED


def test_completed_task_without_upload_failure_stays_not_retryable():
    store = get_task_store()
    store.create_task("done", status=TaskStatus.UPLOADING)
    store.upsert_file("done", 1, status=FileStatus.UPLOADED)
    store.complete_task("done")

    with pytest.raises(ValueError):
        store.retry_task("done")


def test_restart_keeps_upload_failure_task_status(tmp_path):
    path = tmp_path / "tasks.sqlite3"
    previous = reset_task_store_for_tests(TaskStateStore(storage_path=path))
    try:
        run_node(1, {1: FileStatus.UPLOAD_FAILED})
    finally:
        reset_task_store_for_tests(previous)

    restarted = TaskStateStore(storage_path=path, recover_interrupted=True)

    assert restarted.get_task(1).status == TaskStatus.COMPLETED_WITH_ERRORS


@pytest.fixture
def client():
    app = web.get_flask_app()
    app.config["TESTING"] = True
    old = app.config.get("LOGIN_DISABLED")
    app.config["LOGIN_DISABLED"] = False
    try:
        with app.test_client() as test_client:
            yield test_client
    finally:
        app.config["LOGIN_DISABLED"] = old


@pytest.mark.parametrize(
    "path",
    [
        "/api/tasks",
        "/api/task-dashboard",
        "/api/channel-libraries",
        "/api/csrf-token",
        "/get_download_list?already_down=true",
        "/get_upload_list",
        "/get_download_status",
    ],
)
def test_expired_session_gets_401_json_on_data_routes(client, path):
    response = client.get(path)

    assert response.status_code == 401
    assert response.get_json()["error_code"] == "unauthorized"


def test_expired_session_still_redirects_pages(client):
    response = client.get("/")

    assert response.status_code == 302
    assert "/login" in response.headers["Location"]


def test_download_list_splits_finished_and_unfinished(monkeypatch):
    def entry(down_byte):
        return {
            "down_byte": down_byte,
            "total_size": 100,
            "download_speed": 0,
            "file_name": f"/x/{down_byte}.mp4",
        }

    monkeypatch.setattr(
        web,
        "get_download_result",
        lambda: {("t", -1, 1): entry(45), ("t", -1, 2): entry(100)},
    )
    app = web.get_flask_app()
    app.config["LOGIN_DISABLED"] = True
    try:
        with app.test_client() as test_client:
            running = test_client.get("/get_download_list?already_down=false")
            done = test_client.get("/get_download_list?already_down=true")
    finally:
        app.config["LOGIN_DISABLED"] = False

    assert [row["id"] for row in running.get_json()] == [1]
    assert [row["id"] for row in done.get_json()] == [2]


def test_index_page_shows_version(monkeypatch):
    monkeypatch.setattr(web, "_current_app", SimpleNamespace())
    app = web.get_flask_app()
    app.config["LOGIN_DISABLED"] = True
    try:
        with app.test_client() as test_client:
            html = test_client.get("/").get_data(as_text=True)
    finally:
        app.config["LOGIN_DISABLED"] = False

    assert f'<span id="app_version">{web.utils.__version__}</span>' in html


def test_publishing_tab_hidden_without_resource_bot(monkeypatch):
    monkeypatch.setattr(web, "_current_app", SimpleNamespace())
    app = web.get_flask_app()
    app.config["LOGIN_DISABLED"] = True
    try:
        with app.test_client() as test_client:
            html = test_client.get("/").get_data(as_text=True)
    finally:
        app.config["LOGIN_DISABLED"] = False

    assert 'aria-controls="tab_publishing" aria-selected="false" hidden>' in html
