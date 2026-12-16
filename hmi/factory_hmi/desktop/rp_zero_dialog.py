"""Shared RP verification dialog. Only the explicit, confirmed submit writes."""

import time
from datetime import datetime
from math import degrees
from uuid import uuid4

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from scripts.rp1_limb_common import RP_MODELS

from .case_filter import limb_label
from .feedback_freshness import DISPLAY_STALE_S, feedback_age_s, finite_number

PHASE = {
    "read": "已读取",
    "skipped": "未发送",
    "failed": "读取或预检失败",
    "intent": "写入未确认",
    "sent": "已发送，待复核",
    "uncertain": "结果未知，待复核",
    "near_zero": "接近零，待上电复核",
    "repower": "未归零，待上电复核",
    "verified": "上电复核通过",
    "mismatch": "复核超差，禁止使能",
}


def angle(value):
    return "—" if value is None else f"{degrees(value):.3f}°"


def open_rp_zero(host, snapshot, indices):
    motors = [
        m for m in snapshot.get("configured_motors", []) if m.get("motor_type") == "RP"
    ]
    chosen = set(indices)
    if (
        not snapshot.get("config_revision")
        or not chosen
        or not chosen.issubset({m.get("index") for m in motors})
        or (snapshot.get("chain") or {}).get("scan_only")
    ):
        QMessageBox.warning(
            host, "RP 标零", "请先应用 RP 配置并扫描电机。串联模式须先接入所选 ID。"
        )
        return
    old = getattr(host, "_rp_zero_dialog", None)
    if old is not None:
        if old.busy:
            old.raise_()
            return
        old.close()
    dialog = RpZeroDialog(host, snapshot, motors, chosen)
    host._rp_zero_dialog = dialog
    dialog.finished.connect(host._restore_page_navigation)
    dialog.show()
    received = host._telemetry_received_at
    gap = (
        max(0.0, time.monotonic() - received) if received is not None else float("inf")
    )
    dialog.update_live(snapshot, gap)


class RpZeroDialog(QDialog):
    def __init__(self, host, snapshot, motors, chosen):
        super().__init__(host)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.host = host
        self.revision = snapshot["config_revision"]
        self.backend = snapshot.get("backend")
        self.limb = (snapshot.get("station") or {}).get("limb")
        self.chain = self.limb == "motor_chain"
        self.pending_versions = {}
        self.motors = motors
        self.busy = False
        self.title = "电机串联测试" if self.chain else limb_label(self.limb)
        self.setWindowTitle(f"{self.title} · 自研 RP 电机标零")
        self.ready = False
        self.live_ids = set()
        self.row_buttons = {}
        self.resize(1120, min(740, 392 + 46 * len(motors)))
        outer = QVBoxLayout(self)
        heading = QLabel("电机标零")
        heading.setObjectName("pageHeading")
        outer.addWidget(heading)
        card = QFrame()
        card.setObjectName("contentCard")
        outer.addWidget(card, 1)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)
        hint = QLabel(
            "标零会改变硬件位置基准。请可靠支撑机构，确认实际失能且处于机械零位。RP 写入后须重新上电复核。"
        )
        hint.setObjectName("zeroWarning")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        top = QHBoxLayout()
        self.identity = QLabel()
        self.identity.setTextFormat(Qt.TextFormat.PlainText)
        self.identity.setObjectName("sectionTitle")
        self.identity.setWordWrap(True)
        top.addWidget(self.identity, 1)
        self.read = QPushButton("读取所选")
        self.history = QPushButton("查看历史")
        top.addWidget(self.read)
        top.addWidget(self.history)
        all_rp = len(motors) == len(snapshot.get("configured_motors", []))
        caption = "一键标零全部关节" if all_rp else "标零全部 RP 关节"
        self.all_button = QPushButton("标零全部接入电机" if self.chain else caption)
        self.all_button.setObjectName("criticalOutlineButton")
        self.all_button.setAutoDefault(False)
        self.all_button.setToolTip("忽略勾选，逐一标零表中全部电机，执行前需再次确认")
        self.all_button.clicked.connect(
            lambda: self.perform("submit", list(self.checks))
        )
        top.addWidget(self.all_button)
        layout.addLayout(top)
        headers = [
            "选",
            "关节 / 型号",
            "ID",
            "CAN",
            "当前角度(°)",
            "标零前",
            "发送后",
            "重上电",
            "结果",
            "故障码",
            "操作",
        ]
        self.table = QTableWidget(len(motors), len(headers))
        self.table.setHorizontalHeaderLabels(headers)
        self.table.verticalHeader().hide()
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setObjectName("zeroTable")
        self.table.verticalHeader().setDefaultSectionSize(46)
        self.table.horizontalHeader().setMinimumSectionSize(32)
        self.table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.ResizeMode.Stretch
        )
        for col, width in enumerate((38, 220, 42, 64, 96, 80, 80, 80, 155, 68, 88)):
            self.table.setColumnWidth(col, width)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.checks = {}
        for row, m in enumerate(motors):
            box = QCheckBox()
            box.setChecked(m["index"] in chosen)
            box.toggled.connect(self.reset_confirmation)
            self.checks[m["index"]] = box
            self.table.setCellWidget(row, 0, box)
            self.put(
                row,
                1,
                f"{m['joint_name']}\n{RP_MODELS[m['motor_model']]}  ·  零偏 {angle(m.get('zero_offset'))}",
            )
            self.put(row, 2, str(m["motor_id"]))
            self.put(row, 3, m["bus"])
            for col in range(4, 10):
                self.put(row, col, "—")
            button = QPushButton("标零")
            button.setAutoDefault(False)
            button.setToolTip(f"只标零 {m['bus']} #{m['motor_id']} · {m['joint_name']}")
            button.clicked.connect(
                lambda checked=False, i=m["index"]: self.perform("submit", [i])
            )
            self.row_buttons[m["index"]] = button
            self.table.setCellWidget(row, 10, button)
        layout.addWidget(self.table, 2)
        self.status = QLabel("请连接 CAN 并扫描电机，核实已失能后再标零。")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setPlaceholderText(
            "本次接入组的标零记录与待复核项目"
            if self.chain
            else "本机按总成 SN 保存标零历史"
        )
        self.log.setMaximumHeight(130)
        self.log.hide()
        layout.addWidget(self.log)
        self.safe = QCheckBox("已可靠支撑并核实实际失能，待标零关节静止且处于机械零位")
        self.repowered = QCheckBox(
            "已核实是原电机、原接线，已断电再上电，并保持原机械零位"
            if self.chain
            else "已核实原总成编号和接线，已断电再上电，并保持原机械零位"
        )
        self.submit = QPushButton("标零所选并回读")
        self.submit.setObjectName("criticalOutlineButton")
        self.verify = QPushButton("上电复核（只读）")
        for box, button in ((self.safe, self.submit), (self.repowered, self.verify)):
            bar = QHBoxLayout()
            bar.addWidget(box, 1)
            bar.addWidget(button)
            layout.addLayout(bar)
        if not self.chain:
            host.robot_id.textChanged.connect(self.new_sn)
        self.update_identity()
        self.safe.toggled.connect(self.controls)
        self.repowered.toggled.connect(self.controls)
        for button, action in (
            (self.read, "read"),
            (self.history, "history"),
            (self.submit, "submit"),
            (self.verify, "recheck"),
        ):
            button.setAutoDefault(False)
            button.clicked.connect(lambda checked=False, a=action: self.perform(a))
        self.finished.connect(self.detach)
        self.controls()

    def detach(self, *_):
        if getattr(self.host, "_rp_zero_dialog", None) is self:
            self.host._rp_zero_dialog = None

    def reject(self):
        if not self.busy:
            super().reject()

    def closeEvent(self, event):
        if self.busy:
            event.ignore()
        else:
            super().closeEvent(event)

    def put(self, row, col, text):
        item = QTableWidgetItem(text)
        item.setToolTip(text)
        if col != 1:
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.table.setItem(row, col, item)

    def serial(self):
        return "" if self.chain else self.host.robot_id.text().strip()

    def update_identity(self):
        name = "模拟" if self.backend == "fake" else "真机"
        info = (
            "按接口和电机 ID 记录"
            if self.chain
            else "总成 SN  " + (self.serial() or "未填写")
        )
        self.identity.setText(f"{self.title}   ·   RP   ·   {name}     {info}")
        if not self.chain and not self.serial():
            self.status.setText(
                "可直接读取。写入前请在首页「样机编号」填写一次整臂或整腿的总成 SN。"
            )

    def new_sn(self, *_):
        self.log.clear()
        self.status.setText("总成编号已变化，请重新读取并核对。")
        self.update_identity()
        for row in range(len(self.motors)):
            for col in range(4, 9):
                self.put(row, col, "—")
        self.reset_confirmation()

    def reset_confirmation(self, *_):
        self.safe.setChecked(False)
        self.repowered.setChecked(False)
        self.controls()

    def selected(self):
        return [i for i, box in self.checks.items() if box.isChecked()]

    def update_live(self, snapshot, local_gap):
        if snapshot.get("config_revision") != self.revision:
            return
        station = snapshot.get("station") or {}
        ready = bool(
            station.get("state") == "connected"
            and station.get("motors_discovered")
            and station.get("motors_enabled") is False
            and not station.get("manual_control_active")
            and not station.get("control_stop_error")
            and not snapshot.get("feedback_read_error")
        )
        fresh = set()
        samples = {
            (item.get("bus"), item.get("motor_id")): item
            for item in (snapshot.get("motors") or [])
            if isinstance(item, dict)
        }
        for row, m in enumerate(self.motors):
            sample = samples.get((m["bus"], m["motor_id"]), {})
            position = finite_number(sample.get("position_rad"))
            offset = finite_number(m.get("zero_offset"))
            ok = bool(
                position is not None
                and offset is not None
                and sample.get("index") == m["index"]
                and not snapshot.get("feedback_read_error")
                and feedback_age_s(sample, snapshot.get("timestamp_s"), local_gap)
                <= DISPLAY_STALE_S
            )
            code = sample.get("error_id") if ok else None
            if ok and code == 0:
                fresh.add(m["index"])
            for col, value in (
                (4, angle(position - offset) if ok else "—"),
                (9, str(code) if code is not None else "—"),
            ):
                item = self.table.item(row, col)
                if item.text() != value:
                    item.setText(value)
                    item.setToolTip(value)
        if self.ready == ready and self.live_ids == fresh:
            return
        was_ready = self.ready
        self.ready, self.live_ids = ready, fresh
        if not fresh or not ready:
            self.reset_confirmation()
        if not ready:
            if not self.busy:
                self.status.setText("请连接 CAN、扫描电机并保持失能。")
        else:
            self.controls()
        if ready and not was_ready and not self.busy:
            self.perform("read")

    def controls(self, *_):
        idle = not self.busy
        selection = self.selected()
        identity = self.chain or bool(self.serial())
        for widget in self.checks.values():
            widget.setEnabled(idle)
        pending = [str(i) in self.pending_versions for i in selection]
        can_act = idle and self.ready and identity
        self.safe.setEnabled(
            can_act and bool(self.live_ids) and not self.repowered.isChecked()
        )
        self.repowered.setEnabled(
            can_act
            and bool(selection)
            and not self.safe.isChecked()
            and (not self.chain or all(pending))
        )
        writable = self.safe.isEnabled() and self.safe.isChecked()
        for i, button in self.row_buttons.items():
            button.setEnabled(writable and i in self.live_ids)
        self.all_button.setEnabled(writable and self.live_ids == set(self.checks))
        self.submit.setEnabled(
            writable and bool(selection) and set(selection) <= self.live_ids
        )
        self.verify.setEnabled(
            self.repowered.isEnabled() and self.repowered.isChecked()
        )
        self.history.setEnabled(idle and identity and bool(selection))
        self.read.setEnabled(idle and self.ready and bool(selection))

    def confirm(self, sn, indices):
        axes = "、".join(
            f"{m['bus']}#{m['motor_id']} {m['joint_name']}"
            for m in self.motors
            if m["index"] in indices
        )
        return (
            QMessageBox.warning(
                self,
                "确认改变硬件零位",
                f"{self.title}  {sn}\n{axes}\n将当前位置写为零位，无法自动撤销。按顺序逐轴执行，异常时停止。"
                "\n写完需按工位规程重新上电并复核。确定继续？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            == QMessageBox.StandardButton.Yes
        )

    def perform(self, action, targets=None):
        sn = self.serial()
        indices = self.selected() if targets is None else targets
        if action == "history":
            if self.log.isVisible():
                self.log.hide()
                self.history.setText("查看历史")
                return
            self.log.show()
            self.history.setText("收起历史")
        if self.busy or not indices or (not sn and not self.chain and action != "read"):
            return
        if (
            action in ("submit", "recheck")
            and not self.chain
            and not self.host._sample_selection_allowed()
        ):
            self.reset_confirmation()
            return
        if action == "submit" and (
            not self.safe.isChecked() or not self.confirm(sn, indices)
        ):
            self.reset_confirmation()
            return
        if action == "recheck" and not self.repowered.isChecked():
            return
        if action == "submit" and (
            not self.safe.isChecked()
            or not self.ready
            or not set(indices) <= self.live_ids
        ):
            self.status.setText("反馈或失能状态已变化，请重新核对。")
            self.reset_confirmation()
            return
        if sn != self.serial() or (targets is None and indices != self.selected()):
            self.reset_confirmation()
            return
        if self.host._last_snapshot.get("config_revision") != self.revision:
            self.status.setText("配置已变更，请关闭窗口并重新选择电机。")
            self.reset_confirmation()
            return
        data = {
            "action": action,
            "revision": self.revision,
            "indices": indices,
            "confirmed": action == "submit",
            "power_cycle_confirmed": action == "recheck",
            "request_id": uuid4().hex,
        }
        if not self.chain:
            data["robot_id"] = sn
        elif action == "recheck":
            data["pending_versions"] = dict(self.pending_versions)
        if targets is not None:
            for i, box in self.checks.items():
                with QSignalBlocker(box):
                    box.setChecked(i in indices)
        self.busy = True
        self.reset_confirmation()
        self.status.setText("正在逐轴标零并读取…" if action == "submit" else "读取中…")
        for row, m in enumerate(self.motors):
            if m["index"] in indices and action != "history":
                self.put(row, 4, "—")
                self.put(row, 8, "处理中")
                if action == "submit":
                    for col in range(5, 8):
                        self.put(row, col, "—")
        self.host._run_rest(
            "RP 标零与复核",
            lambda: self.host.client.rp_zero(**data),
            lambda response: self.show_result(response["result"], action),
            quiet=True,
            on_failure=self.failed,
            on_finished=self.job_finished,
        )

    def job_finished(self):
        self.busy = False
        if self.host._last_snapshot.get("config_revision") != self.revision:
            self.close()
            return
        self.controls()

    def failed(self, exc):
        self.status.setText(f"{str(exc)[:220]}。请查历史和实际反馈，未自动重试。")
        for row in range(len(self.motors)):
            if self.table.item(row, 8).text() == "处理中":
                self.put(row, 8, "未确认")

    def show_result(self, result, action):
        if (
            result["revision"] != self.host._last_snapshot.get("config_revision")
            or result["robot_id"] != self.serial()
        ):
            self.failed("配置或对象已切换，请重新读取原电机记录")
            return
        history = result["history"]
        for i in self.selected():
            self.pending_versions.pop(str(i), None)
        self.pending_versions.update(result.get("pending_versions", {}))
        fresh = {r["index"]: r for r in result["rows"]}
        for row, m in enumerate(self.motors):
            prior = next(
                (
                    r
                    for r in history
                    if r["limb"] == self.limb
                    and (r["bus"], r["motor_id"], r["joint"], r["model"])
                    == (m["bus"], m["motor_id"], m["joint_name"], m["motor_model"])
                ),
                None,
            )
            r = fresh.get(m["index"])
            if r:
                self.put(
                    row, 4, angle(r.get("current", r.get("recheck", r.get("after"))))
                )
            if r and r["phase"] != "read":
                detail = r
            elif prior:
                detail = prior["payload"]
            elif r:
                detail = r
            else:
                continue
            for col, key in enumerate(("before", "after", "recheck"), 5):
                self.put(row, col, angle(detail.get(key)))
            self.put(row, 8, PHASE[detail["phase"]])
        # Keep each write and its recheck together. Preserve the original events in SQLite.
        attempts = {}
        for event in history:
            submit_id = event["payload"].get("submit_id", event["request_id"])
            attempts.setdefault((submit_id, event["bus"], event["motor_id"]), event)
        self.log.setPlainText(
            "\n".join(self.history_line(r) for r in attempts.values())
        )
        self.status.setText(
            result["error"]
            or {
                "submit": "已发送并自动回读。即使接近零位，也需断电重上电后复核，再使能。",
                "history": "已读取本机记录，未操作电机。当前角度随网关反馈刷新。",
                "read": "勾选安全确认后，可在行末单独标零，或点击右上角标零全部关节。角度已扣除软件零偏。",
                "recheck": "已按人工确认的重上电状态读取，请逐轴查看结果。超差时禁止使能。",
            }[action]
        )
        if not result["error"] and action == "read":
            self.update_identity()
            if self.chain:
                self.status.setText(
                    "已自动匹配待复核记录。请确认仍为原电机，勾选待复核轴后再复核。"
                    if self.pending_versions
                    else "已读取所选 ID。标零记录仅关联本次接入组，不关联样机。"
                )

    @staticmethod
    def history_line(r):
        stamp = (
            datetime.fromisoformat(r["stamp"])
            .astimezone()
            .strftime("%Y-%m-%d %H:%M:%S")
        )
        p = r["payload"]
        return (
            f"#{r['version']}   {stamp}   {r['limb']}   {r['bus']}#{r['motor_id']}   "
            f"{PHASE[r['phase']]}   标零前 {angle(p.get('before'))}   发送后 {angle(p.get('after'))}   "
            f"上电 {angle(p.get('recheck'))}  {p.get('error', '')}"
        )
