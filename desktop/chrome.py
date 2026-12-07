"""Custom window controls, rounded surface and a cached external shadow."""
import sys

from PySide6.QtCore import QEvent, QPoint, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen, QPixmap, QRegion
from PySide6.QtWidgets import QAbstractButton, QApplication, QHBoxLayout, QLabel, QMainWindow, QVBoxLayout, QWidget


def work_area_bounds(monitor, work):
    """Convert Windows monitor/work rectangles to MAXINFO offsets and dimensions."""
    return work[0] - monitor[0], work[1] - monitor[1], work[2] - work[0], work[3] - work[1]


class WindowButton(QAbstractButton):
    def __init__(self, kind, parent=None):
        super().__init__(parent)
        self.kind = kind
        self.setFixedSize(36, 29)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.set_kind(kind)

    def set_kind(self, kind):
        self.kind = kind
        name = {'minimize': '最小化', 'maximize': '最大化', 'restore': '还原', 'close': '关闭'}[kind]
        self.setToolTip(name)
        self.setAccessibleName(name)
        self.update()

    def enterEvent(self, event):
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        close_hover = self.kind == 'close' and (self.underMouse() or self.isDown())
        background = '#ba6471' if self.isDown() and close_hover else '#c77681' if close_hover else '#e1eee6' if self.isDown() else '#eff6f1'
        if self.underMouse() or self.isDown():
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(background))
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 7, 7)
        painter.setPen(QPen(QColor('#fff' if close_hover else '#83988b'), 1.15))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        x, y = self.width() / 2, self.height() / 2
        if self.kind == 'minimize':
            painter.drawLine(QPoint(round(x - 5), round(y + 2)), QPoint(round(x + 5), round(y + 2)))
        elif self.kind == 'maximize':
            painter.drawRoundedRect(QRectF(x - 4.5, y - 4.5, 9, 9), .8, .8)
        elif self.kind == 'restore':
            path = QPainterPath()
            path.moveTo(x - 2, y - 4.5)
            path.lineTo(x + 5, y - 4.5)
            path.lineTo(x + 5, y + 2.5)
            painter.drawPath(path)
            painter.drawRoundedRect(QRectF(x - 5, y - 1.5, 7.5, 7.5), .6, .6)
        else:
            painter.drawLine(QPoint(round(x - 4), round(y - 4)), QPoint(round(x + 4), round(y + 4)))
            painter.drawLine(QPoint(round(x + 4), round(y - 4)), QPoint(round(x - 4), round(y + 4)))
        if self.hasFocus():
            painter.setPen(QPen(QColor('#96ceb2'), 1, Qt.PenStyle.DotLine))
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(2, 2, -2, -2), 6, 6)


class TitleBar(QWidget):
    def __init__(self, window):
        super().__init__(window)
        self.owner = window
        self._drag_offset = None
        self.setFixedHeight(44)
        self.setMouseTracking(True)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 0, 8, 0)
        layout.setSpacing(8)
        self.icon = QLabel(self)
        self.icon.setFixedSize(16, 16)
        self.icon.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.caption = QLabel(window.windowTitle() or 'AI Proxy', self)
        self.caption.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        font = QFont('Segoe UI')
        font.setPointSizeF(8.5)
        self.caption.setFont(font)
        self.caption.setStyleSheet('color:#899b8e;background:transparent')
        layout.addWidget(self.icon)
        layout.addWidget(self.caption)
        layout.addStretch(1)
        controls = QHBoxLayout()
        controls.setSpacing(3)
        self.minimize_button = WindowButton('minimize', self)
        self.maximize_button = WindowButton('maximize', self)
        self.close_button = WindowButton('close', self)
        self.minimize_button.clicked.connect(window.showMinimized)
        self.maximize_button.clicked.connect(window.toggle_maximized)
        self.close_button.clicked.connect(lambda: window.close())
        for button in (self.minimize_button, self.maximize_button, self.close_button):
            controls.addWidget(button)
        layout.addLayout(controls)
        window.windowTitleChanged.connect(self.caption.setText)
        window.windowIconChanged.connect(lambda icon: self.icon.setPixmap(icon.pixmap(16, 16)))

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor('#fff'))
        painter.setPen(QColor('#eef3ef'))
        painter.drawLine(0, self.height() - 1, self.width(), self.height() - 1)

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        position = self.owner.mapFromGlobal(event.globalPosition().toPoint())
        if self.owner.begin_resize(position):
            event.accept()
            return
        handle = self.owner.windowHandle()
        if handle and handle.startSystemMove():
            self._drag_offset = None
        else:
            self._drag_offset = event.globalPosition().toPoint() - self.owner.frameGeometry().topLeft()
        event.accept()

    def mouseMoveEvent(self, event):
        if self._drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
            point = event.globalPosition().toPoint()
            if self.owner.isMaximized():
                fraction = self._drag_offset.x() / max(1, self.owner.width())
                self.owner.showNormal()
                self._drag_offset = QPoint(round(self.owner.width() * fraction), self.height() // 2)
            self.owner.move(point - self._drag_offset)
            event.accept()
            return
        self.owner.update_resize_cursor(self.owner.mapFromGlobal(event.globalPosition().toPoint()))
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._drag_offset = None
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = None
            self.owner.toggle_maximized()
            event.accept()
        else:
            super().mouseDoubleClickEvent(event)


class RoundedSurface(QWidget):
    def __init__(self, parent):
        super().__init__(parent)
        self.rounded = True
        self.setMouseTracking(True)

    def update_shape(self, rounded):
        self.rounded = rounded
        if rounded:
            path = QPainterPath()
            path.addRoundedRect(QRectF(self.rect()), 14, 14)
            self.setMask(QRegion(path.toFillPolygon().toPolygon()))
        else:
            self.clearMask()
        self.update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.update_shape(self.rounded)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor('#e0e9e3'), 1))
        painter.setBrush(QColor('#fff'))
        rect = QRectF(self.rect()).adjusted(.5, .5, -.5, -.5)
        painter.drawRoundedRect(rect, 14 if self.rounded else 0, 14 if self.rounded else 0)


class ChromeWindow(QMainWindow):
    shadow_margin = 20

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowMinMaxButtonsHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setMouseTracking(True)
        self._shadow_key = None
        self._shadow_pixmap = None
        self._windows_frame_enabled = False
        self.chrome_content = None
        self._host = QWidget(self)
        self._host.setMouseTracking(True)
        self._host.installEventFilter(self)
        self._frame_layout = QVBoxLayout(self._host)
        self._frame_layout.setContentsMargins(*([self.shadow_margin] * 4))
        self._frame_layout.setSpacing(0)
        self.surface = RoundedSurface(self._host)
        self.surface.installEventFilter(self)
        self._surface_layout = QVBoxLayout(self.surface)
        self._surface_layout.setContentsMargins(1, 1, 1, 1)
        self._surface_layout.setSpacing(0)
        self.title_bar = TitleBar(self)
        self._surface_layout.addWidget(self.title_bar)
        self._frame_layout.addWidget(self.surface)
        self.setCentralWidget(self._host)

    def set_chrome_content(self, widget):
        if self.chrome_content is not None:
            self._surface_layout.removeWidget(self.chrome_content)
            self.chrome_content.setParent(None)
        self.chrome_content = widget
        self._surface_layout.addWidget(widget, 1)

    def toggle_maximized(self):
        self.showNormal() if self.isMaximized() else self.showMaximized()

    def restore_window(self):
        if self.isMinimized():
            self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.show()
        self.raise_()
        self.activateWindow()

    def _sync_frame(self):
        maximized = self.isMaximized() or self.isFullScreen()
        margin = 0 if maximized else self.shadow_margin
        self._frame_layout.setContentsMargins(*([margin] * 4))
        self._surface_layout.setContentsMargins(*([0 if maximized else 1] * 4))
        self.surface.update_shape(not maximized)
        self.title_bar.maximize_button.set_kind('restore' if maximized else 'maximize')
        self._shadow_key = None
        self.update()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange and hasattr(self, 'surface'):
            self._sync_frame()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._shadow_key = None

    def paintEvent(self, event):
        if self.isMaximized() or self.isFullScreen():
            return
        ratio = self.devicePixelRatioF()
        key = (self.width(), self.height(), ratio)
        if self._shadow_key != key:
            self._shadow_pixmap = QPixmap(round(self.width() * ratio), round(self.height() * ratio))
            self._shadow_pixmap.setDevicePixelRatio(ratio)
            self._shadow_pixmap.fill(Qt.GlobalColor.transparent)
            shadow = QPainter(self._shadow_pixmap)
            shadow.setRenderHint(QPainter.RenderHint.Antialiasing)
            shadow.setPen(Qt.PenStyle.NoPen)
            rect = QRectF(self.rect()).adjusted(self.shadow_margin, self.shadow_margin, -self.shadow_margin, -self.shadow_margin)
            for spread in range(17, 0, -1):
                alpha = round(1 + 5 * (1 - spread / 18) ** 1.5)
                shadow.setBrush(QColor(49, 75, 62, alpha))
                shadow.drawRoundedRect(rect.adjusted(-spread, -spread + 3, spread, spread + 3), 14 + spread, 14 + spread)
            shadow.end()
            self._shadow_key = key
        painter = QPainter(self)
        painter.drawPixmap(0, 0, self._shadow_pixmap)

    def resize_edges(self, position):
        if self.isMaximized() or self.isFullScreen():
            return Qt.Edge(0)
        border = self.shadow_margin + 3
        edges = Qt.Edge(0)
        if position.x() < border:
            edges |= Qt.Edge.LeftEdge
        elif position.x() >= self.width() - border:
            edges |= Qt.Edge.RightEdge
        if position.y() < border:
            edges |= Qt.Edge.TopEdge
        elif position.y() >= self.height() - border:
            edges |= Qt.Edge.BottomEdge
        return edges

    def begin_resize(self, position):
        edges = self.resize_edges(position)
        handle = self.windowHandle()
        return bool(edges and handle and handle.startSystemResize(edges))

    def update_resize_cursor(self, position):
        edges = self.resize_edges(position)
        horizontal = edges & (Qt.Edge.LeftEdge | Qt.Edge.RightEdge)
        vertical = edges & (Qt.Edge.TopEdge | Qt.Edge.BottomEdge)
        if horizontal and vertical:
            diagonal = edges in (Qt.Edge.TopEdge | Qt.Edge.LeftEdge, Qt.Edge.BottomEdge | Qt.Edge.RightEdge)
            self.setCursor(Qt.CursorShape.SizeFDiagCursor if diagonal else Qt.CursorShape.SizeBDiagCursor)
        elif horizontal:
            self.setCursor(Qt.CursorShape.SizeHorCursor)
        elif vertical:
            self.setCursor(Qt.CursorShape.SizeVerCursor)
        else:
            self.unsetCursor()

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.MouseMove, QEvent.Type.MouseButtonPress):
            position = self.mapFromGlobal(event.globalPosition().toPoint())
            if event.type() == QEvent.Type.MouseMove:
                self.update_resize_cursor(position)
            elif event.button() == Qt.MouseButton.LeftButton and self.begin_resize(position):
                return True
        elif event.type() == QEvent.Type.Leave:
            self.unsetCursor()
        return super().eventFilter(watched, event)

    def showEvent(self, event):
        super().showEvent(event)
        if sys.platform == 'win32' and QApplication.platformName() == 'windows' and not self._windows_frame_enabled:
            self._enable_windows_frame()

    def _enable_windows_frame(self):
        """Keep Windows resizing, snapping and taskbar animations behind our title bar."""
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        get_style = getattr(user32, 'GetWindowLongPtrW', user32.GetWindowLongW)
        set_style = getattr(user32, 'SetWindowLongPtrW', user32.SetWindowLongW)
        get_style.argtypes = [wintypes.HWND, ctypes.c_int]
        get_style.restype = ctypes.c_ssize_t
        set_style.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
        set_style.restype = ctypes.c_ssize_t
        user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
        handle = int(self.winId())
        style = get_style(handle, -16)
        self._windows_frame_enabled = True
        set_style(handle, -16, style | 0x00C00000 | 0x00040000 | 0x00020000 | 0x00010000)
        user32.SetWindowPos(handle, None, 0, 0, 0, 0, 0x0037)

    def nativeEvent(self, event_type, message):
        if sys.platform == 'win32':
            import ctypes
            from ctypes import wintypes

            msg = wintypes.MSG.from_address(int(message))
            if msg.message == 0x0083 and msg.wParam:  # WM_NCCALCSIZE: hide the system caption/frame.
                return True, 0
            if msg.message == 0x0024:  # WM_GETMINMAXINFO: maximize to this monitor's work area.
                class MonitorInfo(ctypes.Structure):
                    _fields_ = [('size', wintypes.DWORD), ('monitor', wintypes.RECT), ('work', wintypes.RECT), ('flags', wintypes.DWORD)]

                class MinMaxInfo(ctypes.Structure):
                    _fields_ = [('reserved', wintypes.POINT), ('max_size', wintypes.POINT), ('max_position', wintypes.POINT),
                                ('min_track', wintypes.POINT), ('max_track', wintypes.POINT)]

                user32 = ctypes.windll.user32
                user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
                user32.MonitorFromWindow.restype = wintypes.HANDLE
                user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MonitorInfo)]
                monitor = user32.MonitorFromWindow(msg.hWnd, 2)
                info = MonitorInfo()
                info.size = ctypes.sizeof(info)
                if monitor and user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
                    area = lambda rect: (rect.left, rect.top, rect.right, rect.bottom)
                    x, y, width, height = work_area_bounds(area(info.monitor), area(info.work))
                    limits = MinMaxInfo.from_address(msg.lParam)
                    limits.max_position.x, limits.max_position.y = x, y
                    limits.max_size.x, limits.max_size.y = width, height
                    ratio = self.devicePixelRatioF()
                    limits.min_track.x = round(self.minimumWidth() * ratio)
                    limits.min_track.y = round(self.minimumHeight() * ratio)
                    return True, 0
        return super().nativeEvent(event_type, message)
