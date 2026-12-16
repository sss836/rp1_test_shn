"""Small factory floor workflow backed by local gateway quick verification."""
from __future__ import annotations
from factory_hmi.client import GatewayError
from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel,
    QFrame, QPushButton, QComboBox, QLineEdit, QDialog, QFormLayout,
    QDialogButtonBox, QDoubleSpinBox, QCheckBox, QButtonGroup)


class QuickVerificationPage(QWidget):
    def __init__(self, client, runner, render_snapshot, parent=None, execution_context=None, sample_validator=None):
        super().__init__(parent)
        self.client, self.runner, self.render_snapshot = client, runner, render_snapshot
        self.execution_context = execution_context
        self.sample_validator = sample_validator
        self.setObjectName('quickVerificationPage')
        self.setStyleSheet("""
            QWidget#quickVerificationPage { background: transparent; }
            QLabel#quickGuide { background: #eaf0fd; color: #3257ad; padding: 8px; border-radius: 6px; }
            QDialog#quickRun { background: white; }
            QPushButton#quickPreset { background: #fff; color: #24435e;
                border: 1px solid #c8d5e1; min-height: 36px; max-height: 54px; padding: 4px 8px; }
            QPushButton#quickPreset:hover { background: #edf4fa; }
            QPushButton#quickPreset:checked { background: #e3f0fc;
                color: #234ccc; border: 1px solid #315ee6; }
            QPushButton#quickPreset:disabled { color: #95a0ac; background: #f0f3f6; }
        """)
        self.profiles = {}
        self.selected = None
        self._suggested_sample = ''
        self._start_error = ''
        self._pending = False
        self._status_pending = False
        self._phase = 'idle'
        self._loading = False
        self._buttons = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 4, 6, 4)
        layout.setSpacing(12)
        heading = QHBoxLayout()
        title = QLabel('工厂快速验证')
        title.setObjectName('pageHeading')
        heading.addWidget(title)
        heading.addStretch()
        note = QLabel('使用本机配置和内置轨迹  ·  固定 1 倍速')
        note.setObjectName('pageDescription')
        heading.addWidget(note)
        layout.addLayout(heading)
        steps = QHBoxLayout()
        for index, step in enumerate(('选择部位与供电', '填写运行时长', '确认首帧反馈', '循环验证', '本机留存'), 1):
            guide = QLabel(f'{index}   {step}')
            guide.setAlignment(Qt.AlignmentFlag.AlignCenter)
            guide.setObjectName('quickGuide')
            steps.addWidget(guide, 1)
        layout.addLayout(steps)

        cards = QHBoxLayout()
        cards.setSpacing(14)
        layout.addLayout(cards)
        self.selection_group = QButtonGroup(self)
        self.selection_group.setExclusive(True)
        choices = QFrame()
        choices.setObjectName('contentCard')
        parts = QVBoxLayout(choices)
        parts.setContentsMargins(16, 14, 16, 14)
        parts.setSpacing(14)
        parts_title = QLabel('选择验证部位')
        parts_title.setObjectName('sectionBand')
        parts.addWidget(parts_title)
        self.grid = QGridLayout()
        self.grid.setSpacing(10)
        parts.addLayout(self.grid, 1)
        local = QLabel('原始记录与摘要保存在本机。')
        local.setObjectName('pageDescription')
        parts.addWidget(local)
        cards.addWidget(choices, 2)
        settings = QFrame()
        settings.setObjectName('contentCard')
        form = QGridLayout(settings)
        form.setContentsMargins(18, 14, 18, 14)
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(10)
        form.setColumnStretch(1, 1)
        form.setColumnStretch(3, 1)
        settings_title = QLabel('本次验证')
        settings_title.setObjectName('sectionBand')
        form.addWidget(settings_title, 0, 0, 1, 2)
        self.test_case = QLabel('等待选择部位')
        form.addWidget(QLabel('测试项目'), 1, 0)
        form.addWidget(self.test_case, 1, 1, 1, 3)
        self.sample = QLineEdit()
        self.sample.setMaxLength(200)
        self.sample.setPlaceholderText('模块编号或 SN，可自由填写，保留前导零')
        form.addWidget(QLabel('样机标识'), 2, 0)
        form.addWidget(self.sample, 2, 1, 1, 3)
        self.power_source = QComboBox()
        self.power_source.addItem('外部供电', 'external')
        self.power_source.addItem('PLC 供电（自动控制）', 'plc')
        form.addWidget(QLabel('供电方式'), 3, 0)
        form.addWidget(self.power_source, 3, 1, 1, 3)
        self.power_note = QLabel()
        self.power_note.setWordWrap(True)
        self.power_note.setObjectName('pageDescription')
        form.addWidget(self.power_note, 4, 0, 1, 4)
        self.power_source.currentIndexChanged.connect(self._power_source_changed)
        self._power_source_changed()
        self.primary_can = QComboBox(); self.secondary_can = QComboBox()
        for widget in [self.primary_can, self.secondary_can]:
            widget.addItems([f'can{i}' for i in range(4)])
            widget.currentTextChanged.connect(self._mapping_changed)
        self.primary_label = QLabel('CAN 接口')
        self.secondary_label = QLabel('右侧 CAN')
        form.addWidget(self.primary_label, 5, 0)
        form.addWidget(self.primary_can, 5, 1)
        form.addWidget(self.secondary_label, 5, 2)
        form.addWidget(self.secondary_can, 5, 3)
        self.asset = QLabel('等待选择部位'); self.asset.setWordWrap(True)
        form.addWidget(QLabel('内置轨迹'), 6, 0)
        form.addWidget(self.asset, 6, 1, 1, 3)
        self.mapping_note = QLabel(); self.mapping_note.setWordWrap(True)
        form.addWidget(QLabel('电机映射'), 7, 0)
        form.addWidget(self.mapping_note, 7, 1, 1, 3)
        self.reload_button = QPushButton('重新读取配置与轨迹')
        self.reload_button.setObjectName('outlineButton')
        self.reload_button.clicked.connect(self._prepare)
        form.addWidget(self.reload_button, 0, 2, 1, 2, Qt.AlignmentFlag.AlignRight)
        cards.addWidget(settings, 3)
        self.detail = QLabel('正在读取本机验证目录…'); self.detail.setWordWrap(True)
        self.detail.setObjectName('qualityLine')
        layout.addWidget(self.detail)
        buttons = QHBoxLayout()
        self.run_button = QPushButton('运行…'); self.run_button.setObjectName('primaryButton')
        self.pause_button = QPushButton('暂停'); self.pause_button.setObjectName('outlineButton')
        self.resume_button = QPushButton('继续'); self.resume_button.setObjectName('outlineButton')
        self.end_button = QPushButton('正常结束测试'); self.end_button.setObjectName('outlineButton')
        self.abort_button = QPushButton('软件失能'); self.abort_button.setObjectName('criticalOutlineButton')
        for button in [self.run_button, self.pause_button, self.resume_button, self.end_button, self.abort_button]:
            if button is self.abort_button:
                buttons.addStretch()
            button.setMinimumHeight(38)
            button.setMinimumWidth(106)
            buttons.addWidget(button)
        self.run_button.clicked.connect(self._ask_run)
        self.pause_button.clicked.connect(lambda: self._action('暂停', self.client.playback_pause))
        self.resume_button.clicked.connect(lambda: self._action('继续', self.client.playback_resume))
        self.end_button.clicked.connect(self._end)
        self.abort_button.clicked.connect(self._abort)
        layout.addLayout(buttons)
        self.supply_note = QLabel('正常结束先补完当前周期。收尾到位并确认稳定后失能；缺少已核实的收尾参数时保持位置。外部电源由现场管理。')
        self.supply_note.setWordWrap(True); layout.addWidget(self.supply_note); layout.addStretch(1)
        self.timer = QTimer(self); self.timer.setInterval(500); self.timer.timeout.connect(self.refresh)
        self.timer.start()
        self._sync_buttons()
        self.runner('读取快速验证目录', self.client.quick_profiles, self._catalog, quiet=True,
                    on_failure=lambda exc: self.detail.setText('本机快速验证目录不可用：'+str(exc)))

    def _power_source_changed(self, _index=0):
        external = self.power_source.currentData() == 'external'
        self.power_note.setText(
            '外部电源供电，通过 CAN 扫描核对电机反馈；PLC 在线状态不影响本模式。'
            if external else
            '由网关按默认参数控制 PLC，实际供电许可确认后才扫描和使能。')
        if hasattr(self, 'supply_note'):
            supply = '外部电源由现场管理。' if external else 'PLC 共用供电不自动停止。'
            self.supply_note.setText('正常结束先补完当前周期。收尾到位并确认稳定后失能；缺少已核实的收尾参数时保持位置。' + supply)

    def _catalog(self, payload):
        for i, profile in enumerate(payload.get('items', [])):
            key = profile['id']; self.profiles[key] = profile
            button = QPushButton(profile['label']); button.setObjectName('quickPreset')
            button.setCheckable(True); self.selection_group.addButton(button, i)
            button.clicked.connect(lambda _checked=False, key=key: self.select(key))
            self.grid.addWidget(button, i//2, i%2); self._buttons.append(button)
        self.detail.setText('请选择部位，自动读取网关默认参数和内置轨迹')
        self._sync_buttons()

    def select(self, key):
        if self._pending or self._phase in {'running', 'paused'}:
            return
        self.selected = key; p = self.profiles[key]
        self.selection_group.button(list(self.profiles).index(key)).setChecked(True)
        self._loading = True
        waist = key == 'waist_hip'
        self.primary_label.setText('左侧 CAN' if waist else 'CAN 接口')
        self.secondary_label.setVisible(waist); self.secondary_can.setVisible(waist)
        self.primary_can.setCurrentText(p['interfaces'][1] if waist else p['interfaces'][0])
        self.secondary_can.setCurrentText(p['interfaces'][0] if waist else 'can1')
        if not self.sample.text().strip() or self.sample.text() == self._suggested_sample:
            self.sample.setText('本地验证-'+key)
        self._suggested_sample = '本地验证-'+key
        self.test_case.setText(' · '.join(filter(None, (p.get('test_case_id'), p.get('test_name')))) or '—')
        self.asset.setText(p['trajectory'])
        self._loading = False
        self._mapping_text()
        self._prepare()

    def _mapping_text(self):
        if self.selected == 'waist_hip':
            self.mapping_note.setText(f"左侧 {self.primary_can.currentText()}：ID1 腰 yaw、ID2 左髋 pitch；"
                                      f"右侧 {self.secondary_can.currentText()}：ID1 腰 roll、ID2 右髋 pitch。")
        elif self.selected:
            self.mapping_note.setText(f"{self.primary_can.currentText()} · {self.profiles[self.selected]['motor_count']} 个电机，沿用网关默认配置。")

    def _mapping_changed(self):
        if self._loading:
            return
        self._mapping_text()
        if self.selected:
            self._phase = 'changed'; self.detail.setText('CAN 映射已修改，请重新读取配置与轨迹')
            self._sync_buttons()

    def _interfaces(self):
        if self.selected == 'waist_hip':
            right, left = self.secondary_can.currentText(), self.primary_can.currentText()
            return [right, left, right, left]
        return [self.primary_can.currentText()]

    def _prepare(self):
        if not self.selected or self._pending:
            return
        key, interfaces = self.selected, self._interfaces()
        self._start_error = ''
        self._pending = True; self._phase = 'preparing'; self._sync_buttons()
        self.detail.setText('正在读取部位配置与内置轨迹（此步骤不使能电机）…')
        self.runner('读取快速验证', lambda: self.client.quick_prepare(key, interfaces), self._received,
                    quiet=True, on_failure=self._failed, on_finished=self._finished)

    def _ask_run(self):
        dialog = QDialog(self); dialog.setWindowTitle('快速验证运行')
        dialog.setObjectName('quickRun')
        dialog.setMinimumWidth(490)
        form = QFormLayout(dialog)
        form.setContentsMargins(20, 18, 20, 18)
        form.setSpacing(14)
        identity = QLabel(f'{self.test_case.text()}   ·   {self.sample.text()}')
        identity.setTextFormat(Qt.TextFormat.PlainText)
        identity.setWordWrap(True)
        identity.setObjectName('sectionBand')
        form.addRow(identity)
        hours = QDoubleSpinBox(); hours.setDecimals(3); hours.setRange(.001, 10000); hours.setValue(1)
        hours.setSuffix(' 小时'); form.addRow('循环运行时间', hours)
        external = self.power_source.currentData() == 'external'
        explanation = QLabel(
            ('使用已接通的外部电源，连接 CAN、扫描并使能电机，\n' if external else
             '按默认参数打开所需 PLC 通道，连接 CAN、扫描并使能电机，\n')
            + '预检通过并确认轨迹首帧反馈后，以 1 倍速循环。')
        explanation.setWordWrap(True)
        explanation.setObjectName('qualityLine')
        form.addRow(explanation)
        safety = QCheckBox(('已接通外部电源，并确认支撑、运动范围及物理急停安全' if external else
                            '已确认机器人支撑、运动范围和物理急停安全'))
        form.addRow(safety)
        from factory_hmi.core.mujoco_completion import ARM_LIMBS, pose_description
        model_supported = self.selected in ARM_LIMBS
        use_model = QCheckBox('手臂默认收尾：按 MuJoCo 轨迹下垂，确认到位后失能')
        use_model.setChecked(model_supported)
        use_model.setVisible(model_supported)
        form.addRow(use_model)
        pose_confirmed = QCheckBox('已核实上述模型姿态适用，且到位后可安全撤力')
        pose_confirmed.setObjectName('quickMujocoPoseConfirmed')
        pose_confirmed.setVisible(model_supported)
        if model_supported:
            note = QLabel(pose_description(self.selected)); note.setWordWrap(True)
            form.addRow(note)
        form.addRow(pose_confirmed)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText('确认并运行')
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText('取消')
        buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(False)
        def update_confirmation():
            buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(
                safety.isChecked() and (not use_model.isChecked() or pose_confirmed.isChecked()))
        safety.toggled.connect(update_confirmation)
        use_model.toggled.connect(update_confirmation)
        pose_confirmed.toggled.connect(update_confirmation)
        buttons.accepted.connect(dialog.accept); buttons.rejected.connect(dialog.reject); form.addRow(buttons)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.start(hours.value(), safety.isChecked(), use_model.isChecked(), pose_confirmed.isChecked())
        dialog.deleteLater()

    def start(self, hours, confirmed, use_model=False, parking_confirmed=False):
        if self._pending or self._phase != 'ready':
            return
        sample = self.sample.text().strip()
        if not sample:
            self.detail.setText('请填写本地样机标识'); return
        run_context = dict(self.execution_context() or {}) if self.execution_context else {}
        if self.sample_validator and not self.sample_validator(sample, self.selected):
            self.detail.setText('研发在线模式请选择当前部位已登记且未运行的样机编号；未登记 SN 请选工厂模式。'); return
        if run_context.get('data_domain') == 'FACTORY' and not str(run_context.get('bench_id') or '').strip():
            self.detail.setText('请先在顶栏填写本次实际台架'); return
        self._start_error = ''
        power_source = self.power_source.currentData()
        self._pending = True; self._phase = 'starting'; self._sync_buttons()
        self.detail.setText('正在准备运行，需要取消时点击“软件失能”')
        options = {'physical_estop_confirmed': confirmed, 'power_source': power_source,
                   'completion_mode': 'mujoco_hanging' if use_model else 'configured', **run_context}
        if use_model:
            options['parking_pose_confirmed'] = parking_confirmed
        self.runner('快速验证运行', lambda: self.client.quick_start(hours, sample,
                    **options),
                    self._received, quiet=True, on_failure=self._start_failed, on_finished=self._finished)

    @staticmethod
    def _failure_text(exc):
        detail = getattr(exc, 'detail', '')
        if isinstance(detail, dict):
            detail = detail.get('message') or str(exc)
        return str(detail or exc)

    def _start_failed(self, exc):
        self._start_error = self._failure_text(exc)
        self._failed(exc)
        if isinstance(exc, GatewayError) and exc.status_code is not None and 400 <= exc.status_code < 500:
            # A confirmed rejection is already handled by the gateway. Sending
            # end here hides the failure and could stop an earlier active run.
            return
        # A lost response does not establish whether motors started. Cancel
        # uncertain/5xx requests, retaining the original cause after cleanup.
        self.runner('取消未确认的快速验证', self.client.quick_abort, self._received, quiet=True,
                    on_failure=self._failed)

    def _action(self, label, operation):
        if self._pending:
            return
        self._pending = True; self._sync_buttons()
        self.runner(label, operation, self._received, quiet=True,
                    on_failure=self._failed, on_finished=self._finished)

    def _end(self):
        self.end_button.setEnabled(False)
        self.detail.setText('已请求正常结束，请等待工位回执。是否自动回位及失能取决于本次配置。')
        self.runner('结束快速验证', self.client.quick_end, self._received, quiet=True,
                    on_failure=self._failed, on_finished=self._finished)

    def _abort(self):
        self.abort_button.setEnabled(False)
        self.detail.setText('正在执行本窗口软件失能…')
        self.runner('软件失能', self.client.quick_abort, self._received, quiet=True,
                    on_failure=self._failed, on_finished=self._finished)

    def _received(self, payload):
        if isinstance(payload.get('snapshot'), dict):
            self.render_snapshot(payload['snapshot'])
        result = payload.get('result', payload)
        if isinstance(result, dict) and 'phase' in result:
            self._phase = result['phase']
            detail = str(result.get('detail', ''))
            failure = self._start_error or str(result.get('failure') or '')
            if failure and failure not in detail:
                detail = failure + '；' + detail
            self.detail.setText(detail)
        self._sync_buttons()

    def _failed(self, exc):
        self._phase = 'fault'
        self.detail.setText('操作未完成：'+self._failure_text(exc))
        self._sync_buttons()

    def _finished(self):
        self._pending = False; self._sync_buttons()

    def refresh(self):
        if not self.selected or self._status_pending:
            return
        self._status_pending = True
        self.runner('读取快速验证状态', self.client.quick_status, self._status_received, quiet=True,
                    on_finished=lambda: setattr(self, '_status_pending', False))

    def _status_received(self, payload):
        if self._phase == 'changed' and payload.get('phase') == 'ready':
            return
        self._received(payload)

    def _sync_buttons(self):
        active = self._phase not in {'idle', 'ready', 'changed', 'ended', 'completed', 'fault'}
        busy = self._pending or active or self._phase in {'running', 'paused'}
        for button in self._buttons:
            button.setEnabled(not busy)
        for widget in [self.primary_can, self.secondary_can, self.sample, self.power_source]:
            widget.setEnabled(not busy)
        self.reload_button.setEnabled(bool(self.selected) and not busy)
        self.run_button.setEnabled(self._phase == 'ready' and not self._pending)
        self.pause_button.setEnabled(self._phase in {'running', 'finishing_cycle'} and not self._pending)
        self.resume_button.setEnabled(self._phase == 'paused' and not self._pending)
        self.end_button.setEnabled(bool(self.selected) and self._phase in {
            'ready', 'running', 'paused', 'finishing_cycle', 'starting',
            'powering', 'connecting', 'discovering', 'enabling', 'preflight'})
        self.abort_button.setEnabled(bool(self.selected) and (active or self._phase in {'ready', 'fault'}))

    def stop(self):
        self.timer.stop()
