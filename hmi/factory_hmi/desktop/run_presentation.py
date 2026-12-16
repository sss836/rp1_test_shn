"""Display-only views. Both motor panes share one immutable snapshot model."""

from PySide6.QtWidgets import QAbstractItemView, QHeaderView, QLabel, QTableView

from .theme import set_tone

IDENTITY = {0, 1, 2}
OPERATING = {7, 8, 9, 10, 11, 12, 13, 14, 17, 18, 21}
WIDTHS = (
    122,
    44,
    56,
    120,
    110,
    205,
    132,
    70,
    70,
    70,
    88,
    92,
    83,
    100,
    100,
    76,
    184,
    104,
    90,
    90,
    78,
    140,
)


def build_motor_tables(layout, model):
    views = []
    layout.setSpacing(7)
    for index, title in enumerate(
        ("运行反馈   /   位置、力矩与电气量", "驱动诊断   /   版本、协议与故障")
    ):
        heading = QLabel(title)
        heading.setObjectName("sectionBand")
        layout.addWidget(heading)
        view = QTableView()
        view.setObjectName("motorTable" if not index else "motorDiagnostics")
        view.setModel(model)
        view.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        view.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        view.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        view.setAlternatingRowColors(True)
        view.setWordWrap(False)
        view.verticalHeader().hide()
        view.verticalHeader().setMinimumSectionSize(23)
        view.verticalHeader().setDefaultSectionSize(25)
        header = view.horizontalHeader()
        header.setMinimumSectionSize(40)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        for col in range(model.columnCount()):
            view.setColumnWidth(col, WIDTHS[col] if col < len(WIDTHS) else 100)
            view.setColumnHidden(
                col, col not in IDENTITY and ((col in OPERATING) == bool(index))
            )
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        view.setMinimumHeight(185)
        layout.addWidget(view, 1)
        views.append(view)
    first, second = views
    second.setSelectionModel(first.selectionModel())
    for source, target in ((first, second), (second, first)):
        source.verticalScrollBar().valueChanged.connect(
            target.verticalScrollBar().setValue
        )
    return views


def render_run_quality(label, snapshot, playback, history):
    record = playback.get("recording") or {}
    obs = record.get("observation_quality") or {}
    seal = record.get("durability") or {}
    run = playback.get("test_id")
    issue = record.get("error") or seal.get("error")
    failure = (snapshot.get("report_errors") or {}).get(run)
    fault = playback.get("fault")
    parts = []
    if fault:
        parts.append("终止故障  " + str(fault.get("message") or "请核对故障记录"))
    if issue:
        parts.append("写入异常  " + str(issue))
    if obs:
        last = obs.get("last_observation_s")
        if last is not None:
            parts.append(f"末次观测  {last:.3f} s")
        parts.append(f"最长间隔  {obs.get('max_interval_s', 0):.3f} s")
        parts.append(f"不完整批次  {obs.get('incomplete_batches', 0)}")
    if seal.get("durable_rows") is not None:
        parts.append(f"已持久化  {seal['durable_rows']} 行")
    if failure:
        parts.append("报告失败  " + str(failure))
    elif run and any(row.get("test_id") == run for row in history):
        parts.append("报告已入本地记录")
    elif record.get("finished"):
        parts.append("报告待确认，请刷新本地记录")
    text = "    ·    ".join(parts) or "采样质量  ·  暂无观测数据"
    set_tone(label, "danger" if fault or issue or failure else "normal")
    if label.text() != text:
        label.setText(text)


def module_illustration(combo):
    from pathlib import Path

    from PySide6.QtCore import Qt
    from PySide6.QtGui import QPixmap

    frame = QLabel()
    frame.setObjectName("moduleArt")
    frame.setFixedSize(226, 170)
    frame.setAlignment(Qt.AlignmentFlag.AlignCenter)

    def show_limb(*_):
        key = str(combo.currentData())
        group = {"upper_body": "upper", "lower_body": "lower"}.get(key)
        if key.endswith(("_arm", "_leg")):
            group = "single-" + key.split("_")[-1]
        path = Path(__file__).parent / "assets" / f"{group}-product-white.webp"
        picture = QPixmap(str(path)) if group else QPixmap()
        frame.setVisible(not picture.isNull())
        if not picture.isNull():
            frame.setPixmap(
                picture.scaled(
                    202,
                    137,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )
        frame.setToolTip(
            combo.currentText() + " · 同类模块示意，左右方向与轴数以配置和实际扫描为准"
        )
        frame.setAccessibleName(frame.toolTip())

    combo.currentIndexChanged.connect(show_limb)
    show_limb()
    return frame


def decorate_navigation(group):
    from PySide6.QtCore import QByteArray, QSize, Qt
    from PySide6.QtGui import QIcon, QPainter, QPixmap
    from PySide6.QtSvg import QSvgRenderer

    paths = (
        "M4 7h4m4 0h8M4 17h8m4 0h4M8 4v6m8 4v6",
        "M2 12h5l3-9 4 18 3-9h5",
        "M5 6h14v12H5z M8 12h8m-4-4v8",
        "M14 2 4 14h7l-1 8 10-12h-7z",
        "M3 18a10 10 0 1 1 18 0M12 14l5-5",
        "M3 12h4m10 0h4M12 3v4m0 10v4M6 6l12 12m0-12L6 18",
        "M3 8h18v12H3z M7 8V4h10v4M7 12h10M7 16h6",
        "M6 4h12v16H6zM9 11l3 3 4-5",
        "M4 5h16v12H9l-5 4zM8 9h8m-8 4h5",
        "M3 18h18M6 14l4-8 5 8 4-4",
        "M12 2l9 5v10l-9 5-9-5V7z M3 7l9 5 9-5M12 12v10",
        "M6 11V6m3 4V3m3 7V2m3 8V4m3 8V7m-12 4-3-2v4l5 7h8l2-8",
    )
    for index, path in enumerate(paths):
        button = group.button(index)
        if button is None:
            continue
        icon = QIcon()
        for state, color in ((QIcon.State.Off, "#345880"), (QIcon.State.On, "white")):
            data = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path fill="none" stroke="{color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" d="{path}"/></svg>'
            pixmap = QPixmap(40, 40)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            QSvgRenderer(QByteArray(data.encode())).render(painter)
            painter.end()
            icon.addPixmap(pixmap, QIcon.Mode.Normal, state)
        button.setIcon(icon)
        button.setIconSize(QSize(17, 17))


def observation_lines(summary):
    detail = summary.get("local_observations") or {}
    rows = []
    if detail.get("fault"):
        rows.append(
            "终止故障  " + str(detail["fault"]) + "。错误样本为零也需核对终止时刻。"
        )
    obs = detail.get("quality") or {}
    if obs:
        rows.append(
            f"实际观测 {obs['observations']} 行    最长间隔 {obs['max_interval_s']:.3f} s"
            f"    不完整批次 {obs['incomplete_batches']} 次"
        )
        for row in obs.get("channels", []):
            rows.append(
                f"{row['joint']}    来源变化 {row['transitions']}    重复 {row['repeated']}"
                f"    标识缺失 {row['unavailable']}    序号回退 {row['resets']}"
            )
    return rows
