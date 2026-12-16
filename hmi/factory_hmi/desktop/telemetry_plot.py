"""Bounded local display traces. No device requests, worker threads or timers."""

from __future__ import annotations

from collections import deque

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QSizePolicy, QWidget

from .feedback_freshness import finite_number


class TelemetryPlot(QWidget):
    """Draw only distinct samples in a fixed time window from one source at a time."""

    def __init__(self, *, seconds: int, step: float):
        super().__init__()
        self.seconds = seconds
        self.step = step
        self.points = deque(maxlen=int(seconds / step) + 1)
        self.source = None
        self.setMinimumHeight(104)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setToolTip("仅显示本窗口收到的状态快照，非全频采集数据。断流时不补点。")

    def clear(self):
        if self.source is not None or self.points:
            self.source = None
            self.points.clear()
            self.update()

    def observe(self, source, stamp, value):
        x, y = finite_number(stamp), finite_number(value)
        if x is None or y is None or x < 0:
            self.clear()
            return
        if self.source != source or (self.points and x < self.points[-1][0]):
            self.points.clear()
            self.source = source
        if self.points and x - self.points[-1][0] < self.step:
            return
        while self.points and x - self.points[0][0] > self.seconds:
            self.points.popleft()
        self.points.append((x, y))
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        try:
            self._draw(p)
        finally:
            p.end()

    def _draw(self, p):
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        ink = QColor("#687d98")
        blue = QColor("#3462ff")
        p.setPen(ink)
        if not self.points:
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "等待有效数据")
            return
        face = p.font()
        face.setPixelSize(12)
        p.setFont(face)
        ys = [v for _, v in self.points]
        lower, upper = min(ys), max(ys)
        pad = max(0.01, (upper - lower) * 0.12, abs(upper) * 0.002)
        lower -= pad
        upper += pad
        digits = 3 if upper - lower < 0.2 else 2 if upper - lower < 2 else 1
        width = (
            max(
                p.fontMetrics().horizontalAdvance(f"{n:.{digits}f}")
                for n in (lower, upper)
            )
            + 10
        )
        x0, y0 = width, 10
        w, h = self.width() - width - 12, self.height() - 36
        if w < 30 or h < 16:
            return
        count = 4 if h >= 125 else 2
        for n in range(count + 1):
            y = y0 + h * n / count
            p.setPen(QPen(QColor("#e2eaf6"), 1.0, Qt.PenStyle.DashLine))
            p.drawLine(QPointF(x0, y), QPointF(x0 + w, y))
            p.setPen(ink)
            p.drawText(
                QRectF(0, y - 9, x0 - 8, 18),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                f"{upper - n / count * (upper - lower):.{digits}f}",
            )
        latest = self.points[-1][0]
        span = min(self.seconds, max(self.step * 10, latest - self.points[0][0]))
        count = 4 if w > 320 else 2
        for n in range(count + 1):
            x = x0 + w * n / count
            lag = span * (count - n) / count
            label = f"−{lag:.1f} s" if span < 20 else f"−{lag:.0f} s"
            if n == count:
                label = "末次"
            p.drawText(
                QRectF(x - 32, y0 + h + 6, 64, 20), Qt.AlignmentFlag.AlignCenter, label
            )
        path = QPainterPath()
        fill = QPainterPath()
        last = None
        point = QPointF()
        for stamp, value in self.points:
            x = x0 + (1.0 - (latest - stamp) / span) * w
            y = y0 + (upper - value) / (upper - lower) * h
            if last is None or stamp - last > self.step * 4:
                if last is not None:
                    fill.lineTo(point.x(), y0 + h)
                    fill.closeSubpath()
                fill.moveTo(x, y0 + h)
                path.moveTo(x, y)
            else:
                path.lineTo(x, y)
            point = QPointF(x, y)
            fill.lineTo(point)
            last = stamp
        fill.lineTo(point.x(), y0 + h)
        fill.closeSubpath()
        shade = QLinearGradient(0, y0, 0, y0 + h)
        shade.setColorAt(0, QColor(52, 98, 255, 35))
        shade.setColorAt(1, QColor(52, 98, 255, 0))
        p.fillPath(fill, shade)
        p.setPen(QPen(blue, 1.8))
        p.drawPath(path)
        p.setPen(QPen(QColor("white"), 2))
        p.setBrush(blue)
        p.drawEllipse(point, 4, 4)
