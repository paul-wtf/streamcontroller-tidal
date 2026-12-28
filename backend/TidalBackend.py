import asyncio
import json
import threading
import hashlib
import os
import tempfile
import subprocess
import time

import requests
from loguru import logger

from backend.OxytidePlayer import OxytidePlayer

try:
    import websockets
except ImportError:
    websockets = None


class TidalState:
    def __init__(self):
        self.is_playing: bool = False
        self.shuffle: bool = False
        self.repeat: int = 0          # 0=off, 1=all, 2=one
        self.track_title: str | None = None
        self.track_artist: str | None = None
        self.track_album: str | None = None
        self.cover_url: str | None = None
        self.track_url: str | None = None
        self.volume: int = 0
        self.connected: bool = False


class TidalBackend:
    """
    Verwaltet die WebSocket-Verbindung zum TidaLuna-Plugin TidalAPI
    und folgt daneben Oxytide über MPRIS (OxytidePlayer).
    Endpoint: ws://127.0.0.1:24123/

    Gemeinsame Instanz für alle Actions, die über Callbacks über
    Statusänderungen informiert werden.
    """

    WS_URL = "ws://127.0.0.1:24123/"
    LINKHOP_URL = "https://linkhop.paul.wtf/api/v1/convert"
    RECONNECT_DELAY = 5
    # Felder, die _handle_message tatsaechlich auswertet. Wir abonnieren nur
    # diese, damit der Server nicht dauerhaft die komplette playQueue
    # mitstreamt (~490 KB/Nachricht, ~31 Mbit/s).
    SUBSCRIBE_FIELDS = [
        "playing", "shuffle", "repeatMode",
        "track", "artist", "album", "volume", "coverUrl",
    ]

    def __init__(self):
        self._tidal = TidalState()
        self._oxytide = TidalState()
        self.state = self._tidal
        self._callbacks: list = []
        self._callbacks_lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ws = None
        self._cover_cache_dir = os.path.join(tempfile.gettempdir(), "streamcontroller_tidal_covers")
        os.makedirs(self._cover_cache_dir, exist_ok=True)

        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="TidalBackendWS")
        self._thread.start()
        self._oxytide_player = OxytidePlayer(self._apply_oxytide)

    # ------------------------------------------------------------------ #
    # WebSocket-Thread                                                     #
    # ------------------------------------------------------------------ #

    def _run_loop(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._ws_loop())

    async def _ws_loop(self):
        while True:
            try:
                async with websockets.connect(self.WS_URL, ping_interval=20) as ws:
                    self._ws = ws
                    self._tidal.connected = True
                    logger.info("TidalBackend: WebSocket verbunden")
                    await ws.send(json.dumps({
                        "action": "subscribe",
                        "all": False,
                        "fields": self.SUBSCRIBE_FIELDS,
                    }))
                    await ws.send(json.dumps({"action": "getPlayer"}))
                    self._notify()

                    async for raw in ws:
                        try:
                            data = json.loads(raw)
                        except json.JSONDecodeError:
                            logger.warning(f"TidalBackend: Ungültige JSON-Nachricht: {raw!r}")
                            continue
                        if isinstance(data, dict):
                            self._handle_message(data)

            except Exception as exc:
                logger.warning(f"TidalBackend: Verbindungsfehler – {exc}")
            finally:
                self._ws = None
                self._tidal.connected = False
                self._notify()

            await asyncio.sleep(self.RECONNECT_DELAY)

    # ------------------------------------------------------------------ #
    # Nachrichtenverarbeitung                                              #
    # ------------------------------------------------------------------ #

    def _handle_message(self, data: dict):
        if data.get("type") == "ok" and data.get("action") == "getPlayer":
            self._apply_fields(self._player_to_fields(data.get("data") or {}))
        elif data.get("type") == "update" and "field" in data:
            self._apply_fields({data["field"]: data.get("value")})

    @staticmethod
    def _player_to_fields(player: dict) -> dict:
        item = player.get("item") or {}
        artists = item.get("artists") or []
        fields = {
            "playing": player.get("is_playing"),
            "shuffle": player.get("shuffle_state"),
            "repeatMode": player.get("repeat_mode"),
            "volume": player.get("volume"),
            "track": {"title": item.get("name"), "url": item.get("url")},
            "artist": artists[0] if artists else None,
            "album": item.get("album"),
            "coverUrl": item.get("cover"),
        }
        return {k: v for k, v in fields.items() if v is not None}

    def _apply_fields(self, f: dict):
        state = self._tidal
        changed = False

        # Wiedergabestatus: f["playing"] ist ein boolean
        if "playing" in f:
            playing = bool(f["playing"])
            if state.is_playing != playing:
                state.is_playing = playing
                changed = True

        # Shuffle
        if "shuffle" in f:
            shuffle = bool(f["shuffle"])
            if state.shuffle != shuffle:
                state.shuffle = shuffle
                changed = True

        # Repeat-Modus: 0=off, 1=all, 2=one
        if "repeatMode" in f:
            try:
                mode = int(f["repeatMode"])
            except (ValueError, TypeError):
                mode = 0
            if state.repeat != mode:
                state.repeat = mode
                changed = True

        # Track-Titel: f["track"]["title"]
        track = f.get("track") or {}
        if track.get("title"):
            if state.track_title != track["title"]:
                state.track_title = track["title"]
                changed = True

        # Künstler: f["artist"]["name"]
        artist_obj = f.get("artist") or {}
        artist_name = artist_obj.get("name") or track.get("artist", {}).get("name")
        if artist_name and state.track_artist != artist_name:
            state.track_artist = artist_name
            changed = True

        # Album-Titel: f["album"]["title"]
        album_obj = f.get("album") or {}
        album_title = album_obj.get("title") or track.get("album", {}).get("title")
        if album_title and state.track_album != album_title:
            state.track_album = album_title
            changed = True

        # Lautstärke
        if "volume" in f:
            try:
                vol = int(f["volume"])
            except (ValueError, TypeError):
                vol = 0
            if state.volume != vol:
                state.volume = vol
                changed = True

        # Cover-URL: direkt in f["coverUrl"]
        cover_url = f.get("coverUrl")
        if cover_url and state.cover_url != cover_url:
            state.cover_url = cover_url
            changed = True

        # Track-URL: f["track"]["url"]
        track_url = track.get("url")
        if track_url and state.track_url != track_url:
            state.track_url = track_url
            changed = True

        if changed:
            self._notify()

    def _apply_oxytide(self, values: dict | None):
        new = {**vars(TidalState()), **(values or {})}
        if vars(self._oxytide) != new:
            vars(self._oxytide).update(new)
            self._notify()

    def _choose(self):
        # The player that plays. If that is both or neither, the one shown so far, as long as it runs.
        players = sorted((self._oxytide, self._tidal), key=lambda player: player is not self.state)
        running = [player for player in players if player.connected]
        self.state = next((player for player in running if player.is_playing), running[0] if running else self._tidal)

    def _controls_oxytide(self) -> bool:
        return self.state is self._oxytide

    # ------------------------------------------------------------------ #
    # Aktionen senden                                                      #
    # ------------------------------------------------------------------ #

    def send(self, payload: dict):
        if self._ws is None or self._loop is None:
            logger.warning("TidalBackend: Nicht verbunden – Aktion wird ignoriert")
            return
        asyncio.run_coroutine_threadsafe(
            self._send_async(json.dumps(payload)),
            self._loop,
        )

    async def _send_async(self, message: str):
        try:
            await self._ws.send(message)
        except Exception as exc:
            logger.error(f"TidalBackend: Sendefehler – {exc}")

    def toggle(self):
        if self._controls_oxytide():
            self._oxytide_player.toggle()
            return
        self.send({"action": "toggle"})

    def next_track(self):
        if self._controls_oxytide():
            self._oxytide_player.next_track()
            return
        self.send({"action": "next"})

    def previous_track(self):
        if self._controls_oxytide():
            self._oxytide_player.previous_track()
            return
        self.send({"action": "previous"})

    def set_shuffle(self, enabled: bool):
        if self._controls_oxytide():
            self._oxytide_player.set_shuffle(enabled)
            return
        self.send({"action": "setShuffleMode", "shuffle": enabled})

    def set_repeat(self, mode: int):
        if self._controls_oxytide():
            self._oxytide_player.set_repeat(mode)
            return
        self.send({"action": "setRepeatMode", "mode": mode})

    def volume_up(self):
        if self._controls_oxytide():
            self._oxytide_player.set_volume(self.state.volume + 5)
            return
        self._http_post("volume", {"volume": "+5"})

    def volume_down(self):
        if self._controls_oxytide():
            self._oxytide_player.set_volume(self.state.volume - 5)
            return
        self._http_post("volume", {"volume": "-5"})

    def _http_post(self, endpoint: str, body: dict):
        """Sendet einen HTTP-POST an die TidaLuna-API (http://localhost:24123/<endpoint>)."""
        threading.Thread(target=self._http_post_sync, args=(endpoint, body), daemon=True).start()

    def _http_post_sync(self, endpoint: str, body: dict):
        try:
            requests.post(f"http://127.0.0.1:24123/{endpoint}", json=body, timeout=5)
        except Exception as exc:
            logger.warning(f"TidalBackend: HTTP-POST /{endpoint} fehlgeschlagen – {exc}")

    # ------------------------------------------------------------------ #
    # Cover-Art                                                            #
    # ------------------------------------------------------------------ #

    def get_cover_art_path(self) -> str | None:
        url = self.state.cover_url
        if not url:
            return None
        ext = url.split(".")[-1].split("?")[0].lower()
        if ext not in ("jpg", "jpeg", "png", "webp"):
            ext = "jpg"
        fname = hashlib.md5(url.encode()).hexdigest() + "." + ext
        fpath = os.path.join(self._cover_cache_dir, fname)
        if not os.path.exists(fpath):
            try:
                resp = requests.get(url, timeout=10)
                resp.raise_for_status()
                with tempfile.NamedTemporaryFile(dir=self._cover_cache_dir, delete=False) as f:
                    f.write(resp.content)
                os.replace(f.name, fpath)
            except Exception as exc:
                logger.warning(f"TidalBackend: Cover-Art konnte nicht heruntergeladen werden – {exc}")
                return None
        return fpath

    # ------------------------------------------------------------------ #
    # linkhop – plattformübergreifende Links                              #
    # ------------------------------------------------------------------ #

    # linkhop-Service-IDs. linkhop kennt kein reines YouTube – 'youtube'
    # wird über den YouTube-Music-Link abgebildet und dessen URL
    # (music.youtube.com/watch?v=...) auf www.youtube.com umgeschrieben.
    PLATFORM_KEYS = {
        "tidal":   "tidal",
        "spotify": "spotify",
        "ytmusic": "youtube_music",
        "youtube": "youtube_music",
    }

    def get_platform_link(self, platform: str) -> str | None:
        """
        Gibt den Musik-Link für die angegebene Plattform zurück.
        platform: 'tidal' | 'spotify' | 'ytmusic' | 'youtube'
        """
        url = self.state.track_url
        if not url:
            logger.warning("TidalBackend: Kein aktueller Track-URL bekannt")
            return None
        try:
            resp = requests.get(
                self.LINKHOP_URL,
                params={"url": url},
                timeout=10,
            )
            resp.raise_for_status()
            data = resp.json()
            key = self.PLATFORM_KEYS.get(platform, platform)

            # Der Quelldienst taucht nicht in 'targets' auf, sondern nur
            # als kanonische URL in 'source'.
            source = data.get("source", {})
            if source.get("service") == key:
                link = source.get("url")
            else:
                entry = data.get("targets", {}).get(key)
                if not entry or entry.get("status") not in ("ok", "ok_low"):
                    logger.warning(f"TidalBackend: Plattform '{platform}' nicht in linkhop-Antwort gefunden")
                    return None
                link = entry.get("url")

            if link and platform == "youtube":
                link = link.replace("music.youtube.com", "www.youtube.com")
            return link
        except Exception as exc:
            logger.error(f"TidalBackend: linkhop-Fehler – {exc}")
            return None

    # ------------------------------------------------------------------ #
    # Clipboard                                                            #
    # ------------------------------------------------------------------ #

    @staticmethod
    def copy_to_clipboard(text: str):
        try:
            subprocess.run(["xclip", "-selection", "clipboard"], input=text.encode(), check=True, timeout=5)
            return
        except (FileNotFoundError, subprocess.CalledProcessError):
            pass
        try:
            subprocess.run(["xsel", "--clipboard", "--input"], input=text.encode(), check=True, timeout=5)
            return
        except (FileNotFoundError, subprocess.CalledProcessError):
            pass
        try:
            subprocess.run(["wl-copy"], input=text.encode(), check=True, timeout=5)
            return
        except (FileNotFoundError, subprocess.CalledProcessError):
            pass
        logger.error("TidalBackend: Kein Clipboard-Tool gefunden (xclip / xsel / wl-copy)")

    # ------------------------------------------------------------------ #
    # Callback-Verwaltung                                                  #
    # ------------------------------------------------------------------ #

    def add_callback(self, cb):
        with self._callbacks_lock:
            if cb not in self._callbacks:
                self._callbacks.append(cb)

    def remove_callback(self, cb):
        with self._callbacks_lock:
            try:
                self._callbacks.remove(cb)
            except ValueError:
                pass

    def _notify(self):
        with self._callbacks_lock:
            self._choose()
            cbs = list(self._callbacks)
        for cb in cbs:
            try:
                cb(self.state)
            except Exception as exc:
                logger.error(f"TidalBackend: Callback-Fehler – {exc}")
