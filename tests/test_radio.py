"""Tests for the radio station, using a fake Spotify player and clock."""

import json
from types import SimpleNamespace

import httpx
import pytest
import requests

from spotify_plus_mcp import lyrics, radio
from spotify_plus_mcp.radio import Playback, Station, Track, pick_match, simplify
from spotify_plus_mcp.radio_server import build


class FakePlayer:
    def __init__(self):
        self.state = None
        self.plays = []
        self.finds = []
        self.pauses = 0
        self.fail = None
        self.browser_device = None

    def find(self, artists, titles):
        self.finds.append((artists, titles))
        artist, title = artists[0], titles[0]
        if title == "Missing":
            return None
        return Track(
            uri=f"spotify:track:{title}",
            title=title,
            artists=[f"SPOTIFY {artist}"],
            album="SPOTIFY album",
            art_url="https://i.scdn.co/x",
            url="https://open.spotify.com/x",
            duration_ms=200_000,
        )

    def play(self, track):
        if self.fail:
            raise self.fail
        self.plays.append(track.title)
        self.state = Playback(track.uri, track.title, True, 0)

    def pause(self):
        self.pauses += 1
        if self.state:
            self.state.is_playing = False

    def resume(self):
        self.state.is_playing = True

    def seek(self, ms):
        self.state.progress_ms = ms

    def playback(self):
        return self.state

    def token(self):
        return "secret"


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = 1000.0

    # Replace the module's name, not time.monotonic itself, which asyncio also uses.
    monkeypatch.setattr(radio, "time", SimpleNamespace(monotonic=lambda: Clock.now))
    return Clock


def songs(*titles):
    return [{"artist": "A", "title": t, "note": f"note {t}"} for t in titles]


async def on_air(player, *titles):
    station = Station(player)
    await station.start_show("Night", "Vera")
    await station.queue(songs(*titles))
    await station.advance()
    return station


async def test_plays_songs_in_order_and_pauses_when_out_of_songs(clock):
    player = FakePlayer()
    station = await on_air(player, "One", "Two")
    assert station.current.note == "note One"

    for _ in range(2):
        clock.now += 200
        player.state = Playback(player.state.uri, player.state.title, False, 0)
        await station.advance()

    assert player.plays == ["One", "Two"]
    assert station.status == "waiting"
    assert [s.title for s in station.played] == ["Two", "One"]


async def test_moves_on_when_autoplay_takes_over_at_the_end(clock):
    player = FakePlayer()
    station = await on_air(player, "One", "Two")
    clock.now += 199
    player.state = Playback("spotify:track:auto", "Auto", True, 500)
    await station.advance()
    assert player.plays == ["One", "Two"]


async def test_lets_go_when_the_listener_plays_something_else(clock):
    player = FakePlayer()
    station = await on_air(player, "One", "Two")
    clock.now += 60
    player.state = Playback("spotify:track:mine", "Mine", True, 500)
    assert await station.advance() is None
    assert station.status == "away"
    assert player.plays == ["One"]

    await station.resume()
    assert player.plays == ["One", "One"]
    assert station.status == "playing"


async def test_pause_near_the_end_does_not_start_the_next_song(clock):
    player = FakePlayer()
    station = await on_air(player, "One", "Two")
    clock.now += 199
    player.state.progress_ms = 199_000
    await station.pause()
    clock.now += 600
    await station.advance()
    assert station.status == "paused"
    assert player.plays == ["One"]


async def test_follows_pause_seek_and_resume_from_the_spotify_app(clock):
    player = FakePlayer()
    station = await on_air(player, "One", "Two")
    clock.now += 60
    player.state = Playback("spotify:track:One", "One", False, 60_000)
    await station.advance()
    assert station.status == "paused"
    player.state = Playback("spotify:track:One", "One", True, 190_000)
    delay = await station.advance()
    assert station.status == "playing"
    assert 10 <= delay <= 11


async def test_accepts_another_release_of_the_same_song(clock):
    player = FakePlayer()
    station = await on_air(player, "One", "Two")
    clock.now += 60
    player.state = Playback("spotify:track:relinked", "One", True, 60_000)
    await station.advance()
    assert station.status == "playing"


async def test_stale_state_after_starting_is_ignored(clock):
    player = FakePlayer()
    station = await on_air(player, "One", "Two")
    clock.now += 1
    player.state = Playback("spotify:track:old", "Old", True, 60_000)
    await station.advance()
    assert station.status == "playing"


async def test_keeps_the_song_when_playback_fails(clock):
    player = FakePlayer()
    player.fail = ConnectionError("Spotify isn't open anywhere.")
    station = Station(player)
    await station.start_show("Night", "Vera")
    await station.queue(songs("One"))
    with pytest.raises(ConnectionError):
        await station.advance()
    player.fail = None
    await station.advance()
    assert station.current.title == "One"
    assert not station.upcoming


async def test_replace_keeps_the_queue_if_nothing_was_found(clock):
    station = await on_air(FakePlayer(), "One", "Two")
    await station.queue(songs("Missing"), replace=True)
    assert [s.title for s in station.upcoming] == ["Two"]
    await station.queue(songs("Three"), replace=True)
    assert [s.title for s in station.upcoming] == ["Three"]


async def test_dj_wait_delivers_each_message_once(clock):
    station = await on_air(FakePlayer(), "One", "Two", "Three", "Four")
    station.tell_dj("slower")
    assert await station.wait_for_dj_work(1) == ["slower"]
    assert await station.wait_for_dj_work(0.01) == []
    await station.skip()
    assert await station.wait_for_dj_work(1) == ["The listener skipped A - One."]


def result(name, artist, **extra):
    return {"name": name, "artists": [{"name": artist}], **extra}


def test_matching():
    remaster = result("Heroes - 2017 Remaster", "David Bowie")
    assert pick_match([remaster], ["David Bowie"], ['"Heroes"']) is remaster
    band = result("Purple Rain", "Prince and the Revolution")
    assert pick_match([band], ["Prince"], ["Purple Rain"]) is band
    remix, original = result("Song (Remix)", "X"), result("Song", "X")
    assert pick_match([remix, original], ["X"], ["Song"]) is original
    assert pick_match([result("Song", "Karaoke Kings")], ["X Y"], ["Song"]) is None
    assert pick_match([result("Song", "X", is_playable=False)], ["X"], ["Song"]) is None
    assert simplify("Björk") == simplify("bjork")
    assert simplify("(Untitled)") == "untitled"


def test_matching_accepts_mixed_scripts():
    song = result("キラーボール", "Gesu No Kiwami Otome")
    artists = ["ゲスの極み乙女", "Gesu no Kiwami Otome"]
    titles = ["Killer Ball", "キラーボール"]
    assert pick_match([song], artists, titles) is song
    assert pick_match([song], artists[:1], titles) is None
    assert pick_match([song], artists, titles[:1]) is None


async def test_blank_alternate_spellings_are_ignored(clock):
    player = FakePlayer()
    station = await on_air(player, "One")
    song = {"artist": "A", "title": "T", "note": "", "alt_artist": "", "alt_title": "U"}
    await station.queue([song])
    assert player.finds[-1] == (["A"], ["T", "U"])


async def test_chat_keeps_both_sides_until_the_next_show(clock):
    station = Station(FakePlayer())
    with pytest.raises(ValueError):
        station.say("hello?")
    await station.start_show("Night", "Vera")
    station.tell_dj("headpat")
    station.say("I'm fine.")
    await station.wait_for_dj_work(1)
    assert station.chat == [
        {"by": "listener", "text": "headpat"},
        {"by": "dj", "text": "I'm fine."},
    ]
    await station.start_show("Morning", "Vera")
    assert station.chat == []


async def test_no_spotify_data_reaches_the_ai(clock):
    station = Station(FakePlayer())
    app = build(station, station.player, 8899)
    mcp_tools = {}
    transport = httpx.ASGITransport(app=app)

    async def call(client, tool, **arguments):
        response = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            },
            headers={"Accept": "application/json, text/event-stream"},
        )
        mcp_tools[tool] = response.text
        assert response.status_code == 200, response.text
        assert not response.json()["result"].get("isError"), response.text

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8899"
        ) as client:
            await call(client, "start_show", name="Night", dj="Vera")
            await call(client, "queue_songs", songs=songs("One", "Two", "Missing"))
            await station.advance()
            await call(client, "wait_for_listener", timeout_seconds=1)
            await call(client, "say", message="Hello.")
            await call(client, "skip_song")
            page_state = (await client.get("/state")).json()
            await call(client, "stop_show")

    assert page_state["current"]["artists"] == "SPOTIFY A"
    assert page_state["chat"] == [{"by": "dj", "text": "Hello."}]
    waited = json.loads(mcp_tools["wait_for_listener"])["result"]["content"][0]["text"]
    assert json.loads(waited)["current_song"] == {"artist": "A", "title": "One"}
    everything = json.dumps(mcp_tools)
    assert "Missing" in everything
    assert "SPOTIFY" not in everything and "spotify:" not in everything


async def test_page_rejects_other_sites(clock):
    station = Station(FakePlayer())
    app = build(station, station.player, 8899)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8899"
    ) as client:
        rebound = await client.get("/token", headers={"Host": "evil.example"})
        assert rebound.status_code == 400
        form = await client.post("/control", content='{"action":"stop"}')
        assert form.status_code == 415


async def test_phone_host_opens_the_page_but_not_the_dj_tools(clock):
    station = Station(FakePlayer())
    app = build(station, station.player, 8899, "box.example.ts.net")
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://box.example.ts.net:8899",
        ) as client:
            assert (await client.get("/")).status_code == 200
            assert (await client.get("/manifest.webmanifest")).json()["name"] == "Radio"
            assert (await client.get("/icon.png")).content.startswith(b"\x89PNG")
            assert (await client.post("/mcp", json={})).status_code == 421


def test_lyrics_parse_repeated_and_blank_lines():
    assert lyrics.parse("[ar:X]\n[00:10.50][01:02.00] la\n[00:12.00]\nuntimed") == [
        {"ms": 10_500, "text": "la"},
        {"ms": 12_000, "text": ""},
        {"ms": 62_000, "text": "la"},
    ]


def test_lyrics_pick_the_same_song_and_cut():
    track = FakePlayer().find(["A"], ["One"])

    def record(name, duration, text):
        return {"trackName": name, "duration": duration, "syncedLyrics": text}

    records = [
        record("One", 200.0, None),
        record("One", 230.0, "[00:01.00]live"),
        record("Another One", 200.0, "[00:01.00]other"),
        record("One", 202.0, "[00:01.00]near"),
        record("One - Remaster", 201.0, "[00:01.00]nearest"),
    ]
    assert lyrics.pick(records, track) == [{"ms": 1000, "text": "nearest"}]
    assert lyrics.pick(records[:3], track) == []


async def test_lyrics_are_looked_up_only_when_the_page_asks(clock, monkeypatch):
    asked = []

    def find(track):
        asked.append(track.title)
        if len(asked) == 1:
            raise requests.ConnectionError
        return [{"ms": 0, "text": "la"}]

    monkeypatch.setattr(lyrics, "find", find)
    station = await on_air(FakePlayer(), "One")
    app = build(station, station.player, 8899)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8899"
    ) as client:
        await client.get("/state")
        assert asked == []
        assert (await client.get("/lyrics")).status_code == 502
        for _ in range(2):
            assert (await client.get("/lyrics")).json()["lines"][0]["text"] == "la"
        assert asked == ["One", "One"]


async def test_seek_ignores_the_old_position_until_spotify_catches_up(clock):
    player = FakePlayer()
    station = await on_air(player, "One", "Two")
    clock.now += 60
    await station.seek(150_000)
    assert player.state.progress_ms == 150_000
    player.state.progress_ms = 60_000
    clock.now += 1
    assert await station.advance() == 2
    assert station.progress_ms() == 151_000
    player.state.progress_ms = 151_500
    await station.advance()
    assert station.progress_ms() == 151_500


async def test_seek_stays_paused_and_inside_the_song(clock):
    player = FakePlayer()
    station = await on_air(player, "One", "Two")
    await station.pause()
    await station.seek(999_999)
    assert station.status == "paused"
    assert station.progress_ms() == 200_000
    assert player.plays == ["One"]
