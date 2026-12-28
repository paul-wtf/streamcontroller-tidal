import threading

from gi.repository import Gio, GLib
from loguru import logger

LOOPS = ["None", "Playlist", "Track"]


class OxytidePlayer:
    """
    Follows Oxytide (https://github.com/wildesPepega/oxytide) over MPRIS.

    `on_change` gets the values for a `TidalState`, or None while Oxytide does not run.
    It is called on a thread of its own.
    """

    NAME = "org.mpris.MediaPlayer2.oxytide"
    PATH = "/org/mpris/MediaPlayer2"
    PLAYER = "org.mpris.MediaPlayer2.Player"

    def __init__(self, on_change):
        self._on_change = on_change
        self._proxy = None
        threading.Thread(target=self._run, daemon=True, name="OxytidePlayer").start()

    def _run(self):
        context = GLib.MainContext.new()
        context.push_thread_default()
        try:
            self._proxy = Gio.DBusProxy.new_for_bus_sync(
                Gio.BusType.SESSION, Gio.DBusProxyFlags.DO_NOT_AUTO_START, None, self.NAME, self.PATH, self.PLAYER, None)
        except GLib.Error as exc:
            logger.warning(f"OxytidePlayer: no session bus: {exc.message}")
            return
        self._proxy.connect("g-properties-changed", self._tell)
        self._proxy.connect("notify::g-name-owner", self._tell)
        self._tell()
        GLib.MainLoop.new(context, False).run()

    def _value(self, name, default):
        value = self._proxy.get_cached_property(name)
        return default if value is None else value.unpack()

    def _tell(self, *_):
        if self._proxy.get_name_owner() is None:
            self._on_change(None)
            return
        song = self._value("Metadata", {})
        loop = self._value("LoopStatus", "None")
        self._on_change({
            "connected": True,
            "is_playing": self._value("PlaybackStatus", "Stopped") == "Playing",
            "shuffle": self._value("Shuffle", False),
            "repeat": LOOPS.index(loop) if loop in LOOPS else 0,
            "volume": round(self._value("Volume", 0.0) * 100),
            "track_title": song.get("xesam:title") or None,
            "track_artist": ", ".join(song.get("xesam:artist", [])) or None,
            "track_album": song.get("xesam:album") or None,
            "track_url": song.get("xesam:url") or None,
            "cover_url": song.get("mpris:artUrl") or None,
        })

    def _send(self, method, args):
        self._proxy.call(method, args, Gio.DBusCallFlags.NO_AUTO_START, 5000, None, self._sent, method)

    @staticmethod
    def _sent(proxy, result, method):
        try:
            proxy.call_finish(result)
        except GLib.Error as exc:
            logger.warning(f"OxytidePlayer: {method} failed: {exc.message}")

    def _set(self, name, value):
        self._send("org.freedesktop.DBus.Properties.Set", GLib.Variant("(ssv)", (self.PLAYER, name, value)))

    def toggle(self):
        self._send("PlayPause", None)

    def next_track(self):
        self._send("Next", None)

    def previous_track(self):
        self._send("Previous", None)

    def set_shuffle(self, enabled: bool):
        self._set("Shuffle", GLib.Variant("b", enabled))

    def set_repeat(self, mode: int):
        self._set("LoopStatus", GLib.Variant("s", LOOPS[mode]))

    def set_volume(self, percent: int):
        self._set("Volume", GLib.Variant("d", max(0, min(100, percent)) / 100))
