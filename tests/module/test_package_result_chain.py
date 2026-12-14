"""资源包链路：细分下载结果、去向记录与三页互跳所依赖的接口契约。"""

import os
from pathlib import Path

import pytest

from module.channel_library_store import PackageFilter
from module.resource_bot_store import ResourceBotStore
from module.task_state import FileStatus, TaskStateStore
from tests.module.test_channel_library_web import (  # noqa: F401  (web_env 是夹具)
    create_library,
    csrf_headers,
    insert_package,
    insert_package_item,
    web_env,
)

INDEX_TEMPLATE = (
    Path(__file__).resolve().parents[2] / "module" / "templates" / "index.html"
)
OUTCOME_COLUMNS = {
    "saved_dir",
    "success_file_count",
    "uploaded_file_count",
    "failed_file_count",
}


def ready_library(env, chat_id=-1001, title="Alpha"):
    library, job = create_library(env, chat_id=chat_id, title=title)
    with env.store.connect() as connection:
        connection.execute(
            "UPDATE channel_libraries SET status = 'ready' WHERE id = ?",
            (library["id"],),
        )
        connection.execute(
            "UPDATE channel_scan_jobs SET status = 'completed' WHERE id = ?",
            (job["id"],),
        )
    return library


def add_package(env, library, start_message_id, title, item_count=1):
    package_id = insert_package(
        env.store, library["id"], start_message_id, title=title, media_count=item_count
    )
    for offset in range(item_count):
        insert_package_item(
            env.store, library["id"], package_id, start_message_id + offset, offset
        )
    return package_id


def finish_attempt(env, library, package_id, status, last_error=None, key=None):
    """建一个单包批次并把它收尾到指定结果，返回批次。"""

    batch, _ = env.service.create_download_batch_result(
        library["id"], key or f"attempt-{package_id}", package_ids=[package_id]
    )
    env.store.finish_download_batch_package(
        batch["id"], package_id, status, last_error=last_error
    )
    return batch


def seed_results(env):
    library = ready_library(env)
    packages = {
        "never": add_package(env, library, 10, "Never"),
        "completed": add_package(env, library, 20, "Completed"),
        "partial": add_package(env, library, 30, "Partial"),
        "upload_failed": add_package(env, library, 40, "Upload Failed"),
        "download_failed": add_package(env, library, 50, "Download Failed"),
        "disk_full": add_package(env, library, 60, "Disk Full"),
        "not_found": add_package(env, library, 70, "Not Found"),
    }
    finish_attempt(env, library, packages["completed"], "completed")
    finish_attempt(
        env, library, packages["partial"], "completed_with_errors", "download_failed"
    )
    finish_attempt(
        env, library, packages["upload_failed"], "upload_failed", "upload_failed"
    )
    finish_attempt(
        env, library, packages["download_failed"], "failed", "download_failed"
    )
    finish_attempt(
        env, library, packages["disk_full"], "failed", "package_exceeds_disk_capacity"
    )
    finish_attempt(env, library, packages["not_found"], "not_found", "not_found")
    return library, packages


def test_failed_packages_are_split_into_specific_results(web_env):
    env = web_env
    _, packages = seed_results(env)

    page = env.store.list_packages_aggregate([], PackageFilter())
    results = {item["id"]: item["download_result"] for item in page.items}

    assert results == {package_id: name for name, package_id in packages.items()}
    # 旧字段保持原样，外部集成不受影响。
    statuses = {item["id"]: item["current_download_status"] for item in page.items}
    assert statuses[packages["partial"]] == "failed"
    assert statuses[packages["not_found"]] == "failed"


def test_result_filter_and_needs_action_exclude_deleted_sources(web_env):
    env = web_env
    _, packages = seed_results(env)

    def ids(**filters):
        page = env.store.list_packages_aggregate([], PackageFilter(**filters))
        return {item["id"] for item in page.items}

    assert ids(download_result="partial") == {packages["partial"]}
    assert ids(download_result="completed") == {packages["completed"]}
    assert ids(download_result="needs_action") == {
        packages["partial"],
        packages["upload_failed"],
        packages["download_failed"],
        packages["disk_full"],
    }
    assert ids(package_id=packages["never"]) == {packages["never"]}
    with pytest.raises(ValueError):
        env.store.list_packages_aggregate([], PackageFilter(download_result="failed"))
    with pytest.raises(ValueError):
        env.store.list_packages_aggregate([], PackageFilter(package_id=0))


def test_counts_ignore_status_filter_and_respect_channel_scope(web_env):
    env = web_env
    library, _ = seed_results(env)
    other = ready_library(env, chat_id=-1002, title="Beta")
    add_package(env, other, 10, "Other Never")

    everything = env.store.count_packages_by_result(
        [], PackageFilter(download_result="partial")
    )
    scoped = env.store.count_packages_by_result([library["id"]], PackageFilter())

    assert everything["total"] == 8
    assert everything["needs_action"] == 4
    assert everything["by_result"]["never"] == 2
    assert everything["by_result"]["not_found"] == 1
    assert scoped["total"] == 7
    assert scoped["by_result"]["never"] == 1


def test_overview_reports_needs_action_count(web_env):
    env = web_env
    library, _ = seed_results(env)

    overview = env.client.get(f"/api/channel-libraries/{library['id']}").get_json()

    assert overview["counts"]["needs_action_package_count"] == 4


def test_packages_api_exposes_result_task_liveness_and_counts(web_env):
    env = web_env
    library, packages = seed_results(env)

    listed = env.client.get("/api/packages?download_result=needs_action")
    counts = env.client.get(f"/api/packages/counts?library_ids={library['id']}")
    invalid = env.client.get("/api/packages?download_result=failed")
    single = env.client.get(f"/api/packages?package_id={packages['completed']}")

    assert listed.status_code == 200
    items = listed.get_json()["items"]
    assert {item["download_result"] for item in items} == {
        "partial",
        "upload_failed",
        "download_failed",
        "disk_full",
    }
    assert all(item["last_download_task_alive"] is True for item in items)
    assert all(item["delivered_count"] == 0 for item in items)
    assert counts.get_json()["needs_action"] == 4
    assert counts.get_json()["total"] == 7
    assert invalid.status_code == 400
    assert [item["id"] for item in single.get_json()["items"]] == [
        packages["completed"]
    ]


def test_task_link_is_dead_once_task_history_is_pruned(web_env):
    env = web_env
    _, packages = seed_results(env)
    target = packages["download_failed"]
    task_id = env.store.get_package(target)["last_download_task_id"]

    assert env.task_store.has_task(task_id) is True
    env.task_store.remove_task(task_id)
    item = env.client.get(f"/api/packages?package_id={target}").get_json()["items"][0]

    assert env.task_store.has_task(task_id) is False
    assert item["last_download_task_id"] == task_id
    assert item["last_download_task_alive"] is False
    # 任务没了，细分结果仍然来自持久的批次记录。
    assert item["download_result"] == "download_failed"


def test_single_package_retry_needs_explicit_redownload_after_success(web_env):
    env = web_env
    library = ready_library(env)
    package_id = add_package(env, library, 10, "Was Fine")
    finish_attempt(env, library, package_id, "completed", key="first")
    scheduled = set()
    env.service.schedule_download_batch_threadsafe = scheduled.add
    headers = csrf_headers(env)

    refused = env.client.post(
        f"/api/packages/{package_id}/download-batch",
        json={},
        headers={**headers, "Idempotency-Key": "retry-1"},
    )
    bad_flag = env.client.post(
        f"/api/packages/{package_id}/download-batch",
        json={"redownload": "yes"},
        headers={**headers, "Idempotency-Key": "retry-2"},
    )
    accepted = env.client.post(
        f"/api/packages/{package_id}/download-batch",
        json={"redownload": True},
        headers={**headers, "Idempotency-Key": "retry-3"},
    )

    assert refused.status_code == 409
    assert refused.get_json()["error_code"] == "redownload_required"
    assert bad_flag.status_code == 400
    assert accepted.status_code == 202
    assert scheduled == {accepted.get_json()["batch"]["id"]}


def test_package_file_outcome_is_recorded_and_survives_task_pruning(web_env):
    env = web_env
    library = ready_library(env)
    package_id = add_package(env, library, 10, "Season One", item_count=3)
    batch, _ = env.service.create_download_batch_result(
        library["id"], "season-one", package_ids=[package_id]
    )
    task_id = batch["task_id"]
    folder = Path(env.app.save_path) / "Season One"
    env.task_store.upsert_file(
        task_id, 10, status=FileStatus.UPLOADED, save_path=str(folder / "a.mp4")
    )
    env.task_store.upsert_file(
        task_id, 11, status=FileStatus.UPLOAD_FAILED, save_path=str(folder / "b.mp4")
    )
    env.task_store.upsert_file(task_id, 12, status=FileStatus.FAILED, save_path="")
    env.store.finish_download_batch_package(
        batch["id"], package_id, "completed_with_errors", last_error="download_failed"
    )

    env.service._record_package_file_outcome(task_id, batch["id"], package_id)
    env.task_store.remove_task(task_id)
    item = env.client.get(f"/api/packages?package_id={package_id}").get_json()["items"][0]

    assert item["last_saved_dir"] == "Season One"
    assert item["last_success_file_count"] == 1
    assert item["last_uploaded_file_count"] == 1
    assert item["last_failed_file_count"] == 2
    assert item["last_download_task_alive"] is False


def test_file_outcome_never_records_paths_outside_save_root(web_env, tmp_path):
    env = web_env
    library = ready_library(env)
    package_id = add_package(env, library, 10, "Elsewhere")
    batch, _ = env.service.create_download_batch_result(
        library["id"], "elsewhere", package_ids=[package_id]
    )
    env.task_store.upsert_file(
        batch["task_id"],
        10,
        status=FileStatus.DOWNLOADED,
        save_path=str(tmp_path / "outside" / "a.mp4"),
    )

    outcome = env.service._package_file_outcome(
        batch["task_id"], batch["id"], package_id
    )

    assert outcome == {
        "saved_dir": None,
        "success_file_count": 1,
        "uploaded_file_count": 0,
        "failed_file_count": 0,
    }


def test_backfill_only_touches_attempts_whose_task_still_exists(web_env):
    env = web_env
    library = ready_library(env)
    kept = add_package(env, library, 10, "Kept")
    pruned = add_package(env, library, 20, "Pruned")
    kept_batch = finish_attempt(env, library, kept, "completed")
    pruned_batch = finish_attempt(env, library, pruned, "completed")
    env.task_store.upsert_file(
        kept_batch["task_id"],
        10,
        status=FileStatus.UPLOADED,
        save_path=os.path.join(env.app.save_path, "Kept", "a.mp4"),
    )
    env.task_store.remove_task(pruned_batch["task_id"])

    first = env.service._backfill_package_file_outcomes()
    second = env.service._backfill_package_file_outcomes()

    assert first == 1
    assert second == 0
    missing = env.store.list_download_batch_packages_missing_files()
    assert [(row["batch_id"], row["package_id"]) for row in missing] == [
        (pruned_batch["id"], pruned)
    ]
    item = env.client.get(f"/api/packages?package_id={kept}").get_json()["items"][0]
    assert item["last_saved_dir"] == "Kept"


def test_recording_failure_is_logged_and_never_raises(web_env, caplog):
    env = web_env
    library = ready_library(env)
    package_id = add_package(env, library, 10, "Broken")
    batch = finish_attempt(env, library, package_id, "completed")

    def boom(*_args, **_kwargs):
        raise RuntimeError("disk gone")

    env.store.record_download_batch_package_files = boom
    with caplog.at_level("ERROR"):
        env.service._record_package_file_outcome(
            batch["task_id"], batch["id"], package_id
        )

    assert "Unable to record file outcome" in caplog.text


def test_existing_database_gains_outcome_columns_without_version_bump(web_env):
    env = web_env
    with env.store.connect() as connection:
        for column in sorted(OUTCOME_COLUMNS):
            connection.execute(
                f"ALTER TABLE channel_download_batch_packages DROP COLUMN {column}"
            )
        before = connection.execute("SELECT MAX(version) FROM schema_meta").fetchone()[0]

    env.store.initialize()
    env.store.initialize()

    with env.store.connect() as connection:
        columns = {
            row[1]
            for row in connection.execute(
                "PRAGMA table_info(channel_download_batch_packages)"
            )
        }
        after = connection.execute("SELECT MAX(version) FROM schema_meta").fetchone()[0]
    assert OUTCOME_COLUMNS <= columns
    assert after == before


def test_delivered_count_comes_from_completed_deliveries(web_env, tmp_path):
    env = web_env
    _, packages = seed_results(env)
    resource_store = ResourceBotStore(tmp_path / "resource_bot.sqlite3")
    resource_store.initialize()
    key = resource_store.create_activation_key(1)
    assert resource_store.redeem_activation_key(key, 200) is True
    resource_store.bind_channel(200, -1001, "Target", "target")
    for index, status in enumerate(("completed", "completed", "failed")):
        job, _ = resource_store.create_delivery_job(
            idempotency_key=f"job-{index}",
            user_id=200,
            package_id=packages["completed"],
            package_revision=1,
            target_chat_id=-1001,
            total_items=1,
        )
        with resource_store.connect() as connection:
            connection.execute(
                "UPDATE resource_delivery_jobs SET status = ? WHERE id = ?",
                (status, job["id"]),
            )
    env.app.resource_bot_store = resource_store
    try:
        item = env.client.get(
            f"/api/packages?package_id={packages['completed']}"
        ).get_json()["items"][0]
    finally:
        env.app.resource_bot_store = None

    assert resource_store.count_completed_deliveries([]) == {}
    assert item["delivered_count"] == 2


def test_task_store_cheap_lookups_do_not_expose_internal_state(tmp_path):
    store = TaskStateStore(storage_path=tmp_path / "tasks.sqlite3")
    store.create_task("old", source="web", task_type="channel_library", title="Old")
    store.upsert_file("old", 1, status=FileStatus.DOWNLOADED, save_path="/x/a.mp4")
    store.upsert_file("old", 2, status=FileStatus.FAILED)

    assert store.has_task("old") is True
    assert store.has_task("missing") is False
    files = store.get_files("old", [1, 3])
    assert set(files) == {"1"}
    files["1"].save_path = "mutated"
    assert store.get_files("old", [1])["1"].save_path == "/x/a.mp4"
    assert store.get_files("missing", [1]) == {}


def test_dashboard_include_parameter_appends_unlisted_task(web_env, monkeypatch):
    env = web_env
    store = env.web.get_task_store()
    store.create_task("pinned-old", source="web", task_type="channel_library", title="P")
    try:
        monkeypatch.setattr(
            env.web,
            "_task_dashboard_payload",
            lambda app=None, limit=100: {"tasks": [], "active_task_count": 0},
        )
        plain = env.client.get("/api/task-dashboard").get_json()
        pinned = env.client.get("/api/task-dashboard?include=pinned-old").get_json()
        unknown = env.client.get("/api/task-dashboard?include=nope").get_json()
    finally:
        store.remove_task("pinned-old")

    assert plain["tasks"] == []
    assert [task["task_id"] for task in pinned["tasks"]] == ["pinned-old"]
    assert unknown["tasks"] == []


def test_package_page_template_has_result_chain_contracts():
    html = INDEX_TEMPLATE.read_text(encoding="utf-8")

    for element_id in (
        "aggregate_result_counts",
        "aggregate_filter_package_id",
        "channel_stat_needs_action",
    ):
        assert html.count(f'id="{element_id}"') == 1
    assert '<option value="needs_action">需要处理</option>' in html
    assert '<option value="failed">失败</option>' not in html
    assert "result.download_result = status" in html
    assert "/api/packages/counts?" in html
    assert 'data-aggregate-mode="${action}"' in html
    assert "submit({redownload:true})" in html
    assert "data-open-task=" in html
    assert "data-open-package=" in html
    assert "data-open-channel=" in html
    assert "query.set('include', state.pinnedTaskId)" in html
    assert "function aggregateDestination(pkg)" in html
    # 定时刷新不再收起已展开的行。
    assert "if (!append) state.aggregate.expandedItems = {};" not in html
