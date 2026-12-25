"""Finds timed lyrics on LRCLIB, sending only a song's title and artist."""

import re

import requests

from .radio import Track, simplify

SEARCH_URL = "https://lrclib.net/api/search"
# Lyrics timed for another cut of the song would drift.
MAX_LENGTH_DIFFERENCE = 3
TIMESTAMP = re.compile(r"\[(\d+):(\d+(?:\.\d+)?)\]")


def parse(lrc: str) -> list[dict]:
    """Turn LRC text into lines with start times, in order."""
    lines = []
    for row in lrc.splitlines():
        # A repeated line can carry several timestamps.
        text = TIMESTAMP.sub("", row).strip()
        for minutes, seconds in TIMESTAMP.findall(row):
            lines.append(
                {"ms": round((int(minutes) * 60 + float(seconds)) * 1000), "text": text}
            )
    return sorted(lines, key=lambda line: line["ms"])


def pick(records: list[dict], track: Track) -> list[dict]:
    """Return the timed lyrics closest to the track's length, or nothing."""
    seconds = track.duration_ms / 1000
    matches = [
        record
        for record in records
        if record.get("syncedLyrics")
        and simplify(record["trackName"]) == simplify(track.title)
        and abs(record["duration"] - seconds) <= MAX_LENGTH_DIFFERENCE
    ]
    if not matches:
        return []
    best = min(matches, key=lambda record: abs(record["duration"] - seconds))
    return parse(best["syncedLyrics"])


def find(track: Track) -> list[dict]:
    response = requests.get(
        SEARCH_URL,
        params={"track_name": track.title, "artist_name": track.artists[0]},
        headers={"User-Agent": "radio-page"},
        timeout=10,
    )
    response.raise_for_status()
    return pick(response.json(), track)
