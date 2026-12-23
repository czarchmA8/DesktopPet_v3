import sys
import time
import ctypes
from ctypes import wintypes
from typing import Literal

import win32gui, win32con, win32api
from PySide6.QtWidgets import QWidget, QApplication
from PySide6.QtCore import Qt, QTimer, QCoreApplication, QPointF, QRectF
from PySide6.QtGui import QPainter, QPen, QWheelEvent, QMouseEvent, QPaintEvent, QPainterPath, QPainterPathStroker, QCursor

import app.utils_debug as utils_debug
import app.logger as logger
from app import config
from app.ipc import IpcChannel, SharedState
from app.windows_z_order.watcher import WindowsWatcher
from app.windows_z_order.neighbors import ignored_hwnds
from app.desktop.mods_manager import ModsManager
from app.desktop.input_events import InputState, MouseButtonEvent

log = logger.get_logger("overlay_manager")

class TransparentWindow(QWidget):
    def __init__(self, target_hwnd: int, mods_manager: ModsManager, always_on_top: bool=False) -> None:
        super().__init__()
        self.mods_manager: ModsManager = mods_manager
        self.always_on_top: bool = always_on_top

        self.setWindowTitle("TransparentWindow")
        flags = Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool | Qt.WindowType.WindowDoesNotAcceptFocus
        if self.always_on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)

        vx = win32api.GetSystemMetrics(win32con.SM_XVIRTUALSCREEN)
        vy = win32api.GetSystemMetrics(win32con.SM_YVIRTUALSCREEN)
        vw = win32api.GetSystemMetrics(win32con.SM_CXVIRTUALSCREEN)
        vh = win32api.GetSystemMetrics(win32con.SM_CYVIRTUALSCREEN)
        self.setGeometry(vx, vy, vw, vh)
        self.origin_x, self.origin_y = vx, vy

        self.target_hwnd: int = target_hwnd
        self.hwnd_self = int(self.winId())
        ignored_hwnds.add(self.hwnd_self)

        self.draw_commands: list = []

        self.show()
        self._click_through: bool | None = None
        self._set_click_through(True)

    def closeEvent(self, event) -> None:
        ignored_hwnds.discard(self.hwnd_self)
        super().closeEvent(event)

    def _set_click_through(self, enabled: bool) -> None:
        if self._click_through == enabled:
            return
        self._click_through = enabled
        style = win32gui.GetWindowLong(self.hwnd_self, win32con.GWL_EXSTYLE)
        style |= win32con.WS_EX_LAYERED
        if enabled:
            style |= win32con.WS_EX_TRANSPARENT
        else:
            style &= ~win32con.WS_EX_TRANSPARENT
        win32gui.SetWindowLong(self.hwnd_self, win32con.GWL_EXSTYLE, style)

    def update_click_through(self) -> None:
        if QApplication.mouseButtons() != Qt.MouseButton.NoButton:
            return
        pos = QCursor.pos()
        self._set_click_through(self._hit_test(pos.x(), pos.y()) is None)

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.translate(-self.origin_x, -self.origin_y)
        for cmd in self.draw_commands:
            kind = cmd[0]
            if kind == "rect":
                _, x, y, w, h, color, filled, stroke_width, hit_id = cmd
                pen = QPen(color)
                pen.setWidth(stroke_width)
                painter.setPen(pen)
                painter.setBrush(color if filled else Qt.BrushStyle.NoBrush)
                painter.drawRect(x, y, w, h)
            elif kind == "line":
                _, x1, y1, x2, y2, color, width, hit_id = cmd
                painter.setPen(QPen(color, width))
                painter.drawLine(x1, y1, x2, y2)
            elif kind == "text":
                _, x, y, text, color, size = cmd
                painter.setPen(QPen(color))
                font = painter.font()
                font.setPointSize(size)
                painter.setFont(font)
                painter.drawText(x, y, text)
            elif kind == "image":
                _, x, y, w, h, pixmap, opacity, _alpha_image, hit_id = cmd
                painter.setOpacity(opacity)
                if w is not None and h is not None:
                    painter.drawPixmap(x, y, w, h, pixmap)
                elif w is not None:
                    h = round(pixmap.height() * (w / pixmap.width()))
                    painter.drawPixmap(x, y, w, h, pixmap)
                elif h is not None:
                    w = round(pixmap.width() * (h / pixmap.height()))
                    painter.drawPixmap(x, y, w, h, pixmap)
                else:
                    painter.drawPixmap(x, y, pixmap)
                painter.setOpacity(1.0)
            elif kind == "ellipse":
                _, x, y, w, h, color, filled, stroke_width, hit_id = cmd
                pen = QPen(color)
                pen.setWidth(stroke_width)
                painter.setPen(pen)
                painter.setBrush(color if filled else Qt.BrushStyle.NoBrush)
                painter.drawEllipse(x, y, w, h)
            elif kind == "polygon":
                _, polygon, color, filled, stroke_width, hit_id = cmd
                pen = QPen(color)
                pen.setWidth(stroke_width)
                painter.setPen(pen)
                painter.setBrush(color if filled else Qt.BrushStyle.NoBrush)
                painter.drawPolygon(polygon)
            else:
                raise Exception(f"Unknown command \"{cmd}\". This shouldn't have happened!")
        painter.end()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        pos = event.position()
        button_name = event.button().name
        if button_name is None:
            log.warning(f"Unknown mouse button: \"{button_name}\"")
            return
        self.on_mouse_button_event(int(pos.x()) + self.origin_x, int(pos.y()) + self.origin_y, button_name, InputState.pressed)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        pos = event.position()
        button_name = event.button().name
        if button_name is None:
            log.warning(f"Unknown mouse button: \"{button_name}\"")
            return
        self.on_mouse_button_event(int(pos.x()) + self.origin_x, int(pos.y()) + self.origin_y, button_name, InputState.released)

    def wheelEvent(self, event: QWheelEvent) -> None:
        self.mods_manager.mouse_scroll.x += event.angleDelta().x()
        self.mods_manager.mouse_scroll.y += event.angleDelta().y()

        pos = event.position()
        x = int(pos.x()) + self.origin_x
        y = int(pos.y()) + self.origin_y

        hit_id = self._hit_test(x, y)
        if hit_id is not None:
            self.mods_manager.mouse_scroll.hit_id = hit_id

    def on_mouse_button_event(self, x: int, y: int, button: str, button_state: InputState) -> None:
        if button not in self.mods_manager.mouse_events or button_state == InputState.pressed:
            pressed_at = time.time()
        else:
            pressed_at = self.mods_manager.mouse_events[button].pressed_at
        released_at = time.time() if button_state == InputState.released else None

        event = MouseButtonEvent(
            state=button_state,
            x=x,
            y=y,
            pressed_at=pressed_at,
            released_at=released_at,
            hit_id=None,
        )
        self.mods_manager.mouse_events[button] = event

        hit_id = self._hit_test(x, y)
        if hit_id is not None:
            self.mods_manager.mouse_events[button].hit_id = hit_id
            if button_state == InputState.pressed:
                self.mods_manager.select_entity(hit_id)

    def _hit_test(self, x: int, y: int) -> str | None:
        alpha_hit_threshold = 10

        for cmd in reversed(self.draw_commands):
            kind = cmd[0]
            if kind == "rect":
                _, rx, ry, rw, rh, color, filled, stroke_width, hit_id = cmd

                if filled:
                    if not (rx <= x <= rx + rw and ry <= y <= ry + rh):
                        continue
                    if color.alpha() <= alpha_hit_threshold:
                        continue
                    return hit_id
                else:
                    rect_path = QPainterPath()
                    rect_path.addRect(QRectF(rx, ry, rw, rh))

                    stroker = QPainterPathStroker()
                    stroker.setWidth(max(stroke_width, 1))

                    stroke_path = stroker.createStroke(rect_path)
                    if stroke_path.contains(QPointF(x, y)):
                        return hit_id
                    else:
                        continue

            elif kind == "line":
                _, x1, y1, x2, y2, color, width, hit_id = cmd

                if color.alpha() <= alpha_hit_threshold:
                    continue

                line_path = QPainterPath()
                line_path.moveTo(x1, y1)
                line_path.lineTo(x2, y2)

                stroker = QPainterPathStroker()
                stroker.setWidth(max(width, 1))

                stroke_path = stroker.createStroke(line_path)
                if stroke_path.contains(QPointF(x, y)):
                    return hit_id
                else:
                    continue

            elif kind == "image":
                _, ix, iy, iw, ih, pixmap, _opacity, alpha_image, hit_id = cmd
                w = iw if iw is not None else pixmap.width()
                h = ih if ih is not None else pixmap.height()
                if w <= 0 or h <= 0 or not (ix <= x <= ix + w and iy <= y <= iy + h):
                    continue

                img_x = int((x - ix) / w * alpha_image.width())
                img_y = int((y - iy) / h * alpha_image.height())
                img_x = min(max(img_x, 0), alpha_image.width() - 1)
                img_y = min(max(img_y, 0), alpha_image.height() - 1)

                if alpha_image.pixelColor(img_x, img_y).alpha() > alpha_hit_threshold:
                    return hit_id
                else:
                    continue

            elif kind == "ellipse":
                _, ex, ey, ew, eh, color, filled, stroke_width, hit_id = cmd

                if color.alpha() <= alpha_hit_threshold:
                    continue

                if filled:
                    # Inside the ellipse: ((x - cx) / rx)^2 + ((y - cy) / ry)^2 <= 1 (ew, eh > 0 is guaranteed by draw_ellipse)
                    rx, ry = ew / 2, eh / 2
                    dx, dy = (x - (ex + rx)) / rx, (y - (ey + ry)) / ry
                    if dx * dx + dy * dy <= 1:
                        return hit_id
                    continue

                half = max(stroke_width, 1) / 2
                if not (ex - half <= x <= ex + ew + half and ey - half <= y <= ey + eh + half):
                    continue

                ellipse_path = QPainterPath()
                ellipse_path.addEllipse(QRectF(ex, ey, ew, eh))

                stroker = QPainterPathStroker()
                stroker.setWidth(max(stroke_width, 1))

                if stroker.createStroke(ellipse_path).contains(QPointF(x, y)):
                    return hit_id
                else:
                    continue

            elif kind == "polygon":
                _, polygon, color, filled, stroke_width, hit_id = cmd

                if color.alpha() <= alpha_hit_threshold:
                    continue

                point = QPointF(x, y)
                half = max(stroke_width, 1) / 2
                if not polygon.boundingRect().adjusted(-half, -half, half, half).contains(point):
                    continue

                if filled:
                    if polygon.containsPoint(point, Qt.FillRule.OddEvenFill):
                        return hit_id
                    continue

                polygon_path = QPainterPath()
                polygon_path.addPolygon(polygon)
                polygon_path.closeSubpath()

                stroker = QPainterPathStroker()
                stroker.setWidth(max(stroke_width, 1))

                if stroker.createStroke(polygon_path).contains(point):
                    return hit_id
                else:
                    continue

        return None

class OverlayManager(QApplication):
    def __init__(self, conn, shared_data: SharedState) -> None:
        super().__init__(sys.argv)

        self.ipc = IpcChannel(conn, "IPC", "DASHBOARD", log)
        self.shared_data: SharedState = shared_data

        self.watcher: WindowsWatcher = WindowsWatcher()
        self.watcher.start()
        self.transparent_windows: dict[int | Literal["top"], TransparentWindow] = {}
        self.draw_commands: dict[int | Literal["top"], list] = {} # "hwnd": [["draw_rect"...], ["draw_image"...]...]

        self.mods_manager = ModsManager(conn, shared_data, self)

        self.transparent_windows["top"] = TransparentWindow(0, self.mods_manager, always_on_top=True)

        # Initialization of the Windows API function to bulk update the z-order of multiple windows in a single operation.
        self.user32 = ctypes.windll.user32
        HDWP = wintypes.HANDLE
        self.user32.BeginDeferWindowPos.argtypes = [ctypes.c_int]
        self.user32.BeginDeferWindowPos.restype = HDWP
        self.user32.DeferWindowPos.argtypes = [HDWP, wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
        self.user32.DeferWindowPos.restype = HDWP
        self.user32.EndDeferWindowPos.argtypes = [HDWP]
        self.user32.EndDeferWindowPos.restype = wintypes.BOOL

        # Debugowanie
        self.process_timer = utils_debug.NamedStopwatch(update_rate_sec=1)

        # Timer / dt
        self.refresh_timer = QTimer(self)
        self.refresh_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.refresh_timer.timeout.connect(self.tick)
        self.refresh_timer.start(1000 // self.shared_data.settings["FPS"])
        self._last_tick_time = time.perf_counter()
        self.dt: float = 0.0

        self.mods_manager.run_mods()

    def tick(self) -> None:
        self.shared_data.pull()
        self.process_timer.start("tick")
        # --- Obliczenie Delta Time ---
        now = time.perf_counter()
        self.dt = now - self._last_tick_time
        self._last_tick_time = now

        self.process_timer.start("check IPC")
        self._handle_ipc_commands()
        self.process_timer.stop("check IPC")

        self.watcher.clear_cache()

        self.process_timer.start("entities tick")
        self.draw_commands.clear()
        self.mods_manager.tick()
        self.process_timer.stop("entities tick")

        self.process_timer.start("update z-order")
        # Creating and updating z-order `TransparentWindow`
        moves: list[tuple[int, int]] = [] # (overlay hwnd, insert after)
        for hwnd in self.draw_commands:
            if not isinstance(hwnd, int):
                continue
            if hwnd not in self.transparent_windows:
                self.transparent_windows[hwnd] = TransparentWindow(hwnd, self.mods_manager)
                title = self.watcher.get_window_title(hwnd)
                log.debug(f'A new layer has been created on the window {hwnd} ({title})')
            if not self.watcher.window_exists(hwnd):
                continue
            overlay = self.transparent_windows[hwnd].hwnd_self
            try:
                above = self.watcher.get_window_above(hwnd)
                if above != overlay:
                    moves.append((overlay, self._insert_after(hwnd, overlay, above)))
            except win32gui.error:
                continue
        self._move_overlays(moves)

        # Deleting a `TransparentWindow` if the window assigned to it does not exist
        for hwnd in list(self.transparent_windows):
            if not isinstance(hwnd, int):
                continue
            if hwnd not in self.draw_commands:
                title = self.watcher.get_window_title(hwnd)
                log.debug(f'Removed layer assigned to hwnd {hwnd} ({title})')
                self.transparent_windows[hwnd].close()
                del self.transparent_windows[hwnd]
        self.process_timer.stop("update z-order")

        self.process_timer.start("windows paint_tick")
        for key, window in self.transparent_windows.items():
            commands = self.draw_commands.get(key, []) # empty list clears what was drawn last frame
            if commands != window.draw_commands:
                window.draw_commands = commands
                window.repaint()
            window.update_click_through()
        self.process_timer.stop("windows paint_tick")

        self.process_timer.stop("tick")

    @staticmethod
    def _is_topmost(hwnd: int) -> bool:
        return bool(win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE) & win32con.WS_EX_TOPMOST)

    def _insert_after(self, target: int, overlay: int, above: int | None) -> int:
        """`hWndInsertAfter` that puts `overlay` directly above `target`. An overlay of a normal window
        must not be inserted after an always-on-top one, because it could become always-on-top too."""
        if self._is_topmost(target):
            return above or win32con.HWND_TOPMOST
        if above and not self._is_topmost(above):
            return above
        return win32con.HWND_NOTOPMOST if self._is_topmost(overlay) else win32con.HWND_TOP

    def _move_overlays(self, moves: list[tuple[int, int]]) -> None:
        """Changes the z-order of all overlays in one operation."""
        if not moves:
            return
        flags = win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE
        hdwp = self.user32.BeginDeferWindowPos(len(moves))
        for overlay, insert_after in moves:
            if not hdwp:
                break
            hdwp = self.user32.DeferWindowPos(hdwp, overlay, insert_after, 0, 0, 0, 0, flags)
        if not hdwp or not self.user32.EndDeferWindowPos(hdwp):
            log.warning("Failed to update the z-order of the overlays")

    def _handle_ipc_commands(self) -> None:
        """Checks messages from other processes"""
        for cmd in self.ipc.receive():
            if cmd[0] == "close_app":
                self.watcher.stop()
                QCoreApplication.quit()
            elif cmd[0] == "spawn_entity": # [mod_id, entity_id]
                self.mods_manager.spawn_entity(cmd[1], cmd[2])
            elif cmd[0] == "kill_entity": # [instance_id]
                self.mods_manager.kill_entity(cmd[1])
            elif cmd[0] == "show_entity": # [instance_id]
                self.mods_manager.show_entity(cmd[1])
            elif cmd[0] == "hide_entity": # [instance_id]
                self.mods_manager.hide_entity(cmd[1])
            elif cmd[0] == "teleport_entity": # [instance_id]
                self.mods_manager.teleport_entity(cmd[1])
            elif cmd[0] == "kill_all_entities":
                self.mods_manager.kill_all_entities()
            elif cmd[0] == "show_all_entities":
                self.mods_manager.show_all_entities()
            elif cmd[0] == "hide_all_entities":
                self.mods_manager.hide_all_entities()
            else:
                self.ipc.unknown(cmd)

def run_app(conn, shared_data: SharedState, log_queue):
    logger.init_child(log_queue)
    log.info("Starting the DESKTOP process...")
    app = OverlayManager(conn, shared_data)
    QApplication.setApplicationName(f"{config.APP_NAME} - {log.name}")
    QApplication.setApplicationVersion(config.APP_VERSION)
    sys.exit(app.exec())
