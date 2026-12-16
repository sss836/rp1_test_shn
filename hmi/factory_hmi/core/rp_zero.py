"""RP zeroing only. A successful host send never proves persistence."""

from __future__ import annotations

import json
import math
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone

from factory_hmi.models import StationState

TOLERANCE_RAD = 0.01
PENDING = {"intent", "sent", "uncertain", "near_zero", "repower"}


class ZeroJournal:
    """Append-only per-axis events. The physical address is shared by both views."""

    def __init__(self, root, backend):
        self.path = root / "rp-zero.sqlite3"
        self.backend = backend

    def open(self):
        db = sqlite3.connect(self.path, timeout=0.5)
        db.row_factory = sqlite3.Row
        try:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS events (
                    version INTEGER PRIMARY KEY, stamp TEXT, backend TEXT, sn TEXT,
                    limb TEXT, joint TEXT, bus TEXT, motor_id INTEGER, model INTEGER,
                    request_id TEXT, revision TEXT, phase TEXT, payload TEXT);
                CREATE INDEX IF NOT EXISTS axis_log ON events(backend,bus,motor_id,version);
                CREATE INDEX IF NOT EXISTS sn_log ON events(backend,sn,version);
            """)
            return db
        except Exception:
            db.close()
            raise

    def latest(self, db, entry):
        return db.execute(
            "SELECT * FROM events WHERE backend=? AND bus=? AND motor_id=? ORDER BY version DESC LIMIT 1",
            (self.backend, entry.interface, int(entry.motor_id)),
        ).fetchone()

    def check_enable(self, entries):
        if not self.path.exists():
            return
        with closing(self.open()) as db:
            for e in entries:
                if e.motor_type != "RP":
                    continue
                last = self.latest(db, e)
                if last and last["phase"] != "verified":
                    raise RuntimeError(
                        f"{e.interface}#{e.motor_id} 的 RP 标零尚未复核通过，请核对 {last['sn'] or '串联原电机'} 并重新上电复核"
                    )

    def append(self, db, data, limb, e, row, phase):
        row["phase"] = phase
        with db:
            db.execute(
                "INSERT INTO events VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    self.backend,
                    data["robot_id"],
                    limb,
                    e.joint_name,
                    e.interface,
                    int(e.motor_id),
                    int(e.motor_model),
                    data["request_id"],
                    data["revision"],
                    phase,
                    json.dumps(row, ensure_ascii=False, allow_nan=False),
                ),
            )

    def chain_history(self, db, entries, revision):
        # An address can be reused by a different motor. Never carry a completed
        # result into a new group. Recover only the latest outstanding attempt.
        rows, pending = [], {}
        for e in entries:
            last = self.latest(db, e)
            if not last or (last["limb"], last["model"], last["joint"]) != (
                "motor_chain",
                e.motor_model,
                e.joint_name,
            ):
                continue
            if last["phase"] != "verified":
                pending[str(e.index)] = last["version"]
            for r in db.execute(
                """SELECT * FROM events WHERE backend=? AND limb='motor_chain'
                   AND bus=? AND motor_id=? AND model=? AND joint=?
                   AND (revision=? OR version=?) ORDER BY version DESC LIMIT 100""",
                (
                    self.backend,
                    e.interface,
                    e.motor_id,
                    e.motor_model,
                    e.joint_name,
                    revision,
                    pending.get(str(e.index), -1),
                ),
            ):
                rows.append(dict(r) | {"sn": "", "payload": json.loads(r["payload"])})
        rows.sort(key=lambda r: r["version"], reverse=True)
        return rows[:100], pending

    def history(self, db, sn):
        return [
            dict(r) | {"payload": json.loads(r["payload"])}
            for r in db.execute(
                "SELECT * FROM events WHERE backend=? AND sn=? AND limb!='motor_chain' ORDER BY version DESC LIMIT 100",
                (self.backend, sn),
            )
        ]


def _guard(c, generation, deadline):
    c._check_motor_operation_cancelled()
    b = c.backend
    c.state_machine.require(StationState.CONNECTED)
    if (
        not b.connected
        or b.motors_enabled
        or b.control_generation != generation
        or b.control_stop_error
        or getattr(b, "_maintenance_quarantined", False)
        or c.position_hold_active
        or c.manual_control_active
        or b.motor_protocols_pending()
    ):
        raise RuntimeError("RP 连接、控制或失能状态异常，已停止")
    if time.monotonic() >= deadline:
        raise RuntimeError("RP 标零超时，已停止")


def _validate(e, sample):
    if (
        (sample.index, sample.bus, sample.motor_id)
        != (e.index, e.interface, e.motor_id)
        or sample.feedback_issue(0.1, time.monotonic())
        or sample.error_id
        or sample.drive_enabled
        or not all(
            math.isfinite(x) for x in (sample.pos_rad, sample.spd_rad_s, e.zero_offset)
        )
    ):
        raise RuntimeError(
            f"{e.interface}#{e.motor_id} 反馈无效或故障码 {sample.error_id}，已停止"
        )
    if abs(sample.spd_rad_s) > 0.02:
        raise RuntimeError(f"{e.interface}#{e.motor_id} 尚未静止")
    return float(sample.pos_rad - e.zero_offset)


def _fresh(c, e, check):
    b = c.backend
    i = e.index
    with c._lock, b._lock:
        check()
        old = b._read_rp_sample(i)
        start = time.monotonic()
        b._query_rp_zero(i)
    while time.monotonic() - start < 0.1:
        with c._lock, b._lock:
            check()
            current = b._read_rp_sample(i)
            if (
                current.feedback_sequence
                and current.feedback_sequence > (old.feedback_sequence or 0)
                and current.timestamp_s > max(start, old.timestamp_s)
            ):
                return _validate(e, current)
        time.sleep(0.002)
    raise RuntimeError(f"{e.interface}#{e.motor_id} 未收到新的 RP 反馈")


def _still(c, e, check):
    first = _fresh(c, e, check)
    time.sleep(0.025)
    second = _fresh(c, e, check)
    if abs(first - second) > 0.002:
        raise RuntimeError(f"{e.interface}#{e.motor_id} 两次位置不稳定")
    return second


def _process(c, data, entries, journal, db, check):
    action = data["action"]
    limb = c.config.limb
    b = c.backend
    rows = {}
    for e in entries:
        row = rows[e.index] = {
            "index": e.index,
            "bus": e.interface,
            "motor_id": e.motor_id,
            "offset": float(e.zero_offset),
            "phase": "skipped",
        }
        last = journal.latest(db, e)
        pending = last and last["phase"] != "verified"
        if action != "read" and pending:
            if (last["limb"], last["joint"], last["model"]) != (
                limb,
                e.joint_name,
                e.motor_model,
            ) or (limb != "motor_chain" and last["sn"] != data["robot_id"]):
                raise RuntimeError(
                    f"{e.interface}#{e.motor_id} 待复核，请核对原设备 {last['sn'] or '串联电机'}、总成和型号"
                )
            if action == "submit" and last["phase"] in PENDING:
                raise RuntimeError(f"ID {e.motor_id} 请先重新上电复核，禁止重复写入")
        if action == "recheck":
            if not pending:
                raise RuntimeError(f"ID {e.motor_id} 无待复核记录，请仅勾选待复核电机")
            if (
                limb == "motor_chain"
                and data.get("pending_versions", {}).get(str(e.index))
                != last["version"]
            ):
                raise RuntimeError(
                    f"ID {e.motor_id} 待复核记录已变化，请重新读取并确认是原电机"
                )
            previous = json.loads(last["payload"])
            row.update(
                before=previous["before"],
                after=previous.get("after"),
                submit_id=previous.get("submit_id", last["request_id"]),
            )

    if action != "read":
        try:
            with db:
                db.execute("INSERT INTO requests VALUES(?)", (data["request_id"],))
        except sqlite3.IntegrityError:
            raise RuntimeError("重复标零请求，未再次执行") from None

    def record(e, phase):
        journal.append(db, data, limb, e, rows[e.index], phase)

    error = ""
    if action == "submit":
        # No axis may be written until the entire selection is observable and still.
        for e in entries:
            rows[e.index]["before"] = _still(c, e, check)
    for e in entries:
        row = rows[e.index]
        try:
            if action == "read":
                row.update(current=_fresh(c, e, check), phase="read")
            elif action == "recheck":
                row["recheck"] = _still(c, e, check)
                check()
                record(
                    e,
                    "verified" if abs(row["recheck"]) <= TOLERANCE_RAD else "mismatch",
                )
            else:
                raw = _still(c, e, check)
                if abs(row["before"] - raw) > 0.002:
                    raise RuntimeError(f"ID {e.motor_id} 预检后位置有变化")
                row["before"] = raw
                check()
                record(e, "intent")  # durable fence, even on power loss/worker exit
                with c._lock, b._lock:
                    check()
                    latest = _validate(e, b._read_rp_sample(e.index))
                    if abs(raw - latest) > 0.002:
                        raise RuntimeError("标零前位置已变化")
                    check()
                    if b._submit_rp_zero(e.index) is not True:
                        raise RuntimeError("驱动未确认发送")
                record(e, "sent")
                row["after"] = _still(c, e, check)
                record(
                    e, "near_zero" if abs(row["after"]) <= TOLERANCE_RAD else "repower"
                )
        except Exception as exc:  # noqa: BLE001 - native driver errors must fence the batch
            error = f"{e.interface}#{e.motor_id} {exc}"
            row["error"] = error
            if action == "submit" and row["phase"] in {"intent", "sent"}:
                record(e, "uncertain")
            else:
                row["phase"] = "failed"
            if action == "submit":
                break
            check()
    return {"rows": list(rows.values()), "error": error}


def run(service, data):
    c = service.controller
    action = data["action"]
    indices = data["indices"]
    chain = c.config.limb == "motor_chain"
    # Chain tests have no serial. In particular never copy a previous limb's SN.
    data = {**data, "robot_id": "" if chain else data.get("robot_id", "").strip()}
    if not chain and not data["robot_id"] and action != "read":
        raise ValueError("请在样机配置与连接中填写整条手臂或腿的总成 SN")
    if data["revision"] != service._config_revision:
        raise RuntimeError("配置已变化，请重新选择 RP 电机")
    service._require_control_route(
        data["revision"] if c.config.limb == "motor_chain" else None
    )
    if (
        action not in {"submit", "read", "history", "recheck"}
        or not indices
        or len(set(indices)) != len(indices)
        or any(
            type(i) is not int or not 0 <= i < len(c.config.entries) for i in indices
        )
    ):
        raise ValueError("请核对 RP 标零请求、样机编号和所选关节")
    entries = [c.config.entries[i] for i in sorted(indices)]
    if any(
        e.motor_type != "RP" or e.index != i
        for i, e in zip(sorted(indices), entries, strict=True)
    ):
        raise ValueError("此入口仅允许已接入的 RP 电机")
    if action == "submit" and data.get("confirmed") is not True:
        raise ValueError("请先确认机构支撑、实际失能和机械零位")
    if action == "recheck" and data.get("power_cycle_confirmed") is not True:
        raise ValueError("请先确认已断电、重新上电，并保持原机械零位")
    journal = c.backend.rp_journal
    with closing(journal.open()) as db:
        result = {"rows": [], "error": ""}
        if action != "history":
            # Service lifecycle + gateway lease exclude a second operation.
            # Lock controller -> backend only for one I/O call at a time;
            # snapshots can proceed between axes, and stop is lock-free.
            with c._lock:
                c.state_machine.require(StationState.CONNECTED)
                if (
                    c._motor_recovery_active.is_set()
                    or c._default_return_active.is_set()
                    or c.backend.motors_enabled
                    or c.position_hold_active
                    or c.manual_control_active
                ):
                    raise RuntimeError("请先停止控制并确认电机失能")
                c._default_return_stop.clear()
                c._motor_recovery_active.set()
                generation = c.backend.control_generation
            try:
                service._require_protective_damping_released()
                service.maintenance_ready()
                # Native set_motor_zero sleeps 500 ms per axis.
                deadline = time.monotonic() + 15.0

                def check():
                    _guard(c, generation, deadline)

                check()
                result = _process(c, data, entries, journal, db, check)
            finally:
                c._motor_recovery_active.clear()
        history, pending = (
            journal.chain_history(db, entries, data["revision"])
            if chain
            else (journal.history(db, data["robot_id"]) if data["robot_id"] else [], {})
        )
        return {
            **result,
            "pending_versions": pending,
            "history": history,
            "revision": data["revision"],
            "robot_id": data["robot_id"],
            "backend": journal.backend,
        }
