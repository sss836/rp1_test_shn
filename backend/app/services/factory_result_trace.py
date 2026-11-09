"""Validate local provenance, without treating a local OS name as authenticated identity."""
import json
from app.core.errors import ApiError

FIELDS = ("record_id", "station_id", "sample_id", "model", "suite", "category", "level", "case_code", "source_id", "test_name", "started_at", "ended_at", "operator", "actual_result", "criterion", "verdict", "notes")

def validate_trace(raw, archive):
    def bad():
        raise ApiError(422, "invalid_factory_trace", "追溯清单与CSV原件或记录不匹配。")
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                bad()
            result[key] = value
        return result
    try:
        manifest = json.loads(raw, object_pairs_hook=unique, parse_constant=lambda _: bad())
    except (ValueError, RecursionError):
        bad()
    if not isinstance(manifest, dict) or manifest.get("schema") != "rp1.summary-trace.v1":
        bad()
    if manifest.get("csv_sha256") != archive["sha256"] or manifest.get("sample_id") != archive["serial_number"] or manifest.get("formal_statistics_eligible") is not False:
        bad()
    for name in ("rows", "edit_history", "source_history"):
        if not isinstance(manifest.get(name), list) or any(not isinstance(row, dict) for row in manifest[name]):
            bad()
    for name in ("identity_scope", "history_scope"):
        if not isinstance(manifest.get(name), str) or not manifest[name].strip():
            bad()
    for edit in manifest["edit_history"]:
        if edit.get("sn") != archive["serial_number"] or not isinstance(edit.get("before"), dict) or not isinstance(edit.get("after"), dict):
            bad()
        for field in ("row_key", "source_token"):
            if not isinstance(edit.get(field), str) or not edit[field].strip():
                bad()
    for row in manifest["rows"]:
        for field in ("row_key", "source_token"):
            if not isinstance(row.get(field), str) or not row[field].strip():
                bad()
    expected = {row["record_id"]: row["values"] for row in archive["rows"]}
    seen = set()
    for row in manifest["rows"]:
        record_id = row.get("record_id")
        if not isinstance(record_id, str) or record_id in seen or record_id not in expected:
            bad()
        seen.add(record_id)
        cells = []
        for field in FIELDS:
            value = row.get(field)
            if not isinstance(value, str):
                bad()
            if field == "notes" and row.get("source_kind") == "simulated":
                value = "\n".join(filter(None, (value, "数据来源：simulated（模拟数据，不代表实机验收）")))
            probe = value.lstrip(" \t\r\n\v\f\ufeff")
            if probe.startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n")):
                value = "'" + value
            cells.append(value)
        if cells != expected[record_id]:
            bad()
    if seen != set(expected):
        bad()
    return manifest
