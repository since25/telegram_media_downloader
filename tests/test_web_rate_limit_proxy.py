"""登录与 MCP 限流键：默认只认连接地址，配置可信代理层数后才读取 X-Forwarded-For。"""
from types import SimpleNamespace

import pytest
from flask import Flask

import module.web as web
from module import mcp_control
from module.web_auth import LoginAttemptLimiter

REMOTE_ADDR = "10.0.0.9"

CASES = [
    # (可信代理层数, X-Forwarded-For, 期望的限流键)
    (0, "1.1.1.1", REMOTE_ADDR),
    (0, None, REMOTE_ADDR),
    (1, "6.6.6.6, 1.1.1.1", "1.1.1.1"),
    (2, "6.6.6.6, 1.1.1.1, 2.2.2.2", "1.1.1.1"),
    (2, "1.1.1.1", REMOTE_ADDR),
    (1, None, REMOTE_ADDR),
]


class _RecordingLimiter(LoginAttemptLimiter):
    def __init__(self):
        super().__init__()
        self.keys = []

    def retry_after(self, key):
        self.keys.append(key)
        return super().retry_after(key)

    def record_failure(self, key):
        self.keys.append(key)
        return super().record_failure(key)


def _headers(forwarded_for):
    return {"X-Forwarded-For": forwarded_for} if forwarded_for else {}


@pytest.mark.parametrize("proxy_count,forwarded_for,expected", CASES)
def test_login_rate_limit_key(monkeypatch, proxy_count, forwarded_for, expected):
    limiter = _RecordingLimiter()
    monkeypatch.setattr(web, "_login_attempt_limiter", limiter)
    monkeypatch.setattr(
        web,
        "_current_app",
        SimpleNamespace(web_trusted_proxy_count=proxy_count),
    )
    client = web.get_flask_app().test_client()

    response = client.post(
        "/login",
        data={"password": ""},
        headers=_headers(forwarded_for),
        environ_base={"REMOTE_ADDR": REMOTE_ADDR},
    )

    assert response.status_code == 200
    assert set(limiter.keys) == {expected}


@pytest.mark.parametrize("proxy_count,forwarded_for,expected", CASES)
def test_mcp_rate_limit_key(
    tmp_path, monkeypatch, proxy_count, forwarded_for, expected
):
    flask_app = Flask(__name__)
    flask_app.config["TESTING"] = True
    app = SimpleNamespace(
        mcp_enabled=True,
        config_file=str(tmp_path / "config.yaml"),
        web_trusted_proxy_count=proxy_count,
    )
    monkeypatch.setenv("TMD_MCP_API_KEY", "test-key")
    monkeypatch.setattr(mcp_control, "_current_app", app, raising=False)
    limiter = _RecordingLimiter()
    monkeypatch.setattr(mcp_control, "_limiter", limiter)
    assert mcp_control.register_mcp_blueprint(flask_app, app) is True

    with flask_app.test_client() as client:
        response = client.get(
            "/api/mcp/ping",
            headers={"Authorization": "Bearer wrong", **_headers(forwarded_for)},
            environ_base={"REMOTE_ADDR": REMOTE_ADDR},
        )

    assert response.status_code == 401
    assert set(limiter.keys) == {expected}


def test_default_config_ignores_spoofed_forwarded_for_when_limiting_login(
    monkeypatch,
):
    """默认配置下轮换伪造的转发头不能绕过登录限流。"""
    monkeypatch.setattr(web, "_login_attempt_limiter", LoginAttemptLimiter())
    monkeypatch.setattr(web, "_current_app", SimpleNamespace())
    client = web.get_flask_app().test_client()

    codes = [
        client.post(
            "/login",
            data={"password": ""},
            headers={"X-Forwarded-For": f"203.0.113.{index}"},
            environ_base={"REMOTE_ADDR": REMOTE_ADDR},
        ).status_code
        for index in range(6)
    ]

    assert codes[-1] == 429
