"""A radio station: an AI queues songs and notes, Spotify plays them in order."""

import asyncio
import re
import threading
import time
import unicodedata
from collections import deque
from dataclasses import dataclass
from typing import Optional, Protocol

import spotipy
from spotipy import SpotifyException

from .spotify_api import Client, StoredTokenAuth

LOW_QUEUE = 2
POLL_SECONDS = 15
# Spotify can keep reporting the previous song for a moment after a play request.
START_GRACE_SECONDS = 8
END_MARGIN_MS = 3000


@dataclass
class Track:
    uri: str
    title: str
    artists: list[str]
    album: str
    art_url: Optional[str]
    url: str
    duration_ms: int


@dataclass
class Playback:
    uri: str
    title: str
    is_playing: bool
    progress_ms: int


@dataclass
class Segment:
    artist: str
    title: str
    note: str
    track: Track


class Player(Protocol):
    def find(self, artists: list[str], titles: list[str]) -> Optional[Track]: ...
    def play(self, track: Track) -> None: ...
    def pause(self) -> None: ...
    def resume(self) -> None: ...
    def seek(self, ms: int) -> None: ...
    def playback(self) -> Optional[Playback]: ...


def simplify(text: str) -> str:
    """Reduce a title or name to what should match across releases."""
    text = unicodedata.normalize("NFKD", text.casefold()).replace("&", "and")
    base = re.sub(r"\(.*?\)|\[.*?\]|\s-\s.*", "", text)
    return "".join(c for c in base if c.isalnum()) or "".join(
        c for c in text if c.isalnum()
    )


def pick_match(
    items: list[dict], artists: list[str], titles: list[str]
) -> Optional[dict]:
    """Return the result that is really the requested song, or None.

    artists and titles are spellings of one artist and one title. Spotify may write
    the two in different scripts, so any artist spelling can go with any title spelling.
    """
    wanted_artists = [simplify(artist) for artist in artists]
    wanted_titles = {simplify(title) for title in titles}
    exact_titles = {title.casefold() for title in titles}
    matches = [
        item
        for item in items
        if item
        and item.get("is_playable", True)
        and simplify(item["name"]) in wanted_titles
        and any(
            wanted in simplify(a["name"]) or simplify(a["name"]) in wanted
            for a in item["artists"]
            for wanted in wanted_artists
        )
    ]
    # Prefer the exact title, so a request for the original skips remixes.
    return min(
        matches,
        key=lambda item: item["name"].casefold() not in exact_titles,
        default=None,
    )


class SpotifyPlayer:
    """Plays through the browser tab when it is connected, or any open Spotify app."""

    def __init__(self, client: Client):
        self.auth = StoredTokenAuth(client)
        # Without retries=0, Spotipy sleeps through rate limits and blocks the station.
        self.sp = spotipy.Spotify(
            auth_manager=self.auth, requests_timeout=10, retries=0, status_retries=0
        )
        self.browser_device: Optional[str] = None
        self._lock = threading.Lock()

    def token(self) -> str:
        with self._lock:
            return self.auth.get_access_token()

    def find(self, artists: list[str], titles: list[str]) -> Optional[Track]:
        spellings = [
            (title.replace('"', ""), artist.replace('"', ""))
            for title in titles
            for artist in artists
        ]
        for query in (
            query
            for title, artist in spellings
            for query in (f'track:"{title}" artist:"{artist}"', f"{title} {artist}")
        ):
            with self._lock:
                results = self.sp.search(query, limit=10, type="track")
            if item := pick_match(results["tracks"]["items"], artists, titles):
                images = item["album"].get("images")
                return Track(
                    uri=item["uri"],
                    title=item["name"],
                    artists=[a["name"] for a in item["artists"]],
                    album=item["album"]["name"],
                    art_url=images[0]["url"] if images else None,
                    url=item["external_urls"]["spotify"],
                    duration_ms=item["duration_ms"],
                )
        return None

    def play(self, track: Track) -> None:
        with self._lock:
            device = self._device()
            self.sp.start_playback(device_id=device, uris=[track.uri])
            # Repeat would loop the song and the station would never move on.
            self.sp.repeat("off", device_id=device)

    def pause(self) -> None:
        with self._lock:
            state = self.sp.current_playback()
            if state and state["is_playing"]:
                self.sp.pause_playback()

    def resume(self) -> None:
        with self._lock:
            self.sp.start_playback(device_id=self._device())

    def seek(self, ms: int) -> None:
        with self._lock:
            self.sp.seek_track(ms)

    def playback(self) -> Optional[Playback]:
        with self._lock:
            state = self.sp.current_playback()
        if not state or not state.get("item"):
            return None
        return Playback(
            uri=state["item"]["uri"],
            title=state["item"]["name"],
            is_playing=state["is_playing"],
            progress_ms=state["progress_ms"] or 0,
        )

    def _device(self) -> str:
        if self.browser_device:
            return self.browser_device
        devices = [d for d in self.sp.devices()["devices"] if d["id"]]
        if not devices:
            raise ConnectionError("Nothing to play on. Press Play in this tab, or open Spotify.")
        return next((d for d in devices if d["is_active"]), devices[0])["id"]


class Station:
    """Keeps the show running. `status` is one of:

    off      no show has been started
    waiting  the show needs songs
    playing
    paused
    away     Spotify is playing something else, so the station has let go
    """

    def __init__(self, player: Player):
        self.player = player
        self.show: Optional[str] = None
        self.dj = ""
        self.status = "off"
        self.error: Optional[str] = None
        self.current: Optional[Segment] = None
        self.upcoming: deque[Segment] = deque()
        self.played: deque[Segment] = deque(maxlen=20)
        self.messages: list[str] = []
        self.chat: list[dict] = []
        self.dj_waiting = 0
        self._progress_ms = 0
        self._progress_at = 0.0
        self._started_at = 0.0
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._dj_wake = asyncio.Event()

    def progress_ms(self) -> int:
        if not self.current:
            return 0
        elapsed = time.monotonic() - self._progress_at if self.status == "playing" else 0
        return min(
            int(self._progress_ms + elapsed * 1000), self.current.track.duration_ms
        )

    async def start_show(self, name: str, dj: str) -> None:
        async with self._lock:
            if self.current and self.status == "playing":
                await asyncio.to_thread(self.player.pause)
            self.show, self.dj, self.status = name, dj, "waiting"
            self.error = self.current = None
            self.upcoming.clear()
            self.played.clear()
            self.messages.clear()
            self.chat.clear()

    async def queue(self, songs: list[dict], replace: bool = False) -> list[dict]:
        """Look up and queue songs. Returns the ones that were not found."""
        segments, missing = [], []
        for song in songs:
            track = await asyncio.to_thread(
                self.player.find,
                [a for a in (song["artist"], song.get("alt_artist")) if a],
                [t for t in (song["title"], song.get("alt_title")) if t],
            )
            if track:
                segments.append(
                    Segment(song["artist"], song["title"], song["note"], track)
                )
            else:
                missing.append({"artist": song["artist"], "title": song["title"]})
        async with self._lock:
            if not self.show:
                raise ValueError("Start a show first.")
            if replace and segments:
                self.upcoming.clear()
            self.upcoming.extend(segments)
        self._wake.set()
        return missing

    async def skip(self) -> None:
        async with self._lock:
            if self.current:
                self.messages.append(
                    f"The listener skipped {self.current.artist} - {self.current.title}."
                )
                await self._next()
            elif self.upcoming:
                self.upcoming.popleft()
        self._wake.set()
        self._dj_wake.set()

    async def pause(self) -> None:
        async with self._lock:
            if self.status == "playing":
                await asyncio.to_thread(self.player.pause)
                self._progress_ms = self.progress_ms()
                self.status = "paused"

    async def resume(self) -> None:
        async with self._lock:
            if self.status == "paused":
                await asyncio.to_thread(self.player.resume)
                self._mark_progress(self._progress_ms)
                self._started_at = time.monotonic()
            elif self.status == "away":
                await self._play(self.current)
        self._wake.set()

    async def seek(self, ms: int) -> None:
        async with self._lock:
            if self.status not in ("playing", "paused"):
                return
            ms = max(0, min(ms, self.current.track.duration_ms))
            await asyncio.to_thread(self.player.seek, ms)
            if self.status == "playing":
                self._mark_progress(ms)
                self._started_at = time.monotonic()
            else:
                self._progress_ms = ms
        self._wake.set()

    async def stop(self) -> None:
        async with self._lock:
            if self.status == "playing":
                await asyncio.to_thread(self.player.pause)
            self.show = self.current = self.error = None
            self.status = "off"
            self.upcoming.clear()
        self._wake.set()
        self._dj_wake.set()

    def tell_dj(self, message: str) -> None:
        self.messages.append(message)
        self.chat.append({"by": "listener", "text": message})
        self._dj_wake.set()

    def say(self, message: str) -> None:
        if not self.show:
            raise ValueError("Start a show first.")
        self.chat.append({"by": "dj", "text": message})

    async def wait_for_dj_work(self, timeout: float) -> list[str]:
        """Return once the DJ is needed, with anything the listener has said."""
        self.dj_waiting += 1
        try:
            async with asyncio.timeout(timeout):
                while (
                    self.show and not self.messages and len(self.upcoming) >= LOW_QUEUE
                ):
                    self._dj_wake.clear()
                    await self._dj_wake.wait()
        except TimeoutError:
            pass
        finally:
            self.dj_waiting -= 1
        messages, self.messages = self.messages, []
        return messages

    async def run(self) -> None:
        while True:
            self._wake.clear()
            async with self._lock:
                try:
                    delay = await self.advance()
                    self.error = None
                except Exception as e:
                    rate_limited = isinstance(e, SpotifyException) and e.http_status == 429
                    self.error = (
                        "Spotify is limiting requests. Trying again in a few minutes."
                        if rate_limited
                        else str(e)
                    )
                    delay = 180 if rate_limited else POLL_SECONDS
            try:
                await asyncio.wait_for(self._wake.wait(), delay)
            except TimeoutError:
                pass

    async def advance(self) -> Optional[float]:
        """Move the show along. Returns seconds until the next check, None for never."""
        if self.status in ("off", "away"):
            return None
        if not self.current:
            if not self.upcoming:
                return None
            await self._next()
            return self._next_check()

        state = await asyncio.to_thread(self.player.playback)
        duration = self.current.track.duration_ms
        near_end = self.progress_ms() >= duration - END_MARGIN_MS
        # Spotify may swap in another release of the same song, with a new URI.
        ours = state and (
            state.uri == self.current.track.uri
            or state.title == self.current.track.title
        )

        settling = time.monotonic() - self._started_at < START_GRACE_SECONDS
        # Right after a seek, Spotify can still report the old position.
        stale = settling and state and abs(state.progress_ms - self.progress_ms()) > 3000

        if ours and state.is_playing and not stale:
            self._mark_progress(state.progress_ms)
        elif settling:
            return 2
        elif ours and self.status == "paused":
            return POLL_SECONDS
        elif self.status == "playing" and (
            near_end or (ours and state.progress_ms == 0)
        ):
            await self._next()
        elif ours:
            self._progress_ms = state.progress_ms
            self.status = "paused"
        else:
            self.status = "away"
            return None
        return self._next_check()

    def _next_check(self) -> Optional[float]:
        if not self.current:
            return None
        remaining = (self.current.track.duration_ms - self.progress_ms()) / 1000
        return min(POLL_SECONDS, max(remaining + 0.3, 1))

    async def _next(self) -> None:
        if self.current:
            self.played.appendleft(self.current)
            self.current = None
            self.status = "waiting"
        if self.upcoming:
            await self._play(self.upcoming[0])
            self.upcoming.popleft()
        else:
            # Spotify's autoplay would otherwise pick its own songs.
            await asyncio.to_thread(self.player.pause)
        self._dj_wake.set()

    async def _play(self, segment: Segment) -> None:
        await asyncio.to_thread(self.player.play, segment.track)
        self.current = segment
        self._started_at = time.monotonic()
        self._mark_progress(0)

    def _mark_progress(self, progress_ms: int) -> None:
        self._progress_ms = progress_ms
        self._progress_at = time.monotonic()
        self.status = "playing"
