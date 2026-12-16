"""Authenticated reliability_v1 summary and verified CSV archive transport."""

from __future__ import annotations

import logging
import hashlib
import copy
import http.cookiejar
import json
import os
import re
import socket
import ssl
import tarfile
import threading
import time
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from typing import Any, Mapping
from urllib import error, request, parse

import yaml

from factory_hmi.client import is_loopback_gateway
from factory_hmi.core.identity import build_execution_code
from .outbox import Outbox, OutboxItem
from .delivery import ReceiptError, YieldTransfer, review_text, segment_offsets
from .uploader import PlatformError, read_secret


DEFAULT_PROFILE_PATH = (
    Path(__file__).resolve().parents[1] / "config" / "reliability_platform.yaml"
)
_PROFILE_REQUIRED = (
    "campaign_id",
    "cycle_id",
    "segment_id",
    "asset_id",
    "configuration_id",
    "test_case_version_id",
    "station_id",
)

_ARCHIVE_UPLOAD_PATH = re.compile(
    r"/api/v1/archives/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}"
    r"-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}/(?:content|segments/(?P<sequence>0|[1-9][0-9]{0,3}))"
    r"\?offset=(?:0|[1-9][0-9]*)"
)
_LOGIN_PATH = "/api/v1/auth/login"
_STANDALONE_PLATFORM_URL = "http://127.0.0.1:8080"
_CA_LABELS = {
    "workstation_ca_file": "工位 config/platform-ca.crt",
    "environment_ca": "进程证书环境配置",
    "system_ca": "系统证书信任",
    "not_applicable": "未使用 HTTPS",
}
_LOGIN_HTTP_FAILURES = {
    401: ("platform_credentials_rejected", "平台拒绝登录，请核对账号、密码及账号状态。"),
    403: ("platform_login_forbidden", "平台禁止此账号登录，请核对账号状态和权限。"),
    404: ("platform_login_route_missing", "已连接该地址，但未找到平台登录接口。"),
    407: ("platform_proxy_rejected", "代理拒绝转发平台登录请求，请核对工位代理配置。"),
    429: ("platform_login_rate_limited", "平台限制登录频率，请稍后重试。"),
}


def _archive_summary(summary: Mapping[str, Any], context: Mapping[str, Any]) -> str:
    """Keep the archive facts field bounded, without changing the v1 schema."""
    from factory_hmi.desktop.operator_review import analysis_text

    text = analysis_text(summary)
    channels = context.get("rp_measurements")
    if not channels:
        return text[:500]

    def peak(key: str, unit: str) -> str:
        maximum = max((motor[key] for motor in channels.values() if motor.get(key) is not None), default=None)
        return "未记录" if maximum is None else f"{maximum:.3f} {unit}"

    rp = (f"RP {len(channels)} 轴，电流绝对峰值 {peak('motor_current_peak_abs_a', 'A')}，"
          f"MOS 最高温度 {peak('mos_temperature_peak_c', '°C')}，未上报力矩。")
    return (rp + text)[:500]


def _connection_diagnostics(url: str) -> dict[str, str]:
    """Report the origin and trust source without URL credentials or local paths."""
    try:
        parsed = parse.urlsplit(url)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return {"platform_origin": "", "ca_source": "not_applicable"}
    if not host or parsed.scheme not in {"http", "https"}:
        return {"platform_origin": "", "ca_source": "not_applicable"}
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority += f":{port}"
    ca_file = os.environ.get("SSL_CERT_FILE", "")
    state_dir = os.environ.get("RP1_HMI_STATE_ROOT", "")
    if parsed.scheme != "https":
        source = "not_applicable"
    elif ca_file and state_dir and Path(ca_file) == Path(state_dir) / "config/platform-ca.crt":
        source = "workstation_ca_file"
    elif ca_file or os.environ.get("SSL_CERT_DIR"):
        source = "environment_ca"
    else:
        source = "system_ca"
    return {"platform_origin": f"{parsed.scheme}://{authority}", "ca_source": source}


def platform_connection_diagnostics() -> dict[str, str]:
    return _connection_diagnostics(os.environ.get("RP1_FACTORY_PLATFORM_URL", _STANDALONE_PLATFORM_URL))


class PlatformLoginError(PlatformError):
    """Safe login error crossing the local gateway boundary."""

    def __init__(self, code: str, message: str, connection: Mapping[str, str], *,
                 gateway_status: int, upstream_status: int | None = None) -> None:
        origin = connection["platform_origin"] or "未配置"
        ca = _CA_LABELS[connection["ca_source"]]
        super().__init__(f"{message} 平台地址 {origin}。证书来源 {ca}。", status=upstream_status)
        self.gateway_status = gateway_status
        self.detail = {"code": code, "message": str(self), **connection, "upstream_status": upstream_status}


def load_test_profiles(path: Path | str | None = None) -> list[dict[str, Any]]:
    profile_path = Path(path or DEFAULT_PROFILE_PATH).expanduser().resolve()
    raw = yaml.safe_load(profile_path.read_text(encoding="utf-8")) or {}
    profiles = raw.get("profiles") if isinstance(raw, Mapping) else None
    if profiles is None:
        return []
    if not isinstance(profiles, list):
        raise ValueError("reliability platform profiles must be a list")
    result: list[dict[str, Any]] = []
    keys: set[str] = set()
    for raw_profile in profiles:
        if not isinstance(raw_profile, Mapping):
            raise ValueError("each reliability platform profile must be a mapping")
        profile = dict(raw_profile)
        profile["test_case_id"] = str(profile.get("test_case_code") or profile.get("case_code") or profile.get("test_case_id") or "").strip().upper()
        profile["sample_id"] = str(profile.get("asset_code") or profile.get("sample_id") or "").strip().upper()
        profile["bench_id"] = str(profile.get("station_code") or profile.get("bench_id") or "").strip().upper()
        key = str(profile.get("key") or "").strip()
        label = str(profile.get("label") or "").strip()
        if not key or not label:
            raise ValueError("each platform profile requires key and label")
        if key in keys:
            raise ValueError(f"duplicate platform profile key: {key}")
        keys.add(key)
        missing = [name for name in _PROFILE_REQUIRED if not str(profile.get(name) or "").strip()]
        missing.extend(name for name in ("test_case_id", "sample_id", "bench_id") if not profile[name])
        for aliases in (("test_case_code", "case_code", "test_case_id"), ("asset_code", "sample_id"), ("station_code", "bench_id")):
            values = {str(raw_profile[name]).strip().upper() for name in aliases if raw_profile.get(name)}
            if len(values) > 1:
                missing.append("/".join(aliases) + " 编号不一致")
        if not missing:
            try:
                build_execution_code(profile["test_case_id"], datetime.now(timezone.utc), profile["sample_id"], profile["bench_id"])
            except ValueError as exc:
                missing.append(str(exc))
        profile["ready"] = not missing
        profile["missing"] = missing
        subject_map = profile.get("subject_map") or {}
        if not isinstance(subject_map, Mapping):
            raise ValueError(f"profile {key} subject_map must be a mapping")
        profile["subject_map"] = {
            str(joint): str(subject)
            for joint, subject in subject_map.items()
            if str(joint).strip() and str(subject).strip()
        }
        result.append(profile)
    return result


def profiles_from_setup(
    campaigns: list[Any],
    contexts_by_campaign: Mapping[str, list[Any]],
    stations: list[Any],
) -> list[dict[str, Any]]:
    """Turn platform campaign contexts into selectable HMI profiles."""
    station_by_id = {
        str(station.get("id")): station
        for station in stations
        if isinstance(station, Mapping) and station.get("id")
    }
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for campaign in campaigns:
        if not isinstance(campaign, Mapping):
            continue
        if str(campaign.get("status") or "") not in {"PLANNED", "ACTIVE"}:
            continue
        campaign_id = str(campaign.get("id") or "")
        raw_stages = campaign.get("stages")
        stages = [
            {
                "sequence_no": int(stage.get("sequence_no") or 1),
                "stage_name": str(stage.get("stage_name") or "").strip(),
            }
            for stage in raw_stages
            if isinstance(stage, Mapping) and str(stage.get("stage_name") or "").strip()
        ] if isinstance(raw_stages, list) else []
        if not stages:
            stages = [{"sequence_no": 1, "stage_name": "测试阶段1"}]
        for item in contexts_by_campaign.get(campaign_id) or []:
            if not isinstance(item, Mapping) or str(item.get("status") or "") == "CANCELLED":
                continue
            raw_context = item.get("context")
            ctx = raw_context if isinstance(raw_context, Mapping) else {}
            case_code = str(item.get("case_code") or "").strip().upper()
            asset_code = str(item.get("asset_code") or "").strip().upper()
            station = station_by_id.get(str(ctx.get("station_id") or ""))
            station_code = str((station or {}).get("code") or "").strip().upper()
            version = str(item.get("version") or "")
            key = str(item.get("id") or f"{case_code}:{asset_code}:{ctx.get('cycle_id')}")
            if not key or key in seen:
                continue
            seen.add(key)
            profile = {
                "key": key,
                "label": " · ".join(
                    part for part in (case_code, version, asset_code, station_code) if part
                ),
                "case_code": case_code,
                "test_case_id": case_code,
                "test_case_code": case_code,
                "test_case_version": version,
                "version": version,
                "sample_id": asset_code,
                "asset_code": asset_code,
                "bench_id": station_code,
                "station_code": station_code,
                "campaign_id": str(ctx.get("campaign_id") or campaign_id),
                "cycle_id": str(ctx.get("cycle_id") or ""),
                "segment_id": str(ctx.get("segment_id") or ""),
                "asset_id": str(ctx.get("asset_id") or item.get("asset_id") or ""),
                "configuration_id": str(ctx.get("configuration_id") or ""),
                "test_case_version_id": str(
                    ctx.get("test_case_version_id") or item.get("test_case_version_id") or ""
                ),
                "station_id": str(ctx.get("station_id") or ""),
                "stages": stages,
                "subject_map": {},
            }
            missing = [name for name in _PROFILE_REQUIRED if not str(profile.get(name) or "").strip()]
            for name, value in (
                ("test_case_id", case_code),
                ("sample_id", asset_code),
                ("station_code", station_code),
            ):
                if not value:
                    missing.append(name)
            if not missing:
                try:
                    build_execution_code(
                        case_code, datetime.now(timezone.utc), asset_code, station_code
                    )
                except ValueError as exc:
                    missing.append(str(exc))
            profile["ready"] = not missing
            profile["missing"] = missing
            result.append(profile)
    result.sort(key=lambda item: (item["case_code"], item["sample_id"], item["key"]))
    return result


class ReliabilityPlatformClient:
    """Cookie/CSRF client for summary approval; obsolete ingestion calls fail closed."""

    def __init__(self, base_url: str, api_key: str = "", *, timeout: float = 30.0) -> None:
        self.base_url = base_url.strip().rstrip("/")
        if not self.base_url.startswith(("http://", "https://")):
            raise ValueError("platform URL must be absolute http(s)")
        self.api_key = api_key.strip()
        self.timeout = float(timeout)
        self.cookies = http.cookiejar.CookieJar()
        handlers: list[request.BaseHandler] = [request.HTTPCookieProcessor(self.cookies)]
        if is_loopback_gateway(self.base_url) or os.environ.get("RP1_FACTORY_PLATFORM_DIRECT") == "1":
            handlers.append(request.ProxyHandler({}))
        self._operator_opener = request.build_opener(*handlers)
        self._operator_lock = threading.RLock()

    def connection_diagnostics(self) -> dict[str, str]:
        return _connection_diagnostics(self.base_url)

    def _login_failure(self, failure: Exception) -> PlatformLoginError:
        connection = self.connection_diagnostics()
        status = failure.status if isinstance(failure, PlatformError) else None
        if status is not None:
            code, message = _LOGIN_HTTP_FAILURES.get(
                status, ("platform_login_http_error", f"平台登录接口返回 HTTP {status}。"),
            )
            return PlatformLoginError(code, message, connection,
                                      gateway_status=status if 400 <= status < 500 else 502,
                                      upstream_status=status)
        # urllib usually wraps TLS, DNS and connection errors in URLError. A
        # response-body timeout or TLS failure can also surface directly.
        transport = failure.__cause__ if isinstance(failure, PlatformError) else failure
        reason = transport.reason if isinstance(transport, error.URLError) else transport
        gateway_status = 502
        if isinstance(reason, ssl.SSLCertVerificationError):
            code, message = "platform_certificate_failed", "平台证书校验失败，请核对可信 CA 和地址是否与证书匹配。"
        elif isinstance(reason, ssl.SSLError):
            code, message = "platform_tls_failed", "平台 TLS 握手失败，请核对 HTTPS 端口和服务。"
        elif isinstance(reason, socket.gaierror):
            code, message = "platform_dns_failed", "无法解析平台地址，请核对工位 DNS 和配置。"
        elif isinstance(reason, TimeoutError):
            code, message = "platform_login_timeout", "等待平台登录响应超时，请核对网络和服务状态。"
            gateway_status = 504
        elif isinstance(reason, OSError) or isinstance(transport, error.URLError):
            code, message = "platform_connection_failed", "无法连接平台，请核对工位网络路由、代理和平台监听。"
        else:
            code, message = "platform_login_response_invalid", "已联系平台地址，但登录响应格式无效。"
        return PlatformLoginError(code, message, connection, gateway_status=gateway_status)

    def _call(
        self,
        method: str,
        path: str,
        *,
        payload: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
        service_auth: bool = True,
        timeout: float | None = None,
        expect: str = "object",
        body: bytes | None = None,
    ) -> Any:
        if path.startswith("/api/v1/ingestion"):
            raise PlatformError("直接采集提交已停用，原始 CSV 必须通过核实后的专用归档与审批流程。", status=410)
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-Change-Reason": "factory HMI execution ingestion",
        }
        if service_auth:
            if not self.api_key:
                raise PlatformError("测试数据提交未配置服务凭据；上位机在线监控仍可使用账号登录。")
            headers["Authorization"] = f"Bearer {self.api_key}"
        else:
            for cookie in self.cookies:
                if cookie.name == "rp1_csrf":
                    headers["X-CSRF-Token"] = cookie.value
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        if body is not None:
            upload = _ARCHIVE_UPLOAD_PATH.fullmatch(path)
            if (method != "PUT" or upload is None
                    or (upload.group("sequence") is not None and int(upload.group("sequence")) >= 4096)):
                raise PlatformError("原始 CSV 仅允许使用专用归档分块接口")
            if len(body) > 4 * 1024 * 1024:
                raise ValueError("归档块不得超过 4 MiB")
            headers["Content-Type"] = "application/octet-stream"
        req = request.Request(
            f"{self.base_url}/{path.lstrip('/')}",
            data=body if body is not None else (json.dumps(dict(payload), ensure_ascii=False).encode("utf-8") if payload is not None else None),
            headers=headers,
            method=method,
        )
        try:
            if service_auth:
                with request.urlopen(req, timeout=timeout or self.timeout) as response:
                    raw = response.read()
            else:
                with self._operator_lock:
                    with self._operator_opener.open(req, timeout=timeout or self.timeout) as response:
                        raw = response.read()
        except error.HTTPError as exc:
            if path == _LOGIN_PATH:
                # Login replies may originate at a proxy. Do not render or retain
                # an arbitrary remote error body in the desktop or local logs.
                exc.close()
                raise PlatformError("平台拒绝登录请求。", status=exc.code) from None
            raw = exc.read()
            try:
                decoded = json.loads(raw.decode("utf-8"))
                detail = decoded.get("error", decoded.get("detail", decoded))
            except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
                detail = raw.decode("utf-8", errors="replace")
            raise PlatformError(
                f"{method} {path} failed: {detail or exc.reason}",
                status=exc.code,
            ) from exc
        except error.URLError as exc:
            raise PlatformError(f"cannot reach reliability platform: {exc.reason}") from exc
        value = json.loads(raw.decode("utf-8")) if raw else {}
        if not isinstance(value, dict):
            raise PlatformError(f"{method} {path} returned a non-object response")
        data = value.get("data", value)
        if expect == "list":
            if not isinstance(data, list):
                raise PlatformError(f"{method} {path} returned invalid DataEnvelope")
            return data
        if not isinstance(data, dict):
            raise PlatformError(f"{method} {path} returned invalid DataEnvelope")
        return data

    def authenticate_operator(self, username: str, password: str) -> dict[str, Any]:
        try:
            grant = self._call("POST", _LOGIN_PATH, payload={"username": username, "password": password},
                               service_auth=False)
            if not isinstance(grant.get("user"), Mapping) or not grant["user"]:
                raise ValueError("login response missing user")
            return grant
        except (PlatformError, OSError, HTTPException, ValueError) as exc:
            raise self._login_failure(exc) from None

    def _software_opener(self) -> Any:
        """Snapshot this session; a package transfer must never lock heartbeats.

        No redirects are accepted on this separate software channel. In
        particular, session cookies must not be forwarded to another host.
        """
        class NoRedirect(request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        jar = http.cookiejar.CookieJar()
        with self._operator_lock:
            for cookie in self.cookies:
                jar.set_cookie(copy.copy(cookie))
        return request.build_opener(NoRedirect(), request.HTTPCookieProcessor(jar))

    def software_latest(self, host: Mapping[str, Any]) -> dict[str, Any]:
        query = parse.urlencode({name: str(host.get(name) or "") for name in
                                 ("os_id", "os_version", "architecture", "current_version")})
        req = request.Request(f"{self.base_url}/api/v1/hmi/updates/latest?{query}",
                              headers={"Accept": "application/json"})
        try:
            with self._software_opener().open(req, timeout=3) as response:
                raw = response.read(262145)
            if len(raw) > 262144:
                raise ValueError("软件版本目录过大")
            payload = json.loads(raw)
            data = payload.get("data")
            if not isinstance(data, dict):
                raise ValueError("软件版本目录格式无效")
            return data
        except (OSError, ValueError) as exc:
            raise PlatformError(f"软件更新检查失败：{exc}") from exc

    def software_package(self, release_id: str) -> Any:
        if not re.fullmatch(r"[0-9a-f]{32}", release_id):
            raise ValueError("无效的软件发布编号")
        req = request.Request(
            f"{self.base_url}/api/v1/hmi/updates/releases/{release_id}/package",
            headers={"Accept": "application/octet-stream"},
        )
        try:
            return self._software_opener().open(req, timeout=10)
        except OSError as exc:
            raise PlatformError(f"软件下载失败：{exc}") from exc

    def _motor_firmware_request(self, suffix: str, target: Mapping[str, Any]):
        query = parse.urlencode({k: target[k] for k in ("model", "hardware", "protocol", "current_version")})
        req = request.Request(f"{self.base_url}/api/v1/hmi/motor-firmware/{suffix}?{query}",
                              headers={"Accept": "application/octet-stream" if suffix.endswith("package") else "application/json"})
        try:
            return self._software_opener().open(req, timeout=10)
        except OSError as exc:
            raise PlatformError("电机固件查询或下载失败，请核对登录、权限及分发服务") from exc

    def motor_firmware_releases(self, target: Mapping[str, Any]) -> dict[str, Any]:
        with self._motor_firmware_request("releases", target) as response:
            raw = response.read(262145)
        if len(raw) > 262144:
            raise PlatformError("适用电机固件目录过大")
        value = json.loads(raw).get("data")
        if not isinstance(value, dict) or not isinstance(value.get("releases"), list):
            raise PlatformError("电机固件目录格式无效")
        return value

    def motor_firmware_package(self, release_id: str, target: Mapping[str, Any]):
        if not re.fullmatch(r"[0-9a-f]{32}", release_id):
            raise ValueError("无效的电机固件发布编号")
        return self._motor_firmware_request(f"releases/{release_id}/package", target)

    def _motor_resource_request(self, suffix: str):
        req = request.Request(f"{self.base_url}/api/v1/hmi/motor-firmware-resources/{suffix}",
                              headers={"Accept": "application/octet-stream" if suffix.endswith("package") else "application/json"})
        try:
            return self._software_opener().open(req, timeout=10)
        except OSError as exc:
            raise PlatformError("电机资源查询或下载失败，请核对登录、权限及分发服务") from exc

    def motor_firmware_resource_releases(self) -> dict[str, Any]:
        with self._motor_resource_request("releases") as response:
            raw = response.read(262145)
        if len(raw) > 262144:
            raise PlatformError("电机下载资源目录过大")
        value = json.loads(raw).get("data")
        if (not isinstance(value, dict) or not isinstance(value.get("releases"), list)
                or value.get("artifact_type") != "motor_firmware_resource" or value.get("flash_eligible") is not False):
            raise PlatformError("电机下载资源目录格式无效")
        return value

    def motor_firmware_resource_package(self, release_id: str):
        if not re.fullmatch(r"[0-9a-f]{32}", release_id):
            raise ValueError("无效的电机资源发布编号")
        return self._motor_resource_request(f"releases/{release_id}/package")

    def heartbeat_presence(self, connection_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._call("PUT", f"/api/v1/hmi/presence/{connection_id}", payload=payload, service_auth=False, timeout=5)

    def disconnect_presence(self, connection_id: str) -> dict[str, Any]:
        return self._call("DELETE", f"/api/v1/hmi/presence/{connection_id}", service_auth=False, timeout=3)

    def logout_operator(self) -> None:
        try:
            self._call("POST", "/api/v1/auth/logout", service_auth=False, timeout=3)
        finally:
            self.cookies.clear()

    def submit_summary(self, payload: Mapping[str, Any], idempotency_key: str) -> dict[str, Any]:
        return self._call("POST", "/api/v1/submissions", payload=payload, idempotency_key=idempotency_key, service_auth=False)

    def create_archive(self, payload: Mapping[str, Any], key: str) -> dict[str, Any]:
        return self._call("POST", "/api/v1/archives", payload=payload, idempotency_key=key, service_auth=False)

    def import_archive(self, payload: Mapping[str, Any], key: str) -> dict[str, Any]:
        return self._call("POST", "/api/v1/archive-imports", payload=payload, idempotency_key=key, service_auth=False)

    def archive(self, archive_id: str) -> dict[str, Any]:
        return self._call("GET", f"/api/v1/archives/{archive_id}", service_auth=False)

    def archive_capabilities(self) -> dict[str, Any]:
        try:
            return self._call("GET", "/api/v1/archive-capabilities", service_auth=False)
        except PlatformError as exc:
            if exc.status == 404: return {"run_segments": False}
            raise

    def archive_segments(self, archive_id: str, manifest: Mapping[str, Any], key: str) -> dict[str, Any]:
        return self._call("POST", f"/api/v1/archives/{archive_id}/segments", payload=manifest, idempotency_key=key, service_auth=False)

    def archive_segment_chunk(self, archive_id: str, sequence: int, offset: int, body: bytes, key: str) -> dict[str, Any]:
        return self._call("PUT", f"/api/v1/archives/{archive_id}/segments/{sequence}?offset={offset}", body=body, idempotency_key=key, service_auth=False)

    def archive_segments_complete(self, archive_id: str, key: str) -> dict[str, Any]:
        return self._call("POST", f"/api/v1/archives/{archive_id}/segments-complete", payload={}, idempotency_key=key, service_auth=False)

    def archive_chunk(self, archive_id: str, offset: int, body: bytes, key: str) -> dict[str, Any]:
        return self._call("PUT", f"/api/v1/archives/{archive_id}/content?offset={offset}", body=body, idempotency_key=key, service_auth=False)

    def archive_action(self, archive_id: str, action: str, payload: Mapping[str, Any], key: str) -> dict[str, Any]:
        if action not in {"complete", "verification", "classification", "submit"}:
            raise ValueError("unsupported archive action")
        return self._call("POST", f"/api/v1/archives/{archive_id}/{action}", payload=payload, idempotency_key=key, service_auth=False)

    def submission(self, submission_id: str) -> dict[str, Any]:
        return self._call("GET", f"/api/v1/submissions/{submission_id}", service_auth=False)

    def find_submission(self, execution_uuid: str) -> dict[str, Any] | None:
        """Read visible receipts, including lost legacy replies, before recovery."""
        from uuid import UUID
        expected = str(UUID(execution_uuid))
        before = None
        seen = set()
        for _ in range(10):
            path = "/api/v1/submissions?limit=100" + (f"&before={before}" if before is not None else "")
            page = self._call("GET", path, service_auth=False)
            if not isinstance(page, Mapping) or not isinstance(page.get("items"), list):
                raise ValueError("平台审批列表不可用，不能确认旧请求状态")
            for item in page["items"]:
                if not isinstance(item, Mapping) or not item.get("id"):
                    raise ValueError("平台审批列表缺少记录身份")
                receipt = self.submission(str(UUID(str(item["id"]))))
                if not isinstance(receipt, Mapping) or not receipt.get("execution_uuid"):
                    raise ValueError("平台审批回执缺少执行身份")
                if str(UUID(str(receipt["execution_uuid"]))) == expected:
                    return dict(receipt)
            cursor = page.get("next_cursor")
            if cursor is None:
                return None
            if not isinstance(cursor, int) or isinstance(cursor, bool) or cursor <= 0 or cursor in seen:
                raise ValueError("平台审批列表分页无效，不能确认旧请求状态")
            seen.add(cursor)
            before = cursor
        raise ValueError("平台审批记录较多，尚未完成旧请求回执核对；请联系维护员")

    def register_execution(
        self, payload: Mapping[str, Any], idempotency_key: str
    ) -> dict[str, Any]:
        return self._call(
            "POST",
            "/api/v1/ingestion/executions",
            payload=payload,
            idempotency_key=idempotency_key,
        )

    def events(
        self,
        producer_execution_key: str,
        payload: Mapping[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any]:
        return self._call(
            "POST",
            f"/api/v1/ingestion/executions/by-producer/{producer_execution_key}/events",
            payload=payload,
            idempotency_key=idempotency_key,
        )

    def telemetry(
        self,
        producer_execution_key: str,
        payload: Mapping[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any]:
        return self._call(
            "POST",
            f"/api/v1/ingestion/executions/by-producer/{producer_execution_key}/telemetry",
            payload=payload,
            idempotency_key=idempotency_key,
        )

    def artifact(
        self,
        producer_execution_key: str,
        payload: Mapping[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any]:
        return self._call(
            "POST",
            f"/api/v1/ingestion/executions/by-producer/{producer_execution_key}/artifacts",
            payload=payload,
            idempotency_key=idempotency_key,
        )

    def finish(
        self,
        producer_execution_key: str,
        payload: Mapping[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any]:
        return self._call(
            "POST",
            f"/api/v1/ingestion/executions/by-producer/{producer_execution_key}/finish",
            payload=payload,
            idempotency_key=idempotency_key,
        )


def _iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def _extract_summary(bundle: Path) -> dict[str, Any]:
    # Only the bounded aggregate is read. Never extract or serialize raw.csv.
    with tarfile.open(bundle, "r:gz") as archive:
        member = archive.getmember("analysis/summary.json")
        if member.size > 65536 or not member.isfile():
            raise ValueError("local summary is invalid or too large")
        handle = archive.extractfile(member)
        if handle is None:
            raise ValueError("execution bundle is missing summary")
        value = json.loads(handle.read(65537).decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("local summary must be an object")
        return value


class ReliabilityUploaderWorker:
    """Submit frozen summaries, then poll independent approval decisions."""

    def __init__(
        self,
        outbox: Outbox,
        client: ReliabilityPlatformClient,
        *,
        poll_interval_s: float = 2.0,
        presence: Any | None = None,
    ) -> None:
        self.outbox = outbox
        self.client = client
        self.poll_interval_s = poll_interval_s
        self.presence = presence
        self.station_id = "reliability-v1"
        self._identity = ""
        self._submission_lock = threading.RLock()
        self._cycle_lock = threading.Lock()
        self._switching = threading.Event()
        self._session_generation = 0
        self._station_cache = None
        self._last_poll = 0.0
        self._poll_error = ""
        self._queue_status = {}
        self._active_transfer = {}
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def authenticate(self, username: str, password: str) -> dict[str, Any]:
        self._switching.set()
        try:
            with self._submission_lock:
                self._session_generation += 1
                self._station_cache = None
                grant = self._authenticate(username, password)
                if isinstance(self.outbox, Outbox):
                    self.outbox.resume_authenticated(self._identity)
                return grant
        finally:
            self._switching.clear()

    def context_profiles(self) -> list[dict[str, Any]]:
        with self._submission_lock:
            if not self._identity:
                return []
            campaigns = self.client._call(
                "GET", "/api/v1/setup/campaigns", service_auth=False, expect="list"
            )
            options = self.client._call("GET", "/api/v1/setup/options", service_auth=False)
            contexts: dict[str, list[Any]] = {}
            unique_campaigns = []
            for campaign in campaigns:
                if not isinstance(campaign, Mapping) or campaign.get("status") not in {"PLANNED", "ACTIVE"}:
                    continue
                if self._switching.is_set():
                    return []
                campaign_id = str(campaign.get("id") or "")
                if not campaign_id or campaign_id in contexts:
                    continue
                unique_campaigns.append(campaign)
                contexts[campaign_id] = self.client._call(
                    "GET",
                    f"/api/v1/setup/campaigns/{campaign_id}/contexts",
                    service_auth=False,
                    expect="list",
                )
            stations = options.get("stations") if isinstance(options.get("stations"), list) else []
            self._station_cache = (self._identity, time.monotonic(), stations)
            return profiles_from_setup(unique_campaigns, contexts, stations)

    def case_options(self) -> list[dict[str, Any]]:
        """Published cases are independent of sample/campaign coverage."""
        with self._submission_lock:
            if not self._identity:
                return []
            rows = self.client._call("GET", "/api/v1/setup/catalog", service_auth=False, expect="list")
            return [dict(row) for row in rows if isinstance(row, Mapping)
                    and row.get("enabled") and row.get("version_id")]

    def sample_options(self) -> list[dict[str, Any]]:
        # The client already serializes its cookie opener. No metadata/approval write.
        return self.client._call("GET", "/api/v1/hmi/samples", service_auth=False, expect="list", timeout=3)

    def station_options(self) -> list[dict[str, Any]]:
        with self._submission_lock:
            if not self._identity:
                return []
            cache = self._station_cache
            if cache and cache[0] == self._identity and time.monotonic() - cache[1] < 5:
                stations = cache[2]
            else:
                stations = self.client._call("GET", "/api/v1/setup/options", service_auth=False).get("stations", [])
            return [dict(item) for item in stations if isinstance(item, Mapping) and item.get("active", True)]

    def _authenticate(self, username: str, password: str) -> dict[str, Any]:
        if self._identity:
            self._clear_credentials()
        grant = self.client.authenticate_operator(username.strip(), password)
        user = grant.get("user") if isinstance(grant.get("user"), Mapping) else {}
        if user.get("must_change_password"):
            try:
                self.client.logout_operator()
            except PlatformError:
                pass
            raise PlatformError("请先在平台网页完成首次登录改密，再登录上位机。", status=403)
        if self.presence is not None:
            try:
                if getattr(self, "requested_bench", ""):
                    self.presence.pending_bench = self.requested_bench
                self.presence.connect()
            except Exception as exc:
                self.presence.disconnect()
                try:
                    self.client.logout_operator()
                except PlatformError:
                    pass
                code = getattr(exc, "status", None)
                note = ("请核对台架、工厂授权和其他窗口正在运行的分区" if code in {401,403,409}
                        else "请核对工位网络和平台连接")
                if isinstance(exc, ValueError):
                    note = "请核对正在运行的窗口与台架是否一致"
                if isinstance(exc, PlatformError) and code == 403 and re.fullmatch(r"[a-zA-Z ]{1,80}", str(exc)):
                    note += f"（{exc}）"
                raise PlatformLoginError("platform_presence_failed", f"账号认证成功，首次工位上报失败。{note}。",
                    platform_connection_diagnostics(), gateway_status=403 if code == 403 else 502, upstream_status=code) from exc
        self._identity = str(user.get("username") or username).strip()
        return {
            "access_token": "browser-session-managed-in-memory",
            "expires_at": grant.get("expires_at", ""),
            "user": dict(user),
        }

    def clear_credentials(self) -> None:
        self._switching.set()
        try:
            with self._submission_lock:
                self._session_generation += 1
                self._station_cache = None
                self._clear_credentials()
        finally:
            self._switching.clear()

    def _clear_credentials(self) -> None:
        self._identity = ""
        if self.presence is not None:
            self.presence.disconnect()
        # The shared assistant also uses this login. Revoke the server session
        # even when online presence is disabled or failed to start.
        try:
            self.client.logout_operator()
        except PlatformError:
            pass

    def authorize_service_identity(self, identity: str = "SERVICE_API") -> None:
        self._identity = identity.strip() or "SERVICE_API"

    def set_presence(self, _payload: Mapping[str, Any]) -> None:
        return

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="rp1-reliability-uploader",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout)

    def wake(self) -> None:
        self._wake.set()

    def status(self) -> dict[str, Any]:
        return {"running": bool(self._thread and self._thread.is_alive()),
                "last_poll": self._last_poll, "poll_error": self._poll_error,
                "queue": dict(self._queue_status), "transfer": dict(self._active_transfer)}

    def _chunk_boundary(self, sequence, offset, size):
        self._active_transfer = {"segment": sequence, "confirmed": offset, "size": size}
        if self._switching.is_set() or self._stop.is_set():
            raise YieldTransfer

    def process_once(self) -> int:
        with self._cycle_lock:
            return self._process_once()

    def _process_once(self) -> int:
        owner, generation = self._identity, self._session_generation
        if not owner or self._switching.is_set():
            return 0
        count = 0
        for item in self.outbox.due(limit=10, owner=owner):
            with self._submission_lock:
                if (self._switching.is_set() or self._stop.is_set()
                        or self._session_generation != generation or owner != self._identity):
                    break
                if not item.submission_owner or item.submission_owner != owner:
                    continue
                try:
                    self._process(item)
                except YieldTransfer:
                    self.outbox.update(item.execution_uuid, state="validating", next_attempt_at=0,
                        last_error="会话切换，等待原提交账号登录后核对断点")
                    break
                except Exception as exc:
                    self._record_failure(item, exc)
                finally:
                    self._active_transfer = {}
                count += 1
        if isinstance(self.outbox, Outbox):
            self._queue_status = self.outbox.delivery_status(owner)
        return count

    def _record_failure(self, item: OutboxItem, exc: Exception) -> None:
        key = item.execution_uuid
        status = getattr(exc, "status", None)
        if item.remote_state == "PENDING" and isinstance(exc, ValueError) and "账号不一致" in str(exc):
            self.outbox.update(key, state="sync_failed", last_error=str(exc), failure_kind="permission")
        elif item.state in {"awaiting_classification", "pending_review"} and item.manifest.get("archive_protocol") == "reliability_v1_csv":
            # Failed GETs remain read-only. Never send verification a second time.
            self.outbox.update(key, last_error="平台回执核对失败：" + str(exc)[:500],
                failure_kind={401: "auth", 403: "permission"}.get(status, "receipt"), next_attempt_at=time.time()+30)
        elif status in {401, 403}:
            self.outbox.update(key, state="sync_failed", failure_kind="auth" if status == 401 else "permission",
                last_error="认证已过期，请原提交人重新登录" if status == 401 else "平台未授权，请核对账号权限和工位")
        elif item.manifest.get("archive_protocol") == "reliability_v1_csv" and status in {400, 422}:
            self.outbox.update(key, state="needs_verification", last_error=str(exc)[:500],
                review_reason="平台校验未通过，请核实后重新提交", next_attempt_at=0)
        elif isinstance(exc, FileNotFoundError) or (isinstance(exc, ValueError) and any(
                text in str(exc) for text in ("冻结证据", "基线", "原始 CSV 已变更", "文件哈希不一致"))):
            self.outbox.update(key, state="sync_failed", failure_kind="evidence",
                last_error="封存证据异常，停止自动重试：" + str(exc)[:500])
        elif status == 409 or isinstance(exc, (ValueError, KeyError, IndexError, TypeError, AttributeError)):
            self.outbox.update(key, state="sync_failed", failure_kind="conflict" if status == 409 else "receipt",
                last_error="回执待核对：" + str(exc)[:500], next_attempt_at=time.time()+30)
        else:
            self.outbox.fail(key, str(exc))

    @staticmethod
    def _validate_manifest(manifest: Mapping[str, Any]) -> None:
        missing = [name for name in _PROFILE_REQUIRED if not str(manifest.get(name) or "").strip()]
        if missing:
            raise ValueError(
                "reliability platform context is incomplete: " + ", ".join(missing)
            )
        build_execution_code(
            str(manifest.get("test_case_id") or ""), _iso(str(manifest["started_at"])),
            str(manifest.get("sample_id") or ""), str(manifest.get("bench_id") or ""),
        )

    def _process(self, item: OutboxItem) -> None:
        if not item.submission_owner or item.submission_owner != self._identity:
            return  # Legacy/unclaimed queues require an explicit signed-in submission.
        manifest = item.manifest
        if manifest.get("archive_protocol") == "reliability_v1_csv":
            self._process_archive(item)
            return
        self._validate_manifest(manifest)
        producer = str(manifest["execution_uuid"])
        if item.submission_id and item.remote_state == "PENDING":
            receipt = self.client.submission(item.submission_id)
        else:
            if item.submission_payload:
                request_payload = json.loads(item.submission_payload)
            else:
                bundle = Path(item.bundle_path).expanduser().resolve(strict=True)
                summary = _extract_summary(bundle)
                verdict = summary.get("verdict") or {}
                timing = summary.get("timing") or {}
                payload = {
                    **{name: manifest[name] for name in _PROFILE_REQUIRED},
                    "execution_uuid": producer,
                    "started_at": manifest["started_at"], "ended_at": manifest["ended_at"],
                    "active_seconds": float(timing.get("active_seconds") or 0),
                    "completed_cycles": int(timing.get("completed_cycles") or 0),
                    "source_status": str(manifest.get("verified_status") or manifest["status"]),
                    "data_quality": "VALID" if float((summary.get("quality") or {}).get("sample_completeness") or 0) >= .99 else "PARTIAL",
                    "clock_quality": "VALID",
                    "exception_count": sum(int(m.get("fault_count") or 0) for m in summary.get("joint_metrics") or []),
                    "summary": (
                        str(manifest.get("operator_summary") or "").strip()
                        or "; ".join(str(reason) for reason in verdict.get("reasons") or [])
                    )[:500],
                    "evidence_sha256": _sha256(bundle),
                }
                request_payload = {
                    "summary": payload, "expected_revision": item.submission_revision,
                    "reason": (
                        str(manifest.get("submission_reason") or "").strip()[:300]
                        or ("提交工位本地测试摘要" if not item.submission_revision else "根据审核意见重新提交本地测试摘要")
                    ),
                }
                # Freeze the exact request BEFORE sending. A lost response or a
                # local report rebuild must not change an idempotent retry.
                self.outbox.update(producer, submission_payload=json.dumps(request_payload, ensure_ascii=False, sort_keys=True))
            try:
                receipt = self.client.submit_summary(request_payload, f"{producer}:summary:{item.submission_revision + 1}")
            except PlatformError as exc:
                # A transport failure or conflict is ambiguous: retain and retry
                # the exact request. Only a definitive 422 plus successful
                # receipt lookups can unlock a new human verification.
                if exc.status != 422 or item.submission_id or item.upload_id or item.remote_state:
                    raise
                frozen = self.outbox.get(producer)
                if frozen is None:
                    raise ValueError("本地旧请求不存在，不能恢复") from exc
                receipt = self.client.find_submission(producer)
                if receipt is None:
                    try:
                        archive = self.client.archive(producer)
                    except PlatformError as lookup_error:
                        if lookup_error.status != 404:
                            raise
                        archive = None
                    if archive is not None:
                        if str(archive.get("execution_uuid")) != producer:
                            raise ValueError("中央归档执行身份不一致")
                        if not archive.get("submission_id"):
                            raise ValueError("平台已有该执行的归档，请先在平台核对核实与送审状态；保留旧请求")
                        receipt = self.client.submission(str(archive["submission_id"]))
                    else:
                        self.outbox.recover_rejected_legacy_summary(frozen, str(exc))
                        return
        if not isinstance(receipt, Mapping):
            raise ValueError("审批回执格式无效")
        from uuid import UUID
        submission_id = str(UUID(str(receipt["id"])))
        if str(receipt.get("execution_uuid")) != producer or receipt.get("submitter") != self._identity:
            raise ValueError("审批回执与本地记录或提交账号不一致")
        status = str(receipt["status"])
        if status not in {"PENDING", "APPROVED", "REJECTED"}:
            raise ValueError("未知审批状态")
        revision = int(receipt["revision"])
        if revision < max(1, item.submission_revision):
            raise ValueError("审批回执版本过期")
        code = str(receipt.get("execution_code") or "")
        if status == "APPROVED":
            expected = build_execution_code(str(manifest["test_case_id"]), _iso(str(manifest["started_at"])), str(manifest["sample_id"]), str(manifest["bench_id"]))
            if not re.fullmatch(re.escape(expected) + r"(?:_E[0-9]+)?", code):
                raise ValueError("平台正式执行单号与本地上下文不一致")
        latest = (receipt.get("revisions") or [{}])[-1]
        self.outbox.update(producer, submission_id=submission_id, submission_revision=revision,
            state={"PENDING": "pending_review", "APPROVED": "approved", "REJECTED": "rejected"}[status],
            remote_state=status, execution_code=code,
            review_reason=str(latest.get("review_reason") or "等待审批；尚未进入正式查询和统计"),
            next_attempt_at=time.time() + 10 if status == "PENDING" else 0, last_error="")

    def _reconcile_archive(self, item: OutboxItem, detail: Mapping[str, Any], *, reason: str = "") -> None:
        """GET receipt reconciliation only; classification changes never auto-submit."""
        status = str(detail.get("submission_status") or "")
        if status not in {"", "PENDING", "APPROVED", "REJECTED"}:
            raise ValueError("未知审批状态")
        if int(detail.get("submission_revision") or item.submission_revision) < item.submission_revision:
            raise ValueError("审批回执版本过期")
        state = {"PENDING": "pending_review", "APPROVED": "approved", "REJECTED": "rejected"}.get(status, "awaiting_classification")
        factory = detail.get("data_domain") == "FACTORY"
        if factory and not status and (detail.get("classification_state") == "CLASSIFIED"
                                       or detail.get("factory_submission_ready") is True):
            state = "archived" if item.manifest.get("origin") == "HISTORY" else "needs_verification"
        classified = detail.get("classification_state") == "CLASSIFIED"
        self.outbox.update(item.execution_uuid, state=state, failure_kind="", remote_state=status or ("CLASSIFIED" if classified else "UNCLASSIFIED"),
            submission_id=str(detail.get("submission_id") or item.submission_id),
            submission_revision=int(detail.get("submission_revision") or item.submission_revision),
            execution_code=str(detail.get("execution_code") or ""), last_error="",
            review_reason=reason or review_text(detail, int(detail.get("submission_revision") or item.submission_revision), status) or ("工厂归档已就绪，请重新核实并显式提交审批" if factory and not status else "中央已归类；请在平台核实并显式送审" if classified and not status else "中央状态：" + (status or "待归类")),
            next_attempt_at=time.time() + 30 if state in {"awaiting_classification", "pending_review"} else 0)

    @staticmethod
    def _archive_identity(item: OutboxItem, frozen: Mapping[str, Any], detail: Mapping[str, Any]) -> str:
        binding = frozen.get("archive_binding") or {}
        expected_uuid = binding.get("server_execution_uuid") or item.execution_uuid
        if str(detail.get("execution_uuid")) != expected_uuid:
            raise ValueError("归档回执执行身份不一致")
        if binding:
            if str(detail.get("id")) != binding["archive_id"] or detail.get("sha256") != binding["sha256"] or detail.get("size_bytes") != binding["size_bytes"]:
                raise ValueError("历史归档身份或文件哈希回执不一致")
        return str(expected_uuid)

    def _process_archive(self, item: OutboxItem) -> None:
        """Resume only an explicitly verified, account-bound CSV; never send a bundle."""
        from uuid import UUID
        producer = str(UUID(item.execution_uuid))
        manifest = item.manifest
        frozen = json.loads(item.submission_payload) if item.submission_payload else {}
        # Existing approval/reconciliation reads are independent of local files and
        # preserve old pending payloads byte-for-byte, including pre-upgrade queues.
        if item.state == "pending_review" and not (item.upload_id and item.remote_state == "PENDING" and item.submission_id):
            raise ReceiptError("待审记录缺少完整回执标识，已停止写入")
        if item.state == "awaiting_classification" and not item.upload_id:
            raise ReceiptError("待归类记录缺少归档标识，已停止写入")
        if item.state == "awaiting_classification" and item.upload_id:
            detail = self.client.archive(item.upload_id)
            self._archive_identity(item, frozen, detail)
            self._reconcile_archive(item, detail)
            return
        if item.submission_id and item.remote_state == "PENDING":
            detail = self.client.archive(item.upload_id)
            canonical = self._archive_identity(item, frozen, detail)
            if detail.get("data_domain") == "FACTORY":
                if detail.get("is_owner") is not True:
                    raise ValueError("工厂审批回执与当前提交账号不一致")
                self._reconcile_archive(item, detail)
                return
            receipt = self.client.submission(item.submission_id)
            if str(receipt.get("execution_uuid")) != canonical:
                raise ValueError("审批回执与执行身份不一致")
            if frozen.get("transport") != "history_import" and receipt.get("submitter") != self._identity:
                raise ValueError("审批回执与提交账号不一致")
            self._reconcile_archive(item, {**detail, "submission_status": receipt["status"],
                "submission_revision": receipt["revision"], "execution_code": receipt.get("execution_code"),
                "revisions": receipt.get("revisions")})
            return
        if manifest.get("origin") == "HISTORY" and frozen and frozen.get("transport") != "history_import":
            raise ValueError("旧历史记录已有冻结归档请求，必须先核对平台回执，不能按严格实测事实续传")
        csv_path = Path(str(manifest["csv_path"])).expanduser().resolve(strict=True)
        from factory_hmi.core.report import validate_baseline
        reference = manifest.get("baseline_evidence")
        if not reference or reference != manifest.get("operator_review", {}).get("baseline_evidence"):
            raise ValueError("缺少摘要与执行包的核实绑定，请重新核实原始封存基线")
        validate_baseline(csv_path.parent.parent, Path(item.bundle_path), expected=reference)
        evidence = reference["files"]["telemetry/raw.csv"]
        verified_size, verified_sha256 = evidence["size_bytes"], evidence["sha256"]
        if not frozen:
            summary = json.loads((csv_path.parent.parent / "analysis/summary.json").read_text(encoding="utf-8"))
            timing, quality, verdict = (summary.get(key) or {} for key in ("timing", "quality", "verdict"))
            config_path = csv_path.parent.parent / "config/execution.json"
            context = json.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}
            station_config = csv_path.parent.parent / "config/station.yaml"
            config = yaml.safe_load(station_config.read_text(encoding="utf-8")) if station_config.is_file() else {}
            acceptance = (config or {}).get("factory_hmi_acceptance") or {}
            allowed = {"criteria_version", "required_active_seconds", "required_cycles", "min_sample_completeness", "max_gap_seconds", "max_temperature_rise_c", "max_tracking_rms_rad", "max_torque_abs_nm"}
            criteria = {key: value for key, value in acceptance.items() if key in allowed}
            criteria["criteria_version"] = str(criteria.get("criteria_version") or "UNCONFIGURED")
            if context.get("record_rate_hz"):
                criteria["record_rate_hz"] = context["record_rate_hz"]
            clock_missing = manifest.get("timestamp_provenance") == "missing"
            machine = str(manifest.get("machine_status") or "unknown")
            machine = {"fault": "failed", "passed": "completed", "blocked": "interrupted", "duration_complete": "completed", "cycles_complete": "completed"}.get(machine, machine)
            if machine not in {"completed", "failed", "stopped", "interrupted", "unknown"}:
                machine = "unknown"
            auto = "unconfigured" if criteria["criteria_version"] == "UNCONFIGURED" else str(verdict.get("status") or "blocked")
            from factory_hmi.data_domain import archive_domain_fields, domain_metadata
            partition = archive_domain_fields(manifest)
            create = {
                **partition,
                "execution_uuid": producer, "test_name": manifest["test_name"], "actual_object": manifest["actual_object"],
                "station_label": str(manifest.get("bench_id") or "unknown"), "origin": manifest.get("origin", "HMI"),
                "filename": csv_path.name, "size_bytes": verified_size, "sha256": verified_sha256,
                "facts": {"started_at": None if clock_missing else manifest["started_at"], "ended_at": None if clock_missing else manifest["ended_at"],
                    "active_seconds": float(timing.get("active_seconds") or 0), "completed_cycles": int(timing.get("completed_cycles") or 0),
                    "machine_status": machine, "automatic_verdict": auto,
                    "data_quality": "VALID" if float(quality.get("sample_completeness") or 0) >= .99 and machine == "completed" else "PARTIAL",
                    "clock_quality": "MISSING" if clock_missing else "VALID", "exception_count": sum(int(j.get("fault_count") or 0) for j in summary.get("joint_metrics") or []),
                    "summary": _archive_summary(summary, context)},
                "acceptance": criteria,
            }
            if domain_metadata(manifest)["data_domain"] != "FACTORY" and manifest.get("recording_scope") == "platform" and all(manifest.get(key) for key in _PROFILE_REQUIRED):
                create["classification"] = {key: manifest[key] for key in _PROFILE_REQUIRED}
            history_import = manifest.get("origin") == "HISTORY"
            if not history_import and (timing.get("active_seconds") is None or timing.get("completed_cycles") is None):
                raise ValueError("实测记录缺少运行事实，不能填零上传")
            if history_import:
                # Imported acquisition facts remain server-owned unknowns.
                create = {"filename": csv_path.name, "size_bytes": verified_size, "sha256": verified_sha256,
                    **partition,
                    "test_name": manifest["test_name"], "actual_object": manifest["actual_object"],
                    "station_id": manifest["operator_review"]["station_id"], "classification": None}
            frozen = {"create": create, "review": dict(manifest["operator_review"]),
                "transport": "history_import" if history_import else "strict_archive"}
            self.outbox.update(producer, submission_payload=json.dumps(frozen, ensure_ascii=False, sort_keys=True))
        create = frozen["create"]
        # Any post-verification change to source CSV fails closed, including retries.
        if csv_path.stat().st_size != create["size_bytes"] or _sha256(csv_path) != create["sha256"]:
            raise ValueError("原始 CSV 已变更，冻结归档不能继续")
        history_import = frozen.get("transport") == "history_import"
        if item.upload_id:
            detail = self.client.archive(item.upload_id)
        elif history_import:
            response = self.client.import_archive(create, producer + ":history-import")
            detail = response["archive"]
            # Persist canonical identity before any CSV transfer. Replay the same
            # create key after a lost receipt; never guess it from the local UUID.
            if detail.get("sha256") != verified_sha256 or detail.get("size_bytes") != verified_size:
                raise ValueError("历史导入回执文件哈希或长度不一致")
            frozen["archive_binding"] = {"local_execution_uuid": producer,
                "server_execution_uuid": str(UUID(str(detail["execution_uuid"]))),
                "archive_id": str(UUID(str(detail["id"]))), "sha256": verified_sha256, "size_bytes": verified_size,
                "reused": bool(response.get("reused"))}
            self.outbox.update(producer, upload_id=frozen["archive_binding"]["archive_id"],
                submission_payload=json.dumps(frozen, ensure_ascii=False, sort_keys=True))
        else:
            detail = self.client.create_archive(create, producer + ":archive")
        archive_id = str(UUID(str(detail["id"])))
        self._archive_identity(item, frozen, detail)
        if (item.failure_kind == "conflict" and detail.get("submission_status") in {"PENDING", "APPROVED", "REJECTED"}
                and int(detail.get("submission_revision") or 0) > item.submission_revision):
            self._reconcile_archive(item, detail)
            return
        if history_import and (detail.get("submission_status") in {"PENDING", "APPROVED"}
                or detail.get("current_verification") or detail.get("is_owner") is not True or detail.get("can_edit") is not True):
            self._reconcile_archive(item, detail, reason="复用已有中央归档；仅对账，不覆盖其核实或送审")
            return
        self.outbox.update(producer, upload_id=archive_id, state="uploading")
        processing_error = str(detail.get("processing_error") or "中央 CSV 解析失败")
        if detail.get("processing_state") == "FAILED" and processing_error != "CHECKSUM_MISMATCH" and item.state != "local_completed":
            # Parsing failures need an explicit operator retry (for example after
            # a parser repair). Do not repeatedly requeue the same invalid CSV.
            self.outbox.update(producer, state="processing_failed", last_error=processing_error,
                review_reason="中央 CSV 解析失败；原件已保留，可在问题修复后点击重试归档", next_attempt_at=0)
            return
        offset = int(detail.get("received_bytes") or 0)
        if offset < 0 or offset > create["size_bytes"]:
            raise ValueError("归档回执字节偏移无效")
        segment_manifest = csv_path.parent / "segments/manifest.json"
        segment_capable = (segment_manifest.is_file() and not history_import and
            hasattr(self.client, "archive_capabilities") and self.client.archive_capabilities().get("run_segments") is True)
        if segment_capable:
            declared = json.loads(segment_manifest.read_text(encoding="utf-8"))
            receipt = self.client.archive_segments(archive_id, declared, producer + ":segments")
            offsets = segment_offsets(declared["segments"], receipt)
            for segment in declared["segments"]:
                sequence = segment["sequence"]
                offset = offsets[sequence]
                with (segment_manifest.parent / f"{sequence:06d}.csv").open("rb") as handle:
                    handle.seek(offset)
                    while chunk := handle.read(4 * 1024 * 1024):
                        receipt = self.client.archive_segment_chunk(archive_id, sequence, offset, chunk, f"{producer}:segment:{sequence}:{offset}")
                        confirmed = segment_offsets(declared["segments"], receipt)[sequence]
                        if confirmed != offset + len(chunk):
                            raise ReceiptError("分段上传回执不一致")
                        offset = confirmed
                        self._chunk_boundary(sequence, offset, segment["size_bytes"])
            detail = self.client.archive_segments_complete(archive_id, producer + ":segments-complete")
        else:
            with csv_path.open("rb") as handle:
                handle.seek(offset)
                while chunk := handle.read(4 * 1024 * 1024):
                    receipt = self.client.archive_chunk(archive_id, offset, chunk, f"{producer}:chunk:{offset}")
                    received = int(receipt["received_bytes"])
                    if received != offset + len(chunk):
                        raise ValueError("归档分块回执偏移不一致")
                    offset = received
                    self.outbox.update(producer, next_chunk_index=offset)
                    self._chunk_boundary(None, offset, create["size_bytes"])
        if detail.get("processing_state") != "READY":
            # The worker resets corrupt content to offset 0. After retransmitting
            # the unchanged frozen CSV, complete must re-run SHA256 validation.
            # Explicit retries also requeue recoverable non-checksum failures.
            detail = self.client.archive_action(archive_id, "complete", {}, producer + ":complete")
            if detail.get("processing_state") == "FAILED":
                error_text = str(detail.get("processing_error") or "中央 CSV 解析失败")
                checksum_failed = error_text == "CHECKSUM_MISMATCH"
                self.outbox.update(producer, state="validating" if checksum_failed else "processing_failed",
                    next_attempt_at=time.time() + 3 if checksum_failed else 0, last_error=error_text,
                    review_reason="校验失败，恢复后重新上传原始 CSV" if checksum_failed else "解析失败；原件已保留，修复后可显式重试")
                return
            if detail.get("processing_state") != "READY":
                self.outbox.update(producer, state="validating", next_attempt_at=time.time() + 3, last_error="")
                return
        central_analysis = (detail.get("manifest") or {}).get("analysis")
        if isinstance(central_analysis, Mapping) and central_analysis.get("verdict") in {"passed", "failed", "blocked", "unconfigured"}:
            self.outbox.record_central_analysis(producer, central_analysis)
        if "verification" not in frozen:
            review = frozen["review"]
            frozen["verification"] = {"expected_revision": int(detail["revision"]), "tester": review["tester"],
                "station_id": review["station_id"], "verdict": review["verified_status"], "notes": review["notes"],
                "discrepancy_reason": review.get("discrepancy_reason", ""), "reason": manifest["submission_reason"]}
            self.outbox.update(producer, submission_payload=json.dumps(frozen, ensure_ascii=False, sort_keys=True))
        verification = frozen["verification"]
        detail = self.client.archive_action(archive_id, "verification", verification,
            f"{producer}:verification:{frozen['review'].get('revision', 1)}")
        if history_import:
            self._reconcile_archive(item, detail, reason="历史 CSV 已核实归档，可查看曲线；缺少运行事实，不能送审或进入正式统计")
            return
        factory = detail.get("data_domain") == "FACTORY"
        if detail.get("classification_state") != "CLASSIFIED" and not (
                factory and detail.get("factory_submission_ready") is True):
            self.outbox.update(producer, state="awaiting_classification", remote_state="UNCLASSIFIED", review_reason="中央归档已完成，等待补齐正式用例关联；后续仅对账，不自动送审", last_error="", next_attempt_at=time.time() + 30)
            return
        # Preserve the planned station in the first classification. A corrected
        # actual station is a new auditable classification after verification.
        classification = detail.get("classification") or create.get("classification") or {}
        corrected_station = frozen["review"]["station_id"]
        if not factory and "classification" not in frozen and str(classification.get("station_id") or "") != corrected_station:
            missing = [key for key in _PROFILE_REQUIRED if not classification.get(key)]
            if missing:
                raise ValueError("正式归类上下文不完整，无法记录工位修正：" + "、".join(missing))
            frozen["classification"] = {"expected_revision": int(detail["revision"]),
                "context": {**{key: str(classification[key]) for key in _PROFILE_REQUIRED}, "station_id": corrected_station},
                "reason": manifest["submission_reason"]}
            self.outbox.update(producer, submission_payload=json.dumps(frozen, ensure_ascii=False, sort_keys=True))
        if not factory and "classification" in frozen:
            detail = self.client.archive_action(archive_id, "classification", frozen["classification"],
                f"{producer}:station:{frozen['review'].get('revision', 1)}")
        if "submit" not in frozen:
            frozen["submit"] = {"expected_revision": int(detail["revision"]),
                "expected_submission_revision": int(detail.get("submission_revision") or item.submission_revision), "reason": manifest["submission_reason"]}
            self.outbox.update(producer, submission_payload=json.dumps(frozen, ensure_ascii=False, sort_keys=True))
        submit = frozen["submit"]
        detail = self.client.archive_action(archive_id, "submit", submit, f"{producer}:submit:{submit['expected_submission_revision'] + 1}")
        status = str(detail.get("submission_status") or "")
        if status not in {"PENDING", "APPROVED", "REJECTED"} or not detail.get("submission_id"):
            raise ReceiptError("送审回执不完整，等待核对")
        self._reconcile_archive(item, detail)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.process_once()
                self._last_poll, self._poll_error = time.time(), ""
            except Exception as exc:
                # A broken SQLite connection or corrupt row must not kill the only uploader.
                self._poll_error = type(exc).__name__
                logging.getLogger(__name__).warning("归档队列轮询失败 %s", self._poll_error)
                self._stop.wait(min(5.0, max(1.0, self.poll_interval_s)))
            self._wake.wait(self.poll_interval_s)
            self._wake.clear()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def reliability_worker_from_environment(outbox: Outbox, *, snapshot_provider: Any = None, on_execution: Any = None) -> ReliabilityUploaderWorker:
    platform_url = os.environ.get("RP1_FACTORY_PLATFORM_URL", _STANDALONE_PLATFORM_URL)
    connection = _connection_diagnostics(platform_url)
    if not connection["platform_origin"]:
        raise PlatformLoginError("platform_not_configured", "工位未配置有效的平台地址。",
                                 connection, gateway_status=503)
    key_file = os.environ.get("RP1_RELIABILITY_SERVICE_KEY_FILE", "").strip()
    try:
        api_key = read_secret(key_file) if key_file else os.environ.get("RP1_RELIABILITY_SERVICE_KEY", "").strip()
    except FileNotFoundError:
        api_key = ""
    client = ReliabilityPlatformClient(platform_url, api_key)
    from .presence import HmiPresencePublisher

    presence = HmiPresencePublisher(
        client, data_root=outbox.path.parent.parent,
        snapshot_provider=snapshot_provider or (lambda: {"runs": [], "plc": {}}),
        on_execution=on_execution,
    )
    return ReliabilityUploaderWorker(outbox, client, presence=presence)


__all__ = [
    "DEFAULT_PROFILE_PATH",
    "PlatformLoginError",
    "ReliabilityPlatformClient",
    "ReliabilityUploaderWorker",
    "load_test_profiles",
    "platform_connection_diagnostics",
    "profiles_from_setup",
    "reliability_worker_from_environment",
]
