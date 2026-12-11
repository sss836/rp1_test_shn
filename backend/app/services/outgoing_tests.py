"""Read the manufacturing service using its own viewer session.

At the site, ``site_write`` also forwards a few administrator writes as the browser's own
site session (see ``site_write``).
"""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
from pathlib import Path
import ssl
from threading import BoundedSemaphore, Lock
from urllib.parse import urlsplit

import httpx

from app.core.config import get_settings
from app.core.errors import ApiError
from app.services.internal_identity import HEADER as INTERNAL_IDENTITY_HEADER


site_token = ContextVar("site_token", default="")
# Signed identity for this request's reads from mfg-api (empty when not configured).
site_assertion = ContextVar("site_assertion", default="")
# mfg-api on the site's Docker network; the api reaches it directly, not through nginx.
MFG_API_ORIGIN = "http://mfg-api:8000"
# Upstream refusals whose code and message are shown as they are. 401 is not among them:
# this api already accepted the session, so a 401 from mfg-api is a configuration fault and
# must not look like the browser's session expiring.
SITE_WRITE_PASSTHROUGH = (403, 404, 409, 422)


class ManufacturingReader:
    def __init__(self):
        self._lock = Lock()
        self._site_reads = BoundedSemaphore(8)
        self._token = ""
        self._expires = 0.0

    def _session(self, client, settings, expired=""):
        with self._lock:
            if self._token and self._token != expired and self._expires > datetime.now(timezone.utc).timestamp() + 30:
                return self._token
            try:
                credentials = json.loads(Path(settings.mfg_reader_credentials_file).read_text())
                login = {"username": credentials["username"], "password": credentials["password"], "client": "web"}
            except (OSError, ValueError, TypeError, KeyError):
                raise ApiError(503, "mfg_credentials", "请配置量产服务的专用只读账号。") from None
            # Detect a Reliability Platform URL before sending factory credentials.
            config = client.get("/api/v1/auth/config")
            if not config.is_success or not config.json().get("data", {}).get("app_id"):
                raise ApiError(502, "mfg_identity", "配置的地址未返回量产认证服务信息。")
            response = client.post("/api/v1/auth/login", json=login)
            if not response.is_success:
                raise ApiError(503, "mfg_login", "量产只读账号登录失败，请核对接口版本与账号配置。")
            identity = response.json()["data"]
            if identity["user"].get("system") != "MFG" or identity["user"].get("mfg_roles") != ["MFG_VIEWER"]:
                raise ApiError(503, "mfg_identity", "接入账号必须仅具有量产查看权限。")
            self._expires = datetime.fromisoformat(identity["expires_at"]).timestamp()
            self._token = response.cookies["rp1_session"]
            return self._token

    @contextmanager
    def stream(self, path, params=None):
        settings = get_settings()
        if settings.mfg_site_integrated:
            token = site_token.get()
            if not token:
                raise ApiError(401, "login_required", "请登录工厂端。")
            if not self._site_reads.acquire(blocking=False):
                raise ApiError(503, "mfg_busy", "量产查询繁忙，请稍后刷新。")
            try:
                assertion = site_assertion.get()
                headers = {INTERNAL_IDENTITY_HEADER: assertion} if assertion else {}
                with httpx.Client(base_url=MFG_API_ORIGIN, timeout=12, trust_env=False,
                                  cookies={"rp1_session": token}, headers=headers) as client:
                    with client.stream("GET", path, params=params) as response:
                        if not response.is_success:
                            code = response.status_code if response.status_code in (401, 403, 404, 422) else 502
                            raise ApiError(code, "mfg_read_failed", "工厂记录暂不可读，请核对账号或记录。")
                        yield response
                        return
            except httpx.HTTPError as exc:
                raise ApiError(502, "mfg_unavailable", "量产服务连接异常，请稍后重试。") from exc
            finally:
                self._site_reads.release()
        if not settings.mfg_reader_credentials_file:
            raise ApiError(503, "mfg_unconfigured", "尚未配置量产结果数据源。")
        origin = urlsplit(settings.mfg_reader_origin)
        if origin.scheme != "https" or not origin.hostname or origin.username or origin.password or origin.query or origin.fragment or origin.path not in {"", "/"}:
            raise ApiError(503, "mfg_configuration", "量产数据源需要独立的 HTTPS 服务地址。")
        try:
            tls = ssl.create_default_context(cafile=settings.mfg_reader_ca_file or None)
            with httpx.Client(base_url=settings.mfg_reader_origin, verify=tls, timeout=6, trust_env=False) as client:
                token = self._session(client, settings)
                for attempt in range(2):
                    with client.stream("GET", path, params=params, headers={"Cookie": "rp1_session=" + token}) as response:
                        if response.status_code == 401 and attempt == 0:
                            token = self._session(client, settings, expired=token)
                            continue
                        if response.status_code == 404:
                            raise ApiError(404, "mfg_not_found", "量产服务没有这条记录。")
                        if not response.is_success:
                            raise ApiError(502, "mfg_read_failed", "量产结果暂不可读，请核对连接与只读权限。")
                        yield response
                        return
        except (httpx.HTTPError, OSError, ValueError, KeyError, AttributeError, TypeError):
            raise ApiError(502, "mfg_unavailable", "量产服务连接、证书或响应异常，请稍后重试。") from None

    def read(self, path, params=None, *, pdf=False):
        with self.stream(path, params) as response:
            raw = bytearray()
            for chunk in response.iter_bytes():
                raw.extend(chunk)
                if len(raw) > 32 * 1024**2:
                    raise ApiError(502, "mfg_response_limit", "量产结果超过单次读取上限。")
            if pdf:
                if response.headers.get("content-type", "").split(";")[0] != "application/pdf" or not raw.startswith(b"%PDF-"):
                    raise ApiError(502, "mfg_invalid_report", "量产服务返回的报告格式异常。")
                return bytes(raw)
            return json.loads(raw)["data"]


def site_write(path, *, csrf_cookie, csrf_header, idempotency_key, body=None):
    """POST to mfg-api as the caller's own site session and return its ``data``.

    No ``X-RP1-Internal-Identity`` assertion is sent: mfg-api accepts those for reads only.
    It checks a write by asking ``/api/v1/factory/site-identity`` with the session cookie,
    the CSRF cookie and the X-CSRF-Token header forwarded here, so the session, its role and
    its CSRF token are verified again for this one request. mfg-api's own role rule decides.
    """
    token = site_token.get()
    if not get_settings().mfg_site_integrated:
        raise ApiError(404, "mfg_site_only", "只有现场一体部署可以在平台处理量产审批任务。")
    if not token:
        raise ApiError(401, "login_required", "请登录工厂端。")
    headers = {"X-CSRF-Token": csrf_header, "Idempotency-Key": idempotency_key}
    try:
        with httpx.Client(base_url=MFG_API_ORIGIN, timeout=12, trust_env=False,
                          cookies={"rp1_session": token, "rp1_csrf": csrf_cookie}) as client:
            response = client.post(path, headers=headers, json=body)
    except httpx.HTTPError as exc:
        # The write may have committed before the answer was lost; the same Idempotency-Key
        # replays it instead of acting twice.
        raise ApiError(502, "mfg_unavailable", "量产服务没有应答，请用同一操作重试或刷新后核对。") from exc
    try:
        body = response.json()
    except ValueError:
        body = None
    if response.is_success and isinstance(body, dict) and "data" in body:
        return body["data"]
    error = body.get("error") if isinstance(body, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    if (response.status_code in SITE_WRITE_PASSTHROUGH and isinstance(code, str) and isinstance(message, str)
            and 0 < len(code) <= 64 and 0 < len(message) <= 500):
        raise ApiError(response.status_code, code, message)
    raise ApiError(502, "mfg_write_failed", "量产服务未完成此操作，请稍后重试。")


reader = ManufacturingReader()
