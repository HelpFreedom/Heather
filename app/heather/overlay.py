"""Окно поверх всего: прозрачная поверхность layer-shell (слой overlay) с WebKit внутри.

В dwl слой overlay рисуется выше полноэкранных окон (LyrOverlay > LyrFS), поэтому чат виден
даже поверх фильма или игры. Поверхность растянута на весь монитор под баром
(exclusive zone 0 — бар не перекрывается), а клики принимает только там, где что-то нарисовано:
область ввода выставляется из JS (input_rects). Во всплывающем режиме — весь экран: клик мимо
закрывает. Клавиатура:
    всплывающий (веер, чат)  — EXCLUSIVE: печатаешь сразу, Esc закрывает;
    закреплённый чат         — ON_DEMAND: фокус по наведению/клику, как у обычного окна;
    пузырь, скрыто           — NONE.

Только главный поток GTK.
"""

from __future__ import annotations

import json
import logging
from typing import Callable

import cairo
import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("WebKit2", "4.1")
gi.require_version("GtkLayerShell", "0.1")
from gi.repository import Gdk, Gtk, GtkLayerShell, WebKit2  # noqa: E402

from . import config  # noqa: E402

log = logging.getLogger("heather.overlay")

KB = {
    "exclusive": GtkLayerShell.KeyboardMode.EXCLUSIVE,
    "on_demand": GtkLayerShell.KeyboardMode.ON_DEMAND,
    "none": GtkLayerShell.KeyboardMode.NONE,
}


class Overlay:
    def __init__(self, on_message: Callable[[dict], None]):
        self.on_message = on_message
        self.monitor: Gdk.Monitor | None = None
        self.visible = False
        self.keyboard = "none"
        self._ready = False
        self._queue: list[str] = []

        win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        win.set_title("Хизер")
        win.set_decorated(False)
        win.set_app_paintable(True)
        screen = win.get_screen()
        visual = screen.get_rgba_visual()
        if visual is not None:
            win.set_visual(visual)

        GtkLayerShell.init_for_window(win)
        GtkLayerShell.set_namespace(win, "heather")
        GtkLayerShell.set_layer(win, GtkLayerShell.Layer.OVERLAY)
        for edge in (GtkLayerShell.Edge.TOP, GtkLayerShell.Edge.BOTTOM,
                     GtkLayerShell.Edge.LEFT, GtkLayerShell.Edge.RIGHT):
            GtkLayerShell.set_anchor(win, edge, True)
        GtkLayerShell.set_exclusive_zone(win, 0)
        GtkLayerShell.set_keyboard_mode(win, KB["none"])
        win.connect("draw", self._on_draw)
        win.connect("delete-event", lambda *a: True)   # закрыть окно может только демон

        ucm = WebKit2.UserContentManager()
        ucm.connect("script-message-received::heather", self._on_script_message)
        ucm.register_script_message_handler("heather")

        ctx = WebKit2.WebContext.get_default()
        ctx.set_cache_model(WebKit2.CacheModel.DOCUMENT_VIEWER)
        view = WebKit2.WebView.new_with_user_content_manager(ucm)
        st = view.get_settings()
        st.set_allow_file_access_from_file_urls(True)
        st.set_enable_developer_extras(config.DEV)
        st.set_enable_write_console_messages_to_stdout(True)
        st.set_javascript_can_access_clipboard(True)
        st.set_media_playback_requires_user_gesture(False)
        st.set_enable_back_forward_navigation_gestures(False)
        st.set_hardware_acceleration_policy(WebKit2.HardwareAccelerationPolicy.ALWAYS)
        view.set_background_color(Gdk.RGBA(0, 0, 0, 0))
        view.connect("decide-policy", self._on_policy)
        view.connect("context-menu", lambda *a: not config.DEV)   # меню только в тестовом режиме
        view.connect("web-process-terminated", self._on_crash)
        view.connect("load-changed", self._on_load)
        win.add(view)
        self.win, self.view = win, view
        self.load()

    # --- загрузка и мост ---
    def load(self) -> None:
        self._ready = False
        self.view.load_uri((config.UI_DIR / "index.html").as_uri())

    def _on_load(self, _view, event):
        if event == WebKit2.LoadEvent.FINISHED:
            log.debug("интерфейс загружен")

    def _on_crash(self, _view, reason):
        log.error("процесс WebKit упал (%s) — перезагружаю интерфейс", reason)
        self.load()

    def _on_policy(self, _view, decision, kind):
        # окно никуда не уходит со своей страницы; ссылки открывает демон через xdg-open
        if kind == WebKit2.PolicyDecisionType.NAVIGATION_ACTION:
            uri = decision.get_navigation_action().get_request().get_uri()
            if uri.startswith("file://") and uri.endswith("/ui/index.html"):
                return False
            decision.ignore()
            return True
        if kind == WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION:
            decision.ignore()
            return True
        return False

    def _on_script_message(self, _ucm, result):
        try:
            val = result.get_js_value() if hasattr(result, "get_js_value") else result
            msg = json.loads(val.to_string())
        except Exception:
            log.exception("не разобрала сообщение из интерфейса")
            return
        if msg.get("cmd") == "ready":
            self._ready = True
            queued, self._queue = self._queue, []
            for js in queued:
                self._eval(js)
        try:
            self.on_message(msg)
        except Exception:
            log.exception("обработчик команды %s упал", msg.get("cmd"))

    def push(self, obj: dict) -> None:
        js = "window.H && H.receive(%s);" % json.dumps(obj, ensure_ascii=False)
        if not self._ready:          # страница ещё грузится — отдадим после её «ready»
            self._queue.append(js)
            return
        self._eval(js)

    def _eval(self, js: str) -> None:
        if hasattr(self.view, "evaluate_javascript"):
            self.view.evaluate_javascript(js, -1, None, None, None, None, None)
        else:  # старые WebKitGTK
            self.view.run_javascript(js, None, None, None)

    # --- показ ---
    def show_on(self, monitor: Gdk.Monitor | None) -> None:
        if self.visible and monitor is not self.monitor:
            self.win.hide()
            self.visible = False
        self.monitor = monitor
        GtkLayerShell.set_monitor(self.win, monitor)
        if not self.visible:
            self.win.show_all()
            self.visible = True

    def hide(self) -> None:
        if self.visible:
            self.win.hide()
            self.visible = False
        self.set_keyboard("none")

    def set_keyboard(self, mode: str) -> None:
        if mode != self.keyboard:
            self.keyboard = mode
            GtkLayerShell.set_keyboard_mode(self.win, KB[mode])
        if mode != "none" and self.visible:
            self.view.grab_focus()

    def set_input(self, rects: list | None, full: bool) -> None:
        gw = self.win.get_window()
        if gw is None:
            return
        if full:
            alloc = self.win.get_allocation()
            gw.input_shape_combine_region(
                cairo.Region(cairo.RectangleInt(0, 0, max(alloc.width, 1), max(alloc.height, 1))), 0, 0)
            return
        region = cairo.Region()
        for r in rects or []:
            try:
                x, y, w, h = (int(v) for v in r)
            except (TypeError, ValueError):
                continue
            if w > 0 and h > 0:
                region.union(cairo.RectangleInt(x, y, w, h))
        gw.input_shape_combine_region(region, 0, 0)

    def _on_draw(self, _w, cr):
        cr.set_source_rgba(0, 0, 0, 0)
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        return False


class Catcher:
    """Ловушка клика мимо на другом мониторе: прозрачный слой overlay во весь экран (поверх
    бара тоже), без клавиатуры. Нужна, потому что dwl, пока у чата эксклюзивная клавиатура,
    не сообщает по ipc о клике на другом мониторе (focusclient выходит раньше printstatus),
    и всплывающий чат не узнаёт, что пора закрыться. Клик на ловушке до окна под ней
    не доходит — как у любого всплывающего меню."""

    def __init__(self, on_click: Callable[[], None]):
        win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        win.set_decorated(False)
        win.set_app_paintable(True)
        visual = win.get_screen().get_rgba_visual()
        if visual is not None:
            win.set_visual(visual)
        GtkLayerShell.init_for_window(win)
        GtkLayerShell.set_namespace(win, "heather-catcher")
        GtkLayerShell.set_layer(win, GtkLayerShell.Layer.OVERLAY)
        for edge in (GtkLayerShell.Edge.TOP, GtkLayerShell.Edge.BOTTOM,
                     GtkLayerShell.Edge.LEFT, GtkLayerShell.Edge.RIGHT):
            GtkLayerShell.set_anchor(win, edge, True)
        GtkLayerShell.set_exclusive_zone(win, -1)      # и поверх бара этого монитора
        GtkLayerShell.set_keyboard_mode(win, KB["none"])
        win.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK
                       | Gdk.EventMask.TOUCH_MASK)
        win.connect("draw", self._on_draw)
        self.on_click = on_click
        win.connect("button-press-event", lambda *_a: True)
        win.connect("button-release-event", self._on_release)
        win.connect("touch-event", self._on_touch)
        win.connect("delete-event", lambda *a: True)
        self.win = win
        self.monitor = None
        self.visible = False

    def _on_release(self, _w, ev) -> bool:
        log.info("ловушка: отпускание кнопки %s — закрываю всплывающее окно",
                 getattr(ev, "button", "?"))
        self.on_click()
        return True

    def _on_touch(self, _w, ev) -> bool:
        if ev.type == Gdk.EventType.TOUCH_END:
            self.on_click()
        return True

    def show_on(self, monitor) -> None:
        if self.visible and monitor == self.monitor:
            return                                # уже стоит там — не перевешивать (мигание)
        if self.visible:
            self.win.hide()
            self.visible = False
        self.monitor = monitor
        GtkLayerShell.set_monitor(self.win, monitor)
        self.win.show_all()
        self.visible = True

    def hide(self) -> None:
        if self.visible:
            self.win.hide()
            self.visible = False

    def destroy(self) -> None:
        self.hide()
        self.win.destroy()

    @staticmethod
    def _on_draw(_w, cr):
        cr.set_source_rgba(0, 0, 0, 0)
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.paint()
        return False
