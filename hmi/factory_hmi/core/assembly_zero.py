"""Keep fixed-assembly identity for the existing LRO single and all-axis path."""

import json
import sqlite3
from contextlib import closing


def zero_and_record(service, indices, assembly):
    c = service.controller
    if not assembly or not assembly["robot_id"].strip():
        raise ValueError("请填写总成 SN 后再标零")
    if service._config_revision != assembly["revision"]:
        raise RuntimeError("配置已变化，请重新核对总成和电机")
    if not indices or any(i < 0 or i >= len(c.config.entries) for i in indices):
        raise ValueError("标零关节索引无效")
    entries = [c.config.entries[i] for i in indices]
    if any(e.motor_type == "RP" for e in entries):
        raise ValueError("RP 电机请使用自研标零与复核页面")
    axes = [
        {
            "index": e.index,
            "bus": e.interface,
            "motor_id": e.motor_id,
            "joint": e.joint_name,
            "model": e.motor_model,
            "family": e.motor_type,
        }
        for e in entries
    ]
    path = service.report_manager.data_root / "assembly-zero.sqlite3"
    with closing(sqlite3.connect(path, timeout=0.5)) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS events(
            version INTEGER PRIMARY KEY, stamp TEXT DEFAULT CURRENT_TIMESTAMP, request_id TEXT,
            sn TEXT, limb TEXT, backend TEXT, revision TEXT, phase TEXT, payload TEXT,
            UNIQUE(request_id,phase))""")

        def record(phase, payload):
            with db:
                db.execute(
                    """INSERT INTO events(request_id,sn,limb,backend,revision,phase,payload)
                    VALUES(?,?,?,?,?,?,?)""",
                    (
                        assembly["request_id"],
                        assembly["robot_id"],
                        c.config.limb,
                        service._backend_name,
                        assembly["revision"],
                        phase,
                        json.dumps(payload, ensure_ascii=False),
                    ),
                )

        try:
            record("intent", axes)
        except sqlite3.IntegrityError:
            raise RuntimeError("重复标零请求，未再次执行") from None
        try:
            result = c.zero_motors(indices)
        except Exception as exc:
            record("unconfirmed", {"error": str(exc)})
            raise
        record("result", result)
    return {**result, "assembly_sn": assembly["robot_id"]}
