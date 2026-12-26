"""Скрепка на ПК. Подмена сеансовой шины исключает открытие окон на рабочем столе."""
import unittest
from unittest.mock import Mock, patch

from gi.repository import Gio, GLib

from heather import file_chooser
from heather.ui import UI


class FileChooserTest(unittest.TestCase):
    def setUp(self):
        self.bus = Mock()
        self.bus.get_unique_name.return_value = ":1.23"
        self.bus.signal_subscribe.return_value = 12
        self.enterContext(patch.object(Gio, "bus_get_sync", return_value=self.bus))
        self.watch = self.enterContext(patch.object(Gio, "bus_watch_name_on_connection", return_value=34))
        self.unwatch = self.enterContext(patch.object(Gio, "bus_unwatch_name"))
        self.ui = UI.__new__(UI)
        self.ui.core = Mock()
        self.ui.music = Mock()
        self.ui.view = "chat"
        self.ui.pinned = False
        self.ui._picking_files = False
        self.ui._hide_timer = 0
        self.ui.monitor_name = "DP-1"
        self.ui.outputs = [{"name": "DP-1", "active": True}]
        self.ui.catchers = {}
        self.ui.overlay = Mock(visible=False)
        self.ui._gdk_monitor = lambda name: name

    def pick(self):
        self.ui._on_js({"cmd": "attach_pick", "token": "attach1"})
        self.ui.overlay.hide.assert_called_once()
        self.assertEqual(self.ui.view, "hidden")
        destination, path, interface, method, args, *_, self.opened = self.bus.call.call_args.args
        self.assertEqual(destination, "org.freedesktop.portal.Desktop")
        self.assertEqual(path, "/org/freedesktop/portal/desktop")
        self.assertEqual((interface, method), ("org.freedesktop.portal.FileChooser", "OpenFile"))
        _, _, options = args.unpack()
        self.assertIs(options["multiple"], True)
        self.path = path + "/request/1_23/" + options["handle_token"]
        signal = self.bus.signal_subscribe.call_args.args
        self.assertEqual(signal[:4], (destination, "org.freedesktop.portal.Request", "Response", self.path))
        self.respond = signal[-1]
        self.bus.call_finish.return_value = GLib.Variant("(o)", (self.path,))

    def response(self, status, uris=None):
        fields = {} if uris is None else {"uris": GLib.Variant("as", uris)}
        self.respond(self.bus, "", self.path, "", "", GLib.Variant("(ua{sv})", (status, fields)))

    def test_multiple_files_pinned_and_double_click(self):
        self.ui.pinned = True
        self.pick()
        self.ui._pick_files("second")
        self.bus.call.assert_called_once()
        self.opened(self.bus, None)
        self.response(0, ["file:///tmp/%D1%8F%20%231.png", "file:///tmp/b%25.txt"])
        self.ui.core.on_ui.assert_called_with({"cmd": "attach_paths", "token": "attach1",
                                                "paths": ["/tmp/я #1.png", "/tmp/b%.txt"]})
        self.ui.overlay.set_keyboard.assert_called_with("on_demand")
        self.assertEqual(self.ui.view, "chat")
        self.assertFalse(self.ui._picking_files)
        self.bus.signal_unsubscribe.assert_called_once_with(12)
        self.unwatch.assert_called_once_with(34)

    def test_yazi_q_before_open_reply_and_monitor_change(self):
        self.pick()
        self.ui.outputs = [{"name": "eDP-1", "active": True}]
        self.response(2, [])
        self.opened(self.bus, None)
        self.watch.assert_not_called()
        self.ui.overlay.show_on.assert_called_once_with("eDP-1")
        self.ui.overlay.set_keyboard.assert_called_with("exclusive")
        self.ui.overlay.push.assert_called_with({"type": "attachment", "token": "attach1", "att": None, "error": ""})

    def test_cancel(self):
        self.pick()
        self.opened(self.bus, None)
        self.response(1)
        self.assertFalse(self.ui.overlay.push.call_args.args[0]["error"])
        self.assertEqual(self.ui.view, "chat")

    def test_refuse_remote_path(self):
        self.pick()
        self.opened(self.bus, None)
        self.response(0, ["file://elsewhere/tmp/data"])
        self.assertIn("локальные", self.ui.overlay.push.call_args.args[0]["error"])

    def test_portal_crash_returns_focus_and_ignores_late_reply(self):
        self.pick()
        self.opened(self.bus, None)
        self.watch.call_args.args[-1](self.bus, "org.freedesktop.portal.Desktop")
        self.response(0, ["file:///tmp/late"])
        self.ui.overlay.show_on.assert_called_once()
        self.assertTrue(self.ui.overlay.push.call_args.args[0]["error"])
        self.assertEqual(self.ui.view, "chat")

    def test_portal_unavailable(self):
        self.pick()
        self.bus.call_finish.side_effect = GLib.Error("not available")
        with self.assertLogs(file_chooser.log, level="WARNING"):
            self.opened(self.bus, None)
        self.assertEqual(self.ui.view, "chat")
        self.assertTrue(self.ui.overlay.push.call_args.args[0]["error"])
        self.assertFalse(self.ui._picking_files)
