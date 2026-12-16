"""Synthetic RP evidence only. No sockets, PLC, hardware or live upload."""
import csv
import io
import json

import pytest
from jsonschema import Draft202012Validator

from factory_hmi.core.factory_quality import evaluate_factory_quality, freeze_factory_quality
from factory_hmi.core.recording.segments import SegmentedWriter
from factory_hmi.core.report import ReportManager
from factory_hmi.core.service import FactoryService
from factory_hmi.standard_record_export import standard_rows
from scripts.log_motor_telemetry import MotorSample, csv_fieldnames, sample_row
from scripts.rp1_limb_common import MotorEntry
from test_factory_quality import SUMMARY_SCHEMA, context_for_factory
from test_verified_csv_archive import ArchiveClient, ID, worker_for


def rp_rows():
    entries = [MotorEntry(0, 1, "canfd", "mock", "RP", 1, 0, 0., 0., 0., 1., "hip")]
    fields = csv_fieldnames(entries)
    rows = []
    for i, (current, mos, error) in enumerate([(-4., 31., 0), (3., 34., 0x100), (float("nan"), 32., 0)]):
        # A stale compatibility value must never become an RP torque.
        motor = MotorSample(0.1, 0.2, .02, 999., 25., error, motor_current_a=current, mos_temperature_c=mos)
        row = sample_row(entries, [motor], elapsed_s=i * .05, sample=i)
        assert {"hip_torque_nm", "hip_bus_voltage_v", "hip_bus_current_a"}.isdisjoint(row)
        assert set(row) == set(fields)
        rows.append(row)
    return fields, rows


def context():
    return dict(execution_uuid=ID, test_id="synthetic-test", test_case_id="OTHER", test_name="模拟电机",
                actual_object="合成样机", sample_id="合成样机", bench_id="A10", recording_scope="local",
                started_at="2026-10-15T00:00:00Z", ended_at="2026-10-15T00:00:00.100Z", active_seconds=.1,
                completed_cycles=1, outcome="interrupted", record_rate_hz=20,
                entries=[dict(joint_name="hip", motor_id=1, motor_type="RP", motor_model=1)],
                acceptance={"rated_torque_nm": {"hip": 555.}},
                rp_measurements={"hip": {"motor_current_peak_abs_a": 666.}})


def test_segmented_rp_fault_and_report_keep_actual_current_and_mos(tmp_path):
    source = tmp_path / "record.csv"
    fields, rows = rp_rows()
    writer = SegmentedWriter(source, fields, max_bytes=1)
    try:
        for row in rows:
            writer.writerow(row)
    finally:
        writer.close()
    manager = ReportManager(tmp_path / "reports")
    ctx = dict(context(), data_domain="FACTORY", data_domain_source="EXPLICIT")
    ctx["factory_quality_policy"] = freeze_factory_quality(ctx)
    report = manager.finalize(source, ctx)
    folder = report.execution_dir
    manager.validate("synthetic-test")
    normalized = json.loads((folder / "config/execution.json").read_text())
    rp = normalized["rp_measurements"]["hip"]
    assert rp == dict(motor_current_peak_abs_a=4., motor_current_rms_a=pytest.approx(12.5 ** .5),
                      motor_current_valid_samples=2, mos_temperature_peak_c=34., mos_temperature_valid_samples=3)
    segments = folder / "telemetry/segments"
    window = json.loads((segments / "windows.jsonl").read_text())["metrics"]
    assert window["hip_motor_current_a"]["rms"] == pytest.approx(12.5 ** .5)
    assert window["hip_mos_temperature_c"]["max"] == 34.
    with (segments / "fault-evidence.csv").open() as stream:
        evidence = list(csv.DictReader(stream))
    with (folder / "telemetry/raw.csv").open() as stream:
        sealed = list(csv.DictReader(stream))
    assert evidence == sealed and len(sealed) == 3
    assert float(sealed[0]["hip_motor_current_a"]) == -4.
    assert float(sealed[1]["hip_mos_temperature_c"]) == 34.
    assert int(sealed[1]["hip_error_id"]) == 256
    assert not any(row.get("hip_torque_nm") for row in sealed)
    Draft202012Validator(json.loads(SUMMARY_SCHEMA.read_text())).validate(report.summary)
    joint = report.summary["joint_metrics"][0]
    for key in ("torque_peak_abs_nm", "torque_p999_abs_nm", "torque_mean_abs_nm", "rated_torque_nm", "torque_utilization"):
        assert joint[key] is None
    assert joint["fault_count"] == 1 and report.summary["verdict"]["status"] == "failed"
    factory = report.summary["factory_quality"]
    assert factory["status"] == "not_evaluated" and not factory["profile"] and "RP" in factory["reason"]
    assert all(check["passed"] is None for metric in factory["metrics"] for check in metric["checks"])
    markdown = report.report_path.read_text()
    exported = next(standard_rows([{"record_directory": str(folder)}]))["实际结果"]
    for text in (markdown, exported):
        assert "电流绝对峰值 4.000 A" in text and "电流 RMS 3.536 A" in text
        assert "MOS 最高温度 34.000 °C" in text and "未上报力矩" in text
        assert "999." not in text and "666." not in text and "555." not in text
    revision = manager.rebuild("synthetic-test", actor="mock", reason="模拟复核")
    assert revision.report_path.read_text() == markdown
    manager.validate("synthetic-test")


def test_rp_csv_verified_upload_preserves_all_measurements_and_never_auto_submits(tmp_path):
    fields, rows = rp_rows()
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=fields)
    writer.writeheader()
    writer.writerows(rows)
    source = tmp_path / "raw.csv"
    source.write_bytes(stream.getvalue().encode())
    service = FactoryService(data_root=tmp_path / "reports")
    service.report_manager.finalize(source, context())
    client = ArchiveClient()
    review = dict(tester="模拟核实人员", bench="A10", station_id=ID, outcome="中止", notes="模拟故障记录",
                  discrepancy_reason="故障中止模拟测试", test_name="模拟电机", actual_object="合成样机")
    worker = worker_for(service, review, client)
    assert worker.process_once() == 1
    assert bytes(client.raw) == source.read_bytes()
    create = next(call[1] for call in client.calls if call[0] == "create")
    description = create["facts"]["summary"]
    assert len(description) <= 500
    assert "电流绝对峰值 4.000 A" in description and "MOS 最高温度 34.000 °C" in description
    assert service.outbox.get(ID).state == "awaiting_classification"
    assert not any(call[0] == "submit" for call in client.calls)


def test_recovered_rp_header_blocks_stale_torque_and_legacy_lro_profiles(tmp_path):
    path = tmp_path / "restored.csv"
    path.write_text("time_s,hip_pos_rad,hip_motor_current_a,hip_mos_temperature_c,hip_torque_nm,hip_estimated_torque_nm\n"
                    "0,0,,,,55\n0.05,0,,-2,44,55\n")
    ctx = dict(context(), entries=[], data_domain="FACTORY", data_domain_source="EXPLICIT")
    ctx["factory_quality_policy"] = freeze_factory_quality(ctx)
    report = ReportManager(tmp_path / "restored").finalize(path, ctx)
    assert report.summary["joint_metrics"][0]["torque_peak_abs_nm"] is None
    assert "电流绝对峰值 未记录" in report.report_path.read_text()
    assert "MOS 最高温度 -2.000 °C" in report.report_path.read_text()
    assert "RP" in report.summary["factory_quality"]["reason"]

    ctx = context_for_factory()
    policy = freeze_factory_quality(ctx)
    assert policy["matched"]
    policy["criteria_version"] = "factory-quality-v1"
    del policy["identity"]["motors"]
    ctx["factory_quality_policy"] = policy
    ctx["entries"][0]["motor_type"] = "RP"
    quality = evaluate_factory_quality(ctx, {}, [])
    assert quality["status"] == "not_evaluated" and quality["profile"] is None
    assert "RP" in quality["reason"]


def test_mixed_bus_hmi_samples_preserve_lro_order_and_rp_measurements(tmp_path):
    from factory_hmi.models import MotorSample as HmiSample

    entries = [MotorEntry(0, 1, "canfd", "mock0", "RP", 1, 0, 0., 0., 0., 1., "hip"),
               MotorEntry(1, 2, "canfd", "mock1", "LRO", 1, 0, 0., 0., 0., 1., "ankle")]
    samples = [HmiSample(0.1, 0.2, .02, float("nan"), 25., 0, motor_current_a=-3., mos_temperature_c=39.),
               HmiSample(0.1, 0.2, .02, 8., 30., 0, bus_voltage_v=48., bus_current_a=2.)]
    row = sample_row(entries, samples, elapsed_s=0, sample=0)
    fields = csv_fieldnames(entries)
    assert set(row) == set(fields)
    assert [key for key in fields if key.startswith("ankle_")] == [
        "ankle_" + suffix for suffix in (
            "cmd_pos_rad", "pos_rad", "spd_rad_s", "torque_nm", "temp_c", "error_id",
            "bus_voltage_v", "bus_current_a", "iq_current_a", "drive_enabled", "feedback_header",
            "estimated_torque_nm", "torque_kt_nm_a", "torque_is_estimated",
        )
    ]
    assert row["ankle_torque_nm"] == 8. and row["ankle_bus_current_a"] == 2.
    assert "hip_torque_nm" not in row and "hip_bus_current_a" not in row
    path = tmp_path / "mixed.csv"
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerow(row)
    report = ReportManager(tmp_path / "reports").finalize(path, context())
    rp, lro = report.summary["joint_metrics"]
    assert rp["torque_peak_abs_nm"] is None and lro["torque_peak_abs_nm"] == 8.
    markdown = report.report_path.read_text()
    assert "MOS 最高温度 39.000 °C" in markdown and "Torque peak/P99.9/mean absolute: 8.0" in markdown
