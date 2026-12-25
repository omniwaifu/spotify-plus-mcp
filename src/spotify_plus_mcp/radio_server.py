"""Runs the radio station: its web page, and the MCP server an AI uses to DJ.

The tools here only ever return what the AI itself sent, plus the listener's
messages. Nothing Spotify returns is passed to the AI.
"""

import asyncio
import json
import os
from importlib.resources import files
from typing import NotRequired, TypedDict

import requests
import uvicorn
from mcp.server.fastmcp import FastMCP
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response

from . import lyrics
from .radio import Segment, SpotifyPlayer, Station
from .spotify_api import CONFIG_FILE, Client

INSTRUCTIONS = """You are the DJ of a personal radio station with one listener.

1. Call start_show, then queue_songs with 4 to 6 songs.
2. Call wait_for_listener. It returns when the queue is low or the listener says
   something. Answer the listener with say, queue more songs or change direction, then
   call it again. Keep going until the show is off or the listener asks you to end it.

Pick songs from your own knowledge, by exact artist and title. When either is
also written in another script, such as Japanese and romanized, give the other spelling
in alt_artist or alt_title: Spotify may use either. Write each note to be
read while its song plays: one to three sentences, in the DJ voice the listener asked
for. Only state facts you are sure of; an opinion beats a doubtful anecdote."""


MANIFEST = {
    "name": "Radio",
    "short_name": "Radio",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#141414",
    "theme_color": "#141414",
    "icons": [{"src": "/icon.png", "sizes": "512x512", "type": "image/png"}],
}


class Song(TypedDict):
    artist: str
    title: str
    note: str
    alt_artist: NotRequired[str]
    alt_title: NotRequired[str]


class QuietLogger:
    """Drops routine messages and prints problems."""

    def info(self, message):
        pass

    def warning(self, message):
        print(message)

    error = warning


def build(station: Station, player: SpotifyPlayer, port: int, host: str | None = None):
    """host is an extra name the page may be opened under, such as a Tailscale one."""
    mcp = FastMCP(
        "radio",
        instructions=INSTRUCTIONS,
        port=port,
        log_level="WARNING",
        stateless_http=True,
        json_response=True,
    )

    @mcp.tool()
    async def start_show(name: str, dj: str) -> str:
        """Start a new show, replacing any current one.

        name: a short show title. dj: the DJ's name.
        """
        await station.start_show(name, dj)
        return "The show is ready. Queue 4 to 6 songs."

    @mcp.tool()
    async def queue_songs(songs: list[Song], replace: bool = False) -> dict:
        """Add songs to the show, each with a note shown while it plays.

        Set replace to drop the songs already waiting, such as when the listener wants
        a different mood. The song playing now is not interrupted.

        alt_artist and alt_title are other spellings, such as the original script when
        the main one is romanized. Any combination can match.
        """
        missing = await station.queue(songs, replace)
        return {"queued": len(songs) - len(missing), "not_found": missing}

    @mcp.tool()
    async def say(message: str) -> str:
        """Show the listener a short message right away, in the DJ's voice.

        Use this to answer the listener. Song notes belong in queue_songs.
        """
        station.say(message)
        return "Said."

    @mcp.tool()
    async def wait_for_listener(timeout_seconds: int = 50) -> dict:
        """Wait until the queue runs low or the listener says something.

        A result with no messages and a healthy queue means nothing happened: call this
        again.
        """
        messages = await station.wait_for_dj_work(max(1, min(timeout_seconds, 50)))
        current = station.current
        return {
            "show_on": station.show is not None,
            # The DJ's own spelling, not Spotify's.
            "current_song": current
            and {"artist": current.artist, "title": current.title},
            "listener_messages": messages,
            "songs_waiting": len(station.upcoming),
        }

    @mcp.tool()
    async def skip_song() -> str:
        """Skip the current song. Only do this when the listener asks."""
        await station.skip()
        return "Skipped."

    @mcp.tool()
    async def stop_show() -> str:
        """End the show and pause the music."""
        await station.stop()
        return "The show is over."

    @mcp.custom_route("/", methods=["GET"])
    async def page(request: Request) -> Response:
        return HTMLResponse(
            files("spotify_plus_mcp").joinpath("radio.html").read_text("utf-8")
        )

    @mcp.custom_route("/manifest.webmanifest", methods=["GET"])
    async def manifest(request: Request) -> Response:
        return JSONResponse(MANIFEST, media_type="application/manifest+json")

    @mcp.custom_route("/icon.png", methods=["GET"])
    async def icon(request: Request) -> Response:
        image = files("spotify_plus_mcp").joinpath("radio.png").read_bytes()
        return Response(image, media_type="image/png")

    @mcp.custom_route("/state", methods=["GET"])
    async def state(request: Request) -> Response:
        return JSONResponse(describe(station))

    found_lyrics: dict[str, list[dict]] = {}

    @mcp.custom_route("/lyrics", methods=["GET"])
    async def current_lyrics(request: Request) -> Response:
        """Timed lyrics for the current song. The page only asks when they are on."""
        if not station.current:
            return JSONResponse({"url": None, "lines": []})
        track = station.current.track
        if track.uri not in found_lyrics:
            try:
                found_lyrics[track.uri] = await asyncio.to_thread(lyrics.find, track)
            except requests.RequestException:
                return JSONResponse({"error": "Couldn't reach LRCLIB for lyrics."}, 502)
        return JSONResponse({"url": track.url, "lines": found_lyrics[track.uri]})

    @mcp.custom_route("/token", methods=["GET"])
    async def token(request: Request) -> Response:
        return JSONResponse({"token": await asyncio.to_thread(player.token)})

    @mcp.custom_route("/control", methods=["POST"])
    async def control(request: Request) -> Response:
        # Other sites cannot send JSON here without a CORS preflight, which fails.
        if request.headers.get("content-type") != "application/json":
            return JSONResponse({"error": "Expected JSON."}, 415)
        body = await request.json()
        try:
            match body["action"]:
                case "skip":
                    await station.skip()
                case "pause":
                    await station.pause()
                case "resume":
                    await station.resume()
                case "seek":
                    await station.seek(int(body["ms"]))
                case "stop":
                    await station.stop()
                case "message":
                    station.tell_dj(body["text"])
                case "device":
                    player.browser_device = body["id"]
                case action:
                    return JSONResponse({"error": f"Unknown action {action}."}, 400)
        except Exception as e:
            return JSONResponse({"error": str(e)}, 502)
        return JSONResponse(describe(station))

    app = mcp.streamable_http_app()
    hosts = ["127.0.0.1", "localhost"] + ([host] if host else [])
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)
    return app


def describe(station: Station) -> dict:
    def song(segment: Segment) -> dict:
        track = segment.track
        return {
            "title": track.title,
            "artists": ", ".join(track.artists),
            "album": track.album,
            "art": track.art_url,
            "url": track.url,
            "note": segment.note,
        }

    return {
        "show": station.show,
        "dj": station.dj,
        "status": station.status,
        "error": station.error,
        "current": station.current
        and song(station.current)
        | {
            "progress_ms": station.progress_ms(),
            "duration_ms": station.current.track.duration_ms,
        },
        "upcoming": [song(s) for s in station.upcoming],
        "played": [song(s) for s in station.played],
        "chat": station.chat,
        "unread_messages": len(station.messages),
        "dj_waiting": station.dj_waiting > 0,
    }


async def serve(app, station: Station, port: int) -> None:
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    )
    show = asyncio.create_task(station.run())
    try:
        await server.serve()
    finally:
        show.cancel()


def main() -> None:
    if not CONFIG_FILE.exists() or not json.loads(CONFIG_FILE.read_text()).get("refresh_token"):
        raise SystemExit("Log in to Spotify first: uv run spotify-plus-mcp-auth")
    client = Client(QuietLogger())
    port = int(os.getenv("RADIO_PORT", "8899"))
    player = SpotifyPlayer(client)
    station = Station(player)
    app = build(station, player, port, os.getenv("RADIO_HOST"))
    print(f"Radio: http://127.0.0.1:{port}")
    print(f"MCP:   http://127.0.0.1:{port}/mcp")
    asyncio.run(serve(app, station, port))
