"""python3 -m unittest discover tests (needs PyGObject and dbus-daemon)."""
import os
import sys
import threading
import time
import unittest

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from backend.TidalBackend import TidalBackend

TidalBackend.WS_URL = "ws://127.0.0.1:9/"

NAME = "org.mpris.MediaPlayer2.oxytide"
PATH = "/org/mpris/MediaPlayer2"
PLAYER = "org.mpris.MediaPlayer2.Player"
XML = f"""<node><interface name="{PLAYER}">
<method name="PlayPause"/><method name="Next"/><method name="Previous"/>
<property name="PlaybackStatus" type="s" access="read"/>
<property name="LoopStatus" type="s" access="readwrite"/>
<property name="Shuffle" type="b" access="readwrite"/>
<property name="Volume" type="d" access="readwrite"/>
<property name="Metadata" type="a{{sv}}" access="read"/>
</interface></node>"""


class FakeOxytide:
    def __init__(self, address):
        flags = Gio.DBusConnectionFlags
        self.bus = Gio.DBusConnection.new_for_address_sync(address, flags.AUTHENTICATION_CLIENT | flags.MESSAGE_BUS_CONNECTION, None, None)
        self.calls = []
        self.values = {
            "PlaybackStatus": GLib.Variant("s", "Playing"),
            "LoopStatus": GLib.Variant("s", "Playlist"),
            "Shuffle": GLib.Variant("b", True),
            "Volume": GLib.Variant("d", 0.29),
            "Metadata": GLib.Variant("a{sv}", {
                "xesam:title": GLib.Variant("s", "Song"),
                "xesam:artist": GLib.Variant("as", ["One", "Two"]),
                "xesam:album": GLib.Variant("s", "Album"),
                "xesam:url": GLib.Variant("s", "https://tidal.com/browse/track/7"),
                "mpris:artUrl": GLib.Variant("s", "https://example.com/cover.jpg"),
            }),
        }
        interface = Gio.DBusNodeInfo.new_for_xml(XML).interfaces[0]
        self.bus.register_object(PATH, interface, self._call, lambda *a: self.values[a[4]], self._set)
        self._own("RequestName", GLib.Variant("(su)", (NAME, 0)))

    def _own(self, method, args):
        self.bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", method, args, None, 0, -1, None)

    def _call(self, _bus, _sender, _path, _interface, method, _args, invocation):
        self.calls.append(method)
        invocation.return_value(None)

    def _set(self, _bus, _sender, _path, _interface, name, value):
        self.put(name, value)
        return True

    def put(self, name, value):
        self.values[name] = value
        self.bus.emit_signal(None, PATH, "org.freedesktop.DBus.Properties", "PropertiesChanged",
                             GLib.Variant("(sa{sv}as)", (PLAYER, {name: value}, [])))

    def quit(self):
        self._own("ReleaseName", GLib.Variant("(s)", (NAME,)))


class OxytideTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dbus = Gio.TestDBus.new(Gio.TestDBusFlags.NONE)
        cls.dbus.up()
        threading.Thread(target=GLib.MainLoop().run, daemon=True).start()
        cls.backend = TidalBackend()

    def setUp(self):
        self.player = FakeOxytide(self.dbus.get_bus_address())
        self.until(lambda state: state.connected and state.track_title == "Song" and state.is_playing)

    def tearDown(self):
        self.tidal(connected=False, is_playing=False, track_title=None)
        self.player.quit()
        self.until(lambda state: not state.connected)

    def until(self, check):
        end = time.monotonic() + 5
        while not check(self.backend.state):
            self.assertLess(time.monotonic(), end, vars(self.backend.state))
            time.sleep(0.01)

    def tidal(self, **values):
        vars(self.backend._tidal).update(values)
        self.backend._notify()

    def test_shows_what_oxytide_plays(self):
        state = self.backend.state
        self.assertEqual((state.track_artist, state.track_album, state.volume, state.shuffle, state.repeat), ("One, Two", "Album", 29, True, 1))
        self.assertEqual((state.track_url, state.cover_url), ("https://tidal.com/browse/track/7", "https://example.com/cover.jpg"))
        told = []
        self.backend.add_callback(told.append)
        self.player.put("PlaybackStatus", GLib.Variant("s", "Paused"))
        self.until(lambda state: not state.is_playing)
        self.backend.remove_callback(told.append)
        self.assertIs(told[-1], self.backend.state)

    def test_a_song_without_a_cover_does_not_keep_the_old_one(self):
        self.player.put("Metadata", GLib.Variant("a{sv}", {"xesam:title": GLib.Variant("s", "Bare")}))
        self.until(lambda state: state.track_title == "Bare")
        state = self.backend.state
        self.assertEqual((state.track_artist, state.cover_url, state.track_url), (None, None, None))

    def test_the_keys_control_oxytide(self):
        self.backend.toggle()
        self.backend.next_track()
        self.backend.previous_track()
        self.until(lambda _: sorted(self.player.calls) == ["Next", "PlayPause", "Previous"])
        self.backend.set_shuffle(False)
        self.backend.set_repeat(2)
        self.until(lambda state: not state.shuffle and state.repeat == 2)
        self.assertEqual(self.player.values["LoopStatus"].unpack(), "Track")

    def test_the_volume_stays_between_nothing_and_everything(self):
        for start, change, end in [(0.29, "volume_up", 34), (0.98, "volume_up", 100), (0.03, "volume_down", 0)]:
            self.player.put("Volume", GLib.Variant("d", start))
            self.until(lambda state: state.volume == round(start * 100))
            getattr(self.backend, change)()
            self.until(lambda state: state.volume == end)

    def test_the_player_that_plays_is_shown(self):
        self.tidal(connected=True, is_playing=True, track_title="Of TIDAL")
        self.assertEqual(self.backend.state.track_title, "Song", "both play: the one that was there stays")
        self.player.put("PlaybackStatus", GLib.Variant("s", "Paused"))
        self.until(lambda state: state.track_title == "Of TIDAL")
        self.tidal(is_playing=False)
        self.assertEqual(self.backend.state.track_title, "Of TIDAL", "nothing plays: the last one stays")
        self.tidal(connected=False)
        self.assertEqual(self.backend.state.track_title, "Song")


if __name__ == "__main__":
    unittest.main()
