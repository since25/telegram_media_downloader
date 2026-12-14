import pytest

from module.task_state import TaskStateStore, reset_task_store_for_tests


@pytest.fixture(autouse=True)
def isolated_process_task_store():
    """Give every test an explicit in-memory process task store."""

    previous_store = reset_task_store_for_tests(TaskStateStore())
    try:
        yield
    finally:
        reset_task_store_for_tests(previous_store)


def pytest_configure(config):
    """并行跑时，先在主进程把过滤器的语法表生成好。

    ply 导入时会写 module/parsetab.py；多个子进程同时生成会读到写了一半的文件。
    """

    if not hasattr(config, "workerinput"):
        from module.filter import Filter

        Filter()
