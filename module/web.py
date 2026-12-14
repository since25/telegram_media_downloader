"""web ui for media download"""

import copy
import hashlib
import hmac
import json
import logging
import os
import secrets
import shutil
import threading
import time
from dataclasses import dataclass
from datetime import timedelta
from functools import wraps
from pathlib import Path
from typing import Any, Optional

import psutil
from flask import (
    Flask,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_login import LoginManager, UserMixin, login_required, login_user, logout_user

import utils
from module.app import Application, TaskNode
from module.channel_library_store import (
    NoIncrementalItemsError,
    PackageExcludedError,
    PackageItemsChangedError,
    PackageFilter,
    RedownloadRequiredError,
    SQLITE_MAX_INTEGER,
)
from module.comment_workflow import (
    CommentNamingContext,
    NamingStrategy,
    PackageNamingContext,
    build_comment_workflow_request,
    build_message_package_workflow_request,
)
from module.download_stat import (
    DownloadState,
    add_active_task_node,
    clear_completed_download_result,
    get_active_task_nodes,
    get_download_result,
    get_download_state,
    get_total_download_speed,
    get_total_upload_speed,
    set_download_state,
)
from module.download_operations import (
    DownloadOperations,
    get_compatibility_operations,
)
from module.task_state import (
    TaskStatus,
    TaskTransitionError,
    WorkflowSnapshot,
    get_task_store,
)
from module.task_state import FileStatus, TERMINAL_TASK_STATUSES, mask_display_name
from module.telegram_activity import get_telegram_activity_gate
from module.web_commands import (
    WebCommandTimeout,
    submit_web_coroutine,
    wait_for_web_command,
)
from module.web_auth import LoginAttemptLimiter, WebAuthState, rate_limit_client_key
from module.mcp_control import register_mcp_blueprint
from module.web_server import WebServer
from utils.format import format_byte

log = logging.getLogger("werkzeug")
log.setLevel(logging.ERROR)
logger = logging.getLogger(__name__)

_flask_app = Flask(__name__)

_flask_app.secret_key = secrets.token_urlsafe(32)
_flask_app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    SESSION_REFRESH_EACH_REQUEST=False,
    MAX_CONTENT_LENGTH=1024 * 1024,
)
_login_manager = LoginManager()
_login_manager.login_view = "login"
_login_manager.init_app(_flask_app)


@_login_manager.unauthorized_handler
def _unauthorized():
    """数据接口回 401 JSON，页面请求仍跳登录页。"""

    if request.path.startswith(("/api/", "/get_")):
        return (
            jsonify({"error_code": "unauthorized", "message": "登录已过期"}),
            401,
        )
    return redirect(url_for(_login_manager.login_view, next=request.path))


_web_auth_state: Optional[WebAuthState] = None
_login_attempt_limiter = LoginAttemptLimiter()
_current_app: Optional[Application] = None
_download_operations: Optional[DownloadOperations] = None
_web_task_counter = 0
_pending_web_task_previews: dict[str, dict] = {}
_pending_web_prescans: dict[str, dict] = {}
_scanning_web_task_nodes: dict[str, TaskNode] = {}
_web_task_state_lock = threading.RLock()
WEB_AUTH_FILE_ENV = "TMD_WEB_AUTH_FILE"
WEB_AUTH_FILE_NAME = ".web_auth.json"
SUPPORTED_MEDIA_TYPES = ["audio", "photo", "video", "document", "voice", "video_note"]
PATH_PREFIX_OPTIONS = ["chat_title", "media_datetime", "media_type"]
NAME_PREFIX_OPTIONS = ["message_id", "file_name", "caption"]
FILE_FORMAT_TYPES = ["audio", "document", "video"]
WEB_PRESCAN_DEFAULT_MESSAGES = 2000
WEB_PRESCAN_MAX_MESSAGES = 10000
WEB_PRESCAN_DEFAULT_PACKAGES = 30
WEB_PRESCAN_MAX_PACKAGES = 100
WEB_PRESCAN_DEFAULT_BATCH_SIZE = 50
WEB_PRESCAN_MAX_BATCH_SIZE = 100
WEB_PRESCAN_BATCH_DELAY_SECONDS = 1
MAX_ITEMS_PER_BATCH = 2000
_active_web_prescan_task_id: Optional[str] = None
_prescan_lock = threading.RLock()


@dataclass(frozen=True)
class SettingsApplyResult:
    """Configured and active settings after one owner-loop update."""

    active_settings: dict
    configured_settings: dict
    restart_fields: tuple[str, ...]

    def to_dict(self) -> dict:
        return {
            "active_settings": self.active_settings,
            "configured_settings": self.configured_settings,
            "restart_required": bool(self.restart_fields),
            "restart_fields": list(self.restart_fields),
        }


CHANNEL_FILTER_FIELDS = frozenset(
    {
        "q",
        "date_from",
        "date_to",
        "message_id_min",
        "message_id_max",
        "media_count_min",
        "media_count_max",
        "size_min",
        "size_max",
        "include_unknown_size",
        "download_status",
        "download_result",
        "package_id",
    }
)


class _ChannelApiError(Exception):
    """Stable client-facing failure without raw exception details."""

    def __init__(self, status: int, error_code: str, message: str):
        super().__init__(error_code)
        self.status = status
        self.error_code = error_code
        self.message = message


class _SettingsValidationError(ValueError):
    """One Web-editable setting failed strict validation."""

    def __init__(self, field: str):
        super().__init__(field)
        self.field = field


class User(UserMixin):
    """Web Login User"""

    def __init__(self):
        self.sid = "root"

    @property
    def id(self):
        """ID"""
        return self.sid


@_login_manager.user_loader
def load_user(_):
    """
    Load a user object from the user ID.

    Returns:
        User: The user object.
    """
    return User()


def get_flask_app() -> Flask:
    """get flask app instance"""
    return _flask_app


def _get_download_operations() -> DownloadOperations:
    """Return explicitly bound operations or the legacy facade adapter."""

    return _download_operations or get_compatibility_operations()


@_flask_app.route("/healthz")
def healthz():
    """Return minimal process readiness without operational details."""

    runtime_health = getattr(_current_app, "runtime_health", None)
    if runtime_health is None or not runtime_health.is_ready:
        return jsonify({"status": "not_ready"}), 503
    return jsonify({"status": "ok"})


def _web_auth_file_path() -> Path:
    """Return the local auth file path."""

    configured_path = os.environ.get(WEB_AUTH_FILE_ENV)
    if configured_path:
        return Path(configured_path)
    return Path(os.path.abspath(".")) / WEB_AUTH_FILE_NAME


def _ensure_web_auth(app: Application) -> None:
    """Load the local verifier or migrate an existing plaintext auth file."""

    global _web_auth_state

    auth_file_path = _web_auth_file_path()
    _web_auth_state = WebAuthState.load_or_create(
        auth_file_path,
        app.web_login_secret,
    )
    if _web_auth_state.has_bootstrap_password:
        logger.warning("web auth initialized at %s", auth_file_path)

    _flask_app.secret_key = _web_auth_state.session_secret
    _flask_app.config.update(
        LOGIN_DISABLED=False,
        SESSION_COOKIE_SECURE=bool(app.web_secure_cookie),
    )


# pylint: disable = W0603
def init_web(
    app: Application,
    client=None,
    operations: Optional[DownloadOperations] = None,
) -> WebServer:
    """
    Set the value of the users variable.

    Args:
        users: The list of users to set.

    Returns:
        None.
    """
    global _current_app, _download_operations
    _current_app = app
    _download_operations = operations
    if client is not None:
        app.web_client = client
    _ensure_web_auth(app)
    get_flask_app().debug = bool(app.debug_web)
    register_mcp_blueprint(get_flask_app(), app)
    server = WebServer(get_flask_app(), app.web_host, app.web_port)
    server.start()
    return server


def _csrf_token() -> str:
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return token


def _require_csrf(function):
    """Require the session's synchronizer token on one mutating endpoint."""

    @wraps(function)
    def wrapped(*args, **kwargs):
        if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
            return function(*args, **kwargs)
        supplied = request.headers.get("X-CSRF-Token", "")
        expected = session.get("csrf_token")
        if not isinstance(expected, str) or not hmac.compare_digest(supplied, expected):
            return (
                jsonify(
                    {
                        "error_code": "csrf_failed",
                        "message": "CSRF token is missing or invalid",
                    }
                ),
                403,
            )
        return function(*args, **kwargs)

    wrapped._csrf_protected = True
    return wrapped


@_flask_app.route("/login", methods=["GET", "POST"])
def login():
    """
    Function to handle the login route.

    Parameters:
    - No parameters

    Returns:
    - If the request method is "POST" and the password matches the
      configured verifier, it returns a JSON response with a code of "1".
    - Otherwise, it returns a JSON response with a code of "0".
    - If the request method is not "POST", it returns the rendered "login.html" template.
    """
    if request.method == "POST":
        client_key = rate_limit_client_key(
            request, getattr(_current_app, "web_trusted_proxy_count", 0)
        )
        retry_after = _login_attempt_limiter.retry_after(client_key)
        if retry_after:
            response = jsonify({"code": "0"})
            response.status_code = 429
            response.headers["Retry-After"] = str(retry_after)
            return response

        web_login_form = {key: value for key, value in request.form.items() if value}

        if not web_login_form.get("password"):
            retry_after = _login_attempt_limiter.record_failure(client_key)
            response = jsonify({"code": "0"})
            if retry_after:
                response.status_code = 429
                response.headers["Retry-After"] = str(retry_after)
            return response

        password = web_login_form["password"]
        if _web_auth_state is not None and _web_auth_state.verify_password(password):
            try:
                _web_auth_state.consume_bootstrap_password()
            except OSError:
                logger.exception("failed to remove consumed Web bootstrap password")
                return jsonify({"code": "0"}), 503
            _login_attempt_limiter.record_success(client_key)
            user = User()
            login_user(user)
            session.permanent = True
            return jsonify({"code": "1"})

        retry_after = _login_attempt_limiter.record_failure(client_key)
        response = jsonify({"code": "0"})
        if retry_after:
            response.status_code = 429
            response.headers["Retry-After"] = str(retry_after)
        return response

    return render_template("login.html")


@_flask_app.route("/logout", methods=["POST"])
@login_required
@_require_csrf
def logout():
    """Log out current web user."""

    logout_user()
    return jsonify({"code": "1"})


@_flask_app.route("/")
@login_required
def index():
    """Index html"""
    return render_template(
        "index.html",
        version=utils.__version__,
        publishing_enabled=getattr(_current_app, "resource_bot_store", None)
        is not None,
        download_state=(
            "pause" if get_download_state() is DownloadState.Downloading else "continue"
        ),
    )


def _channel_error(status: int, error_code: str, message: str):
    return jsonify({"error_code": error_code, "message": message}), status


def _channel_api(function):
    """Map channel adapter failures to one safe JSON contract."""

    @wraps(function)
    def wrapped(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except _ChannelApiError as error:
            return _channel_error(error.status, error.error_code, error.message)
        except KeyError:
            return _channel_error(
                404, "not_found", "Requested channel object was not found"
            )
        except Exception:
            logger.exception("Channel library API operation failed")
            return _channel_error(
                503,
                "service_unavailable",
                "Channel library service is unavailable",
            )

    return wrapped


def _channel_service():
    service = getattr(_active_app(), "channel_library_service", None)
    if service is None:
        raise _ChannelApiError(
            503,
            "service_unavailable",
            "Channel library service is unavailable",
        )
    return service


def _resource_store():
    store = getattr(_active_app(), "resource_bot_store", None)
    if store is None:
        raise _ChannelApiError(
            410,
            "resource_delivery_disabled",
            "Resource delivery is disabled",
        )
    return store


def _invalid_request(message: str = "Request parameters are invalid") -> None:
    raise _ChannelApiError(400, "invalid_request", message)


def _require_query_fields(allowed_fields: frozenset[str] = frozenset()) -> None:
    if set(request.args) - allowed_fields:
        _invalid_request("Request contains unsupported query parameters")


def _require_no_body() -> None:
    if request.get_data(cache=True):
        _invalid_request("Request body is not supported")


def _require_empty_command_input() -> None:
    _require_query_fields()
    if not request.get_data(cache=True):
        return
    if request.get_json(silent=True) != {}:
        _invalid_request("Command does not accept JSON fields")


def _json_object(allowed_fields: frozenset[str]) -> dict:
    _require_query_fields()
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        _invalid_request("A JSON object is required")
    unknown = set(payload) - allowed_fields
    if unknown:
        _invalid_request("Request contains unsupported fields")
    return payload


def _json_int(
    value: Any,
    name: str,
    *,
    minimum: int = 0,
    maximum: int = SQLITE_MAX_INTEGER,
) -> int:
    if type(value) is not int or value < minimum or value > maximum:
        _invalid_request(f"{name} must be an integer in range")
    return value


def _query_int(
    name: str,
    default: Optional[int] = None,
    *,
    minimum: int = 0,
    maximum: int = SQLITE_MAX_INTEGER,
) -> Optional[int]:
    value = request.args.get(name)
    if value is None:
        return default
    if not value or not value.isascii() or not value.isdecimal():
        _invalid_request(f"{name} must be an integer in range")
    parsed = int(value)
    if parsed < minimum or parsed > maximum:
        _invalid_request(f"{name} must be an integer in range")
    return parsed


def _page_inputs() -> tuple[Optional[str], int]:
    cursor = request.args.get("cursor")
    if cursor == "":
        _invalid_request("cursor must not be empty")
    page_size = _query_int("page_size", 50, minimum=1, maximum=200)
    return cursor, int(page_size)


def _filter_from_mapping(
    values: Any,
    *,
    query: bool,
    extra_fields: frozenset[str] = frozenset(),
) -> PackageFilter:
    if query:
        unknown = (
            set(request.args)
            - CHANNEL_FILTER_FIELDS
            - {"cursor", "page_size"}
            - extra_fields
        )
        if unknown:
            _invalid_request("Request contains unsupported query parameters")
        getter = request.args.get
    else:
        _require_query_fields()
        if not isinstance(values, dict):
            _invalid_request("A JSON object is required")
        unknown = set(values) - CHANNEL_FILTER_FIELDS - extra_fields
        if unknown:
            _invalid_request("Request contains unsupported fields")
        getter = values.get

    text_values = {}
    for field_name in (
        "q",
        "date_from",
        "date_to",
        "download_status",
        "download_result",
    ):
        value = getter(field_name)
        if value is not None and not isinstance(value, str):
            _invalid_request(f"{field_name} must be a string")
        text_values[field_name] = value

    numeric_values = {}
    for field_name in (
        "message_id_min",
        "message_id_max",
        "media_count_min",
        "media_count_max",
        "size_min",
        "size_max",
        "package_id",
    ):
        if query:
            numeric_values[field_name] = _query_int(field_name)
        else:
            value = getter(field_name)
            numeric_values[field_name] = (
                None if value is None else _json_int(value, field_name)
            )

    include_unknown = getter("include_unknown_size")
    if query:
        if include_unknown is None:
            include_unknown = False
        elif include_unknown == "true":
            include_unknown = True
        elif include_unknown == "false":
            include_unknown = False
        else:
            _invalid_request("include_unknown_size must be true or false")
    elif include_unknown is None:
        include_unknown = False
    elif type(include_unknown) is not bool:
        _invalid_request("include_unknown_size must be a boolean")

    return PackageFilter(
        **text_values,
        **numeric_values,
        include_unknown_size=include_unknown,
    )


def _library_ids_from_query() -> list[int]:
    values = []
    for raw_value in request.args.getlist("library_ids"):
        values.extend(raw_value.split(","))
    result = []
    for value in values:
        value = value.strip()
        if not value or not value.isascii() or not value.isdecimal():
            _invalid_request("library_ids must contain positive integers")
        parsed = int(value)
        if parsed < 1 or parsed > SQLITE_MAX_INTEGER:
            _invalid_request("library_ids must contain positive integers")
        if parsed not in result:
            result.append(parsed)
    return result


def _library_ids_from_payload(payload: dict) -> list[int]:
    raw_values = payload.get("library_ids", [])
    if not isinstance(raw_values, list):
        _invalid_request("library_ids must be an array")
    return list(
        dict.fromkeys(
            _json_int(value, "library_ids", minimum=1) for value in raw_values
        )
    )


def _keyword_list(payload: dict, field_name: str) -> list[str]:
    values = payload.get(field_name, [])
    if not isinstance(values, list) or any(
        not isinstance(value, str) for value in values
    ):
        _invalid_request(f"{field_name} must be an array of strings")
    if any(len(value) > 200 for value in values):
        _invalid_request(f"{field_name} contains an overlong keyword")
    return values


def _save_keyword_monitor_group(group_id: Optional[int] = None):
    payload = _json_object(
        frozenset(
            {
                "name",
                "enabled",
                "required_keywords",
                "match_keywords",
                "blacklist_keywords",
            }
        )
    )
    name = payload.get("name")
    enabled = payload.get("enabled", True)
    if not isinstance(name, str) or not name.strip():
        _invalid_request("name must be a non-empty string")
    if type(enabled) is not bool:
        _invalid_request("enabled must be a boolean")
    service = _channel_service()
    try:
        group = service.store.save_keyword_monitor_group(
            name=name,
            enabled=enabled,
            required_keywords=_keyword_list(payload, "required_keywords"),
            match_keywords=_keyword_list(payload, "match_keywords"),
            blacklist_keywords=_keyword_list(payload, "blacklist_keywords"),
            group_id=group_id,
        )
        service.trigger_keyword_monitors()
        return group
    except ValueError as error:
        _invalid_request(str(error))


def _safe_scan(scan: Optional[dict]) -> Optional[dict]:
    if scan is None:
        return None
    result = dict(scan)
    had_error = bool(result.pop("last_error", None))
    if had_error or result.get("status") == "failed":
        result["error_code"] = "scan_failed"
        result["error_message"] = "The scan did not complete"
    scanned = max(0, int(result.get("scanned_id_count") or 0))
    if result.get("kind") in {"full", "incremental"}:
        start = max(1, int(result.get("start_message_id") or 1))
        snapshot = int(result.get("snapshot_max_message_id") or 0)
        total = max(0, snapshot - start + 1)
        fetched = int(result.get("fetched_through_message_id") or 0)
        covered = max(0, fetched - start + 1)
        result["progress_completed_id_count"] = min(total, max(scanned, covered))
        result["progress_total_id_count"] = total
    else:
        result["progress_completed_id_count"] = scanned
        result["progress_total_id_count"] = None
    return result


def _safe_overview(overview: dict) -> dict:
    result = dict(overview)
    result["library"] = dict(overview["library"])
    result["scan"] = _safe_scan(overview.get("scan"))
    failures = []
    for failure in overview.get("failures", []):
        safe_failure = dict(failure)
        safe_failure.pop("last_error", None)
        safe_failure["error_code"] = "scan_range_failed"
        failures.append(safe_failure)
    result["failures"] = failures
    return result


def _batch_summary(batch: dict) -> dict:
    """Return only batch-level fields; never the full package/item snapshot.

    A "download all" batch can hold tens of thousands of items, so serializing
    the whole snapshot into the HTTP response is a needless memory/transfer cost.
    """

    packages = batch.get("packages", [])
    return {
        "id": batch["id"],
        "task_id": batch["task_id"],
        "status": batch["status"],
        "dispatch_status": batch["dispatch_status"],
        "download_mode": (
            "items" if batch.get("item_scoped") else batch.get("download_mode", "full")
        ),
        "channel_title": batch["channel_title"],
        "package_count": len(packages),
        "item_count": sum(len(package.get("items", [])) for package in packages),
    }


@_flask_app.route("/api/csrf-token")
@login_required
@_channel_api
def csrf_token():
    """Return the current authenticated session's synchronizer token."""

    _require_query_fields()
    _require_no_body()
    return jsonify({"csrf_token": _csrf_token()})


def _resource_delivery_payload(job: dict, package: Optional[dict]) -> dict:
    package_data = package or {}
    return {
        "public_id": job["public_id"],
        "telegram_user_id": int(job["telegram_user_id"]),
        "package_id": int(job["package_id"]),
        "package_title": package_data.get("title") or f"资源包 #{job['package_id']}",
        "source_title": package_data.get("channel_title")
        or package_data.get("source_chat_title"),
        "target_chat_id": int(job["target_chat_id"]),
        "target_title": job.get("binding_title"),
        "target_username": job.get("binding_username"),
        "status": job["status"],
        "queue_position": job.get("queue_position"),
        "total_items": int(job["total_items"]),
        "downloaded_items": int(job["downloaded_items"]),
        "uploaded_items": int(job["uploaded_items"]),
        "download_speed": int(job.get("download_speed") or 0),
        "upload_speed": int(job.get("upload_speed") or 0),
        "error_code": job.get("error_code"),
        "error_summary": job.get("error_summary"),
        "created_at": job.get("created_at"),
        "started_at": job.get("started_at"),
        "updated_at": job.get("updated_at"),
        "finished_at": job.get("finished_at"),
    }


@_flask_app.route("/api/resource-deliveries")
@login_required
@_channel_api
def resource_deliveries():
    """Return one newest-first page of resource Bot delivery jobs."""

    _require_query_fields(frozenset({"page", "page_size"}))
    _require_no_body()
    if getattr(_active_app(), "resource_bot_store", None) is None:
        return jsonify(
            {
                "items": [],
                "page": 1,
                "page_size": 0,
                "total": 0,
                "summary": {},
                "disabled": True,
            }
        )
    page = _query_int("page", 1, minimum=1, maximum=100000)
    page_size = _query_int("page_size", 100, minimum=1, maximum=200)
    jobs, total = _resource_store().list_delivery_jobs(
        limit=int(page_size), offset=(int(page) - 1) * int(page_size)
    )
    channel_service = getattr(_active_app(), "channel_library_service", None)
    channel_store = (
        getattr(channel_service, "store", None) if channel_service is not None else None
    )
    package_cache = {}
    items = []
    for job in jobs:
        package_id = int(job["package_id"])
        if package_id not in package_cache:
            package_cache[package_id] = (
                channel_store.get_package(package_id)
                if channel_store is not None
                else None
            )
        items.append(_resource_delivery_payload(job, package_cache[package_id]))
    return jsonify(
        {
            "items": items,
            "page": int(page),
            "page_size": int(page_size),
            "total": total,
            "summary": _resource_store().delivery_job_summary(),
        }
    )


@_flask_app.route("/api/resource-deliveries/<public_id>/cancel", methods=["POST"])
@login_required
@_channel_api
@_require_csrf
def cancel_resource_delivery(public_id: str):
    """Cancel one queued resource delivery without touching active uploads."""

    _require_empty_command_input()
    try:
        job = _resource_store().cancel_queued_delivery_job(public_id)
    except ValueError:
        raise _ChannelApiError(
            409,
            "state_conflict",
            "Only queued resource deliveries can be cancelled",
        )
    return jsonify({"job": _resource_delivery_payload(job, None)})


@_flask_app.route("/api/resource-deliveries/<public_id>/clear", methods=["POST"])
@login_required
@_channel_api
@_require_csrf
def clear_resource_delivery(public_id: str):
    """Clear one terminal resource delivery from Web history."""

    _require_empty_command_input()
    try:
        cleared = _resource_store().clear_terminal_delivery_job(public_id)
    except ValueError:
        raise _ChannelApiError(
            409,
            "state_conflict",
            "Only terminal resource deliveries can be cleared",
        )
    return jsonify({"cleared": cleared, "public_id": public_id})


@_flask_app.route("/api/resource-deliveries/clear-terminal", methods=["POST"])
@login_required
@_channel_api
@_require_csrf
def clear_terminal_resource_deliveries():
    """Clear all completed, failed, and cancelled delivery history."""

    _require_empty_command_input()
    cleared = _resource_store().clear_terminal_delivery_jobs()
    return jsonify({"cleared": cleared})


@_flask_app.route("/api/channel-library-settings/incremental-scan", methods=["GET"])
@login_required
@_channel_api
def incremental_scan_settings():
    """Return the persisted global automatic incremental-scan schedule."""

    _require_query_fields()
    _require_no_body()
    return jsonify(_channel_service().get_incremental_scan_settings())


@_flask_app.route("/api/channel-library-settings/incremental-scan", methods=["PUT"])
@login_required
@_channel_api
@_require_csrf
def update_incremental_scan_settings():
    """Persist and hot-apply the global automatic incremental-scan schedule."""

    fields = frozenset({"enabled", "cron", "timezone"})
    payload = _json_object(fields)
    if set(payload) != fields:
        _invalid_request("enabled, cron, and timezone are required")
    enabled = payload["enabled"]
    expression = payload["cron"]
    timezone = payload["timezone"]
    if type(enabled) is not bool:
        _invalid_request("enabled must be a boolean")
    if not isinstance(expression, str):
        _invalid_request("cron must be a string")
    if not isinstance(timezone, str) or not timezone.strip():
        _invalid_request("timezone must be a non-empty string")
    try:
        future = _channel_service().submit_incremental_scan_settings_threadsafe(
            enabled, expression, timezone
        )
        settings = wait_for_web_command(future, timeout=10)
    except WebCommandTimeout:
        raise _ChannelApiError(
            503,
            "service_timeout",
            "Incremental scan settings are still being applied",
        )
    except ValueError:
        raise _ChannelApiError(
            400,
            "invalid_request",
            "Cron expression or timezone is invalid",
        )
    except RuntimeError:
        raise _ChannelApiError(
            503,
            "service_unavailable",
            "Channel library service is unavailable",
        )
    return jsonify(settings)


@_flask_app.route(
    "/api/channel-library-settings/incremental-scan/run", methods=["POST"]
)
@login_required
@_channel_api
@_require_csrf
def run_incremental_scan_now():
    """人工触发一次全频道增量清扫，与自动计划的开关和时间点无关。"""

    _require_empty_command_input()
    try:
        future = _channel_service().submit_incremental_sweep_threadsafe()
        result = wait_for_web_command(future, timeout=30)
    except WebCommandTimeout:
        # 频道多时清扫会超过 HTTP 等待上限，但服务循环仍在继续执行。
        return jsonify({"queued": None, "blocked": False, "pending": True}), 202
    except RuntimeError:
        raise _ChannelApiError(
            503,
            "service_unavailable",
            "Channel library service is unavailable",
        )
    return jsonify(
        {
            "queued": len(result["queued"]),
            "blocked": bool(result["blocked"]),
            "pending": False,
        }
    )


@_flask_app.route("/api/channel-libraries", methods=["GET"])
@login_required
@_channel_api
def channel_libraries():
    """List channel libraries with their latest persisted scan summary."""

    _require_query_fields(frozenset({"cursor", "page_size"}))
    _require_no_body()
    service = _channel_service()
    cursor, page_size = _page_inputs()
    try:
        page = service.store.list_libraries(cursor=cursor, limit=page_size)
    except (TypeError, ValueError):
        _invalid_request()
    items = []
    for library in page.items:
        overview = service.store.get_library_overview(
            int(library["id"]),
            include_keyword_distribution=False,
            include_resource_distribution=False,
        )
        if overview is None:
            continue
        safe = _safe_overview(overview)
        item = dict(safe.pop("library"))
        item.update(safe)
        items.append(item)
    return jsonify({"items": items, "next_cursor": page.next_cursor})


@_flask_app.route("/api/channel-libraries", methods=["POST"])
@login_required
@_channel_api
@_require_csrf
def create_channel_library():
    """Resolve one Telegram link on the owner loop and persist a full scan."""

    payload = _json_object(frozenset({"link", "scan_mode"}))
    link = payload.get("link")
    scan_mode = payload.get("scan_mode", "messages")
    if not isinstance(link, str) or not link.strip():
        _invalid_request("link must be a non-empty string")
    if scan_mode not in {"messages", "comments", "both"}:
        _invalid_request("scan_mode must be messages, comments, or both")
    service = _channel_service()
    try:
        future = (
            service.submit_library_link_threadsafe(link.strip())
            if scan_mode == "messages"
            else service.submit_library_link_threadsafe(link.strip(), scan_mode)
        )
        result = wait_for_web_command(future, timeout=30)
    except WebCommandTimeout:
        raise _ChannelApiError(
            503,
            "service_timeout",
            "Channel library command is still being processed",
        )
    except ValueError:
        raise _ChannelApiError(400, "invalid_link", "Telegram channel link is invalid")
    except RuntimeError:
        raise _ChannelApiError(
            503,
            "service_unavailable",
            "Channel library service is unavailable",
        )
    response = {
        "created": bool(result.created),
        "library": dict(result.library),
        "scan": _safe_scan(result.job),
    }
    return jsonify(response), 202 if result.created else 200


@_flask_app.route("/api/channel-libraries/<int:library_id>", methods=["GET"])
@login_required
@_channel_api
def channel_library_detail(library_id: int):
    """Return one channel library's persisted status and counts."""

    _require_query_fields()
    _require_no_body()
    overview = _channel_service().store.get_library_overview(library_id)
    if overview is None:
        raise KeyError(library_id)
    return jsonify(_safe_overview(overview))


@_flask_app.route("/api/channel-libraries/<int:library_id>", methods=["DELETE"])
@login_required
@_channel_api
@_require_csrf
def delete_channel_library(library_id: int):
    """Version-check and delete one inactive library index."""

    payload = _json_object(frozenset({"confirm_library_id", "library_version"}))
    confirm_library_id = _json_int(
        payload.get("confirm_library_id"), "confirm_library_id", minimum=1
    )
    if confirm_library_id != library_id:
        _invalid_request("confirm_library_id does not match the route")
    library_version = payload.get("library_version")
    if not isinstance(library_version, str) or not library_version:
        _invalid_request("library_version must be a non-empty string")
    try:
        deleted = _channel_service().store.delete_library(
            library_id, confirm_library_id, library_version
        )
    except ValueError:
        raise _ChannelApiError(
            409,
            "state_conflict",
            "Channel library changed or still has active work",
        )
    return jsonify({"deleted": True, "library_id": int(deleted["id"])})


@_flask_app.route("/api/channel-libraries/<int:library_id>/scans", methods=["POST"])
@login_required
@_channel_api
@_require_csrf
def create_channel_scan(library_id: int):
    """Queue an incremental, repair, or retry scan command."""

    payload = _json_object(frozenset({"mode", "failure_ids", "failed_job_id"}))
    mode = payload.get("mode")
    if mode not in {"incremental", "repair", "retry"}:
        _invalid_request("mode must be incremental, repair, or retry")
    service = _channel_service()
    try:
        if mode == "incremental":
            if set(payload) != {"mode"}:
                _invalid_request("incremental mode does not accept extra fields")
            future = service.submit_incremental_threadsafe(library_id)
            scan = wait_for_web_command(future, timeout=30)
        elif mode == "repair":
            if "failed_job_id" in payload:
                _invalid_request("repair mode does not accept failed_job_id")
            failure_ids = payload.get("failure_ids")
            if failure_ids is not None:
                if not isinstance(failure_ids, list):
                    _invalid_request("failure_ids must be an array")
                failure_ids = [
                    _json_int(value, "failure_ids", minimum=1) for value in failure_ids
                ]
            scan = service.queue_repair(library_id, failure_ids)
        else:
            if "failure_ids" in payload:
                _invalid_request("retry mode does not accept failure_ids")
            failed_job_id = _json_int(
                payload.get("failed_job_id"), "failed_job_id", minimum=1
            )
            scan = service.retry_failed_job(library_id, failed_job_id)
    except WebCommandTimeout:
        raise _ChannelApiError(
            503,
            "service_timeout",
            "Channel scan command is still being processed",
        )
    except ValueError:
        raise _ChannelApiError(
            409, "state_conflict", "Channel scan command is invalid for this state"
        )
    except RuntimeError:
        raise _ChannelApiError(
            503,
            "service_unavailable",
            "Channel library service is unavailable",
        )
    return jsonify({"scan": _safe_scan(scan)}), 202


def _control_channel_scan(job_id: int, action: str):
    _require_empty_command_input()
    service = _channel_service()
    operation = {
        "pause": service.pause,
        "resume": service.resume,
        "stop": service.stop_job,
    }[action]
    try:
        scan = operation(job_id)
    except ValueError:
        raise _ChannelApiError(
            409, "state_conflict", "Scan control is invalid for this state"
        )
    return jsonify({"scan": _safe_scan(scan)})


@_flask_app.route("/api/channel-scans/<int:job_id>/pause", methods=["POST"])
@login_required
@_channel_api
@_require_csrf
def pause_channel_scan(job_id: int):
    return _control_channel_scan(job_id, "pause")


@_flask_app.route("/api/channel-scans/<int:job_id>/resume", methods=["POST"])
@login_required
@_channel_api
@_require_csrf
def resume_channel_scan(job_id: int):
    return _control_channel_scan(job_id, "resume")


@_flask_app.route("/api/channel-scans/<int:job_id>/stop", methods=["POST"])
@login_required
@_channel_api
@_require_csrf
def stop_channel_scan(job_id: int):
    return _control_channel_scan(job_id, "stop")


@_flask_app.route("/api/channel-libraries/<int:library_id>/packages")
@login_required
@_channel_api
def channel_packages(library_id: int):
    """Return one filtered keyset page of channel packages."""

    _require_no_body()
    cursor, page_size = _page_inputs()
    package_filter = _filter_from_mapping(request.args, query=True)
    service = _channel_service()
    try:
        page = service.store.list_packages(
            library_id, package_filter, cursor=cursor, limit=page_size
        )
    except (TypeError, ValueError):
        _invalid_request()
    return jsonify(
        {
            "items": page.items,
            "next_cursor": page.next_cursor,
            "library_revision": page.library_revision,
        }
    )


@_flask_app.route("/api/packages")
@login_required
@_channel_api
def aggregate_packages():
    """Return one filtered package page across all or selected channels."""

    _require_no_body()
    cursor, page_size = _page_inputs()
    library_ids = _library_ids_from_query()
    package_filter = _filter_from_mapping(
        request.args, query=True, extra_fields=frozenset({"library_ids"})
    )
    try:
        page = _channel_service().store.list_packages_aggregate(
            library_ids, package_filter, cursor=cursor, limit=page_size
        )
    except (TypeError, ValueError):
        _invalid_request()
    # 任务历史只保留最近若干条；页面据此决定任务号能不能点。
    task_store = _channel_service().task_store
    for item in page.items:
        task_id = item.get("last_download_task_id")
        item["last_download_task_alive"] = bool(task_id) and task_store.has_task(
            task_id
        )
    resource_store = getattr(_active_app(), "resource_bot_store", None)
    delivered = (
        resource_store.count_completed_deliveries(
            [int(item["id"]) for item in page.items]
        )
        if resource_store is not None
        else {}
    )
    excluded_ids = set(_channel_service().store.excluded_among(page.items))
    for item in page.items:
        item["delivered_count"] = delivered.get(int(item["id"]), 0)
        item["excluded"] = int(item["id"]) in excluded_ids
    return jsonify({"items": page.items, "next_cursor": page.next_cursor})


@_flask_app.route("/api/packages/counts")
@login_required
@_channel_api
def aggregate_package_counts():
    """Return package counts per fine-grained download result."""

    _require_no_body()
    library_ids = _library_ids_from_query()
    package_filter = _filter_from_mapping(
        request.args, query=True, extra_fields=frozenset({"library_ids"})
    )
    try:
        counts = _channel_service().store.count_packages_by_result(
            library_ids, package_filter
        )
    except (TypeError, ValueError):
        _invalid_request()
    return jsonify(counts)


@_flask_app.route("/api/packages/<int:package_id>/items")
@login_required
@_channel_api
def aggregate_package_items(package_id: int):
    """Return one aggregate package's source media metadata."""

    _require_no_body()
    cursor, page_size = _page_inputs()
    _require_query_fields(frozenset({"cursor", "page_size"}))
    try:
        page = _channel_service().store.list_package_items_aggregate(
            package_id, cursor=cursor, limit=page_size
        )
    except (TypeError, ValueError):
        _invalid_request()
    hide_file_name = bool(getattr(_active_app(), "hide_file_name", False))
    items = []
    for item in page.items:
        safe_item = dict(item)
        safe_item["file_name"] = mask_display_name(
            safe_item.get("file_name"), hide_file_name
        )
        items.append(safe_item)
    return jsonify({"items": items, "next_cursor": page.next_cursor})


@_flask_app.route("/api/packages/<int:package_id>/selection", methods=["PUT"])
@login_required
@_channel_api
@_require_csrf
def set_aggregate_package_selection(package_id: int):
    payload = _json_object(frozenset({"selected"}))
    selected = payload.get("selected")
    if type(selected) is not bool:
        _invalid_request("selected must be a boolean")
    try:
        result = _channel_service().store.set_package_selected_aggregate(
            package_id, selected
        )
    except ValueError:
        raise _ChannelApiError(
            409, "state_conflict", "Package cannot be selected in its current state"
        )
    return jsonify({"selection": result})


@_flask_app.route("/api/packages/<int:package_id>/download-batch", methods=["POST"])
@login_required
@_channel_api
@_require_csrf
def create_aggregate_package_download_batch(package_id: int):
    """Persist and schedule one exact aggregate package without changing selection."""

    payload = request.get_json(silent=True)
    if payload is None:
        payload = {}
    if not isinstance(payload, dict) or set(payload) - {
        "mode",
        "redownload",
        "message_ids",
    }:
        _invalid_request()
    mode = payload.get("mode", "full")
    if mode not in {"full", "incremental", "items"}:
        _invalid_request("mode must be full, incremental or items")
    message_ids = payload.get("message_ids")
    if mode == "items":
        if (
            not isinstance(message_ids, list)
            or not 1 <= len(message_ids) <= MAX_ITEMS_PER_BATCH
            or any(type(value) is not int for value in message_ids)
        ):
            _invalid_request(
                f"message_ids must list 1 to {MAX_ITEMS_PER_BATCH} integers"
            )
    elif "message_ids" in payload:
        _invalid_request("message_ids requires items mode")
    redownload = payload.get("redownload", False)
    if type(redownload) is not bool:
        _invalid_request("redownload must be a boolean")
    idempotency_key = request.headers.get("Idempotency-Key", "").strip()
    if not idempotency_key or len(idempotency_key) > 160:
        _invalid_request("Idempotency-Key is required")
    service = _channel_service()
    package = service.store.get_package(package_id)
    if package is None:
        raise KeyError(f"Channel package {package_id} does not exist")
    try:
        batch, created = service.create_download_batch_result(
            int(package["library_id"]),
            idempotency_key,
            redownload=redownload or mode != "full",
            download_mode=mode,
            package_ids=[package_id],
            item_message_ids=message_ids,
        )
    except PackageItemsChangedError:
        raise _ChannelApiError(
            409,
            "items_changed",
            "Package no longer contains every requested message",
        )
    except RedownloadRequiredError:
        raise _ChannelApiError(
            409,
            "redownload_required",
            "Package requires explicit redownload confirmation",
        )
    except NoIncrementalItemsError:
        return jsonify({"batch": None, "created": False, "reason": "no_new_items", "mode": mode}), 200
    except PackageExcludedError as error:
        raise _ChannelApiError(
            409,
            "package_excluded",
            "Packages marked as not wanted cannot be downloaded: "
            + ",".join(str(value) for value in error.package_ids),
        )
    except ValueError:
        raise _ChannelApiError(
            409,
            "state_conflict",
            "Package cannot be downloaded in its current state",
        )
    try:
        service.schedule_download_batch_threadsafe(int(batch["id"]))
    except RuntimeError:
        raise _ChannelApiError(
            503,
            "service_unavailable",
            "Download batch was persisted and will resume when service is available",
        )
    return jsonify({"batch": _batch_summary(batch), "created": created}), (
        202 if created else 200
    )


@_flask_app.route("/api/download-overview")
@login_required
@_channel_api
def download_overview():
    """近 24 小时和近 7 天的资源包下载统计。"""

    _require_query_fields()
    _require_no_body()
    store = _channel_service().store
    now = time.time()
    return jsonify(
        {
            "24h": store.get_download_overview(now - 86400),
            "7d": store.get_download_overview(now - 7 * 86400),
        }
    )


@_flask_app.route("/api/download-batches/<int:batch_id>/results")
@login_required
@_channel_api
def download_batch_results(batch_id: int):
    """Return per-file outcomes of one download batch."""

    _require_no_body()
    _require_query_fields()
    results = _channel_service().store.get_download_batch_results(batch_id)
    if results is None:
        raise KeyError(f"Download batch {batch_id} does not exist")
    return jsonify(results)


@_flask_app.route("/api/packages/selection/select-filtered", methods=["POST"])
@login_required
@_channel_api
@_require_csrf
def select_filtered_aggregate_packages():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        _invalid_request("A JSON object is required")
    library_ids = _library_ids_from_payload(payload)
    package_filter = _filter_from_mapping(
        payload, query=False, extra_fields=frozenset({"library_ids"})
    )
    try:
        result = _channel_service().store.select_filtered_aggregate(
            library_ids, package_filter
        )
    except (TypeError, ValueError):
        _invalid_request()
    return jsonify(result)


@_flask_app.route("/api/packages/selection/clear", methods=["POST"])
@login_required
@_channel_api
@_require_csrf
def clear_aggregate_selection():
    payload = _json_object(frozenset({"library_ids"}))
    library_ids = _library_ids_from_payload(payload)
    cleared = _channel_service().store.clear_selection_aggregate(library_ids)
    return jsonify({"cleared_count": cleared})


@_flask_app.route("/api/packages/cleanup-invalid", methods=["POST"])
@login_required
@_channel_api
@_require_csrf
def cleanup_invalid_aggregate_packages():
    """Remove unavailable package candidates while preserving active history."""

    payload = _json_object(frozenset({"library_ids"}))
    library_ids = _library_ids_from_payload(payload)
    result = _channel_service().store.cleanup_invalid_packages(library_ids)
    return jsonify(result)


@_flask_app.route("/api/packages/selection")
@login_required
@_channel_api
def aggregate_selection_summary():
    _require_no_body()
    _require_query_fields(frozenset({"library_ids"}))
    library_ids = _library_ids_from_query()
    return jsonify(_channel_service().store.selection_summary_aggregate(library_ids))


@_flask_app.route("/api/packages/download-batches", methods=["POST"])
@login_required
@_channel_api
@_require_csrf
def create_aggregate_download_batches():
    """Fan one aggregate selection out into source-channel download batches."""

    payload = _json_object(frozenset({"redownload"}))
    redownload = payload.get("redownload", False)
    if type(redownload) is not bool:
        _invalid_request("redownload must be a boolean")
    idempotency_key = request.headers.get("Idempotency-Key", "").strip()
    if not idempotency_key or len(idempotency_key) > 160:
        _invalid_request("Idempotency-Key is required")
    service = _channel_service()
    aggregate_prefix = f"{idempotency_key}:library:"
    existing_batches = service.store.list_download_batches_by_idempotency_prefix(
        aggregate_prefix
    )
    if existing_batches:
        for batch in existing_batches:
            service.schedule_download_batch_threadsafe(int(batch["id"]))
        return jsonify(
            {
                "batches": [_batch_summary(batch) for batch in existing_batches],
                "created": False,
            }
        )
    summary = service.store.selection_summary_aggregate()
    if int(summary["selected_count"]) == 0:
        raise _ChannelApiError(409, "state_conflict", "No packages are selected")
    if summary["requires_redownload"] and not redownload:
        raise _ChannelApiError(
            409,
            "redownload_required",
            "Selected packages require explicit redownload confirmation",
        )
    batches = []
    any_created = False
    try:
        for group in service.store.selected_download_groups():
            library_id = int(group["library_id"])
            source_chat_id = int(group["source_chat_id"])
            batch, created = service.create_download_batch_result(
                library_id,
                f"{idempotency_key}:library:{library_id}:source:{source_chat_id}",
                redownload=redownload,
                package_ids=group["package_ids"],
            )
            service.schedule_download_batch_threadsafe(int(batch["id"]))
            batches.append(_batch_summary(batch))
            any_created = any_created or created
        service.store.clear_selection_aggregate()
    except RedownloadRequiredError:
        raise _ChannelApiError(
            409,
            "redownload_required",
            "Selected packages require explicit redownload confirmation",
        )
    except PackageExcludedError as error:
        raise _ChannelApiError(
            409,
            "package_excluded",
            "Packages marked as not wanted cannot be downloaded: "
            + ",".join(str(value) for value in error.package_ids),
        )
    except ValueError:
        raise _ChannelApiError(
            409,
            "state_conflict",
            "Selected packages cannot be downloaded in their current state",
        )
    except RuntimeError:
        raise _ChannelApiError(
            503,
            "service_unavailable",
            "Download batches were persisted and will resume when service is available",
        )
    return jsonify({"batches": batches, "created": any_created}), (
        202 if any_created else 200
    )


@_flask_app.route(
    "/api/channel-libraries/<int:library_id>/packages/<int:package_id>/items"
)
@login_required
@_channel_api
def channel_package_items(library_id: int, package_id: int):
    """Return one keyset page of package media metadata."""

    _require_no_body()
    cursor, page_size = _page_inputs()
    if set(request.args) - {"cursor", "page_size"}:
        _invalid_request("Request contains unsupported query parameters")
    service = _channel_service()
    try:
        page = service.store.list_package_items(
            library_id, package_id, cursor=cursor, limit=page_size
        )
    except (TypeError, ValueError):
        _invalid_request()
    hide_file_name = bool(getattr(_active_app(), "hide_file_name", False))
    items = []
    for item in page.items:
        safe_item = dict(item)
        safe_item["file_name"] = mask_display_name(
            safe_item.get("file_name"), hide_file_name
        )
        items.append(safe_item)
    return jsonify(
        {
            "items": items,
            "next_cursor": page.next_cursor,
            "library_revision": page.library_revision,
        }
    )


@_flask_app.route(
    "/api/channel-libraries/<int:library_id>/selection/packages/<int:package_id>",
    methods=["PUT"],
)
@login_required
@_channel_api
@_require_csrf
def set_channel_package_selection(library_id: int, package_id: int):
    payload = _json_object(frozenset({"selected"}))
    selected = payload.get("selected")
    if type(selected) is not bool:
        _invalid_request("selected must be a boolean")
    try:
        result = _channel_service().store.set_package_selected(
            library_id, package_id, selected
        )
    except ValueError:
        raise _ChannelApiError(
            409, "state_conflict", "Package cannot be selected in its current state"
        )
    return jsonify({"selection": result})


@_flask_app.route(
    "/api/channel-libraries/<int:library_id>/selection/select-filtered",
    methods=["POST"],
)
@login_required
@_channel_api
@_require_csrf
def select_filtered_channel_packages(library_id: int):
    payload = request.get_json(silent=True)
    package_filter = _filter_from_mapping(payload, query=False)
    try:
        result = _channel_service().store.select_filtered(library_id, package_filter)
    except (TypeError, ValueError):
        _invalid_request()
    return jsonify(result)


@_flask_app.route(
    "/api/channel-libraries/<int:library_id>/selection/clear", methods=["POST"]
)
@login_required
@_channel_api
@_require_csrf
def clear_channel_selection(library_id: int):
    _require_empty_command_input()
    cleared = _channel_service().store.clear_selection(library_id)
    return jsonify({"cleared_count": cleared})


@_flask_app.route("/api/channel-libraries/<int:library_id>/selection")
@login_required
@_channel_api
def channel_selection_summary(library_id: int):
    _require_query_fields()
    _require_no_body()
    return jsonify(_channel_service().store.selection_summary(library_id))


@_flask_app.route(
    "/api/channel-libraries/<int:library_id>/download-batches", methods=["POST"]
)
@login_required
@_channel_api
@_require_csrf
def create_channel_download_batch(library_id: int):
    """Persist and owner-loop schedule the current channel selection."""

    payload = _json_object(frozenset({"redownload"}))
    redownload = payload.get("redownload", False)
    if type(redownload) is not bool:
        _invalid_request("redownload must be a boolean")
    idempotency_key = request.headers.get("Idempotency-Key", "")
    if not idempotency_key.strip() or len(idempotency_key) > 200:
        _invalid_request("Idempotency-Key is required")
    idempotency_key = idempotency_key.strip()
    service = _channel_service()
    try:
        batch, created = service.create_download_batch_result(
            library_id, idempotency_key, redownload=redownload
        )
    except RedownloadRequiredError:
        raise _ChannelApiError(
            409,
            "redownload_required",
            "Selected packages require explicit redownload confirmation",
        )
    except PackageExcludedError as error:
        raise _ChannelApiError(
            409,
            "package_excluded",
            "Packages marked as not wanted cannot be downloaded: "
            + ",".join(str(value) for value in error.package_ids),
        )
    except ValueError:
        raise _ChannelApiError(
            409,
            "state_conflict",
            "Selected packages cannot be downloaded in their current state",
        )
    try:
        service.schedule_download_batch_threadsafe(int(batch["id"]))
    except RuntimeError:
        raise _ChannelApiError(
            503,
            "service_unavailable",
            "Download batch was persisted and will resume when service is available",
        )
    return jsonify({"batch": _batch_summary(batch), "created": created}), (
        202 if created else 200
    )


COVER_BATCH_MAX_IDS = 500


def _cover_response(cover: dict):
    image = cover["image"]
    response = make_response(image)
    response.headers["Content-Type"] = cover["mime_type"] or "image/jpeg"
    response.headers["Cache-Control"] = "private, max-age=86400"
    response.headers["ETag"] = f'"{hashlib.sha1(image).hexdigest()}"'
    response.headers["X-Cover-Source"] = "rn"
    return response.make_conditional(request)


def _cover_not_found(reason: str):
    return (
        jsonify(
            {
                "error_code": "cover_not_found",
                "message": "No cover is available for this package",
                "reason": reason,
            }
        ),
        404,
    )


@_flask_app.route("/api/packages/<int:package_id>/cover")
@login_required
@_channel_api
def package_cover(package_id: int):
    """Return the stored Telegram thumbnail of a package, or 404 with a reason."""

    _require_query_fields()
    _require_no_body()
    cover = _channel_service().store.get_package_cover(package_id)
    if not cover["available"]:
        return _cover_not_found(cover["reason"])
    return _cover_response(cover)


@_flask_app.route("/api/packages/covers")
@login_required
@_channel_api
def package_covers_availability():
    """Tell which of the given packages have a stored cover (no image bytes)."""

    _require_query_fields(frozenset({"ids"}))
    _require_no_body()
    raw = request.args.get("ids", "")
    try:
        ids = [int(part) for part in raw.split(",") if part.strip()]
    except ValueError:
        _invalid_request("ids must be comma-separated integers")
    if not ids or len(ids) > COVER_BATCH_MAX_IDS:
        _invalid_request(f"ids must list 1 to {COVER_BATCH_MAX_IDS} package ids")
    result = _channel_service().store.cover_availability(ids)
    return jsonify({"items": {str(key): value for key, value in result.items()}})


@_flask_app.route("/api/package-covers/by-folder")
@login_required
@_channel_api
def package_cover_by_folder():
    """Return the cover of the newest package whose RN folder name matches."""

    _require_query_fields(frozenset({"folder"}))
    _require_no_body()
    folder = request.args.get("folder", "").strip()
    if not folder or len(folder) > 300:
        _invalid_request("folder is required")
    found = _channel_service().store.find_package_covers_by_folder(folder)
    if not found:
        return _cover_not_found("package_missing")
    for entry in found:
        if entry["available"]:
            response = _cover_response(entry)
            response.headers["X-Package-Id"] = str(entry["package_id"])
            return response
    return _cover_not_found(found[0]["reason"])


@_flask_app.route("/api/package-covers/stats")
@login_required
@_channel_api
def package_cover_stats():
    _require_query_fields()
    _require_no_body()
    return jsonify(_channel_service().store.cover_stats())


@_flask_app.route("/api/package-covers/backfill", methods=["POST"])
@login_required
@_channel_api
@_require_csrf
def package_cover_backfill():
    """Start a background pass that fetches every missing package cover."""

    _require_empty_command_input()
    try:
        started = _channel_service().backfill_package_covers_threadsafe()
    except RuntimeError:
        raise _ChannelApiError(
            503, "service_unavailable", "Channel library service is unavailable"
        )
    return jsonify({"started": started}), 202


@_flask_app.route("/api/package-exclusions", methods=["GET"])
@login_required
@_channel_api
def package_exclusions_list():
    _require_query_fields()
    _require_no_body()
    items = _channel_service().store.list_package_exclusions()
    return jsonify({"items": items, "count": len(items)})


@_flask_app.route("/api/package-exclusions", methods=["PUT"])
@login_required
@_channel_api
@_require_csrf
def package_exclusions_replace():
    """Replace one source's whole not-wanted list (idempotent; empty clears)."""

    payload = _json_object(frozenset({"source", "folders", "package_ids"}))
    source = payload.get("source")
    folders = payload.get("folders", [])
    package_ids = payload.get("package_ids", [])
    if not isinstance(source, str) or not source.strip():
        _invalid_request("source is required")
    if not isinstance(folders, list) or any(not isinstance(v, str) for v in folders):
        _invalid_request("folders must be a list of strings")
    if not isinstance(package_ids, list) or any(
        type(v) is not int or v < 0 for v in package_ids
    ):
        _invalid_request("package_ids must be a list of integers")
    try:
        result = _channel_service().store.replace_package_exclusions(
            source, folders, package_ids
        )
    except ValueError as error:
        _invalid_request(str(error))
    return jsonify(result)


@_flask_app.route("/api/keyword-monitor-groups", methods=["GET"])
@login_required
@_channel_api
def keyword_monitor_groups():
    _require_query_fields()
    _require_no_body()
    return jsonify({"items": _channel_service().store.list_keyword_monitor_groups()})


@_flask_app.route("/api/keyword-monitor-groups", methods=["POST"])
@login_required
@_channel_api
@_require_csrf
def create_keyword_monitor_group():
    return jsonify({"group": _save_keyword_monitor_group()}), 201


@_flask_app.route("/api/keyword-monitor-groups/<int:group_id>", methods=["GET"])
@login_required
@_channel_api
def keyword_monitor_group(group_id: int):
    _require_query_fields()
    _require_no_body()
    group = _channel_service().store.get_keyword_monitor_group(group_id)
    if group is None:
        raise KeyError(group_id)
    return jsonify({"group": group})


@_flask_app.route("/api/keyword-monitor-groups/<int:group_id>", methods=["PUT"])
@login_required
@_channel_api
@_require_csrf
def update_keyword_monitor_group(group_id: int):
    return jsonify({"group": _save_keyword_monitor_group(group_id)})


@_flask_app.route("/api/keyword-monitor-groups/<int:group_id>", methods=["DELETE"])
@login_required
@_channel_api
@_require_csrf
def delete_keyword_monitor_group(group_id: int):
    _require_empty_command_input()
    if not _channel_service().store.delete_keyword_monitor_group(group_id):
        raise KeyError(group_id)
    return jsonify({"deleted": True, "group_id": group_id})


@_flask_app.route("/api/keyword-monitor-groups/<int:group_id>/history")
@login_required
@_channel_api
def keyword_monitor_history(group_id: int):
    _require_no_body()
    _require_query_fields(frozenset({"cursor", "page_size"}))
    cursor, page_size = _page_inputs()
    service = _channel_service()
    try:
        page = service.store.list_keyword_monitor_history(
            group_id, cursor=cursor, limit=page_size
        )
    except (TypeError, ValueError):
        _invalid_request()
    items = []
    for value in page.items:
        item = dict(value)
        task = service.task_store.get_task(item["task_id"])
        if task is not None:
            snapshot = task.to_dict()
            item["progress"] = {
                key: snapshot[key]
                for key in (
                    "status",
                    "total_count",
                    "success_count",
                    "failed_count",
                    "skipped_count",
                    "upload_success_count",
                    "updated_at",
                )
            }
        else:
            item["progress"] = None
        items.append(item)
    return jsonify(
        {
            "items": items,
            "next_cursor": page.next_cursor,
            "summary": service.store.get_keyword_monitor_summary(group_id),
        }
    )


@_flask_app.route(
    "/api/keyword-monitor-groups/<int:group_id>/retry-failures",
    methods=["POST"],
)
@login_required
@_channel_api
@_require_csrf
def retry_keyword_monitor_failures(group_id: int):
    """Requeue every currently recoverable failure in one monitor group."""

    _require_empty_command_input()
    service = _channel_service()
    try:
        result = wait_for_web_command(
            service.retry_keyword_monitor_failures_threadsafe(group_id),
            timeout=5,
        )
    except WebCommandTimeout:
        raise _ChannelApiError(503, "service_unavailable", "Retry scheduling timed out")
    except RuntimeError:
        raise _ChannelApiError(
            503, "service_unavailable", "Channel service is unavailable"
        )
    if result["scheduled_count"] <= 0:
        raise _ChannelApiError(
            409, "state_conflict", "No recoverable failures are available"
        )
    return jsonify({"ok": True, **result}), 202


@_flask_app.route("/get_download_status")
@login_required
def get_download_speed():
    """Get download speed"""
    return jsonify(
        {
            "download_speed": format_byte(get_total_download_speed()) + "/s",
            "upload_speed": "0.00 B/s",
        }
    )


@_flask_app.route("/api/system")
@login_required
def system_metrics():
    """Return CPU / memory / disk / throughput for the monitor card."""
    from module.file_cleanup import collect_storage_metrics

    app = _active_app()
    save_path = getattr(app, "save_path", None) or "/"
    try:
        usage = shutil.disk_usage(save_path)
    except OSError:
        usage = shutil.disk_usage("/")
    vmem = psutil.virtual_memory()
    return jsonify(
        {
            "cpu_percent": round(psutil.cpu_percent(interval=None), 1),
            "mem_used": int(vmem.total - vmem.available),
            "mem_total": int(vmem.total),
            "disk_used": int(usage.used),
            "disk_total": int(usage.total),
            "disk_free": int(usage.free),
            "download_speed": format_byte(get_total_download_speed()) + "/s",
            "upload_speed": format_byte(get_total_upload_speed()) + "/s",
            **collect_storage_metrics(app),
        }
    )


@_flask_app.route("/set_download_state", methods=["POST"])
@login_required
@_require_csrf
def web_set_download_state():
    """Set download state"""
    state = request.args.get("state")
    try:
        result = wait_for_web_command(
            submit_web_coroutine(
                getattr(_active_app(), "loop", None),
                _set_download_state_owned(state),
            ),
            timeout=1,
        )
    except WebCommandTimeout:
        return jsonify({"ok": False, "error": "state change timed out"}), 503
    except RuntimeError:
        return jsonify({"ok": False, "error": "service unavailable"}), 503
    return result


async def _set_download_state_owned(state: Optional[str]) -> Optional[str]:
    """Apply pause/resume state on the application owner loop."""

    if state == "continue" and get_download_state() is DownloadState.StopDownload:
        set_download_state(DownloadState.Downloading)
        return "pause"

    if state == "pause" and get_download_state() is DownloadState.Downloading:
        set_download_state(DownloadState.StopDownload)
        return "continue"

    return state


@_flask_app.route("/get_app_version")
@login_required
def get_app_version():
    """Get telegram_media_downloader version"""
    return utils.__version__


@_flask_app.route("/get_download_list")
@login_required
def get_download_list():
    """get download list"""
    if request.args.get("already_down") is None:
        return "[]"

    already_down = request.args.get("already_down") == "true"

    result = []
    download_result = get_download_result()
    for (task_id, chat_id, message_id), value in download_result.items():
        is_already_down = value["down_byte"] == value["total_size"]

        if already_down != is_already_down:
            continue

        download_speed = format_byte(value["download_speed"]) + "/s"
        total_size = value["total_size"] or 1
        result.append(
            {
                "task_id": task_id,
                "chat": chat_id,
                "id": message_id,
                "filename": os.path.basename(value["file_name"]),
                "total_size": format_byte(value["total_size"]),
                "download_progress": round(value["down_byte"] / total_size * 100, 1),
                "download_speed": download_speed,
                "save_path": value["file_name"].replace("\\", "/"),
            }
        )

    return jsonify(result)


@_flask_app.route("/clear_download_list", methods=["POST"])
@login_required
@_require_csrf
def clear_download_list():
    """Remove completed entries from the Files page download cache."""
    cleared = clear_completed_download_result()
    return jsonify({"ok": True, "cleared": cleared})


@_flask_app.route("/get_upload_list")
@login_required
def get_upload_list():
    """get upload list

    This deployment uploads via rclone/cloud-drive, which populates
    node.cloud_drive_upload_stat_dict (not the Telegram re-upload
    node.upload_status/upload_stat_dict path), so read from there.
    """

    app = _active_app()
    hide_file_name = bool(getattr(app, "hide_file_name", False))

    result = []
    for node in get_active_task_nodes().values():
        for message_id, stat in (
            getattr(node, "cloud_drive_upload_stat_dict", {}) or {}
        ).items():
            try:
                upload_progress = float(str(stat.percentage).strip().rstrip("%") or 0)
            except ValueError:
                upload_progress = 0.0
            result.append(
                {
                    "chat": f"{getattr(node, 'chat_id', '')}",
                    "id": f"{message_id}",
                    "filename": mask_display_name(stat.file_name, hide_file_name),
                    # total_size/upload_speed are already rclone-formatted
                    # strings (e.g. "12.3 MiB", "1.2 MiB/s") - pass through.
                    "total_size": stat.total,
                    "upload_progress": upload_progress,
                    "upload_speed": stat.speed or "0 B/s",
                }
            )

    return jsonify(result)


def _task_dashboard_payload(
    app: Optional[Application] = None, limit: int = 100
) -> dict:
    """Build the Web task dashboard payload."""

    hide_file_name = bool(getattr(app, "hide_file_name", False)) if app else False
    payload = get_task_store().dashboard(hide_file_name=hide_file_name, limit=limit)
    payload.update(
        {
            "download_state": get_download_state().name,
            "download_speed": format_byte(get_total_download_speed()) + "/s",
            "download_speed_bytes": get_total_download_speed(),
        }
    )
    return payload


@_flask_app.route("/api/task-dashboard")
@login_required
def task_dashboard():
    """Return task dashboard summary for the Web UI."""

    app = _active_app()
    payload = _task_dashboard_payload(
        app,
        limit=_as_positive_int(request.args.get("limit"), 100, minimum=1, maximum=500),
    )
    # 列表只含最近更新的一批任务；从资源包页点过来的较早任务按需补进列表。
    included = request.args.get("include")
    if included and all(task["task_id"] != included for task in payload["tasks"]):
        task = get_task_store().get_task(included)
        if task is not None:
            payload["tasks"].append(
                task.to_dict(
                    hide_file_name=bool(getattr(app, "hide_file_name", False))
                )
            )
    # 页面每秒轮询一次：内容没变时回 304，让浏览器沿用上一份，不重传整份列表。
    response = jsonify(payload)
    response.headers["Cache-Control"] = "private, no-cache"
    response.add_etag()
    return response.make_conditional(request)


@_flask_app.route("/api/tasks")
@login_required
def task_list():
    """Return task summaries for the Web UI."""

    app = _active_app()
    return jsonify(
        get_task_store().serialize_tasks(
            hide_file_name=bool(getattr(app, "hide_file_name", False))
        )
    )


@_flask_app.route("/api/tasks/<task_id>")
@login_required
def task_detail(task_id: str):
    """Return one task with file details."""

    app = _active_app()
    task = get_task_store().get_task(task_id)
    if not task:
        return jsonify({"error": "task not found"}), 404
    return jsonify(
        task.to_dict(
            hide_file_name=bool(getattr(app, "hide_file_name", False)),
            include_files=True,
        )
    )


@_flask_app.route("/api/tasks/<task_id>/files")
@login_required
def task_files(task_id: str):
    """Return one task's file rows with pagination."""

    app = _active_app()
    page = _as_positive_int(request.args.get("page"), 1, minimum=1, maximum=100000)
    page_size = _as_positive_int(
        request.args.get("page_size"), 50, minimum=1, maximum=200
    )
    task = get_task_store().get_task(task_id)
    if not task:
        return jsonify({"error": "task not found"}), 404
    return jsonify(
        get_task_store().paginate_files(
            task_id,
            page=page,
            page_size=page_size,
            max_page_size=200,
            hide_file_name=bool(getattr(app, "hide_file_name", False)),
        )
    )


@_flask_app.route("/api/tasks/<task_id>/packages")
@login_required
def task_packages(task_id: str):
    """Return paginated package progress for one persisted channel task."""

    page = _as_positive_int(request.args.get("page"), 1, minimum=1, maximum=100000)
    page_size = _as_positive_int(
        request.args.get("page_size"), 50, minimum=1, maximum=200
    )
    service = getattr(_active_app(), "channel_library_service", None)
    if service is None:
        return jsonify({"error": "channel task service is unavailable"}), 503
    batch = service.store.get_download_batch_header_by_task_id(task_id)
    task = service.task_store.get_task(task_id)
    if batch is None or task is None:
        return jsonify({"error": "channel task not found"}), 404
    package_page = service.store.paginate_download_batch_package_summaries(
        int(batch["id"]), page, page_size
    )
    page_summaries = package_page["items"]
    item_keys = service.store.list_download_batch_package_item_keys(
        int(batch["id"]),
        [int(summary["package_id"]) for summary in page_summaries],
    )
    items = []
    for summary in page_summaries:
        package_id = int(summary["package_id"])
        package_item_keys = item_keys.get(package_id, [])
        files = [task.files.get(message_id) for message_id in package_item_keys]
        success_count = sum(
            item is not None
            and item.status in {FileStatus.DOWNLOADED, FileStatus.UPLOADED}
            for item in files
        )
        failed_count = sum(
            item is not None
            and item.status in {FileStatus.FAILED, FileStatus.UPLOAD_FAILED}
            for item in files
        )
        skipped_count = sum(
            item is not None and item.status == FileStatus.SKIPPED for item in files
        )
        items.append(
            {
                "package_id": package_id,
                "title": summary["title"],
                "status": summary["status"],
                "media_count": len(package_item_keys),
                "known_total_size": int(summary["known_total_size"]),
                "processed_count": success_count + failed_count + skipped_count,
                "success_count": success_count,
                "failed_count": failed_count,
                "skipped_count": skipped_count,
            }
        )
    return jsonify(
        {
            "task_id": task_id,
            "page": package_page["page"],
            "page_size": package_page["page_size"],
            "total": package_page["total"],
            "items": items,
        }
    )


def _next_web_task_id() -> str:
    """Return a process-local Web task id."""

    global _web_task_counter
    _web_task_counter += 1
    return f"web-{int(time.time() * 1000)}-{_web_task_counter}"


def _schedule_web_coroutine(app: Application, coroutine) -> None:
    """Schedule a coroutine on the downloader loop from the Flask thread."""

    future = submit_web_coroutine(getattr(app, "loop", None), coroutine)

    def log_failure(completed):
        try:
            completed.result()
        except Exception:
            logger.exception("Web owner-loop command failed")

    future.add_done_callback(log_failure)


def _web_client(app: Application):
    """Return the running Telegram client bound to the Web UI."""

    client = getattr(app, "web_client", None)
    if client is None:
        raise RuntimeError("telegram client is not available for web submissions")
    return client


def _prescan_limits_from_payload(payload: dict) -> dict:
    """Return bounded Web prescan limits for small RackNerd servers."""

    return {
        "max_messages": _as_positive_int(
            payload.get("max_messages"),
            WEB_PRESCAN_DEFAULT_MESSAGES,
            minimum=1,
            maximum=WEB_PRESCAN_MAX_MESSAGES,
        ),
        "max_packages": _as_positive_int(
            payload.get("max_packages"),
            WEB_PRESCAN_DEFAULT_PACKAGES,
            minimum=1,
            maximum=WEB_PRESCAN_MAX_PACKAGES,
        ),
        "batch_size": _as_positive_int(
            payload.get("batch_size"),
            WEB_PRESCAN_DEFAULT_BATCH_SIZE,
            minimum=1,
            maximum=WEB_PRESCAN_MAX_BATCH_SIZE,
        ),
        "batch_delay_seconds": WEB_PRESCAN_BATCH_DELAY_SECONDS,
    }


def _try_acquire_prescan_slot(task_id: str) -> bool:
    """Allow only one Web prescan scan to run at a time."""

    global _active_web_prescan_task_id
    with _prescan_lock:
        if _active_web_prescan_task_id and _active_web_prescan_task_id != task_id:
            return False
        _active_web_prescan_task_id = task_id
        return True


def _release_prescan_slot(task_id: str) -> None:
    """Release the Web prescan slot if this task owns it."""

    global _active_web_prescan_task_id
    with _prescan_lock:
        if _active_web_prescan_task_id == task_id:
            _active_web_prescan_task_id = None


def _create_web_task(
    task_id: str,
    task_type: str,
    chat_id,
    title: str,
    workflow_type: str,
) -> TaskNode:
    """Create a Web-visible task node before async scan/download starts."""

    node = TaskNode(
        chat_id=chat_id,
        from_user_id="web",
        replay_message=title,
        task_id=task_id,
    )
    node.task_source = "web"
    node.task_display_type = task_type
    node.is_running = True
    with _web_task_state_lock:
        _scanning_web_task_nodes[task_id] = node
    get_task_store().create_task(
        task_id=task_id,
        source="web",
        task_type=task_type,
        chat_id=chat_id,
        title=title,
        status=TaskStatus.SCANNING,
        workflow=WorkflowSnapshot(
            workflow_type=workflow_type,
            status=TaskStatus.SCANNING,
            summary="Scanning Telegram link",
        ),
    )
    return node


def _mark_web_task_cancelled(task_id: str, workflow_type: str) -> None:
    """Keep a cancelled scan cancelled instead of resurrecting it."""

    get_task_store().update_task(
        task_id,
        status=TaskStatus.CANCELLED,
        needs_confirmation=False,
        workflow=WorkflowSnapshot(
            workflow_type=workflow_type,
            status=TaskStatus.CANCELLED,
            summary="Cancelled during scan",
        ),
    )


def _mark_web_task_failed(
    task_id: str, task_type: str, workflow_type: str, title: str, error: str
) -> None:
    """标记 Web 任务失败；解析阶段失败时任务尚未建立，则补建一条失败记录。"""

    workflow = WorkflowSnapshot(
        workflow_type=workflow_type,
        status=TaskStatus.FAILED,
        error=error,
    )
    store = get_task_store()
    if (
        store.update_task(
            task_id, status=TaskStatus.FAILED, error=error, workflow=workflow
        )
        is None
    ):
        store.create_task(
            task_id=task_id,
            source="web",
            task_type=task_type,
            title=title,
            status=TaskStatus.FAILED,
            error=error,
            workflow=workflow,
        )


def _package_summary(package, selected: bool = False) -> dict:
    """Return a Web-safe prescan package summary."""

    size_summary = getattr(package, "size_summary", None)
    known_total_size = int(getattr(size_summary, "known_total_size", 0) or 0)
    return {
        "package_id": int(getattr(package, "package_id", 0) or 0),
        "title": str(getattr(package, "title", "") or ""),
        "start_message_id": int(getattr(package, "start_message_id", 0) or 0),
        "end_message_id": int(getattr(package, "end_message_id", 0) or 0),
        "media_count": int(getattr(package, "media_count", 0) or 0),
        "known_total_size": format_byte(known_total_size),
        "known_total_size_bytes": known_total_size,
        "selected": selected,
    }


def _update_web_prescan_progress(task_id: str, progress: dict) -> None:
    """Publish bounded prescan progress while scan is still running."""

    scanned_count = int(progress.get("scanned_count") or 0)
    package_count = int(progress.get("package_count") or 0)
    rate_limited_seconds = progress.get("rate_limited_seconds")
    summary = f"Prescanning: {scanned_count} messages, {package_count} packages"
    if rate_limited_seconds is not None:
        summary = f"{summary}. Rate limited for {rate_limited_seconds}s"
    get_task_store().update_task(
        task_id,
        status=TaskStatus.SCANNING,
        workflow=WorkflowSnapshot(
            workflow_type="prescan",
            status=TaskStatus.SCANNING,
            scan_count=scanned_count,
            media_count=package_count,
            selected_count=0,
            summary=summary,
        ),
    )


async def _run_web_prescan_task(
    app: Application,
    client,
    task_id: str,
    workflow_request,
    limits: dict,
):
    """Run a bounded Web prescan and wait for package selection."""

    request_title = (
        f"Prescan {workflow_request.source_chat}/{workflow_request.start_message_id}"
    )
    if not _try_acquire_prescan_slot(task_id):
        _mark_web_task_failed(
            task_id,
            "prescan",
            "prescan",
            request_title,
            "another web prescan is already running",
        )
        return

    node = None
    try:
        async with get_telegram_activity_gate().download_permit():
            entity = await client.get_chat(workflow_request.source_chat)
        channel = entity.username or entity.title or str(entity.id)
        title = f"Prescan {channel}/{workflow_request.start_message_id}"
        node = _create_web_task(task_id, "prescan", entity.id, title, "prescan")
        node.client = client
        async with get_telegram_activity_gate().download_permit():
            scan_result = await _get_download_operations().scan_prescan_packages(
                client,
                entity.id,
                workflow_request.start_message_id,
                max_messages=limits["max_messages"],
                max_packages=limits["max_packages"],
                batch_size=limits["batch_size"],
                batch_delay_seconds=limits["batch_delay_seconds"],
                progress_callback=lambda progress: _update_web_prescan_progress(
                    task_id, progress
                ),
                should_stop=lambda: bool(node.is_stop_transmission),
            )
        if node.is_stop_transmission:
            _mark_web_task_cancelled(task_id, "prescan")
            return
        plan = scan_result.prescan_plan
        packages = list(getattr(plan, "packages", []) or [])
        with _web_task_state_lock:
            _pending_web_prescans[task_id] = {
                "channel": channel,
                "node": node,
                "packages": packages,
                "selected_package_ids": set(),
            }
        summary = (
            f"Prescan ready: {len(packages)} packages, "
            f"{getattr(plan, 'scanned_count', 0)} messages scanned"
        )
        warning = getattr(plan, "warning", None)
        if warning:
            summary = f"{summary}. {warning}"
        get_task_store().update_task(
            task_id,
            status=TaskStatus.WAITING_CONFIRMATION,
            title=title,
            total_count=len(packages),
            needs_confirmation=True,
            workflow=WorkflowSnapshot(
                workflow_type="prescan",
                status=TaskStatus.WAITING_CONFIRMATION,
                scan_count=int(getattr(plan, "scanned_count", 0) or 0),
                media_count=sum(
                    int(getattr(package, "media_count", 0) or 0) for package in packages
                ),
                selected_count=0,
                summary=summary,
            ),
        )
    except Exception as error:
        if node is not None and node.is_stop_transmission:
            logger.info("web prescan task cancelled during scan: %s", error)
            _mark_web_task_cancelled(task_id, "prescan")
        else:
            logger.error("web prescan task failed: %s", error, exc_info=True)
            _mark_web_task_failed(
                task_id, "prescan", "prescan", request_title, str(error)
            )
    finally:
        with _web_task_state_lock:
            _scanning_web_task_nodes.pop(task_id, None)
        _release_prescan_slot(task_id)


async def _run_web_package_task(
    app: Application, client, task_id: str, workflow_request
):
    """Scan an ordinary message package link and wait for Web confirmation."""

    node = None
    try:
        async with get_telegram_activity_gate().download_permit():
            entity = await client.get_chat(workflow_request.source_chat)
        channel = entity.username or entity.title or str(entity.id)
        title = f"{channel}/{workflow_request.start_message_id}"
        node = _create_web_task(
            task_id,
            "package",
            entity.id,
            title,
            "message_package",
        )
        node.client = client
        async with get_telegram_activity_gate().download_permit():
            scan_result = await _get_download_operations().scan_message_package(
                client,
                entity.id,
                workflow_request.start_message_id,
            )

        if node.is_stop_transmission:
            _mark_web_task_cancelled(task_id, "message_package")
            return
        package_plan = scan_result.package_plan
        package_items = list(getattr(package_plan, "items", []) or [])
        if not package_items:
            get_task_store().update_task(
                task_id,
                status=TaskStatus.FAILED,
                error="No downloadable media package was found.",
                workflow=WorkflowSnapshot(
                    workflow_type="message_package",
                    status=TaskStatus.FAILED,
                    summary="No downloadable media package was found.",
                ),
            )
            return

        package_title = package_plan.package_title
        node.replay_message = f"{channel}/{workflow_request.start_message_id}"
        node.package_naming_context = PackageNamingContext(
            strategy=NamingStrategy.RECOMMENDED,
            channel=channel,
            start_message_id=workflow_request.start_message_id,
            package_title=package_title,
        )
        node.package_plan = package_plan
        node.package_media_items = {item.message.id: item for item in package_items}
        with _web_task_state_lock:
            _pending_web_task_previews[task_id] = {
                "task_type": "package",
                "node": node,
                "messages": scan_result.messages,
                "failed_message_ids": getattr(scan_result, "failed_message_ids", None),
            }
        for item in package_items:
            message_id = getattr(getattr(item, "message", None), "id", None)
            if message_id is not None:
                get_task_store().upsert_file(
                    task_id,
                    message_id,
                    status=FileStatus.QUEUED,
                )
        get_task_store().update_task(
            task_id,
            status=TaskStatus.WAITING_CONFIRMATION,
            title=package_title or node.replay_message,
            total_count=len(package_items),
            needs_confirmation=True,
            workflow=WorkflowSnapshot(
                workflow_type="message_package",
                status=TaskStatus.WAITING_CONFIRMATION,
                scan_count=getattr(package_plan.summary, "scanned_count", 0),
                media_count=getattr(package_plan.summary, "media_count", 0),
                selected_count=len(package_items),
                summary=f"Preview ready: {len(package_items)} media files",
            ),
        )
    except Exception as error:
        if node is not None and node.is_stop_transmission:
            logger.info("web package task cancelled during scan: %s", error)
            _mark_web_task_cancelled(task_id, "message_package")
        else:
            logger.error("web package task failed: %s", error, exc_info=True)
            _mark_web_task_failed(
                task_id,
                "package",
                "message_package",
                f"{workflow_request.source_chat}/{workflow_request.start_message_id}",
                str(error),
            )
    finally:
        with _web_task_state_lock:
            _scanning_web_task_nodes.pop(task_id, None)


async def _run_web_comment_task(
    app: Application, client, task_id: str, workflow_request
):
    """Prepare a comment link and wait for Web confirmation."""

    node = None
    try:
        async with get_telegram_activity_gate().download_permit():
            entity = await client.get_chat(workflow_request.source_chat)
        channel = entity.username or entity.title or str(entity.id)
        title = f"{channel}/{workflow_request.post_id}?comment={workflow_request.start_comment_id}"
        node = _create_web_task(
            task_id,
            "comment",
            entity.id,
            title,
            "comment",
        )
        node.client = client
        node.comment_naming_context = CommentNamingContext(
            strategy=NamingStrategy.RECOMMENDED,
            channel=channel,
            post_id=workflow_request.post_id,
            post_title=title,
        )
        if node.is_stop_transmission:
            _mark_web_task_cancelled(task_id, "comment")
            return
        with _web_task_state_lock:
            _pending_web_task_previews[task_id] = {
                "task_type": "comment",
                "node": node,
                "request": workflow_request,
                "entity_id": entity.id,
            }
        get_task_store().update_task(
            task_id,
            status=TaskStatus.WAITING_CONFIRMATION,
            needs_confirmation=True,
            total_count=1,
            workflow=WorkflowSnapshot(
                workflow_type="comment",
                status=TaskStatus.WAITING_CONFIRMATION,
                scan_count=1,
                media_count=1,
                selected_count=1,
                summary="Comment link ready for confirmation",
            ),
        )
    except Exception as error:
        if node is not None and node.is_stop_transmission:
            logger.info("web comment task cancelled during scan: %s", error)
            _mark_web_task_cancelled(task_id, "comment")
        else:
            logger.error("web comment task failed: %s", error, exc_info=True)
            _mark_web_task_failed(
                task_id,
                "comment",
                "comment",
                f"{workflow_request.source_chat}/{workflow_request.post_id}"
                f"?comment={workflow_request.start_comment_id}",
                str(error),
            )
    finally:
        with _web_task_state_lock:
            _scanning_web_task_nodes.pop(task_id, None)


async def _run_confirmed_package_download(preview: dict):
    """Start a confirmed package preview download."""

    node = preview["node"]
    task_id = node.task_id
    get_task_store().update_task(
        task_id,
        status=TaskStatus.QUEUED,
        needs_confirmation=False,
        workflow=WorkflowSnapshot(
            workflow_type="message_package",
            status=TaskStatus.QUEUED,
            summary="Confirmed and queued for download",
        ),
    )
    add_active_task_node(
        node,
        source="web",
        task_type="package",
        publish_snapshot=False,
    )
    await _get_download_operations().download_prepared_messages(
        preview.get("messages") or [],
        None,
        node,
        failed_message_ids=preview.get("failed_message_ids"),
    )


async def _run_confirmed_comment_download(preview: dict, client):
    """Start a confirmed comment preview download."""

    node = preview["node"]
    workflow_request = preview["request"]
    task_id = node.task_id
    get_task_store().update_task(
        task_id,
        status=TaskStatus.QUEUED,
        needs_confirmation=False,
        workflow=WorkflowSnapshot(
            workflow_type="comment",
            status=TaskStatus.QUEUED,
            summary="Confirmed and queued for download",
        ),
    )
    add_active_task_node(
        node,
        source="web",
        task_type="comment",
        publish_snapshot=False,
    )
    await _get_download_operations().download_comments(
        client,
        preview["entity_id"],
        workflow_request.post_id,
        workflow_request.start_comment_id,
        workflow_request.start_comment_id,
        None,
        node,
    )


async def _run_confirmed_prescan_download(prescan: dict):
    """Start confirmed Web prescan package downloads."""

    node = prescan["node"]
    task_id = node.task_id
    selected_ids = set(prescan.get("selected_package_ids") or set())
    get_task_store().update_task(
        task_id,
        status=TaskStatus.QUEUED,
        needs_confirmation=False,
        workflow=WorkflowSnapshot(
            workflow_type="prescan",
            status=TaskStatus.QUEUED,
            selected_count=len(selected_ids),
            summary=f"Confirmed {len(selected_ids)} packages for download",
        ),
    )
    add_active_task_node(
        node,
        source="web",
        task_type="prescan",
        publish_snapshot=False,
    )
    await _get_download_operations().download_prescan_packages(
        prescan.get("packages") or [],
        prescan.get("channel") or "",
        node,
        selected_ids,
    )


def _submit_web_task(app: Application, link: str) -> dict:
    """Validate and schedule a Web-submitted Telegram task."""

    link = str(link or "").strip()
    if not link:
        return {"ok": False, "error": "link is required"}, 400

    comment_request = build_comment_workflow_request(link)
    package_request = build_message_package_workflow_request(link)
    if not comment_request and not package_request:
        return {"ok": False, "error": "unsupported telegram link"}, 400

    client = _web_client(app)
    task_id = _next_web_task_id()
    if comment_request:
        coroutine = _run_web_comment_task(app, client, task_id, comment_request)
        task_type = "comment"
    else:
        coroutine = _run_web_package_task(app, client, task_id, package_request)
        task_type = "package"

    _schedule_web_coroutine(app, coroutine)
    return {
        "ok": True,
        "task_id": task_id,
        "task_type": task_type,
        "status": TaskStatus.SCANNING,
    }, 202


def _submit_web_prescan(app: Application, link: str, payload: dict) -> dict:
    """Validate and schedule a Web prescan task."""

    link = str(link or "").strip()
    if not link:
        return {"ok": False, "error": "link is required"}, 400
    workflow_request = build_message_package_workflow_request(link)
    if not workflow_request:
        return {"ok": False, "error": "unsupported prescan link"}, 400
    client = _web_client(app)
    task_id = _next_web_task_id()
    if not _try_acquire_prescan_slot(task_id):
        return {"ok": False, "error": "another web prescan is already running"}, 409
    _release_prescan_slot(task_id)
    limits = _prescan_limits_from_payload(payload)
    coroutine = _run_web_prescan_task(app, client, task_id, workflow_request, limits)
    _schedule_web_coroutine(app, coroutine)
    return {
        "ok": True,
        "task_id": task_id,
        "task_type": "prescan",
        "status": TaskStatus.SCANNING,
    }, 202


@_flask_app.route("/api/tasks", methods=["POST"])
@login_required
@_require_csrf
def submit_task():
    """Submit a Telegram link from the Web UI."""

    app = _active_app()
    payload = request.get_json(silent=True) or {}
    try:
        if payload.get("mode") == "prescan":
            response_payload, status_code = _submit_web_prescan(
                app, payload.get("link"), payload
            )
        else:
            response_payload, status_code = _submit_web_task(app, payload.get("link"))
    except RuntimeError as error:
        response_payload, status_code = {"ok": False, "error": str(error)}, 503
    return jsonify(response_payload), status_code


def _prune_orphaned_prescans() -> None:
    """Drop retained prescan entries whose task no longer exists in the store.

    `confirm_task` retains prescan entries so `/api/prescans/<id>/packages`
    stays readable during download. The task store LRU-evicts old completed
    tasks once it exceeds its recent-task limit; without this reconciliation
    a confirmed prescan's entry would orphan forever once its task is
    evicted that way (unbounded memory growth).
    """
    store = get_task_store()
    with _web_task_state_lock:
        for task_id in list(_pending_web_prescans):
            if store.get_task(task_id) is None:
                _pending_web_prescans.pop(task_id, None)


@_flask_app.route("/api/tasks/<task_id>/confirm", methods=["POST"])
@login_required
@_require_csrf
def confirm_task(task_id: str):
    """Confirm a scanned Web preview and queue its download."""

    _prune_orphaned_prescans()
    with _web_task_state_lock:
        prescan = _pending_web_prescans.get(task_id)
        # 已确认检查与置标记在同一临界区完成，避免重复确认重复排下载。
        if prescan and prescan.get("confirmed"):
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": "prescan has already been confirmed",
                    }
                ),
                409,
            )
        preview = _pending_web_task_previews.pop(task_id, None)
        if prescan:
            selected_ids = frozenset(prescan.get("selected_package_ids") or ())
            if selected_ids:
                prescan["confirmed"] = True
            confirmed_prescan = {
                "channel": prescan.get("channel") or "",
                "node": prescan.get("node"),
                "packages": tuple(prescan.get("packages") or ()),
                "selected_package_ids": selected_ids,
            }
        else:
            selected_ids = frozenset()
            confirmed_prescan = None
    if not preview and not prescan:
        task = get_task_store().get_task(task_id)
        if task and (
            task.status == TaskStatus.WAITING_CONFIRMATION
            or task.error == "restart_interrupted"
        ):
            get_task_store().update_task(
                task_id,
                status=TaskStatus.FAILED,
                error="restart_interrupted",
                needs_confirmation=False,
                workflow=WorkflowSnapshot(
                    workflow_type=(
                        task.workflow.workflow_type
                        if task.workflow is not None
                        else task.task_type
                    ),
                    status=TaskStatus.FAILED,
                    error="restart_interrupted",
                ),
            )
            return jsonify({"ok": False, "error": "restart_interrupted"}), 409
        return (
            jsonify({"ok": False, "error": "task is not waiting for confirmation"}),
            404,
        )

    app = _active_app()
    try:
        if prescan:
            if not selected_ids:
                return (
                    jsonify({"ok": False, "error": "select at least one package"}),
                    400,
                )
            coroutine = _run_confirmed_prescan_download(confirmed_prescan)
        elif preview["task_type"] == "comment":
            coroutine = _run_confirmed_comment_download(preview, _web_client(app))
        else:
            coroutine = _run_confirmed_package_download(preview)
        _schedule_web_coroutine(app, coroutine)
    except RuntimeError as error:
        if prescan:
            with _web_task_state_lock:
                prescan.pop("confirmed", None)
        else:
            with _web_task_state_lock:
                _pending_web_task_previews[task_id] = preview
        return jsonify({"ok": False, "error": str(error)}), 503

    return jsonify({"ok": True, "task_id": task_id, "status": TaskStatus.QUEUED})


def _cancel_task_payload(task_id: str) -> tuple[dict, int]:
    """Build the cancellation response shared by Web and MCP callers."""

    service = (
        getattr(_current_app, "channel_library_service", None)
        if _current_app is not None
        else None
    )
    if (
        service is not None
        and service.store.get_download_batch_header_by_task_id(task_id) is not None
    ):
        try:
            cancelled = wait_for_web_command(
                service.cancel_download_batch_threadsafe(task_id),
                timeout=1,
            )
        except WebCommandTimeout:
            return {"ok": False, "error": "cancellation timed out"}, 503
        except RuntimeError:
            return {"ok": False, "error": "service unavailable"}, 503
        if not cancelled:
            return {"ok": False, "error": "task cannot be cancelled"}, 409
        service.task_store.update_task(
            task_id,
            status=TaskStatus.CANCELLED,
            needs_confirmation=False,
            error="cancelled",
        )
        return {"ok": True, "task_id": task_id, "status": TaskStatus.CANCELLED}, 200

    with _web_task_state_lock:
        preview = _pending_web_task_previews.get(task_id)
        prescan = _pending_web_prescans.get(task_id)
        scanning_node = _scanning_web_task_nodes.get(task_id)
    node = (
        (preview or prescan or {}).get("node")
        or scanning_node
        or get_active_task_nodes().get(task_id)
    )
    task = get_task_store().get_task(task_id)
    if node:
        workflow_type = ((preview or prescan) or {}).get("task_type") or (
            task.task_type if task else "prescan"
        )
        try:
            result = wait_for_web_command(
                submit_web_coroutine(
                    getattr(_active_app(), "loop", None),
                    _cancel_web_task_owned(task_id, node, workflow_type),
                ),
                timeout=1,
            )
        except WebCommandTimeout:
            return {"ok": False, "error": "cancellation timed out"}, 503
        except RuntimeError:
            return {"ok": False, "error": "service unavailable"}, 503
        return result, 200
    if not node and not task:
        return {"ok": False, "error": "task not found"}, 404
    status = task.status if task else None
    if status in {TaskStatus.DOWNLOADING, TaskStatus.UPLOADING, TaskStatus.SCANNING}:
        return {
            "ok": False,
            "error": "runtime handle is unavailable",
            "error_code": "runtime_handle_missing",
        }, 409
    get_task_store().remove_task(task_id)
    return {"ok": True, "task_id": task_id, "removed": True}, 200


@_flask_app.route("/api/tasks/<task_id>/cancel", methods=["POST"])
@login_required
@_require_csrf
def cancel_task(task_id: str):
    """Cancel a Web task using the shared cancellation contract."""

    payload, status = _cancel_task_payload(task_id)
    return jsonify(payload), status


async def _cancel_web_task_owned(task_id: str, node, workflow_type: str) -> dict:
    """Cancel one live Web task on the application owner loop."""

    node.stop_transmission()
    with _web_task_state_lock:
        _pending_web_task_previews.pop(task_id, None)
        _pending_web_prescans.pop(task_id, None)
        _scanning_web_task_nodes.pop(task_id, None)

    task = get_task_store().get_task(task_id)
    status = task.status if task else None
    if status in {TaskStatus.DOWNLOADING, TaskStatus.UPLOADING, TaskStatus.SCANNING}:
        get_task_store().update_task(
            task_id,
            status=TaskStatus.CANCELLED,
            needs_confirmation=False,
            workflow=WorkflowSnapshot(
                workflow_type=workflow_type,
                status=TaskStatus.CANCELLED,
                summary="Cancelled",
            ),
        )
        return {"ok": True, "task_id": task_id, "status": TaskStatus.CANCELLED}

    get_task_store().remove_task(task_id)
    return {"ok": True, "task_id": task_id, "removed": True}


@_flask_app.route("/api/tasks/<task_id>/clear", methods=["POST"])
@login_required
@_require_csrf
def clear_task(task_id: str):
    """Remove one terminal task from Web history."""

    task = get_task_store().get_task(task_id)
    if not task:
        return jsonify({"ok": False, "error": "task not found"}), 404
    if task.status not in TERMINAL_TASK_STATUSES:
        return (
            jsonify({"ok": False, "error": "only terminal tasks can be cleared"}),
            400,
        )
    removed = get_task_store().remove_task(task_id)
    with _web_task_state_lock:
        _pending_web_prescans.pop(task_id, None)
    return jsonify({"ok": removed, "task_id": task_id})


@_flask_app.route("/api/tasks/clear-completed", methods=["POST"])
@login_required
@_require_csrf
def clear_completed_tasks():
    """Remove completed task history from the Web dashboard."""

    terminal_ids = {
        task.task_id
        for task in get_task_store().tasks()
        if task.status in TERMINAL_TASK_STATUSES
    }
    cleared = get_task_store().clear_completed()
    with _web_task_state_lock:
        for cleared_task_id in terminal_ids:
            _pending_web_prescans.pop(cleared_task_id, None)
    _prune_orphaned_prescans()
    return jsonify({"ok": True, "cleared": cleared})


@_flask_app.route("/api/tasks/<task_id>/upload-retries")
@login_required
def upload_retry_files(task_id: str):
    """Return only retained files eligible for an upload-only retry."""

    task = get_task_store().get_task(task_id)
    if task is None:
        return jsonify({"ok": False, "error": "task not found"}), 404
    app = _active_app()
    hide_file_name = bool(getattr(app, "hide_file_name", False))
    return jsonify(
        {
            "task_id": task_id,
            "items": [
                file.to_dict(hide_file_name)
                for file in task.files.values()
                if file.status == FileStatus.UPLOAD_FAILED
            ],
        }
    )


@_flask_app.route("/api/tasks/<task_id>/upload-retries/cleanup", methods=["POST"])
@login_required
@_require_csrf
def cleanup_upload_retry_files(task_id: str):
    """Schedule explicit cleanup of retained channel-library upload failures."""

    if not get_task_store().get_task(task_id):
        return jsonify({"ok": False, "error": "task not found"}), 404
    service = getattr(_active_app(), "channel_library_service", None)
    if service is None or not service.store.get_download_batch_by_task_id(task_id):
        return jsonify({"ok": False, "error": "upload cleanup is unavailable"}), 409
    try:
        scheduled = wait_for_web_command(
            service.schedule_upload_cleanup_threadsafe(task_id),
            timeout=1,
        )
    except WebCommandTimeout:
        return jsonify({"ok": False, "error": "cleanup scheduling timed out"}), 503
    except RuntimeError:
        return jsonify({"ok": False, "error": "service unavailable"}), 503
    if scheduled:
        return jsonify({"ok": True, "task_id": task_id}), 202
    return jsonify({"ok": False, "error": "task has no retained upload failures"}), 409


@_flask_app.route("/api/tasks/<task_id>/retry", methods=["POST"])
@login_required
@_require_csrf
def retry_task(task_id: str):
    """Retry retained uploads or failed downloads for one channel batch."""

    task = get_task_store().get_task(task_id)
    if not task:
        return jsonify({"ok": False, "error": "task not found"}), 404
    service = getattr(_active_app(), "channel_library_service", None)
    if service is not None and service.store.get_download_batch_by_task_id(task_id):
        upload_only = any(
            item.status == FileStatus.UPLOAD_FAILED for item in task.files.values()
        )
        try:
            scheduled = wait_for_web_command(
                (
                    service.schedule_upload_retry_threadsafe(task_id)
                    if upload_only
                    else service.schedule_download_retry_threadsafe(task_id)
                ),
                timeout=1,
            )
        except WebCommandTimeout:
            return jsonify({"ok": False, "error": "retry scheduling timed out"}), 503
        except TaskTransitionError:
            return (
                jsonify({"ok": False, "error": "当前任务状态不能重试"}),
                409,
            )
        except RuntimeError:
            return jsonify({"ok": False, "error": "service unavailable"}), 503
        if scheduled:
            return (
                jsonify(
                    {
                        "ok": True,
                        "task_id": task_id,
                        "mode": "upload_only" if upload_only else "download_failed",
                    }
                ),
                202,
            )
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "task has no retryable failures",
                }
            ),
            409,
        )
    return (
        jsonify(
            {
                "ok": False,
                "error": "retry requires persisted original command metadata",
            }
        ),
        409,
    )


@_flask_app.route("/api/prescans/<task_id>/packages")
@login_required
def prescan_packages(task_id: str):
    """Return paginated packages for a Web prescan."""

    with _web_task_state_lock:
        prescan = _pending_web_prescans.get(task_id)
        packages = tuple(prescan.get("packages") or ()) if prescan else ()
        selected_ids = (
            frozenset(prescan.get("selected_package_ids") or ())
            if prescan
            else frozenset()
        )
    if not prescan:
        return jsonify({"error": "prescan not found"}), 404
    page = _as_positive_int(request.args.get("page"), 1, minimum=1, maximum=100000)
    page_size = _as_positive_int(
        request.args.get("page_size"), 50, minimum=1, maximum=200
    )
    start = (page - 1) * page_size
    end = start + page_size
    return jsonify(
        {
            "task_id": task_id,
            "page": page,
            "page_size": page_size,
            "total": len(packages),
            "selected_count": len(selected_ids),
            "items": [
                _package_summary(
                    package,
                    selected=int(getattr(package, "package_id", 0) or 0)
                    in selected_ids,
                )
                for package in packages[start:end]
            ],
        }
    )


@_flask_app.route(
    "/api/prescans/<task_id>/packages/<int:package_id>/select", methods=["POST"]
)
@login_required
@_require_csrf
def select_prescan_package(task_id: str, package_id: int):
    """Select or deselect one Web prescan package."""

    payload = request.get_json(silent=True) or {}
    selected = _as_bool(payload.get("selected"), True)
    with _web_task_state_lock:
        prescan = _pending_web_prescans.get(task_id)
        if not prescan:
            return jsonify({"ok": False, "error": "prescan not found"}), 404
        selected_ids = prescan.setdefault("selected_package_ids", set())
        if selected:
            selected_ids.add(package_id)
        else:
            selected_ids.discard(package_id)
        selected_count = len(selected_ids)
        is_selected = package_id in selected_ids
    get_task_store().update_workflow(task_id, selected_count=selected_count)
    return jsonify(
        {
            "ok": True,
            "task_id": task_id,
            "package_id": package_id,
            "selected": is_selected,
            "selected_count": selected_count,
        }
    )


@_flask_app.route("/api/prescans/<task_id>/packages/select-all", methods=["POST"])
@login_required
@_require_csrf
def select_all_prescan_packages(task_id: str):
    """Select or clear every Web prescan package at once."""

    payload = request.get_json(silent=True) or {}
    selected = _as_bool(payload.get("selected"), True)
    with _web_task_state_lock:
        prescan = _pending_web_prescans.get(task_id)
        if not prescan:
            return jsonify({"ok": False, "error": "prescan not found"}), 404
        packages = tuple(prescan.get("packages") or ())
        if selected:
            selected_ids = {
                int(getattr(package, "package_id", 0) or 0) for package in packages
            }
        else:
            selected_ids = set()
        prescan["selected_package_ids"] = selected_ids
    get_task_store().update_workflow(task_id, selected_count=len(selected_ids))
    return jsonify(
        {
            "ok": True,
            "task_id": task_id,
            "selected": selected,
            "selected_count": len(selected_ids),
            "total": len(packages),
        }
    )


@_flask_app.route(
    "/api/prescans/<task_id>/packages/delete-selected", methods=["POST"]
)
@login_required
@_require_csrf
def delete_selected_prescan_packages(task_id: str):
    """Remove selected candidates from a Web prescan awaiting confirmation."""

    with _web_task_state_lock:
        prescan = _pending_web_prescans.get(task_id)
        if not prescan:
            return jsonify({"ok": False, "error": "prescan not found"}), 404
        if prescan.get("confirmed"):
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": "prescan has already been confirmed",
                    }
                ),
                409,
            )

        packages = tuple(prescan.get("packages") or ())
        selected_ids = set(prescan.get("selected_package_ids") or ())
        remaining = [
            package
            for package in packages
            if int(getattr(package, "package_id", 0) or 0) not in selected_ids
        ]
        deleted_count = len(packages) - len(remaining)
        remaining_ids = {
            int(getattr(package, "package_id", 0) or 0) for package in remaining
        }
        selected_ids.intersection_update(remaining_ids)
        prescan["packages"] = remaining
        prescan["selected_package_ids"] = selected_ids
        media_count = sum(
            int(getattr(package, "media_count", 0) or 0) for package in remaining
        )
        selected_count = len(selected_ids)

    get_task_store().update_task(task_id, total_count=len(remaining))
    get_task_store().update_workflow(
        task_id,
        media_count=media_count,
        selected_count=selected_count,
    )
    return jsonify(
        {
            "ok": True,
            "task_id": task_id,
            "deleted_count": deleted_count,
            "total": len(remaining),
            "selected_count": selected_count,
        }
    )


def _active_app() -> Application:
    """Return the web-bound application or fail with a JSON-friendly error."""

    if _current_app is None:
        raise RuntimeError("web application is not initialized")
    return _current_app


def _as_bool(value: Any, default: bool = False) -> bool:
    """Parse a web boolean value."""

    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return default


def _as_positive_int(value: Any, default: int, minimum: int = 1, maximum: int = 10000):
    """Parse a bounded positive integer."""

    try:
        parsed_value = int(value)
    except (TypeError, ValueError):
        return default
    return min(max(parsed_value, minimum), maximum)


def _as_string_list(
    value: Any, allowed_values: Optional[list[str]] = None
) -> list[str]:
    """Normalize comma-separated or JSON-list string input."""

    if isinstance(value, str):
        items = [item.strip() for item in value.split(",")]
    elif isinstance(value, list):
        items = [str(item).strip() for item in value]
    else:
        items = []

    normalized = []
    for item in items:
        if not item:
            continue
        if allowed_values and item not in allowed_values:
            continue
        if item not in normalized:
            normalized.append(item)
    return normalized


def _validate_settings_int(
    value: Any,
    field: str,
    *,
    minimum: int,
    maximum: int,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _SettingsValidationError(field)
    if value < minimum or value > maximum:
        raise _SettingsValidationError(field)
    return value


def _validate_settings_bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise _SettingsValidationError(field)
    return value


def _validate_settings_string(
    value: Any,
    field: str,
    *,
    allow_empty: bool = True,
) -> str:
    if not isinstance(value, str):
        raise _SettingsValidationError(field)
    normalized = value.strip() if not allow_empty else value
    if not allow_empty and not normalized:
        raise _SettingsValidationError(field)
    return normalized


def _validate_settings_string_list(
    value: Any,
    field: str,
    *,
    allowed_values: Optional[list[str]] = None,
    allow_empty: bool = True,
) -> list[str]:
    if not isinstance(value, list):
        raise _SettingsValidationError(field)
    normalized = []
    for item in value:
        if not isinstance(item, str):
            raise _SettingsValidationError(field)
        item = item.strip()
        if not item or (allowed_values is not None and item not in allowed_values):
            raise _SettingsValidationError(field)
        if item not in normalized:
            normalized.append(item)
    if not allow_empty and not normalized:
        raise _SettingsValidationError(field)
    return normalized


def _validate_date_format(value: Any) -> str:
    date_format = _validate_settings_string(
        value,
        "date_format",
        allow_empty=False,
    )
    supported_directives = frozenset("aAwdbBmyYHIpMSfzZjUWcxXGguV%")
    index = 0
    while index < len(date_format):
        if date_format[index] != "%":
            index += 1
            continue
        index += 1
        if index >= len(date_format):
            raise _SettingsValidationError("date_format")
        while index < len(date_format) and date_format[index] in "-_0^#":
            index += 1
        while index < len(date_format) and date_format[index].isdigit():
            index += 1
        if index >= len(date_format) or date_format[index] not in supported_directives:
            raise _SettingsValidationError("date_format")
        index += 1
    return date_format


def _normalize_settings_payload(app: Application, payload: dict) -> dict:
    """Validate and normalize a complete settings request without mutation."""

    allowed_top_level = {
        "save_path",
        "media_types",
        "file_formats",
        "file_path_prefix",
        "file_name_prefix",
        "file_name_prefix_split",
        "max_download_task",
        "max_concurrent_transmissions",
        "start_timeout",
        "date_format",
        "hide_file_name",
        "drop_no_audio_video",
        "enable_download_txt",
        "after_upload_telegram_delete",
        "upload_drive",
        "web",
        "chats",
    }
    unknown_fields = set(payload) - allowed_top_level
    if unknown_fields:
        raise _SettingsValidationError(sorted(unknown_fields)[0])

    normalized = {}
    if "save_path" in payload:
        save_path = _validate_settings_string(
            payload["save_path"],
            "save_path",
            allow_empty=False,
        )
        # 与已配置值相同则原样接受；改动时必须是非根目录的绝对路径且不含 ".." 段
        if save_path != str(app.config.get("save_path", app.save_path)):
            path = Path(save_path)
            if not path.is_absolute() or ".." in path.parts or len(path.parts) <= 1:
                raise _SettingsValidationError("save_path")
        normalized["save_path"] = save_path
    if "media_types" in payload:
        normalized["media_types"] = _validate_settings_string_list(
            payload["media_types"],
            "media_types",
            allowed_values=SUPPORTED_MEDIA_TYPES,
            allow_empty=False,
        )
    if "file_formats" in payload:
        file_formats = payload["file_formats"]
        if not isinstance(file_formats, dict):
            raise _SettingsValidationError("file_formats")
        if set(file_formats) - set(FILE_FORMAT_TYPES):
            raise _SettingsValidationError("file_formats")
        normalized_formats = {}
        for media_type in FILE_FORMAT_TYPES:
            field = f"file_formats.{media_type}"
            if media_type not in file_formats:
                normalized_formats[media_type] = ["all"]
                continue
            values = _validate_settings_string_list(
                file_formats[media_type],
                field,
            )
            normalized_formats[media_type] = values or ["all"]
        normalized["file_formats"] = normalized_formats
    for field, allowed_values in (
        ("file_path_prefix", PATH_PREFIX_OPTIONS),
        ("file_name_prefix", NAME_PREFIX_OPTIONS),
    ):
        if field in payload:
            normalized[field] = _validate_settings_string_list(
                payload[field],
                field,
                allowed_values=allowed_values,
            )
    if "file_name_prefix_split" in payload:
        normalized["file_name_prefix_split"] = _validate_settings_string(
            payload["file_name_prefix_split"],
            "file_name_prefix_split",
        )
    for field, minimum, maximum in (
        ("max_download_task", 1, 32),
        ("max_concurrent_transmissions", 1, 200),
        ("start_timeout", 1, 3600),
    ):
        if field in payload:
            normalized[field] = _validate_settings_int(
                payload[field],
                field,
                minimum=minimum,
                maximum=maximum,
            )
    if "date_format" in payload:
        normalized["date_format"] = _validate_date_format(payload["date_format"])
    for field in (
        "hide_file_name",
        "drop_no_audio_video",
        "enable_download_txt",
        "after_upload_telegram_delete",
    ):
        if field in payload:
            normalized[field] = _validate_settings_bool(payload[field], field)

    if "upload_drive" in payload:
        upload_drive = payload["upload_drive"]
        if not isinstance(upload_drive, dict):
            raise _SettingsValidationError("upload_drive")
        allowed_upload_fields = {
            "enable_upload_file",
            "before_upload_file_zip",
            "after_upload_file_delete",
            "upload_adapter",
            "rclone_path",
            "remote_dir",
        }
        if set(upload_drive) - allowed_upload_fields:
            raise _SettingsValidationError("upload_drive")
        normalized_upload = {}
        for field in (
            "enable_upload_file",
            "before_upload_file_zip",
            "after_upload_file_delete",
        ):
            if field in upload_drive:
                normalized_upload[field] = _validate_settings_bool(
                    upload_drive[field],
                    f"upload_drive.{field}",
                )
        for field in ("upload_adapter", "rclone_path", "remote_dir"):
            if field in upload_drive:
                normalized_upload[field] = _validate_settings_string(
                    upload_drive[field],
                    f"upload_drive.{field}",
                )
        # rclone 程序路径网页只读：只接受与当前生效值相同的回传，修改需改 config.yaml
        if (
            "rclone_path" in normalized_upload
            and normalized_upload["rclone_path"] != app.cloud_drive_config.rclone_path
        ):
            raise _SettingsValidationError("upload_drive.rclone_path")
        normalized["upload_drive"] = normalized_upload

    if "web" in payload:
        web_config = payload["web"]
        if not isinstance(web_config, dict):
            raise _SettingsValidationError("web")
        if set(web_config) - {"enable_web", "web_host", "web_port"}:
            raise _SettingsValidationError("web")
        normalized_web = {}
        if "enable_web" in web_config:
            normalized_web["enable_web"] = _validate_settings_bool(
                web_config["enable_web"],
                "web.enable_web",
            )
        if "web_host" in web_config:
            normalized_web["web_host"] = _validate_settings_string(
                web_config["web_host"],
                "web.web_host",
                allow_empty=False,
            )
        if "web_port" in web_config:
            normalized_web["web_port"] = _validate_settings_int(
                web_config["web_port"],
                "web.web_port",
                minimum=1,
                maximum=65535,
            )
        normalized["web"] = normalized_web

    if "chats" in payload:
        chats = payload["chats"]
        if not isinstance(chats, list):
            raise _SettingsValidationError("chats")
        normalized_chats = []
        for index, chat in enumerate(chats):
            field_prefix = f"chats.{index}"
            if not isinstance(chat, dict) or "chat_id" not in chat:
                raise _SettingsValidationError(field_prefix)
            if set(chat) - {
                "chat_id",
                "last_read_message_id",
                "download_filter",
                "upload_telegram_chat_id",
            }:
                raise _SettingsValidationError(field_prefix)
            chat_id = chat["chat_id"]
            if chat_id not in app.chat_download_config:
                raise _SettingsValidationError(f"{field_prefix}.chat_id")
            normalized_chat = {"chat_id": chat_id}
            if "last_read_message_id" in chat:
                normalized_chat["last_read_message_id"] = _validate_settings_int(
                    chat["last_read_message_id"],
                    f"{field_prefix}.last_read_message_id",
                    minimum=0,
                    maximum=2**63 - 1,
                )
            if "download_filter" in chat:
                normalized_chat["download_filter"] = _validate_settings_string(
                    chat["download_filter"],
                    f"{field_prefix}.download_filter",
                )
            if "upload_telegram_chat_id" in chat:
                upload_chat_id = chat["upload_telegram_chat_id"]
                if isinstance(upload_chat_id, bool) or not isinstance(
                    upload_chat_id,
                    (str, int),
                ):
                    raise _SettingsValidationError(
                        f"{field_prefix}.upload_telegram_chat_id"
                    )
                normalized_chat["upload_telegram_chat_id"] = str(upload_chat_id)
            normalized_chats.append(normalized_chat)
        normalized["chats"] = normalized_chats
    return normalized


def _settings_from_app(app: Application) -> dict:
    """Serialize advanced download settings for the web UI."""

    return {
        "save_path": app.save_path,
        "media_types": list(app.media_types),
        "file_formats": {
            media_type: list(app.file_formats.get(media_type, []))
            for media_type in FILE_FORMAT_TYPES
        },
        "file_path_prefix": list(app.file_path_prefix),
        "file_name_prefix": list(app.file_name_prefix),
        "file_name_prefix_split": app.file_name_prefix_split,
        "max_download_task": app.max_download_task,
        "max_concurrent_transmissions": app.max_concurrent_transmissions,
        "start_timeout": app.start_timeout,
        "date_format": app.date_format,
        "hide_file_name": app.hide_file_name,
        "drop_no_audio_video": app.drop_no_audio_video,
        "enable_download_txt": app.enable_download_txt,
        "after_upload_telegram_delete": app.after_upload_telegram_delete,
        "upload_drive": {
            "enable_upload_file": app.cloud_drive_config.enable_upload_file,
            "upload_adapter": app.cloud_drive_config.upload_adapter,
            "rclone_path": app.cloud_drive_config.rclone_path,
            "remote_dir": app.cloud_drive_config.remote_dir,
            "before_upload_file_zip": app.cloud_drive_config.before_upload_file_zip,
            "after_upload_file_delete": app.cloud_drive_config.after_upload_file_delete,
        },
        "web": {
            "enable_web": app.enable_web,
            "web_host": app.web_host,
            "web_port": app.web_port,
        },
        "chats": [
            {
                "chat_id": chat_id,
                "last_read_message_id": chat_config.last_read_message_id,
                "download_filter": chat_config.download_filter or "",
                "upload_telegram_chat_id": chat_config.upload_telegram_chat_id or "",
            }
            for chat_id, chat_config in app.chat_download_config.items()
        ],
        "options": {
            "media_types": SUPPORTED_MEDIA_TYPES,
            "file_path_prefix": PATH_PREFIX_OPTIONS,
            "file_name_prefix": NAME_PREFIX_OPTIONS,
        },
    }


def _configured_settings_from_app(app: Application) -> dict:
    """Overlay persisted restart-required values onto the active settings."""

    configured = copy.deepcopy(_settings_from_app(app))
    config = app.config
    configured["save_path"] = str(config.get("save_path", app.save_path))
    configured["max_download_task"] = int(
        config.get("max_download_task", app.max_download_task)
    )
    configured["max_concurrent_transmissions"] = int(
        config.get(
            "max_concurrent_transmissions",
            app.max_concurrent_transmissions,
        )
    )
    configured["start_timeout"] = int(config.get("start_timeout", app.start_timeout))

    upload_config = config.get("upload_drive")
    if isinstance(upload_config, dict):
        configured["upload_drive"]["upload_adapter"] = str(
            upload_config.get(
                "upload_adapter",
                app.cloud_drive_config.upload_adapter,
            )
        )

    configured["web"] = {
        "enable_web": _as_bool(config.get("enable_web"), app.enable_web),
        "web_host": str(config.get("web_host", app.web_host)),
        "web_port": int(config.get("web_port", app.web_port)),
    }
    return configured


def _settings_apply_result(app: Application) -> SettingsApplyResult:
    """Return active/configured values and exact pending-restart fields."""

    active = _settings_from_app(app)
    configured = _configured_settings_from_app(app)
    restart_fields = []
    comparisons = (
        ("save_path", active["save_path"], configured["save_path"]),
        (
            "max_download_task",
            active["max_download_task"],
            configured["max_download_task"],
        ),
        (
            "max_concurrent_transmissions",
            active["max_concurrent_transmissions"],
            configured["max_concurrent_transmissions"],
        ),
        (
            "start_timeout",
            active["start_timeout"],
            configured["start_timeout"],
        ),
        (
            "upload_drive.upload_adapter",
            active["upload_drive"]["upload_adapter"],
            configured["upload_drive"]["upload_adapter"],
        ),
        (
            "web.enable_web",
            active["web"]["enable_web"],
            configured["web"]["enable_web"],
        ),
        (
            "web.web_host",
            active["web"]["web_host"],
            configured["web"]["web_host"],
        ),
        (
            "web.web_port",
            active["web"]["web_port"],
            configured["web"]["web_port"],
        ),
    )
    for field_name, active_value, configured_value in comparisons:
        if active_value != configured_value:
            restart_fields.append(field_name)
    return SettingsApplyResult(
        active_settings=active,
        configured_settings=configured,
        restart_fields=tuple(sorted(restart_fields)),
    )


def _update_chat_config(app: Application, chats: Any) -> None:
    """Apply editable per-chat download settings."""

    if not isinstance(chats, list):
        return

    config_chats = app.config.setdefault("chat", [])
    chat_config_by_id = {
        chat.get("chat_id"): chat for chat in config_chats if isinstance(chat, dict)
    }
    for chat_payload in chats:
        if not isinstance(chat_payload, dict):
            continue
        chat_id = chat_payload.get("chat_id")
        if chat_id not in app.chat_download_config:
            continue

        chat_config = app.chat_download_config[chat_id]
        if "download_filter" in chat_payload:
            chat_config.download_filter = chat_payload["download_filter"]
        if "last_read_message_id" in chat_payload:
            chat_config.last_read_message_id = chat_payload["last_read_message_id"]
        if "upload_telegram_chat_id" in chat_payload:
            upload_chat_id = chat_payload["upload_telegram_chat_id"].strip()
            chat_config.upload_telegram_chat_id = upload_chat_id or None

        config_entry = chat_config_by_id.get(chat_id)
        if config_entry is None:
            config_entry = {"chat_id": chat_id}
            config_chats.append(config_entry)
            chat_config_by_id[chat_id] = config_entry
        if "last_read_message_id" in chat_payload:
            config_entry["last_read_message_id"] = chat_config.last_read_message_id
        if "download_filter" in chat_payload:
            config_entry["download_filter"] = chat_config.download_filter
        if "upload_telegram_chat_id" in chat_payload:
            if chat_config.upload_telegram_chat_id:
                config_entry["upload_telegram_chat_id"] = (
                    chat_config.upload_telegram_chat_id
                )
            else:
                config_entry.pop("upload_telegram_chat_id", None)


async def _apply_settings_owned(
    app: Application,
    payload: dict,
) -> SettingsApplyResult:
    """Apply hot fields and persist restart-required fields on the owner loop."""

    payload = _normalize_settings_payload(app, payload)

    if "save_path" in payload:
        app.config["save_path"] = payload["save_path"]

    if "media_types" in payload:
        app.media_types = payload["media_types"]
        app.config["media_types"] = payload["media_types"]

    if "file_formats" in payload:
        app.file_formats = payload["file_formats"]
        app.config["file_formats"] = payload["file_formats"]

    if "file_path_prefix" in payload:
        app.file_path_prefix = payload["file_path_prefix"]
        app.config["file_path_prefix"] = payload["file_path_prefix"]

    if "file_name_prefix" in payload:
        app.file_name_prefix = payload["file_name_prefix"]
        app.config["file_name_prefix"] = payload["file_name_prefix"]

    if "file_name_prefix_split" in payload:
        app.file_name_prefix_split = payload["file_name_prefix_split"]
        app.config["file_name_prefix_split"] = app.file_name_prefix_split

    if "max_download_task" in payload:
        app.config["max_download_task"] = payload["max_download_task"]

    if "max_concurrent_transmissions" in payload:
        app.config["max_concurrent_transmissions"] = payload[
            "max_concurrent_transmissions"
        ]

    if "start_timeout" in payload:
        app.config["start_timeout"] = payload["start_timeout"]

    if "date_format" in payload:
        app.date_format = payload["date_format"]
        app.config["date_format"] = app.date_format

    for key in (
        "hide_file_name",
        "drop_no_audio_video",
        "enable_download_txt",
        "after_upload_telegram_delete",
    ):
        if key in payload:
            setattr(app, key, payload[key])
            app.config[key] = getattr(app, key)

    if "upload_drive" in payload:
        upload_drive = payload["upload_drive"]
        upload_config = app.config.setdefault("upload_drive", {})
        for key in (
            "enable_upload_file",
            "before_upload_file_zip",
            "after_upload_file_delete",
        ):
            if key in upload_drive:
                setattr(app.cloud_drive_config, key, upload_drive[key])
                upload_config[key] = getattr(app.cloud_drive_config, key)
        if "upload_adapter" in upload_drive:
            upload_config["upload_adapter"] = upload_drive["upload_adapter"]
        if "remote_dir" in upload_drive:
            app.cloud_drive_config.remote_dir = upload_drive["remote_dir"]
            upload_config["remote_dir"] = app.cloud_drive_config.remote_dir

    if "web" in payload:
        web_config = payload["web"]
        if "web_host" in web_config:
            app.config["web_host"] = web_config["web_host"]
        if "web_port" in web_config:
            app.config["web_port"] = web_config["web_port"]
        if "enable_web" in web_config:
            app.config["enable_web"] = web_config["enable_web"]

    if "chats" in payload:
        _update_chat_config(app, payload["chats"])
    app.update_config(True)
    return _settings_apply_result(app)


@_flask_app.route("/api/settings", methods=["GET", "POST"])
@login_required
@_require_csrf
def web_settings():
    """Read or update advanced download settings."""

    app = _active_app()
    if request.method == "GET":
        result = _settings_apply_result(app)
        return jsonify({**result.configured_settings, **result.to_dict()})

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "invalid json"}), 400

    try:
        result = wait_for_web_command(
            submit_web_coroutine(
                getattr(app, "loop", None),
                _apply_settings_owned(app, payload),
            ),
            timeout=10,
        )
    except WebCommandTimeout:
        return jsonify({"ok": False, "error": "settings update timed out"}), 503
    except _SettingsValidationError as error:
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "invalid settings",
                    "error_code": "invalid_settings",
                    "field": error.field,
                }
            ),
            400,
        )
    except RuntimeError:
        return jsonify({"ok": False, "error": "service unavailable"}), 503
    return jsonify(
        {
            "ok": True,
            "settings": result.configured_settings,
            **result.to_dict(),
        }
    )
