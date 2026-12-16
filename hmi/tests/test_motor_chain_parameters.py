"""Offline sparse motor selection. No CAN transport or real window session."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication
from test_module_firmware_maintenance import observation, wait
from test_module_parameters import finish, make
from test_module_parameters_desktop import complete_version_preparation

from factory_hmi.core.motor_maintenance import digest, effective_targets
from factory_hmi.desktop.motor_parameters_dialog import MotorParametersDialog
from scripts.rp1_limb_common import MotorEntry


def chain(motor_ids=(7, 1, 4)):
    entries = [
        MotorEntry(
            i,
            motor_id,
            "canfd",
            "can-fixture",
            "LRO",
            0,
            0,
            0.0,
            0.0,
            0.0,
            1.0,
            f"motor_{motor_id}",
        )
        for i, motor_id in enumerate(motor_ids)
    ]
    return effective_targets(SimpleNamespace(limb="motor_chain", entries=entries))


@pytest.fixture
def dialogs():
    app = QApplication.instance() or QApplication([])
    opened = []

    def create(**kwargs):
        run, client = Mock(), Mock()
        dialog = MotorParametersDialog(client, run, lambda: "signed-in", **kwargs)
        opened.append(dialog)
        dialog.timer.stop()
        rows = [{**r, "firmware_generation": 109} for r in chain()]
        client.motor_parameter_status.return_value = {
            "result": {
                "targets": rows,
                "job": {"active": False, "status": "idle"},
                "configuration_sha256": digest(rows),
                "write_authorized": True,
            }
        }
        call = run.call_args
        call.args[2](call.args[1]())
        call.kwargs["on_finished"]()
        return dialog, client, run

    yield create
    for dialog in opened:
        dialog.close()
        dialog.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert app is not None


def test_chain_preselects_physical_id_with_current_dense_index(dialogs):
    dialog, client, run = dialogs(
        start_local=True, selected_motor=(2, "can-fixture", 4, "LRO_5550")
    )
    assert dialog.is_local() and dialog._selected() == [2]
    assert dialog.table.item(2, 3).text() == "4"
    client.motor_parameter_status.assert_called_once_with(local=True)
    dialog.read_reference_button.click()
    call = complete_version_preparation(dialog, run, client)
    call.args[1]()
    client.motor_parameter_action.assert_called_once_with(
        "read-reference",
        {"indices": [2], "configuration_sha256": dialog.configuration_sha256},
        local=True,
    )


@pytest.mark.parametrize(
    "selected",
    [
        None,
        (2, "can-fixture", 7, "LRO_5550"),
        (2, "other", 4, "LRO_5550"),
        (2, "can-fixture", 4, "LRO_8462"),
    ],
)
def test_no_chain_selection_on_missing_or_reassigned_id(dialogs, selected):
    dialog, client, _ = dialogs(start_local=True, selected_motor=selected)
    assert dialog.is_local() and not dialog._selected()
    assert not dialog.preview_button.isEnabled() and not dialog.read_button.isEnabled()
    client.motor_parameter_action.assert_not_called()


def test_standard_entry_still_uses_signed_in_identity(dialogs):
    dialog, client, _ = dialogs()
    assert not dialog.is_local() and dialog._selected() == [0, 1, 2]
    client.motor_parameter_status.assert_called_once_with()


def test_sparse_selection_and_reconfiguration_protect_local_write_readback(tmp_path):
    task, selections, writes, _, _, record, _ = make(tmp_path, 3)
    rows = chain()
    task.targets = lambda: deepcopy(rows)
    task.observations = lambda: [
        {**observation(r["index"]), "motor_id": r["motor_id"]} for r in rows
    ]
    task.version_reader = lambda row, stop: task.observations()[row["index"]]
    task.authorize_local = lambda: {"username": "mock", "client_session": "mock"}
    task.local_template = lambda *_: deepcopy(record)
    try:
        task.read([selections[2]], configuration_sha256=digest(rows), local=True)
        checked = finish(task)
        assert checked["status"] == "checked_with_differences" and not writes
        plan = task.preview(checked["job_id"], local=True)
        assert [row["motor_id"] for row in plan["targets"]] == [4]
        rows[:] = chain((7, 1, 3))
        with pytest.raises(ValueError, match="配置已变化"):
            task.start(plan["preview_id"], True, local=True)
        assert not writes
        rows[:] = chain()
        task.read([selections[2]], configuration_sha256=digest(rows), local=True)
        plan = task.preview(finish(task)["job_id"], local=True)
        task.start(plan["preview_id"], True, local=True)
        waiting = wait(task, "awaiting_power")
        assert not waiting["targets"][0]["post_power_verified"]
        task.acknowledge(waiting["job_id"], local=True)
        task.readback(waiting["job_id"], local=True)
        done = finish(task)
        assert done["status"] == "verified" and done["targets"][0]["motor_id"] == 4
        assert done["targets"][0]["post_power_verified"]
        assert writes == [(2, "kt"), (2, "kp")]
    finally:
        task.cancel()
