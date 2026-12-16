"""Read-only presentation components for the existing controller and monitor."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from .feedback_freshness import finite_number
from .run_presentation import build_motor_tables
from .telemetry_plot import TelemetryPlot


def label(text="", role="muted"):
    item = QLabel(text)
    item.setTextFormat(Qt.TextFormat.PlainText)
    item.setObjectName(role)
    return item


def card():
    item = QFrame()
    item.setObjectName("contentCard")
    box = QVBoxLayout(item)
    box.setContentsMargins(16, 12, 16, 12)
    box.setSpacing(8)
    return item


def segments(parent, titles):
    group = QButtonGroup(parent)
    line = QHBoxLayout()
    line.setSpacing(3)
    for number, title in enumerate(titles):
        button = QPushButton(title)
        button.setObjectName("stationTab")
        button.setCheckable(True)
        button.setAutoDefault(False)
        group.addButton(button, number)
        line.addWidget(button)
    group.button(0).setChecked(True)
    return group, line


def scroll(widget):
    area = QScrollArea()
    area.setFrameShape(QFrame.Shape.NoFrame)
    area.setWidgetResizable(True)
    area.setWidget(widget)
    return area


def style(page):
    page.setStyleSheet("""
        QPushButton#stationTab {background:#eaf0f8; color:#4b6281; border:1px solid transparent;
            min-height:29px; padding:1px 13px; border-radius:7px;}
        QPushButton#stationTab:checked {color:#2d56dc; background:white; border-color:#dbe5f5; font-weight:700;}
        QPushButton#stationTab:hover, QPushButton#stationTab:focus {border-color:#6f95ff;}
        QLabel#statNumber {font-weight:700; font-size:20px; color:#122649;}
        QLabel#detailNumber {font-weight:600; font-size:15px; color:#14294a;}
        QLabel#detailNumber[tone="danger"] {color:#b42323;}
        QLabel#detailNumber[tone="warning"] {color:#965000;}
        QLabel#detailNumber[tone="success"] {color:#087960;}
        QLabel#detailName {color:#526889; font-size:13px;}
        QProgressBar#runPercent {max-height:5px; border:0; border-radius:2px; background:#e5ecf8;}
        QProgressBar#runPercent::chunk {background:#355ff4; border-radius:2px;}
        QFrame#statRule {background:#e3eaf5; border:none;}
        QLabel#observationText {color:#445e82; font-size:13px;}
        QLabel#observationText[tone="danger"] {color:#b42323; font-weight:700;}
        QScrollArea, QScrollArea > QWidget > QWidget {background:transparent;}
        QHeaderView::section {padding:0 4px; min-height:32px; font-weight:500; font-size:13px;}
        QTableView::item:selected {color:#17345c; background:#e8f0ff;}
        QTableView {border:0; background:white; alternate-background-color:#f9fbfe;}
    """)


def ntext(value, suffix="", digits=0):
    number = finite_number(value)
    return "—" if number is None else f"{number:,.{digits}f}{suffix}"


class _AlarmDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        # Selecting an axis must never cover warning/fault cells with blue.
        if (
            option.state & QStyle.StateFlag.State_Selected
            and index.data(Qt.ItemDataRole.BackgroundRole) is not None
        ):
            option = QStyleOptionViewItem(option)
            option.state &= ~QStyle.StateFlag.State_Selected
        super().paint(painter, option, index)


class DriveMonitor(QWidget):
    METRICS = (
        ("位置误差 °", 9),
        ("速度 °/s", 10),
        ("力矩 N·m", 11),
        ("温度 °C", 12),
        ("Iq 电流 A", 18),
        ("电机电流 A", 22),
        ("MOS 温度 °C", 23),
    )

    def __init__(self, model, note):
        super().__init__()
        style(self)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(9, 7, 9, 9)
        layout.setSpacing(10)
        header = QHBoxLayout()
        header.addWidget(label("电机监控", "pageHeading"))
        self.status = label("等待反馈")
        header.addWidget(self.status)
        header.addStretch()
        self.selector, switches = segments(self, ("运行数据", "版本与诊断"))
        header.addLayout(switches)
        layout.addLayout(header)
        tables = card()
        self.table, self.diagnostics = build_motor_tables(tables.layout(), model)
        self.titles = tables.findChildren(QLabel)
        self.titles[0].setText("关节实时反馈")
        self.titles[1].setText("固件版本、协议与故障")
        for title in self.titles:
            title.setObjectName("cardTitle")
        for view in (self.table, self.diagnostics):
            view.setShowGrid(False)
            view.setItemDelegate(_AlarmDelegate(view))
            view.verticalHeader().setDefaultSectionSize(26)
            view.setMinimumHeight(120)
        self.table.showColumn(15)
        self.table.showColumn(16)
        self.table.setColumnWidth(16, 119)
        self.table.horizontalHeader().setMinimumSectionSize(40)
        for col in (17, 18, 21):
            self.table.hideColumn(col)
            self.diagnostics.showColumn(col)
        self.table.setColumnWidth(15, 67)
        self.table.setColumnWidth(2, 64)
        for col in (22, 23):
            self.diagnostics.hideColumn(col)
        self.has_rp = False
        layout.addWidget(tables, 6)
        self.detail = QWidget()
        detail = QHBoxLayout(self.detail)
        detail.setContentsMargins(0, 0, 0, 0)
        detail.setSpacing(10)
        graph = card()
        top = QHBoxLayout()
        self.name = label("所选关节", "cardTitle")
        self.name.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        top.addWidget(self.name, 1)
        self.metric = QComboBox()
        for title, col in self.METRICS:
            self.metric.addItem(title, col)
        top.addWidget(self.metric)
        graph.layout().addLayout(top)
        self.plot = TelemetryPlot(seconds=60, step=0.1)
        graph.layout().addWidget(self.plot, 1)
        detail.addWidget(graph, 5)
        electrical = card()
        electrical.layout().addWidget(label("电气与通信", "cardTitle"))
        grid = QGridLayout()
        grid.setVerticalSpacing(4)
        self.values = {}
        for i, (title, col) in enumerate(
            (
                ("母线电压 V", 13),
                ("母线电流 A", 14),
                ("反馈延迟 s", 17),
                ("Iq 电流 A", 18),
                ("实测 Kt N·m/A", 21),
                ("错误码", 15),
                ("固件版本", 3),
                ("驱动状态", 19),
                ("反馈头", 20),
                ("电机电流 A", 22),
                ("MOS 温度 °C", 23),
            )
        ):
            grid.addWidget(label(title), 2 * (i // 3), i % 3)
            value = label("—", "detailNumber")
            value.setSizePolicy(
                QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
            )
            grid.addWidget(value, 2 * (i // 3) + 1, i % 3)
            self.values[col] = value
        electrical.layout().addLayout(grid, 1)
        detail.addWidget(electrical, 3)
        layout.addWidget(self.detail, 4)
        layout.addWidget(note)
        self.rows = []
        self.samples = []
        self.selector.idClicked.connect(self.switch)
        self.table.selectionModel().currentRowChanged.connect(self._selected)
        self.metric.currentIndexChanged.connect(self._selected)
        self.switch(0)

    def switch(self, index):
        self.titles[0].setVisible(index == 0)
        self.titles[1].setVisible(index == 1)
        self.table.setVisible(index == 0)
        self.diagnostics.setVisible(index == 1)
        self.detail.setVisible(index == 0)

    def ingest(self, rows, samples):
        self.rows, self.samples = rows, samples
        has_rp = any(row[22] != "—" or row[23] != "—" for row in rows)
        if has_rp != self.has_rp:
            self.has_rp = has_rp
            for col in (22, 23):
                self.table.setColumnHidden(col, not has_rp)
            if has_rp:
                self.table.setColumnWidth(22, 90)
                self.table.setColumnWidth(23, 96)
        self.status.setText(
            f"有效反馈  {sum(s is not None for s in samples)} / {len(rows)}"
            if rows
            else "等待反馈"
        )
        if rows and not self.table.currentIndex().isValid():
            self.table.selectRow(0)
        self._selected()

    def _selected(self, *_):
        row = self.table.currentIndex().row()
        valid = 0 <= row < len(self.rows)
        fields = self.rows[row] if valid else ()
        channel = self.samples[row] if valid else None
        self.name.setText(
            f"{fields[0]}   ·   {fields[2]} / ID {fields[1]}" if valid else "所选关节"
        )
        self.name.setToolTip(self.name.text())
        for col, widget in self.values.items():
            text = (
                fields[col]
                if channel is not None or (valid and col in (3, 15))
                else "—"
            )
            if widget.text() != text:
                widget.setText(text)
                widget.setToolTip(text)
        if channel is None:
            self.plot.clear()
            return
        stamp, torque, source = channel
        col = self.metric.currentData()
        value = torque if col == 11 else fields[col]
        if col == 11 and "估算" in fields[col]:
            self.name.setText(self.name.text() + "  ·  估算力矩")
        self.plot.observe((source, fields[:3], col), stamp, value)


class AgingDashboard(QWidget):
    def __init__(self, w, history):
        super().__init__()
        style(self)
        self.setObjectName("tabPage")
        self.run = None
        self.joints = []
        self.live = {}
        self.elapsed = None
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 3)
        outer.setSpacing(10)
        header = QHBoxLayout()
        header.addWidget(label("老化测试", "pageHeading"))
        self.tabs, buttons = segments(
            self, ("运行设置", "运行与结果", "本地记录与归档")
        )
        header.addLayout(buttons)
        header.addStretch()
        header.addWidget(label("测试单号"))
        w.test_id.setMaximumWidth(350)
        header.addWidget(w.test_id, 1)
        outer.addLayout(header)
        self.pages = QStackedWidget()
        body = QWidget()
        box = QVBoxLayout(body)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(10)
        self.workflow = card()
        steps = QHBoxLayout()
        for num, name in enumerate(
            ("导入轨迹", "低速回默认位", "安全预检", "老化运行", "保存记录 / 下一组"), 1
        ):
            if num > 1:
                rule = QFrame()
                rule.setObjectName("statRule")
                rule.setFixedHeight(1)
                steps.addWidget(rule, 1)
            steps.addWidget(label(f"{num:02}   {name}", "detailName"))
        self.workflow.layout().addLayout(steps)
        box.addWidget(self.workflow)
        self.summary = self._summary()
        box.addWidget(self.summary)
        columns = QHBoxLayout()
        columns.setSpacing(10)
        self.config = self._settings(w)
        columns.addWidget(self.config, 4)
        results = card()
        title = QHBoxLayout()
        title.addWidget(label("逐关节统计", "cardTitle"))
        title.addStretch()
        title.addWidget(w.preview_curves_button)
        results.layout().addLayout(title)
        self.compact = QWidget()
        stats = QHBoxLayout(self.compact)
        stats.setContentsMargins(0, 0, 0, 0)
        for text in (w.aging_elapsed_label, w.aging_cycle_label):
            text.setObjectName("detailNumber")
            stats.addWidget(text, 1)
        results.layout().addWidget(self.compact)
        self.table = w.aging_statistics_table
        self.table.setItemDelegate(_AlarmDelegate(self.table))
        self.table.setShowGrid(False)
        self.table.setSelectionBehavior(self.table.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(self.table.SelectionMode.SingleSelection)
        self.table.setMinimumHeight(183)
        self.table.verticalHeader().setDefaultSectionSize(38)
        self.table.horizontalHeader().setMinimumSectionSize(83)
        self.table.selectionModel().currentRowChanged.connect(self._temperature)
        results.layout().addWidget(self.table, 1)
        for item in (w.aging_record_label, w.quality_line, w.submission_status_label):
            item.setWordWrap(True)
            item.setTextFormat(Qt.TextFormat.PlainText)
            item.setObjectName("observationText" if item is w.quality_line else "muted")
            results.layout().addWidget(item)
        columns.addWidget(results, 7)
        self.side = self._sidebar()
        columns.addWidget(self.side, 3)
        box.addLayout(columns, 1)
        self.pages.addWidget(scroll(body))
        self.pages.addWidget(scroll(history))
        outer.addWidget(self.pages, 1)
        self.footer = card()
        actions = QHBoxLayout()
        self.config_actions = QWidget()
        config_actions = QHBoxLayout(self.config_actions)
        config_actions.setContentsMargins(0, 0, 0, 0)
        for item in (w.reset_button, w.motor_fault_reset_button, w.preflight_button):
            config_actions.addWidget(item)
        actions.addWidget(self.config_actions)
        actions.addStretch()
        self.start = w.start_button
        for item in (
            w.start_button,
            w.pause_button,
            w.resume_button,
            w.stop_button,
            w.disable_button,
        ):
            actions.addWidget(item)
        self.footer.layout().addLayout(actions)
        status = QHBoxLayout()
        status.addWidget(w.mujoco_completion)
        w.completion_label.setTextFormat(Qt.TextFormat.PlainText)
        w.completion_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        w.completion_label.setWordWrap(True)
        w.completion_label.setObjectName("detailName")
        status.addWidget(w.completion_label, 1)
        self.footer.layout().addLayout(status)
        outer.addWidget(self.footer)
        self.tabs.idClicked.connect(self.switch)
        self.switch(0)

    def switch(self, choice):
        config = choice == 0
        self.tabs.button(choice).setChecked(True)
        self.pages.setCurrentIndex(int(choice == 2))
        for item in (
            self.config,
            self.start,
            self.compact,
            self.workflow,
            self.config_actions,
        ):
            item.setVisible(config)
        self.summary.setVisible(not config)
        self.side.setVisible(not config)

    def _settings(self, w):
        pane = card()
        box = pane.layout()
        box.addWidget(label("运行设置", "cardTitle"))
        pairs = QGridLayout()
        pairs.setHorizontalSpacing(12)
        pairs.setVerticalSpacing(6)
        row = QHBoxLayout()
        row.addWidget(w.record)
        row.addWidget(w.record_rate_hz, 1)
        for i, (title, field) in enumerate(
            (
                ("用例编号", w.platform_case_code),
                ("测试阶段", w.platform_stage),
                ("测试计划（可选）", w.platform_test_profile),
                ("播放速度", w.speed),
            )
        ):
            pairs.addWidget(label(title, "detailName"), (i // 2) * 2, i % 2)
            pairs.addWidget(field, (i // 2) * 2 + 1, i % 2)
            if isinstance(field, QComboBox):
                field.setSizeAdjustPolicy(
                    QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
                )
                field.setMinimumContentsLength(6)
        pairs.addWidget(w.duration_mode, 4, 0)
        pairs.addWidget(w.cycles_mode, 4, 1)
        pairs.addWidget(w.duration_hours, 5, 0)
        pairs.addWidget(w.cycles, 5, 1)
        pairs.addWidget(label("记录频率", "detailName"), 6, 0)
        pairs.addLayout(row, 6, 1)
        pairs.setColumnStretch(0, 1)
        pairs.setColumnStretch(1, 1)
        box.addLayout(pairs)
        box.addWidget(w.platform_context_status)
        box.addStretch()
        import_row = QHBoxLayout()
        import_row.addWidget(w.import_button)
        import_row.addWidget(w.trajectory_path, 1)
        box.addLayout(import_row)
        for text in (w.trajectory_info, w.preflight_result):
            box.addWidget(text)
        return pane

    def _summary(self):
        strip = card()
        box = QHBoxLayout()
        self.numbers = []
        for title in (
            "已运行",
            "完成进度",
            "已完成循环",
            "记录频率",
            "最高温度",
            "错误样本合计",
        ):
            if self.numbers:
                line = QFrame()
                line.setFixedWidth(1)
                line.setObjectName("statRule")
                box.addWidget(line)
                box.addSpacing(10)
            metric = QVBoxLayout()
            metric.setSpacing(3)
            metric.addWidget(label(title, "detailName"))
            value = label("—", "statNumber")
            note = label("—")
            note.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            metric.addWidget(value)
            metric.setAlignment(Qt.AlignmentFlag.AlignTop)
            if title == "完成进度":
                self.progress = QProgressBar()
                self.progress.setObjectName("runPercent")
                self.progress.setRange(0, 1000)
                self.progress.setTextVisible(False)
                metric.addSpacing(4)
                metric.addWidget(self.progress)
                note.setParent(strip)
                note.hide()
            else:
                metric.addWidget(note)
            self.numbers.append((value, note))
            box.addLayout(metric, 1)
        strip.layout().addLayout(box)
        return strip

    def _sidebar(self):
        pane = QWidget()
        box = QVBoxLayout(pane)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(10)
        quality = card()
        quality.layout().addWidget(label("记录质量", "cardTitle"))
        self.quality = []
        for title in ("末次观测", "最长间隔", "不完整批次", "已持久化", "写入状态"):
            line = QHBoxLayout()
            line.addWidget(label(title, "detailName"))
            number = label("—", "detailNumber")
            line.addWidget(number, 1, Qt.AlignmentFlag.AlignRight)
            self.quality.append(number)
            quality.layout().addLayout(line)
        self.live_values = label()
        self.live_values.setWordWrap(True)
        self.live_values.hide()
        quality.layout().addWidget(self.live_values)
        box.addWidget(quality)
        trend = card()
        self.plot_title = label("温升 °C", "cardTitle")
        self.plot_title.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        trend.layout().addWidget(self.plot_title)
        self.plot = TelemetryPlot(seconds=300, step=1.0)
        trend.layout().addWidget(self.plot, 1)
        box.addWidget(trend, 1)
        return pane

    def ingest_feedback(self, rows, samples, state):
        # The statistics source only names the joint and ID. Suppress live
        # overlays if the pair is not unique across buses.
        self.live = {}
        if state not in ("running", "paused"):
            self.live_values.hide()
            return
        for fields, sample in zip(rows, samples):
            key = fields[0], fields[1]
            if key in self.live or sample is None:
                self.live[key] = None
            else:
                self.live[key] = fields[22], fields[23]

        if not any(self.live.values()):
            self.live_values.hide()

    def _temperature(self, *_):
        row = self.table.currentIndex().row()
        if not 0 <= row < len(self.joints):
            self.live_values.hide()
            self.plot_title.setText("温升 °C")
            self.plot.clear()
            return
        joint = self.joints[row]
        name = joint.get("joint_name", f"关节 {row + 1}")
        self.plot_title.setText(f"{name}   ·   温升 °C")
        readings = self.live.get((name, str(joint.get("motor_id"))))
        if readings and readings != ("—", "—"):
            current, mos = readings
            self.live_values.setText(
                f"{name} 实时值    电机电流 {current} A    MOS {mos} °C"
            )
            self.live_values.show()
        else:
            self.live_values.hide()
        self.plot.observe(
            (self.run, row, name), self.elapsed, joint.get("temperature_rise_c")
        )

    def show_run(self, data, progress, state, joints):
        identity = data.get("test_id"), data.get("test_started_at")
        is_new = identity != self.run
        self.run = identity
        self.elapsed = finite_number(progress.get("active_seconds"))
        self.joints = joints
        if is_new:
            self.plot.clear()
            if state in ("running", "paused") and self.tabs.checkedId() == 0:
                self.switch(1)
            elif not data and self.tabs.checkedId() == 1:
                self.switch(0)
        if joints and (is_new or not self.table.currentIndex().isValid()):
            self.table.selectRow(0)
        self._temperature()
        opts = data.get("options") or {}
        record = data.get("recording") or {}
        observation = record.get("observation_quality") or {}
        seal = record.get("durability") or {}
        seconds = finite_number(opts.get("duration_s"))
        cycles = finite_number(opts.get("cycles"))
        done = finite_number(progress.get("completed_cycles"))
        if seconds and seconds > 0:
            ratio = self.elapsed / seconds if self.elapsed is not None else None
            target = "目标 " + ntext(seconds / 3600, " h", 2)
        elif cycles and cycles > 0:
            ratio = done / cycles if done is not None else None
            target = "目标 " + ntext(cycles, " 次")
        else:
            ratio, target = None, "未设目标"
        rate = finite_number(data.get("record_rate_hz") or record.get("rate_hz"))
        peaks = [
            (v, i)
            for i, j in enumerate(joints)
            if (v := finite_number(j.get("temperature_peak_c"))) is not None
        ]
        peak, idx = max(peaks, default=(None, None))
        errors = [finite_number(j.get("error_samples")) for j in joints]
        error_count = sum(errors) if errors and None not in errors else None
        fraction = min(100.0, max(0.0, 100 * ratio)) if ratio is not None else None
        self.progress.setValue(round((fraction or 0) * 10))
        t = int(self.elapsed or 0)
        clock = (
            f"{t // 3600:02}:{(t // 60) % 60:02}:{t % 60:02}"
            if self.elapsed is not None
            else "—"
        )
        for (value, note), (number, detail) in zip(
            self.numbers,
            (
                (clock, target),
                (ntext(fraction, " %", 1), ""),
                (ntext(done, " 次"), "播放速度  " + ntext(opts.get("speed"), "×", 2)),
                (ntext(rate, " Hz"), ntext(record.get("row_count"), " 行")),
                (
                    ntext(peak, " °C", 1),
                    str(joints[idx].get("joint_name") or "—")
                    if idx is not None
                    else "—",
                ),
                (ntext(error_count), "按关节累加"),
            ),
        ):
            value.setText(number)
            note.setText(detail)
            note.setToolTip(detail)
        status = (
            "异常"
            if record.get("error") or seal.get("error")
            else "封存中"
            if record.get("closing")
            else "已结束"
            if record.get("finished")
            else "写入中"
            if record.get("active")
            else "未开始"
            if record.get("enabled")
            else "—"
        )
        for field, value in zip(
            self.quality,
            (
                ntext(observation.get("last_observation_s"), " s", 3),
                ntext(observation.get("max_interval_s"), " s", 3),
                ntext(observation.get("incomplete_batches")),
                ntext(seal.get("durable_rows"), " 行"),
                status,
            ),
        ):
            field.setText(value)
