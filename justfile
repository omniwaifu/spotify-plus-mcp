port := env("RADIO_PORT", "8899")

# List the commands
default:
    @just --list

# Log in to Spotify (needed once)
login:
    uv run spotify-plus-mcp-auth

# Run the radio
radio:
    RADIO_PORT={{port}} uv run spotify-plus-radio

# Run the radio and share its page with your Tailscale devices
phone:
    #!/usr/bin/env sh
    set -e
    host=$(tailscale status --json | python3 -c 'import json, sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')
    tailscale serve --bg --https={{port}} http://127.0.0.1:{{port}}
    trap 'tailscale serve --https={{port}} off' EXIT
    trap 'exit 130' INT TERM
    echo "Phone: https://$host:{{port}}"
    RADIO_HOST=$host RADIO_PORT={{port}} uv run spotify-plus-radio

# Open the radio page
open:
    xdg-open http://127.0.0.1:{{port}}

# Add the radio to Claude Code, Codex or Gemini
connect app:
    #!/usr/bin/env sh
    url=http://127.0.0.1:{{port}}/mcp
    case "{{app}}" in
        claude) claude mcp add --scope user --transport http radio "$url" ;;
        codex) codex mcp add radio --url "$url" ;;
        gemini) gemini mcp add --scope user --transport http radio "$url" ;;
        *) echo "Use claude, codex or gemini." >&2; exit 1 ;;
    esac

# Run the tests
test *args:
    uv run pytest {{args}}

# Build the Claude Desktop bundle
bundle:
    npx -y @anthropic-ai/mcpb@2.1.2 validate manifest.json
    npx -y @anthropic-ai/mcpb@2.1.2 pack . spotify-plus-mcp.mcpb
