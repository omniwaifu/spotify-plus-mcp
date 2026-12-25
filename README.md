# Spotify Plus MCP Server

MCP server for Spotify playback control, search, playlist management, and enhanced metadata.

## Features

- Playback control (play, pause, skip, volume)
- Search (tracks, albums, artists, playlists)
- Queue management
- Playlist management with pagination support
  - Fetch specific pages of playlist tracks using offset
  - Export complete playlists (all tracks) to JSON
- Enhanced metadata from Last.fm and MusicBrainz
- Similar artist discovery

## Setup

### 1. Get Spotify Credentials

1. Create app at [Spotify Developer Dashboard](https://developer.spotify.com/dashboard)
2. Set redirect URI: `http://127.0.0.1:8888/callback`
3. Save Client ID and Secret

### 2. Install

```bash
git clone https://github.com/omniwaifu/spotify-plus-mcp.git
cd spotify-plus-mcp
uv sync

# Create .env
echo "SPOTIFY_CLIENT_ID=your_client_id" > .env
echo "SPOTIFY_CLIENT_SECRET=your_client_secret" >> .env
echo "SPOTIFY_REDIRECT_URI=http://127.0.0.1:8888/callback" >> .env

# Authenticate (one-time)
python auth.py
```

Tokens are saved to `~/.spotify-plus-mcp/spotify-config.json`.

### 3. Configure MCP

Add to config:

```json
{
  "mcpServers": {
    "spotify": {
      "command": "uv",
      "args": [
        "--directory",
        "/path/to/spotify-plus-mcp",
        "run",
        "spotify-plus-mcp"
      ],
      "env": {
        "LASTFM_API_KEY": "optional_api_key"
      }
    }
  }
}
```

## Radio

An AI picks songs and writes a note for each one. A local page shows the notes while
Spotify plays the music.

Radio is a separate MCP server. It never sends the AI anything Spotify returns: the AI
names songs from its own knowledge and only hears back which ones weren't found. To keep
it that way, don't enable the `spotify` server above in the same AI session.

```bash
just login   # log in again if you logged in before radio was added
just radio   # leave this running
just open
```

On the page, press **Play in this tab**, or keep a Spotify app open.
Set `RADIO_PORT` to use another port.

**Show lyrics** shows timed lyrics from [LRCLIB](https://lrclib.net). They are off until you
press it; press a line to jump to it. While on, LRCLIB is sent the title and artist of each song played. The AI never
sees the lyrics.

To use the page on your phone, run `just phone` instead of `just radio`, open the address
it prints, and add it to your home screen. This needs Tailscale. Anyone on your tailnet
can then control the radio and get its Spotify access token.

Connect any of these, then ask it to start a show:

```bash
just connect claude   # or codex, gemini
```

The AI has to keep its turn going to hear requests and add songs. If it stops, the queued
songs finish and the show waits; ask it to check the radio.

## Requirements

- Spotify Premium
- Python 3.12+
- uv

## Build An MCP Bundle

Packaged release artifacts use the `.mcpb` extension.

```bash
npx -y @anthropic-ai/mcpb@2.1.2 validate manifest.json
npx -y @anthropic-ai/mcpb@2.1.2 pack . spotify-plus-mcp.mcpb
```

Open the resulting `.mcpb` file in Claude Desktop to install it.

## Playlist Export

The MCP now supports full playlist export with pagination:

### Get specific page of tracks
```
action: get_tracks
playlist_id: <playlist_id>
limit: 50
offset: 100  # Start from track 101
```

### Export complete playlist
```
action: get_all_tracks
playlist_id: <playlist_id>
```

This returns all tracks regardless of playlist size, handling pagination automatically.

## Troubleshooting

- **No active device**: Open Spotify on any device
- **Auth failed**: Run `python auth.py`
- **Permission denied**: Need Spotify Premium

## License

MIT
