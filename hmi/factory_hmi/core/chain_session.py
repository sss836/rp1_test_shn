"""Isolated, single-bus motor diagnostics. The station owns CAN and the control lease."""

import math
import time
from pathlib import Path

from factory_hmi.models import StationState

from .chain_config import CHAIN_LIMB, build_chain_config


def scan_config(backend, bindings, options):
    if not bindings or len(bindings) != 1 or not isinstance(options, dict):
        raise ValueError("请选择一条 CAN-FD 总线")
    ids = options.get("simulated_ids")
    if backend != "fake" and ids is not None:
        raise ValueError("真机不接受模拟 ID")
    return build_chain_config(bindings[0], options["motor_type"], [], scan_only=True, simulated_ids=ids)


def chain_info(config):
    return {
        "scan_only": config.raw["chain_scan_only"],
        "motor_type": config.entries[0].motor_type,
        "interface": config.entries[0].interface,
        "ids": [e.motor_id for e in config.entries],
        "directions": [e.sign for e in config.entries],
    }


def check_samples(controller):
    samples = controller.backend.read_samples()
    entries = controller.config.entries
    if len(entries) != len(samples):
        raise RuntimeError("选中电机反馈不完整，请失能后重新扫描")
    now = time.monotonic()
    for e, s in zip(entries, samples, strict=True):
        if (
            (e.index, e.interface, e.motor_id) != (s.index, s.bus, s.motor_id)
            or s.feedback_issue(0.1, now)
            or s.error_id
            or not math.isfinite(s.pos_rad)
        ):
            raise RuntimeError(f"ID {e.motor_id} 反馈过期、身份不匹配或故障，请失能后重新扫描")
    return samples


def _verify_bus(rows, selected, wired_ids=None):
    online = {row["motor_id"]: row for row in rows if row["online"]}
    missing = sorted(set(selected) - set(online))
    if missing:
        raise RuntimeError(f"所选 ID {missing} 未响应，已取消切换，请重新选择在线电机")
    if wired_ids is not None and (wired_ids != selected or sorted(online) != selected):
        raise RuntimeError("RP 为整条总线广播，实际接线 ID、所选 ID 和在线 ID 必须完全一致")
    for motor_id in selected:
        row = online[motor_id]
        if row.get("drive_enabled") is True or row.get("error_id") not in (None, 0):
            raise RuntimeError(f"ID {motor_id} 已使能或有故障，请先排查")


def _switch(service, old, selected, scan, wired_ids=None):
    if old.backend.motors_enabled or old.position_hold_active or old.manual_control_active:
        raise RuntimeError("请先停止控制并失能")
    binding = service._can_bindings[0]
    config = old.config
    next_config = build_chain_config(
        binding,
        config.entries[0].motor_type,
        selected,
        scan_only=scan,
        simulated_ids=config.raw["chain_simulated_ids"] if service._backend_name == "fake" else None,
    )
    if not scan:
        if not config.raw["chain_scan_only"]:
            raise RuntimeError("先返回扫描，重新核对在线 ID")
        ids = [entry.motor_id for entry in next_config.entries]
        rp_bus = service._backend_name != "fake" and config.entries[0].motor_type == "RP"
        if rp_bus:
            # RP 0x400 has seven slots and no per-slot ignore bit.
            _verify_bus(_read(service, old), ids, wired_ids or [])
        _verify_bus(_read(service, old), ids, (wired_ids or []) if rp_bus else None)
    # No change to CAN binding, station ownership, transport kind or lease.
    # The scan backend is closed before the real group is created.
    old.disconnect()
    service.configure(
        config_path=str(Path(__file__)),
        limb=CHAIN_LIMB,
        backend=service._backend_name,
        bus_bindings=[binding],
        station_config=next_config,
        replacing_chain=old,
    )
    if not scan:
        service.discover_motors(chain_revision=service._config_revision)
    return chain_info(next_config)


def _read(service, controller):
    if not controller.config.raw["chain_scan_only"]:
        raise RuntimeError("请返回只读扫描后查找设备")
    if service._chain_probe is None:
        from .chain_probe import ChainProbe

        ids = controller.config.raw["chain_simulated_ids"] if service._backend_name == "fake" else None
        service._chain_probe = ChainProbe(controller.backend, ids)
    return service._chain_probe.read()


def dispatch(service, action, revision, data):
    controller = service.controller
    config = controller.config
    if config.limb != CHAIN_LIMB or service._config_revision != revision:
        raise ValueError("串联测试配置已改变，请刷新后核对")
    if not service.can_status()["all_up"]:
        raise RuntimeError("CAN 未就绪，请连接总线")
    if action == "scan":
        return _read(service, controller)
    if action == "select":
        return _switch(service, controller, data["rows"], False, data.get("wired_ids"))
    if action == "rescan":
        return _switch(service, controller, [], True)
    if config.raw["chain_scan_only"]:
        raise RuntimeError("只读扫描不允许控制，请先选择在线电机")
    if action == "discover":
        if config.entries[0].motor_type == "RP" and service._backend_name != "fake":
            raise RuntimeError("RP 重新连接必须返回扫描，重新核对总线全部电机")
        service.discover_motors(chain_revision=revision)
        return True
    if controller.state != StationState.CONNECTED or not controller.backend.connected:
        raise RuntimeError("请先重新读取所选电机")
    if action == "enable" and data["confirmed"]:
        service.enable_motors(physical_estop_confirmed=True, chain_revision=revision)
        return True
    if action == "move":
        if not controller.backend.motors_enabled:
            raise RuntimeError("请先确认使能")
        if data["ids"] != [e.motor_id for e in config.entries]:
            raise ValueError("电机顺序已变化，请重新读取当前位置")
        check_samples(controller)
        service.manual_move(
            targets_deg=data["targets_deg"], speed_deg_s=data["speed_deg_s"], chain_revision=revision
        )
        return True
    if action == "zero" and data["confirmed"]:
        if (
            controller.backend.motors_enabled
            or controller.position_hold_active
            or controller.manual_control_active
        ):
            raise RuntimeError("请先停止并失能，再执行标零")
        if controller.backend.motor_protocols_pending():
            raise RuntimeError("请等待读取固件与协议完成")
        selected = data["ids"]
        if not selected or selected != sorted(set(selected)):
            raise ValueError("请选择按 ID 排序且不重复的标零目标")
        lookup = {entry.motor_id: entry.index for entry in config.entries}
        if not set(selected).issubset(lookup):
            raise ValueError("请选择已接入的电机")
        return controller.zero_motors([lookup[motor_id] for motor_id in selected])
    raise ValueError("操作无效或未人工确认")
