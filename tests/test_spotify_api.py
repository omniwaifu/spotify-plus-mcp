"""Tests for login renewal and Spotify's 2026 playlist format."""

import json
import stat
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

import pytest

from spotify_plus_mcp import spotify_api, utils


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(spotify_api, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(spotify_api, "CONFIG_FILE", tmp_path / "config.json")
    (tmp_path / "config.json").write_text(
        json.dumps(
            {
                "client_id": "id",
                "client_secret": "secret",
                "access_token": "old",
                "refresh_token": "refresh",
                "expires_at": (datetime.now() - timedelta(hours=1)).isoformat(),
            }
        )
    )
    return spotify_api.Client(Mock())


def test_expired_login_is_renewed_for_any_request(client):
    reply = Mock(status_code=200)
    reply.json.return_value = {"access_token": "new", "expires_in": 3600}
    with patch.object(spotify_api.requests, "post", return_value=reply) as post:
        assert client.sp._auth_headers() == {"Authorization": "Bearer new"}
        client.sp._auth_headers()
    assert post.call_count == 1
    assert stat.S_IMODE(spotify_api.CONFIG_FILE.stat().st_mode) == 0o600


def test_failed_renewal_says_what_to_do(client):
    with patch.object(
        spotify_api.requests, "post", return_value=Mock(status_code=400)
    ):
        with pytest.raises(ValueError, match="spotify-plus-mcp-auth"):
            client.sp._auth_headers()


@pytest.mark.parametrize("contents,entry", [("items", "item"), ("tracks", "track")])
def test_reads_both_playlist_formats(contents, entry):
    track = {"name": "One", "id": "1", "duration_ms": 5, "artists": [{"name": "A"}]}
    playlist = {
        "name": "P",
        "id": "p",
        "owner": {"display_name": "me"},
        contents: {"total": 1, "items": [{entry: track}]},
    }
    parsed = utils.parse_playlist(playlist, "me", detailed=True)
    assert parsed["total_tracks"] == 1
    assert parsed["tracks"][0]["name"] == "One"
    assert parsed["tracks"][0]["duration_ms"] == 5
