"""Offline execution-bundle finalization for the factory aging HMI."""

from __future__ import annotations

import csv
import fcntl
import gzip
import hashlib
import io
import json
import math
import os
import shutil
import statistics
import tarfile
import tempfile
import threading
import uuid
from dataclasses import dataclass
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from factory_hmi.execution_history import select_history, history_csv
from factory_hmi.data_domain import domain_metadata
from .factory_quality import execution_check_values, format_quality_value, quality_status_label

import yaml


SCHEMA_VERSION = "1.0"
BUNDLE_FORMAT = "rp1-execution-bundle"
SUMMARY_PATH = "analysis/summary.json"
TELEMETRY_PATH = "telemetry/raw.csv"
_FILE_ROLES = {
    TELEMETRY_PATH: "telemetry",
    SUMMARY_PATH: "summary",
    "analysis/report.md": "report",
    "logs/native.log": "log",
    "config/station.yaml": "config",
    "config/execution.json": "config",
    "trajectory/metadata.json": "trajectory_metadata",
}


@dataclass(frozen=True)
class ReportResult:
    execution_dir: Path
    manifest_path: Path
    summary_path: Path
    report_path: Path
    bundle_path: Path
    manifest: dict[str, Any]
    summary: dict[str, Any]
    analysis_revision: dict[str, Any] | None = None


def validate_baseline(execution: Path, bundle: Path, *, expected: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Validate the original seal, including tar members, without refreshing hashes.

    Local analysis revisions and human reviews are deliberately outside this seal.
    The returned reference is stored in each verification and checked before upload.
    """
    manifest_path = execution / "manifest.json"
    if manifest_path.is_symlink() or bundle.is_symlink():
        raise ValueError("基线证据不允许符号链接")
    manifest_bytes = manifest_path.read_bytes()
    manifest = json.loads(manifest_bytes)
    entries = {entry["path"]: entry for entry in manifest["files"]}
    required = {TELEMETRY_PATH, SUMMARY_PATH, "config/execution.json", "config/station.yaml"}
    if len(entries) != len(manifest["files"]) or not required <= entries.keys():
        raise ValueError("基线证据清单缺失或重复，不能重新分析或核实")
    for name, entry in entries.items():
        path = execution / name
        if Path(name).is_absolute() or ".." in Path(name).parts or not path.resolve().is_relative_to(execution.resolve()):
            raise ValueError("基线证据路径无效")
        if any(part.is_symlink() for part in [path, *path.parents] if part != execution.parent):
            raise ValueError("基线证据不允许符号链接")
        if not path.is_file() or path.stat().st_size != entry["size_bytes"] or _sha256(path) != entry["sha256"]:
            raise ValueError(f"已冻结证据不一致：{name}；不能重新分析、核实或归档")
    try:
        with tarfile.open(bundle, "r:gz") as archive:
            members = archive.getmembers()
            by_name = {member.name: member for member in members}
            if len(by_name) != len(members) or set(by_name) != {*entries, "manifest.json"}:
                raise ValueError("原执行包成员与基线清单不一致")
            for name, member in by_name.items():
                if not member.isfile():
                    raise ValueError("原执行包包含非普通文件")
                handle = archive.extractfile(member)
                digest = hashlib.sha256()
                with handle:
                    while chunk := handle.read(1024 * 1024):
                        digest.update(chunk)
                expected_hash = hashlib.sha256(manifest_bytes).hexdigest() if name == "manifest.json" else entries[name]["sha256"]
                expected_size = len(manifest_bytes) if name == "manifest.json" else entries[name]["size_bytes"]
                if digest.hexdigest() != expected_hash or member.size != expected_size:
                    raise ValueError(f"原执行包成员与基线证据不一致：{name}")
    except (tarfile.TarError, EOFError) as exc:
        raise ValueError("原执行包无法校验") from exc
    reference = {
        "version": "baseline-v1", "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "bundle_sha256": _sha256(bundle),
        "files": {name: {key: entry[key] for key in ("sha256", "size_bytes")} for name, entry in entries.items()},
    }
    if expected is not None and reference != expected:
        raise ValueError("基线摘要、上下文或执行包与核实版本不一致，不能归档")
    return reference


def _utc_iso(value: Any = None) -> str:
    if isinstance(value, str) and value.strip():
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    elif isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (int, float)):
        parsed = datetime.fromtimestamp(float(value), tz=timezone.utc)
    else:
        parsed = datetime.now(timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _seconds_between(started_at: str, ended_at: str) -> float:
    start = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
    end = datetime.fromisoformat(ended_at.replace("Z", "+00:00"))
    return max(0.0, (end - start).total_seconds())


def _safe_test_id(value: str) -> str:
    value = value.strip()
    if not value or value in {".", ".."}:
        raise ValueError("test_id must not be empty")
    if any(character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for character in value):
        raise ValueError("test_id may contain only letters, digits, dot, underscore, and dash")
    return value


def _json_bytes(value: Any) -> bytes:
    return (
        json.dumps(
            value,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
            allow_nan=False,
        )
        + "\n"
    ).encode("utf-8")


def _write_fsynced(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    with temporary.open("wb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _finite(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _quantile(values: Iterable[float], quantile: float) -> float | None:
    ordered = sorted(float(value) for value in values if math.isfinite(float(value)))
    if not ordered:
        return None
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * float(quantile)
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    fraction = position - lower
    return ordered[lower] * (1.0 - fraction) + ordered[upper] * fraction


def _maximum(values: Iterable[float | None]) -> float | None:
    finite = [float(value) for value in values if value is not None and math.isfinite(float(value))]
    return max(finite) if finite else None


def _metric_rule(
    name: str,
    actual: float | int | str | None,
    limit: float | int | str | None,
    unit: str,
    *,
    passed: bool | None,
    detail: str = "",
) -> dict[str, Any]:
    return {
        "name": name,
        "result": (
            "not_evaluated"
            if passed is None
            else ("passed" if passed else "failed")
        ),
        "actual": actual,
        "limit": limit,
        "unit": unit,
        "detail": detail,
    }


def _read_csv(path: Path) -> tuple[list[str], list[dict[str, str]], list[float], bool]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError(f"{path} has no CSV header")
        fields = list(reader.fieldnames)
        rows = list(reader)
    times: list[float] = []
    non_monotonic = False
    previous: float | None = None
    for row in rows:
        value = _finite(row.get("time_s"))
        if value is None:
            continue
        if previous is not None and value <= previous:
            non_monotonic = True
        previous = value
        times.append(value)
    return fields, rows, times, non_monotonic


def _joint_names(fields: Iterable[str]) -> list[str]:
    names = [
        field[: -len("_cmd_pos_rad")]
        for field in fields
        if field.endswith("_cmd_pos_rad")
    ]
    if names:
        return names
    return [
        field[: -len("_pos_rad")]
        for field in fields
        if field.endswith("_pos_rad") and not field.endswith("_cmd_pos_rad")
    ]


def _entry_map(context: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    entries = context.get("entries")
    if not isinstance(entries, list):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for index, raw in enumerate(entries):
        if not isinstance(raw, Mapping):
            continue
        name = str(raw.get("joint_name", "")).strip()
        if name:
            result[name] = {
                "motor_id": int(raw.get("motor_id", index)),
                "motor_type": raw.get("motor_type"),
                "module_name": str(
                    raw.get("module_name")
                    or context.get("module_name")
                    or context.get("limb")
                    or "unknown"
                ),
            }
    return result


def _joint_metrics(
    fields: list[str],
    rows: list[dict[str, str]],
    times: list[float],
    context: Mapping[str, Any],
    expected_samples: int,
    max_gap: float,
) -> list[dict[str, Any]]:
    from .streaming_metrics import is_rp_channel
    names = _joint_names(fields)
    if not names:
        raise ValueError("telemetry CSV contains no joint position columns")
    entries = _entry_map(context)
    acceptance = context.get("acceptance")
    if not isinstance(acceptance, Mapping):
        acceptance = {}
    ratings = acceptance.get("rated_torque_nm")
    if not isinstance(ratings, Mapping):
        ratings = {}
    active_seconds = max(0.0, float(context.get("active_seconds") or 0.0))
    stable_window = min(60.0, active_seconds * 0.1)
    valid_times = sorted(times)
    first_time = valid_times[0] if valid_times else 0.0
    last_time = valid_times[-1] if valid_times else first_time
    result: list[dict[str, Any]] = []
    for index, name in enumerate(names):
        samples: list[tuple[float, dict[str, str]]] = []
        for row in rows:
            timestamp = _finite(row.get("time_s"))
            if timestamp is not None:
                samples.append((timestamp, row))
        temperatures = [
            value
            for _, row in samples
            if (value := _finite(row.get(f"{name}_temp_c"))) is not None
        ]
        start_temperatures = [
            value
            for timestamp, row in samples
            if timestamp <= first_time + stable_window
            and (value := _finite(row.get(f"{name}_temp_c"))) is not None
        ]
        end_temperatures = [
            value
            for timestamp, row in samples
            if timestamp >= last_time - stable_window
            and (value := _finite(row.get(f"{name}_temp_c"))) is not None
        ]
        start_temperature = (
            float(statistics.median(start_temperatures))
            if start_temperatures
            else None
        )
        end_temperature = (
            float(statistics.median(end_temperatures))
            if end_temperatures
            else None
        )
        peak_temperature = max(temperatures) if temperatures else None
        is_rp = is_rp_channel(name, entries.get(name, {}), fields)
        torques = [] if is_rp else [
            abs(value)
            for _, row in samples
            if (value := (_finite(row.get(f"{name}_torque_nm")) if _finite(row.get(f"{name}_torque_nm")) is not None else _finite(row.get(f"{name}_estimated_torque_nm")))) is not None
        ]
        tracking = [
            command - position
            for _, row in samples
            if (command := _finite(row.get(f"{name}_cmd_pos_rad"))) is not None
            and (position := _finite(row.get(f"{name}_pos_rad"))) is not None
        ]
        fault_count = 0
        active_fault = False
        for _, row in samples:
            error = _finite(row.get(f"{name}_error_id"))
            fault = error is not None and int(error) != 0
            if fault and not active_fault:
                fault_count += 1
            active_fault = fault
        entry = entries.get(name, {})
        rated = None if is_rp else _finite(ratings.get(name))
        p999 = _quantile(torques, 0.999)
        result.append(
            {
                "module_name": str(
                    entry.get("module_name")
                    or context.get("module_name")
                    or context.get("limb")
                    or "unknown"
                ),
                "joint_name": name,
                "motor_id": int(entry.get("motor_id", index)),
                "sample_count": len(samples),
                "sample_completeness": min(
                    1.0,
                    len(samples) / expected_samples if expected_samples else 0.0,
                ),
                "max_gap_seconds": max_gap,
                "temperature_start_c": start_temperature,
                "temperature_end_c": end_temperature,
                "temperature_peak_c": peak_temperature,
                "temperature_rise_c": (
                    end_temperature - start_temperature
                    if start_temperature is not None and end_temperature is not None
                    else None
                ),
                "temperature_peak_rise_c": (
                    peak_temperature - start_temperature
                    if start_temperature is not None and peak_temperature is not None
                    else None
                ),
                "torque_is_estimated": any(_finite(row.get(f"{name}_estimated_torque_nm")) is not None for row in rows),
                "torque_peak_abs_nm": max(torques) if torques else None,
                "torque_p999_abs_nm": p999,
                "torque_mean_abs_nm": (
                    sum(torques) / len(torques) if torques else None
                ),
                "rated_torque_nm": rated,
                "torque_utilization": (
                    p999 / rated
                    if p999 is not None and rated is not None and rated > 0.0
                    else None
                ),
                "tracking_rms_rad": (
                    math.sqrt(sum(value * value for value in tracking) / len(tracking))
                    if tracking
                    else None
                ),
                "tracking_max_rad": (
                    max(abs(value) for value in tracking) if tracking else None
                ),
                "fault_count": fault_count,
            }
        )
    return result


def _build_verdict(
    context: Mapping[str, Any],
    quality: Mapping[str, Any],
    joints: list[dict[str, Any]],
    *,
    non_monotonic: bool,
) -> dict[str, Any]:
    acceptance = context.get("acceptance")
    if not isinstance(acceptance, Mapping):
        acceptance = {}
    criteria_version = str(acceptance.get("criteria_version") or "UNCONFIGURED")
    rules: list[dict[str, Any]] = []
    blocked_names: set[str] = set()
    failed_names: set[str] = set()

    def minimum(name: str, actual: float | int | None, key: str, unit: str) -> None:
        limit = _finite(acceptance.get(key))
        passed = None if limit is None or actual is None else float(actual) >= limit
        rules.append(_metric_rule(name, actual, limit, unit, passed=passed))
        if passed is False:
            blocked_names.add(name)

    def maximum(
        name: str,
        actual: float | None,
        key: str,
        unit: str,
        *,
        product_failure: bool,
    ) -> None:
        limit = _finite(acceptance.get(key))
        passed = None if actual is None or limit is None else actual <= limit
        rules.append(_metric_rule(name, actual, limit, unit, passed=passed))
        if passed is False:
            (failed_names if product_failure else blocked_names).add(name)

    minimum(
        "required_active_seconds",
        _finite(context.get("active_seconds")),
        "required_active_seconds",
        "s",
    )
    minimum(
        "required_cycles",
        _finite(context.get("completed_cycles")),
        "required_cycles",
        "cycles",
    )
    minimum(
        "sample_completeness",
        _finite(quality["sample_completeness"]),
        "min_sample_completeness",
        "ratio",
    )
    maximum(
        "max_gap_seconds",
        float(quality["max_gap_seconds"]),
        "max_gap_seconds",
        "s",
        product_failure=False,
    )
    monotonic_rule = _metric_rule(
        "monotonic_time",
        "non_monotonic" if non_monotonic else "monotonic",
        "monotonic",
        "",
        passed=not non_monotonic,
    )
    rules.append(monotonic_rule)
    if non_monotonic:
        blocked_names.add("monotonic_time")

    runtime_v2 = criteria_version == "hmi-runtime-v2"
    for joint in joints:
        name = str(joint["joint_name"])
        # Keep historical v1 semantics when reanalyzing an old sealed context.
        # New runtime-v2 still calculates every measurement, but the operator
        # explicitly removed these three acceptance rules.
        if not runtime_v2:
            maximum(f"{name}.temperature_peak_rise_c", joint["temperature_peak_rise_c"],
                "max_temperature_rise_c", "°C", product_failure=True)
            maximum(f"{name}.torque_p999_utilization", joint["torque_utilization"],
                "max_torque_p999_utilization", "ratio", product_failure=True)
            maximum(f"{name}.tracking_rms_rad", joint["tracking_rms_rad"],
                "max_tracking_rms_rad", "rad", product_failure=True)
        fault_name = f"{name}.fault_intervals"
        no_faults = int(joint["fault_count"]) == 0
        rules.append(
            _metric_rule(
                fault_name,
                int(joint["fault_count"]),
                0,
                "intervals",
                passed=no_faults,
                detail="non-zero drive faults are motor safety failures",
            )
        )
        if not no_faults:
            failed_names.add(fault_name)

    explicit_failure = bool(
        context.get("product_failure") or context.get("safety_failure")
    )
    rules.append(
        _metric_rule(
            "terminal_safety_or_product_failure",
            "true" if explicit_failure else "false",
            "false",
            "",
            passed=not explicit_failure,
        )
    )
    if explicit_failure:
        failed_names.add("terminal_safety_or_product_failure")

    outcome = str(context.get("outcome") or "")
    interrupted = bool(context.get("manual_stop")) or outcome in {
        "stopped",
        "fault",
        "interrupted",
    }
    if interrupted and not explicit_failure:
        blocked_names.add("execution_interrupted")
        rules.append(
            _metric_rule(
                "execution_interrupted",
                outcome or "manual_stop",
                "completed",
                "",
                passed=False,
                detail=str(context.get("stop_reason") or "execution did not complete"),
            )
        )

    if failed_names:
        status = "failed"
        reasons = [f"failed rule: {name}" for name in sorted(failed_names)]
    elif blocked_names:
        status = "blocked"
        reasons = [f"blocked rule: {name}" for name in sorted(blocked_names)]
    elif criteria_version == "UNCONFIGURED" or any(rule["result"] == "not_evaluated" for rule in rules):
        status = "unconfigured"
        reasons = [f"unconfigured rule: {rule['name']}" for rule in rules if rule["result"] == "not_evaluated"]
        if not reasons:
            reasons = ["acceptance criteria not configured"]
    else:
        status = "passed"
        reasons = []
    return {
        "status": status,
        "criteria_version": criteria_version,
        "reasons": reasons,
        "rules": rules,
    }


def _module_metrics(
    joints: list[dict[str, Any]],
    *,
    active_seconds: float,
    quality_acceptable: bool,
) -> list[dict[str, Any]]:
    by_module: dict[str, list[dict[str, Any]]] = {}
    for joint in joints:
        by_module.setdefault(str(joint["module_name"]), []).append(joint)
    result = []
    for module_name in sorted(by_module):
        items = by_module[module_name]

        def score(item: Mapping[str, Any]) -> tuple[float, str]:
            values = (
                item.get("temperature_peak_rise_c"),
                item.get("torque_utilization"),
                item.get("tracking_rms_rad"),
                float(item.get("fault_count") or 0),
            )
            return (
                max(
                    (float(value) for value in values if value is not None),
                    default=0.0,
                ),
                str(item["joint_name"]),
            )

        worst = max(items, key=score)
        result.append(
            {
                "module_name": module_name,
                "active_seconds": active_seconds,
                "effective_aging_hours": (
                    active_seconds / 3600.0 if quality_acceptable else 0.0
                ),
                "worst_joint": str(worst["joint_name"]),
                "max_temperature_rise_c": _maximum(
                    item["temperature_peak_rise_c"] for item in items
                ),
                "max_torque_utilization": _maximum(
                    item["torque_utilization"] for item in items
                ),
                "max_tracking_rms_rad": _maximum(
                    item["tracking_rms_rad"] for item in items
                ),
                "fault_count": sum(int(item["fault_count"]) for item in items),
            }
        )
    return result


def _build_summary(
    csv_path: Path,
    context: Mapping[str, Any],
    *,
    rp_measurements: dict | None = None,
) -> dict[str, Any]:
    from .streaming_metrics import analyze
    if rp_measurements is None:
        rp_measurements = {}
    valid_time_rows, non_monotonic, max_gap, expected, joints = analyze(
        csv_path, context, rp_measurements=rp_measurements
    )
    active_seconds = max(0.0, float(context.get("active_seconds") or 0.0))
    record_rate_hz = max(0.0, float(context.get("record_rate_hz") or 0.0))
    completeness = min(1.0, valid_time_rows / expected if expected > 0 else 0.0)
    quality = {"sample_count": valid_time_rows, "expected_sample_count": expected,
               "sample_completeness": completeness, "max_gap_seconds": max_gap}
    verdict = _build_verdict(
        context,
        {**quality, "sample_completeness": completeness if context.get("active_seconds") is not None and record_rate_hz > 0 else None},
        joints,
        non_monotonic=non_monotonic or not valid_time_rows,
    )
    acceptance = context.get("acceptance")
    if not isinstance(acceptance, Mapping):
        acceptance = {}
    minimum = _finite(acceptance.get("min_sample_completeness"))
    maximum_gap = _finite(acceptance.get("max_gap_seconds"))
    quality_acceptable = (
        bool(valid_time_rows)
        and not non_monotonic
        and minimum is not None
        and completeness >= minimum
        and maximum_gap is not None
        and max_gap <= maximum_gap
    )
    started_at = _utc_iso(context.get("started_at"))
    ended_at = _utc_iso(context.get("ended_at"))
    wall_seconds = _seconds_between(started_at, ended_at)
    result = {
        "schema_version": SCHEMA_VERSION,
        "execution_uuid": str(context["execution_uuid"]),
        "test_id": str(context["test_id"]),
        "timing": {
            "started_at": started_at,
            "ended_at": ended_at,
            "wall_seconds": wall_seconds,
            "active_seconds": active_seconds,
            "paused_seconds": max(0.0, wall_seconds - active_seconds),
            "completed_cycles": max(
                0, int(context.get("completed_cycles") or 0)
            ),
        },
        "quality": quality,
        "verdict": verdict,
        "module_metrics": _module_metrics(
            joints,
            active_seconds=active_seconds,
            quality_acceptable=quality_acceptable,
        ),
        "joint_metrics": joints,
    }

    if context.get("active_seconds") is None:
        result["timing"]["active_seconds"] = None
        result["timing"]["paused_seconds"] = None
        for module in result["module_metrics"]:
            module["active_seconds"] = None
            module["effective_aging_hours"] = None
    if context.get("completed_cycles") is None:
        result["timing"]["completed_cycles"] = None
    if context.get("active_seconds") is None or record_rate_hz <= 0:
        result["quality"]["expected_sample_count"] = None
        result["quality"]["sample_completeness"] = None
        for joint in result["joint_metrics"]:
            joint["sample_completeness"] = None
    if context.get("factory_quality_policy") is not None:
        from .factory_quality import evaluate_factory_quality
        factory_quality = evaluate_factory_quality(
            context, result["quality"], joints, contains_rp=bool(rp_measurements),
            non_monotonic=non_monotonic or not valid_time_rows
        )
        if factory_quality is not None:
            result["factory_quality"] = factory_quality
    return result


def _render_report(summary: Mapping[str, Any], manifest_identity: Mapping[str, Any], *, context=None) -> str:
    # Keep strict v1 summary JSON intact. The sealed execution context owns details.
    context = context or {}
    timing = summary["timing"]
    quality = summary["quality"]
    verdict = summary["verdict"]
    clock_missing = manifest_identity.get("timestamp_provenance") == "missing"
    def number(value: Any, digits: int = 3) -> str:
        return "未记录" if value is None else f"{value:.{digits}f}"
    lines = [
        f"# Factory aging report: {manifest_identity.get('execution_code') or summary['test_id']}",
        "",
        f"- Execution UUID: `{summary['execution_uuid']}`",
        f"- Local record ID: `{summary['test_id']}`",
        f"- Test case: `{manifest_identity['test_case_id']}`",
        f"- Sample: `{manifest_identity['sample_id']}`",
        f"- Data domain: `{manifest_identity.get('data_domain', 'UNCLASSIFIED')}` ({manifest_identity.get('data_domain_source', 'NO_EVIDENCE')})",
        f"- Factory SN: `{manifest_identity.get('serial_number', '')}`",
        f"- Bench/station: `{manifest_identity['bench_id']}` / `{manifest_identity.get('station_id', '')}`",
        f"- Operator: `{manifest_identity.get('operator_id', '')}`",
        f"- Started: {'未记录（历史 CSV 缺少绝对时间）' if clock_missing else timing['started_at']}",
        f"- Ended: {'未记录' if clock_missing else timing['ended_at']}",
        (f"- Active seconds: {number(timing['active_seconds'])}; wall / paused seconds: 未记录" if clock_missing else
         f"- Active / wall / paused seconds: {number(timing['active_seconds'])} / {number(timing['wall_seconds'])} / {number(timing['paused_seconds'])}"),
        f"- Completed cycles: {number(timing['completed_cycles'], 0)}",
        "",
        f"## Verdict: {'UNCONFIGURED / 未配置判据' if verdict['criteria_version'] == 'UNCONFIGURED' else str(verdict['status']).upper()}",
        "",
        f"Criteria version: `{verdict['criteria_version']}`",
        "",
    ]
    if fault := context.get("terminal_fault"):
        lines.extend(["", "## 终止故障", "", "故障反馈可能在有效记录截止后被拒绝。原始 CSV 的零错误行不代表本次无故障。",
                      "", "```json", json.dumps(fault, ensure_ascii=False, sort_keys=True), "```", ""])
    if obs := context.get("observation_quality"):
        lines.extend(["", "## 采样质量", "",
                      f"有效列观测 {obs['observations']} 行，字段数异常 {obs['incomplete_batches']} 次，最长间隔 {number(obs['max_interval_s'])} 秒，末次观测 {number(obs['last_observation_s'])} 秒。",
                      "观察值按源序号或时间戳区分。变化数含首帧，重复数不计作独立样本。无来源标识时仅显示观测行数。", "",
                      "|关节|来源变化|重复|标识缺失|序号回退|最大反馈年龄 (s)|", "|---|---:|---:|---:|---:|---:|"])
        for c in obs["channels"]:
            lines.append(f"|{c['joint']}|{c['transitions']}|{c['repeated']}|{c['unavailable']}|{c['resets']}|{number(c['maximum_age_s'])}|")
        lines.extend(["", "### 判定依据", ""])
    if verdict["reasons"]:
        lines.extend(f"- {reason}" for reason in verdict["reasons"])
    elif verdict["criteria_version"] == "UNCONFIGURED":
        lines.append("- Acceptance criteria not configured / 未配置正式合格判据。")
    else:
        lines.append("- All configured acceptance rules passed.")
    if factory_quality := summary.get("factory_quality"):
        profile = factory_quality.get("profile") or {}
        status = quality_status_label(factory_quality["status"], profile.get("basis_kind"))
        lines.extend(["", f"## 工厂质量筛查：{status}", "", factory_quality["reason"],
                      f"规程：`{factory_quality['schema_version']}`；工况：{profile.get('label', '未匹配')}",
                      profile.get("basis", ""), profile.get("scope_note", ""), ""])
        check_labels = {True: "满足", False: "超限", None: "未比较"}
        if factory_quality["execution_checks"]:
            lines.extend(["| 判定前提 | 实测或状态 | 要求 | 结果 |", "| --- | --- | --- | --- |"])
            for check in factory_quality["execution_checks"]:
                actual, target = execution_check_values(check)
                lines.append(f"| {check['label']} | {actual} | {target} | "
                             f"{'满足' if check['passed'] else '未满足'} |")
            lines.append("")
        lines.extend(["| 电机通道 | 指标 | 实测 | 上限 | 对照结果 | 超出量 |",
                      "| --- | --- | ---: | ---: | --- | ---: |"])
        for motor in factory_quality["metrics"]:
            for check in motor["checks"]:
                unit = check["unit"]
                motor_label = motor.get("motor_label") or motor["joint_name"]
                excess = check.get("exceedance")
                lines.append(f"| {motor_label}（ID {motor['motor_id']}） | {check['label']} | "
                             f"{format_quality_value(check['value'], unit)} | "
                             f"{format_quality_value(check['limit'], unit)} | "
                             f"{check_labels[check['passed']]} | "
                             f"{'—' if excess is None else format_quality_value(excess, unit)} |")
    lines.extend(
        [
            "",
            "## Sampling quality",
            "",
            f"- Samples: {quality['sample_count']} / {quality['expected_sample_count']}",
            f"- Completeness: {number(quality['sample_completeness'], 6)}",
            f"- Maximum gap: {quality['max_gap_seconds']:.6f} s",
            "",
            "## Joint metrics",
            "",
        ]
    )
    from .streaming_metrics import describe_rp
    for joint in summary["joint_metrics"]:
        rp = (context.get("rp_measurements") or {}).get(joint["joint_name"])
        lines.extend(
            [
                f"### {joint['joint_name']}",
                f"- Temperature start/end/peak: {joint['temperature_start_c']} / {joint['temperature_end_c']} / {joint['temperature_peak_c']} °C",
                f"- Temperature end/peak rise: {joint['temperature_rise_c']} / {joint['temperature_peak_rise_c']} °C",
                *([f"- {describe_rp(rp)}"] if rp is not None else [
                    f"- {'Estimated torque (Iq × device-read Kt)' if joint.get('torque_is_estimated') else 'Torque'} peak/P99.9/mean absolute: {joint['torque_peak_abs_nm']} / {joint['torque_p999_abs_nm']} / {joint['torque_mean_abs_nm']} N·m",
                    f"- Rated torque/utilization: {joint['rated_torque_nm']} N·m / {joint['torque_utilization']}",
                ]),
                f"- Tracking RMS/max: {joint['tracking_rms_rad']} / {joint['tracking_max_rad']} rad",
                f"- Fault intervals: {joint['fault_count']}",
                "",
            ]
        )
    lines.extend(["## Acceptance rules", ""])
    for rule in verdict["rules"]:
        lines.append(
            f"- **{rule['result']}** `{rule['name']}`: actual={rule.get('actual')} limit={rule.get('limit')} {rule.get('unit', '')}".rstrip()
        )
    return "\n".join(lines) + "\n"


def _deterministic_tar_gz(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name("." + destination.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("xb") as raw:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=9) as compressed:
                with tarfile.open(fileobj=compressed, mode="w|", format=tarfile.USTAR_FORMAT) as archive:
                    for path in sorted(item for item in source.rglob("*") if item.is_file()):
                        if path.is_symlink(): raise ValueError("bundle must not contain symbolic links")
                        info = tarfile.TarInfo(path.relative_to(source).as_posix())
                        info.size = path.stat().st_size
                        info.mode = 0o640
                        info.mtime = info.uid = info.gid = 0
                        info.uname = info.gname = ""
                        with path.open("rb") as handle: archive.addfile(info, handle)
            raw.flush()
            os.fsync(raw.fileno())
        os.replace(temporary, destination)
        _fsync_directory(destination.parent)
    finally:
        temporary.unlink(missing_ok=True)


class ReportManager:
    """Create and rebuild v1 bundles without requiring motor hardware."""

    def __init__(self, data_root: Path | str) -> None:
        self.data_root = Path(data_root).expanduser().resolve()
        self.executions_root = self.data_root / "executions"
        self.exports_root = self.data_root / "exports"
        self.executions_root.mkdir(parents=True, exist_ok=True)
        self.exports_root.mkdir(parents=True, exist_ok=True)
        self._review_lock = threading.RLock()
        from .history_index import HistoryIndex
        self.history_index = HistoryIndex(self.data_root / "history.sqlite3")
        if not self.history_index.initialized():
            self.rebuild_history_index()

    @contextmanager
    def evidence_lock(self):
        # Separate lock descriptions serialize threads and gateway/uploader processes.
        with self._review_lock, (self.data_root / ".evidence.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def recover_publication(self, test_id: str) -> None:
        """Under evidence_lock only. Complete an interrupted two-file publication."""
        key = _safe_test_id(test_id)
        destination = self.executions_root / key
        pending = self.exports_root / f".{key}.pending.tar.gz"
        target = self.exports_root / f"{key}.tar.gz"
        if destination.is_symlink() or pending.is_symlink() or target.is_symlink():
            raise ValueError("执行包路径不能是符号链接")
        if not pending.is_file():
            return
        if target.exists() and not pending.samefile(target):
            raise ValueError("检测到不同的执行包，保留两份证据等待核对")
        validate_baseline(destination, pending)
        if not target.exists():
            os.link(pending, target)
            _fsync_directory(self.exports_root)
        pending.unlink()
        _fsync_directory(self.exports_root)

    def validate(self, test_id: str) -> dict[str, Any]:
        return validate_baseline(self.execution_dir(test_id), self.bundle_path(test_id))

    def finalize(self, csv_path: Path | str, context: Mapping[str, Any], *, native_log: Path | str | None = None) -> ReportResult:
        with self.evidence_lock():
            return self._finalize(csv_path, context, native_log=native_log)

    def _finalize(
        self,
        csv_path: Path | str,
        context: Mapping[str, Any],
        *,
        native_log: Path | str | None = None,
        publication=None,
    ) -> ReportResult:
        source = Path(csv_path).expanduser()
        if source.is_symlink():
            raise ValueError("telemetry source must be a regular file")
        source = source.resolve(strict=True)
        if not source.is_file():
            raise ValueError("telemetry source must be a regular file")
        normalized = self._normalize_context(context)
        test_id = _safe_test_id(str(normalized["test_id"]))
        destination = self.executions_root / test_id
        bundle_path = self.exports_root / f"{test_id}.tar.gz"
        temporary_bundle = self.exports_root / f".{test_id}.pending.tar.gz"
        if destination.exists() or destination.is_symlink() or bundle_path.exists() or bundle_path.is_symlink():
            raise ValueError("执行证据已封存，禁止覆盖；重新分析只能追加本地版本")
        if temporary_bundle.exists() or temporary_bundle.is_symlink():
            # No published directory. Keep the orphan for inspection on restart.
            if temporary_bundle.is_symlink() or not temporary_bundle.is_file():
                raise ValueError("无法识别暂存执行包")
            orphan = Path(tempfile.mkdtemp(prefix=".unpublished-", dir=self.exports_root))
            os.rename(temporary_bundle, orphan / "bundle.tar.gz")
        temporary = Path(
            tempfile.mkdtemp(prefix=f".{test_id}.", dir=self.executions_root)
        )
        try:
            telemetry = temporary / TELEMETRY_PATH
            telemetry.parent.mkdir(parents=True, exist_ok=True)
            from .recording.segments import copy_logical_csv
            parts = copy_logical_csv(source, telemetry)
            segment_manifest = source.with_suffix(".segments.json")
            if segment_manifest.exists():
                original = json.loads(segment_manifest.read_text())
                segment_root = temporary / "telemetry/segments"
                segment_root.mkdir()
                descriptors = []
                for index, part in enumerate(parts):
                    target = segment_root / f"{index:06d}.csv"
                    # Verify the bytes we publish as we copy, without an extra
                    # whole-record pass or trusting a previous path validation.
                    digest = hashlib.sha256()
                    with part.open("rb") as src, target.open("xb") as dst:
                        while block := src.read(1024 * 1024):
                            digest.update(block)
                            dst.write(block)
                        dst.flush()
                        os.fsync(dst.fileno())
                    if digest.hexdigest() != original["segments"][index]["sha256"]:
                        raise ValueError("segment changed during publication")
                    descriptors.append({key: value for key, value in original["segments"][index].items() if key not in {"path", "sealed"}})
                run_manifest = {"schema_version": "run-segments-v1", "execution_uuid": normalized["execution_uuid"],
                    "logical_sha256": _sha256(telemetry), "logical_size_bytes": telemetry.stat().st_size,
                    "policy_sha256": (normalized.get("recording_policy") or {}).get("sha256"), "segments": descriptors}
                _write_fsynced(segment_root / "manifest.json", _json_bytes(run_manifest))
                for companion in ("windows.jsonl", "events.jsonl", "fault-evidence.csv"):
                    companion_source=source.with_suffix(".segments")/companion
                    if companion_source.is_file():
                        shutil.copyfile(companion_source,segment_root/companion)
                        with (segment_root/companion).open("rb") as handle: os.fsync(handle.fileno())


            with telemetry.open("rb") as handle:
                os.fsync(handle.fileno())

            station_config = normalized.get("config")
            if not isinstance(station_config, Mapping):
                station_config = {}
            config_bytes = yaml.safe_dump(
                dict(station_config),
                allow_unicode=True,
                sort_keys=True,
            ).encode("utf-8")
            _write_fsynced(temporary / "config/station.yaml", config_bytes)
            # Seal derived RP facts alongside observation_quality. Never accept
            # aggregates from a caller or history sidecar as measurements.
            normalized.pop("rp_measurements", None)
            rp_measurements = {}
            summary = _build_summary(telemetry, normalized, rp_measurements=rp_measurements)
            if rp_measurements:
                normalized["rp_measurements"] = rp_measurements
            _write_fsynced(
                temporary / "config/execution.json",
                _json_bytes(self._rebuild_context(normalized)),
            )

            trajectory = normalized.get("trajectory")
            if not isinstance(trajectory, Mapping):
                trajectory = {}
            trajectory_metadata = dict(trajectory)
            if trajectory_metadata.get("path"):
                trajectory_metadata["filename"] = Path(
                    str(trajectory_metadata.pop("path"))
                ).name
            _write_fsynced(
                temporary / "trajectory/metadata.json",
                _json_bytes(trajectory_metadata),
            )

            if native_log is not None:
                log_source = Path(native_log).expanduser().resolve(strict=True)
                if log_source.is_file() and not log_source.is_symlink():
                    target = temporary / "logs/native.log"
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(log_source, target)

            _write_fsynced(temporary / SUMMARY_PATH, _json_bytes(summary))

            identity = self._manifest_identity(normalized, summary)
            report = _render_report(summary, identity, context=normalized)
            _write_fsynced(
                temporary / "analysis/report.md",
                report.encode("utf-8"),
            )

            files = []
            for path in sorted(
                item
                for item in temporary.rglob("*")
                if item.is_file() and item != temporary / "manifest.json"
            ):
                if path.is_symlink():
                    raise ValueError("bundle must not contain symbolic links")
                relative = path.relative_to(temporary).as_posix()
                files.append(
                    {
                        "path": relative,
                        "role": _FILE_ROLES.get(relative, "other"),
                        "size_bytes": path.stat().st_size,
                        "sha256": _sha256(path),
                    }
                )
            manifest = {
                **identity,
                "files": files,
            }
            _write_fsynced(temporary / "manifest.json", _json_bytes(manifest))
            _fsync_directory(temporary)

            # Build before publication; an existing execution is never replaced.
            _deterministic_tar_gz(temporary, temporary_bundle)
            with temporary_bundle.open("rb") as handle:
                os.fsync(handle.fileno())
            _fsync_directory(self.exports_root)
            with publication() if publication is not None else nullcontext():
                os.rename(temporary, destination)
                _fsync_directory(self.executions_root)
                os.link(temporary_bundle, bundle_path)
                _fsync_directory(self.exports_root)
                temporary_bundle.unlink()
                _fsync_directory(self.exports_root)
            self.refresh_history_index(test_id)
            self.write_ledger(None)
            return ReportResult(
                execution_dir=destination,
                manifest_path=destination / "manifest.json",
                summary_path=destination / SUMMARY_PATH,
                report_path=destination / "analysis/report.md",
                bundle_path=bundle_path,
                manifest=manifest,
                summary=summary,
            )
        except Exception:
            if temporary.exists():
                shutil.rmtree(temporary, ignore_errors=True)
            if not destination.exists():
                temporary_bundle.unlink(missing_ok=True)
            raise

    def rebuild(self, test_id: str, *, actor: str, reason: str) -> ReportResult:
        """Append a local, view-only analysis. Submission always uses baseline-v1."""
        if not actor.strip() or not reason.strip() or len(reason.strip()) > 300:
            raise ValueError("追加分析必须记录当前账号和 1 至 300 字原因")
        with self.evidence_lock():
            reference = self.validate(test_id)
            execution = self.execution_dir(test_id)
            context = json.loads((execution / "config/execution.json").read_text(encoding="utf-8"))
            context["config"] = yaml.safe_load((execution / "config/station.yaml").read_text(encoding="utf-8")) or {}
            context["acceptance"] = context.get("acceptance", context["config"].get("factory_hmi_acceptance", {}))
            context["trajectory"] = json.loads((execution / "trajectory/metadata.json").read_text(encoding="utf-8"))
            context["rp_measurements"] = {}
            summary = _build_summary(execution / TELEMETRY_PATH, context, rp_measurements=context["rp_measurements"])
            manifest = self.manifest(test_id)
            summary_bytes = _json_bytes(summary)
            report_bytes = _render_report(summary, manifest, context=context).encode("utf-8")
            previous = self.analysis_revisions(test_id)
            number = max((item["revision"] for item in previous), default=0) + 1
            revision = {
                "revision": number, "created_at": _utc_iso(), "actor": actor.strip(), "reason": reason.strip(),
                "usage": "local_view_only", "baseline": reference,
                "analyzer_sha256": _sha256(Path(__file__)),
                "summary_sha256": hashlib.sha256(summary_bytes).hexdigest(),
                "report_sha256": hashlib.sha256(report_bytes).hexdigest(),
                "previous_version_sha256": previous[-1]["version_sha256"] if previous else None,
            }
            revision["version_sha256"] = hashlib.sha256(_json_bytes(revision)).hexdigest()
            # Validate again after analysis and before the first version write.
            validate_baseline(execution, self.bundle_path(test_id), expected=reference)
            temporary = Path(tempfile.mkdtemp(prefix=".analysis-", dir=self.data_root))
            destination = execution / "analysis/revisions" / f"v{number:06d}"
            try:
                _write_fsynced(temporary / "summary.json", summary_bytes)
                _write_fsynced(temporary / "report.md", report_bytes)
                _write_fsynced(temporary / "revision.json", _json_bytes(revision))
                destination.parent.mkdir(exist_ok=True)
                os.rename(temporary, destination)
                _fsync_directory(destination.parent)
            except Exception:
                shutil.rmtree(temporary, ignore_errors=True)
                raise
            return ReportResult(execution, execution / "manifest.json", destination / "summary.json",
                destination / "report.md", self.bundle_path(test_id), manifest, summary, revision)

    def analysis_revisions(self, test_id: str) -> list[dict[str, Any]]:
        values = []
        for path in sorted((self.execution_dir(test_id) / "analysis/revisions").glob("v*/revision.json")):
            value = json.loads(path.read_text(encoding="utf-8"))
            expected_hash = value.pop("version_sha256")
            if hashlib.sha256(_json_bytes(value)).hexdigest() != expected_hash:
                raise ValueError("本地追加分析版本哈希不一致")
            value["version_sha256"] = expected_hash
            if value["revision"] != len(values) + 1 or path.parent.name != f"v{value['revision']:06d}" or value["previous_version_sha256"] != (values[-1]["version_sha256"] if values else None):
                raise ValueError("本地追加分析版本链不连续")
            if _sha256(path.parent / "summary.json") != value["summary_sha256"] or _sha256(path.parent / "report.md") != value["report_sha256"]:
                raise ValueError("本地追加分析内容哈希不一致")
            values.append(value)
        return values

    def recover_orphans(self, record_root: Path | str) -> list[ReportResult]:
        results: list[ReportResult] = []
        for csv_path in Path(record_root).glob("*.csv"):
            if csv_path.with_suffix(".checkpoint.json").exists() and not csv_path.with_suffix(".segments.json").exists():
                continue  # An unfinished segmented run must never be treated as one legacy CSV.
            test_id = csv_path.stem
            if (self.executions_root / test_id / "manifest.json").is_file():
                continue
            sidecar = csv_path.with_suffix(".context.json")
            if sidecar.is_file():
                context = json.loads(sidecar.read_text(encoding="utf-8"))
                if not isinstance(context, dict):
                    raise ValueError("历史上下文文件格式无效")
                declared = dict(context)
                context.update(test_id=test_id, origin="HISTORY", timestamp_provenance="missing", machine_status="unknown",
                    started_at="1970-01-01T00:00:00Z", ended_at="1970-01-01T00:00:00Z", active_seconds=None,
                    completed_cycles=None, record_rate_hz=None, outcome="unknown",
                    history_declared_context=declared, history_context_sha256=_sha256(sidecar))
            else:
                context = {
                    "execution_uuid": str(
                        uuid.uuid5(
                            uuid.NAMESPACE_URL,
                            f"rp1-history-sha256:{_sha256(csv_path)}",
                        )
                    ),
                    "test_id": test_id,
                    "test_case_id": "recovered-csv",
                    "sample_id": "unknown",
                    "bench_id": "unknown",
                    "station_id": "",
                    "operator_id": "",
                    "origin": "HISTORY",
                    "timestamp_provenance": "missing",
                    "machine_status": "unknown",
                    "test_name": "",
                    "actual_object": "",
                    "started_at": "1970-01-01T00:00:00Z",
                    "ended_at": "1970-01-01T00:00:00Z",
                    "active_seconds": None,
                    "completed_cycles": None,
                    "record_rate_hz": None,
                    "outcome": "interrupted",
                    "manual_stop": True,
                    "config": {},
                    "acceptance": {},
                    "trajectory": {},
                }
            results.append(self.finalize(csv_path, context))
        return results

    def execution_dir(self, test_id: str) -> Path:
        path = (self.executions_root / _safe_test_id(test_id)).resolve()
        if path.parent != self.executions_root or not path.is_dir():
            raise FileNotFoundError(f"execution not found: {test_id}")
        return path

    def manifest(self, test_id: str) -> dict[str, Any]:
        return json.loads(
            (self.execution_dir(test_id) / "manifest.json").read_text(
                encoding="utf-8"
            )
        )

    def write_operator_review(self, test_id: str, review: Mapping[str, Any], *, central_analysis: Mapping[str, Any] | None = None) -> Path:
        with self.evidence_lock():
            return self._write_operator_review(test_id, review, central_analysis=central_analysis)

    def _write_operator_review(self, test_id: str, review: Mapping[str, Any], *, central_analysis: Mapping[str, Any] | None = None) -> Path:
        from factory_hmi.desktop.operator_review import review_package
        unknown = set(review) - {"tester", "bench", "station_id", "outcome", "notes", "analysis", "verified_status", "operator_summary", "submission_reason", "discrepancy_reason", "test_name", "actual_object"}
        if unknown:
            raise ValueError("核实只能修改人员、工位、人工结论和备注，禁止修改采集事实：" + "、".join(sorted(unknown)))
        reference = self.validate(test_id)
        summary = self.summary(test_id)
        if central_analysis:
            summary["central_analysis"] = dict(central_analysis)
        body = review_package(
            tester=str(review.get("tester") or ""), bench=str(review.get("bench") or ""),
            station_id=str(review.get("station_id") or ""), outcome=str(review.get("outcome") or ""),
            notes=str(review.get("notes") or ""), discrepancy_reason=str(review.get("discrepancy_reason") or ""),
            test_name=str(review.get("test_name") or ""), actual_object=str(review.get("actual_object") or ""),
            summary=summary,
        )
        body["baseline_evidence"] = reference
        directory = self.execution_dir(test_id) / "analysis"
        directory.mkdir(exist_ok=True)
        path = directory / "operator_review.json"
        with self._review_lock:
            body["revision"] = max((int(item.stem.split(".v")[-1]) for item in directory.glob("operator_review.v*.json")), default=0) + 1
            body["verified_at"] = _utc_iso()
            _write_fsynced(directory / f"operator_review.v{body['revision']}.json", _json_bytes(body))
            _write_fsynced(path, _json_bytes(body))
        return path

    def summary(self, test_id: str) -> dict[str, Any]:
        return json.loads(
            (self.execution_dir(test_id) / SUMMARY_PATH).read_text(
                encoding="utf-8"
            )
        )

    def observation_details(self, test_id: str, manifest: Mapping[str, Any]) -> dict:
        """Read only the sealed sampling facts, never station credentials or local paths."""
        name = "config/execution.json"
        entry = next((f for f in manifest.get("files", ()) if f.get("path") == name), None)
        if not entry:
            return {}
        path = self.execution_dir(test_id) / name
        if path.is_symlink() or path.parent.is_symlink() or path.stat().st_size > 2 * 1024**2:
            raise ValueError("执行上下文无效")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != entry.get("sha256"):
            raise ValueError("原始执行上下文与封存记录不匹配")
        data = json.loads(raw)
        fault = data.get("terminal_fault") or {}
        quality = data.get("observation_quality") or {}
        return {"fault": str(fault.get("message") or "故障详情请查看原始报告")[:400] if fault else "",
                "quality": quality} if fault or quality else {}

    def local_correction_store(self, test_id: str):
        from .local_corrections import LocalCorrections
        execution = self.execution_dir(test_id)
        manifest = execution / 'manifest.json'
        summary = execution / SUMMARY_PATH
        if manifest.is_symlink() or summary.is_symlink() or not summary.is_file():
            raise ValueError('请选择已完成并有本地报告的记录')
        context = execution / 'config/execution.json'
        if summary.stat().st_size > 16 * 1024 * 1024 or (context.exists() and (context.is_symlink() or context.stat().st_size > 2 * 1024 * 1024)):
            raise ValueError('本地业务摘要或执行上下文无效')
        return LocalCorrections(self.data_root, test_id, manifest.read_bytes(),
            summary=json.loads(summary.read_text(encoding='utf-8')),
            context=json.loads(context.read_text(encoding='utf-8')) if context.is_file() else {})

    def local_corrections(self, test_id: str) -> dict[str, Any]:
        with self.evidence_lock():
            return self.local_correction_store(test_id).state()

    def report_path(self, test_id: str) -> Path:
        path = self.execution_dir(test_id) / "analysis/report.md"
        if not path.is_file():
            raise FileNotFoundError(f"report not found: {test_id}")
        return path

    def bundle_path(self, test_id: str) -> Path:
        path = (self.exports_root / f"{_safe_test_id(test_id)}.tar.gz").resolve()
        if path.parent != self.exports_root or not path.is_file():
            raise FileNotFoundError(f"bundle not found: {test_id}")
        return path

    def history(self, limit: int | None = 100, *, start_at: str = "", end_at: str = "") -> list[dict[str, Any]]:
        if not self.history_index.initialized():
            self.rebuild_history_index()
        if limit is None:
            return list(self.iter_history(start_at=start_at, end_at=end_at))
        result = self.history_index.page(limit=min(500, limit), start_at=start_at, end_at=end_at)
        return result["items"]

    def iter_history(self, **filters):
        cursor = None
        while True:
            page = self.history_index.page(limit=500, cursor=cursor, **filters)
            yield from page["items"]
            cursor = page["next_cursor"]
            if not cursor: break

    def rebuild_history_index(self) -> None:
        with self.evidence_lock():
            self.history_index.replace_all(self._scan_history())

    def refresh_history_index(self, test_id: str) -> None:
        for item in self._scan_history(test_id):
            self.history_index.put(item)

    def _scan_history(self, test_id: str | None = None):
        from .local_corrections import apply_to_history, view_values
        pattern = f"{_safe_test_id(test_id) if test_id else '*'}/manifest.json"
        # The persistent index supplies ordering. Rebuild one sealed record at
        # a time instead of retaining every expanded business view in memory.
        for path in self.executions_root.glob(pattern):
            if path.parent.name.startswith("."):
                continue
            try:
                manifest = json.loads(path.read_text(encoding="utf-8"))
                summary = json.loads((path.parent / SUMMARY_PATH).read_text(encoding="utf-8"))
                if manifest.get("test_id") != path.parent.name:
                    raise ValueError("execution directory mismatch")
                if not {"sample_id", "test_id", "execution_uuid"} <= manifest.keys():
                    raise ValueError("incomplete execution manifest")
                if manifest.get("timestamp_provenance") != "missing" and not {"started_at", "ended_at"} <= manifest.keys():
                    raise ValueError("missing timestamps")
                if not isinstance(summary.get("verdict"), dict) or not summary["verdict"].get("status"):
                    raise ValueError("incomplete analysis")
                if summary.get("factory_quality") and not {"status", "reason"} <= summary["factory_quality"].keys():
                    raise ValueError("incomplete screening")
            except (ValueError, KeyError, AttributeError, TypeError, FileNotFoundError) as exc:
                import logging
                logging.getLogger(__name__).warning("history record unavailable %s (%s)", path.parent.name, type(exc).__name__)
                continue
            item = {
                **domain_metadata(manifest),
                "execution_uuid": manifest["execution_uuid"],
                "test_id": manifest["test_id"],
                "execution_code": manifest.get("execution_code", ""),
                "sample_id": manifest["sample_id"],
                "recording_scope": manifest.get("recording_scope", "platform"),
                "station_id": manifest.get("station_id", ""),
                "operator_id": manifest.get("operator_id", ""),
                "test_name": manifest.get("test_name", ""),
                "actual_object": manifest.get("actual_object", ""),
                "bench_id": manifest.get("bench_id", ""),
                "origin": manifest.get("origin", "HMI"),
                "record_directory": str(path.parent.resolve()),
                "raw_csv_path": str((path.parent / TELEMETRY_PATH).resolve()),
                "started_at": "" if manifest.get("timestamp_provenance") == "missing" else manifest["started_at"],
                "ended_at": "" if manifest.get("timestamp_provenance") == "missing" else manifest["ended_at"],
                "verdict": "未配置判据" if summary["verdict"].get("criteria_version") == "UNCONFIGURED" or summary["verdict"]["status"] == "unconfigured" else summary["verdict"]["status"],
                "bundle_path": str(self.exports_root / f"{manifest['test_id']}.tar.gz"),
            }
            if factory_quality := summary.get("factory_quality"):
                item["factory_quality_status"] = factory_quality["status"]
                item["factory_quality_reason"] = factory_quality["reason"]
                item["factory_quality_basis"] = (factory_quality.get("profile") or {}).get("basis_kind")
            try:
                store = self.local_correction_store(item['test_id'])
                item.update(view_values(store.original))
                apply_to_history(item, store.state())
            except (OSError, ValueError, KeyError, TypeError) as exc:
                item['local_correction_error'] = str(exc)
            yield item

    def write_ledger(self, items: list[dict[str, Any]] | None) -> Path:
        """Caller holds evidence_lock so multi-window refreshes cannot regress."""
        target = self.executions_root / "执行台账.csv"
        descriptor, temporary = tempfile.mkstemp(prefix=".ledger-", dir=self.executions_root)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                chunks = history_csv(items) if items is not None else self.history_index.ledger_chunks()
                for chunk in chunks:
                    stream.write(chunk)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
            _fsync_directory(self.executions_root)
        finally:
            Path(temporary).unlink(missing_ok=True)
        return target

    @staticmethod
    def _normalize_context(context: Mapping[str, Any]) -> dict[str, Any]:
        value = dict(context)
        execution_uuid = str(value.get("execution_uuid") or uuid.uuid4())
        uuid.UUID(execution_uuid)
        value["execution_uuid"] = execution_uuid
        value["test_id"] = _safe_test_id(str(value.get("test_id") or ""))
        value["test_case_id"] = str(
            value.get("test_case_id") or value.get("limb") or "factory-aging"
        )
        value["sample_id"] = str(
            value.get("sample_id") or value.get("robot_id") or "unknown"
        )
        value["bench_id"] = str(
            value.get("bench_id")
            or (value.get("station_id") if value.get("recording_scope") != "local" else None)
            or "unknown"
        )
        value.update(domain_metadata(value))
        value["started_at"] = _utc_iso(value.get("started_at"))
        value["ended_at"] = _utc_iso(
            value.get("ended_at") or value["started_at"]
        )
        config = value.get("config")
        if not isinstance(config, Mapping):
            config = {}
        value["config"] = dict(config)
        acceptance = value.get("acceptance")
        if not isinstance(acceptance, Mapping):
            acceptance = config.get("factory_hmi_acceptance", {})
        value["acceptance"] = (
            dict(acceptance) if isinstance(acceptance, Mapping) else {}
        )
        return value

    @staticmethod
    def _rebuild_context(context: Mapping[str, Any]) -> dict[str, Any]:
        allowed = {
            "capacity_admission", "recording_policy",
            "execution_uuid",
            "test_id",
            "recording_scope",
            "data_domain", "data_domain_source", "serial_number",
            "execution_code",
            "campaign_id",
            "cycle_id",
            "segment_id",
            "asset_id",
            "configuration_id",
            "test_case_version_id",
            "test_case_id",
            "test_case_version",
            "sample_id",
            "bench_id",
            "robot_id",
            "station_id",
            "operator_id",
            "stage_code",
            "stage_name",
            "subject_map",
            "started_at",
            "ended_at",
            "active_seconds",
            "completed_cycles",
            "record_rate_hz",
            "outcome",
            "manual_stop",
            "product_failure",
            "safety_failure",
            "stop_reason",
            "module_name",
            "limb",
            "entries",
            "software",
            "calibration_version",
            "test_name", "actual_object", "origin", "machine_status", "timestamp_provenance",
            "acceptance", "history_declared_context", "history_context_sha256",
            "preparation", "run_request", "motion_completion", "terminal_fault", "factory_quality_policy", "observation_quality", "rp_measurements",
        }
        return {
            key: value
            for key, value in context.items()
            if key in allowed
        }

    @staticmethod
    def _manifest_identity(
        context: Mapping[str, Any],
        summary: Mapping[str, Any],
    ) -> dict[str, Any]:
        config_bytes = yaml.safe_dump(
            dict(context.get("config") or {}),
            allow_unicode=True,
            sort_keys=True,
        ).encode("utf-8")
        trajectory = context.get("trajectory")
        trajectory_sha = (
            str(trajectory.get("sha256") or "")
            if isinstance(trajectory, Mapping)
            else ""
        )
        identity: dict[str, Any] = {
            "bundle_format": BUNDLE_FORMAT,
            **{key: str(context.get(key) or "") for key in ("data_domain", "data_domain_source", "serial_number")},
            "schema_version": SCHEMA_VERSION,
            "execution_uuid": str(context["execution_uuid"]),
            "test_id": str(context["test_id"]),
            "campaign_id": (
                str(context["campaign_id"])
                if context.get("campaign_id") is not None
                else None
            ),
            "cycle_id": str(context.get("cycle_id") or ""),
            "segment_id": str(context.get("segment_id") or ""),
            "asset_id": str(context.get("asset_id") or ""),
            "configuration_id": str(context.get("configuration_id") or ""),
            "test_case_version_id": str(
                context.get("test_case_version_id") or ""
            ),
            "test_case_id": str(context["test_case_id"]),
            "test_case_version": str(context.get("test_case_version") or ""),
            "sample_id": str(context["sample_id"]),
            "bench_id": str(context["bench_id"]),
            "robot_id": str(context.get("robot_id") or ""),
            "station_id": str(context.get("station_id") or ""),
            "operator_id": str(context.get("operator_id") or ""),
            "stage_code": str(context.get("stage_code") or "AGING"),
            "stage_name": str(context.get("stage_name") or "老化运行"),
            "subject_map": dict(context.get("subject_map") or {}),
            "status": str(summary["verdict"]["status"]),
            "started_at": str(summary["timing"]["started_at"]),
            "ended_at": str(summary["timing"]["ended_at"]),
            "generated_at": str(summary["timing"]["ended_at"]),
            "summary_path": SUMMARY_PATH,
            "telemetry_path": TELEMETRY_PATH,
            "test_name": str(context.get("test_name") or context["test_case_id"]),
            "actual_object": str(context.get("actual_object") or context["sample_id"]),
            "origin": str(context.get("origin") or ("OTHER" if context["test_case_id"] == "OTHER" else "HMI")),
            "machine_status": str(context.get("machine_status") or context.get("outcome") or "unknown"),
            "timestamp_provenance": str(context.get("timestamp_provenance") or "recorded"),
            "software": dict(context.get("software") or {}),
            "provenance": {
                "config_sha256": hashlib.sha256(config_bytes).hexdigest(),
                "trajectory_sha256": trajectory_sha,
                "calibration_version": str(
                    context.get("calibration_version") or ""
                ),
            },
        }
        if "recording_scope" in context:
            identity["recording_scope"] = str(context["recording_scope"])
        if "execution_code" in context:
            identity["execution_code"] = str(context["execution_code"])
        return identity


__all__ = [
    "BUNDLE_FORMAT",
    "ReportManager",
    "ReportResult",
    "SCHEMA_VERSION",
]
