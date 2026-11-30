"""Read the manufacturing service using its own viewer session."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import ssl
from threading import Lock
from urllib.parse import urlsplit

import httpx

from app.core.config import get_settings
from app.core.errors import ApiError


class ManufacturingReader:
    def __init__(self):
        self._lock = Lock()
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


reader = ManufacturingReader()
