# Model Citizen Producer

**A careful producer for OBS that your AI agent can talk to.**

An MCP server that lets Claude (or any MCP client) check your OBS setup before you record or go live and watch it while you're on. It's the first piece of the [Model Citizen Kit](../README.md) (MIT).

> Status: v0.1, week 1. The read-only tools (`obs_status`, `preflight`, `health`) work. Scene switching, recording control, a gated go-live, clip markers, a run sheet and a dashboard come next.

## What it checks
| Check | Passes when |
|---|---|
| Mic present / unmuted | your mic input exists and OBS's mute flag is off |
| Mic fader | not at -inf, ≥ -10 dB |
| Mic level | peaks between -20 and -6 dBFS while you talk for a few seconds |
| Game below mic | desktop/game audio fader ≤ -6 dB |
| Output resolution / fps | ≥ 1080p; fps matches your target |
| Scenes | every scene you list in the config exists |
| Disk | ≥ 40 GB free where OBS records |
| Recording | (optional) OBS is recording and the timecode is moving |

`health` reports **rates over the last few seconds**, not lifetime totals: render lag, encoder lag, network drops, fps, CPU, frame render time, disk, a stalled recording, and bitrate.

Every result says how to fix it.

## What it refuses to do
- **Touch your mic.** Requests that change your mic input (mute, volume, filters, settings) are refused inside the client before they reach OBS. There is no "set mic" tool, by design.
- **Read your stream key.** `GetStreamServiceSettings` is blocked.
- **Change anything in a read-only session.** The v0.1 tools only send `Get*` requests.

## Install
1. OBS 28 or newer. **Tools → WebSocket Server Settings**: enable it and set a password.
2. Clone the repo, then `cd producer && uv sync` (Python 3.11+, [uv](https://docs.astral.sh/uv/)). Not on PyPI yet.
3. Give it the password, then pick one:
   - env: `OBS_WS_PASSWORD=...`
   - macOS Keychain: `security add-generic-password -U -s model-citizen-producer -a obs-websocket -w` (nothing after `-w`: macOS prompts, so the password stays out of your shell history)
   - or set `password_from_obs_config = true` to read OBS's own local websocket config

## Use it from Claude Code
```bash
claude mcp add producer -- uv --directory /path/to/model-citizen-kit/producer run mc-producer serve
```
Claude Desktop (`claude_desktop_config.json`):
```json
{ "mcpServers": { "producer": { "command": "uv",
  "args": ["--directory", "/path/to/model-citizen-kit/producer", "run", "mc-producer", "serve"] } } }
```
Then ask: "Run preflight, I'll talk for the mic check."

## Command line
```bash
uv run mc-producer preflight            # talk for 5 s during it
uv run mc-producer preflight --listen 0 # skip the level check
uv run mc-producer health --window 10
uv run mc-producer status
```
Exit code 0 means ready or healthy, 1 means at least one fail.

## Config
Copy `examples/producer.toml` to `producer/producer.toml` (gitignored), or point `PRODUCER_CONFIG` at it. Every key is optional; the defaults are in `mcproducer/config.py`. Never put the password in it.

## Tools
| Tool | Args | Returns |
|---|---|---|
| `obs_status` | | connected, versions, streaming/recording + timecodes, scene |
| `preflight` | `listen_seconds=5`, `expect_recording=false` | `ready`, summary counts, checks `[{id, status, detail, fix}]` |
| `health` | `window_seconds=5` | `status`, `alerts`, rates, fps, cpu, disk, bitrate |

## Pair it with (free, run inside OBS)
- **Mic-Check** (Lua script): alarms when the mic mute state doesn't match the scene
- **Dropped Frame Alarm**: alarm + graph for render/encode/network lag
- **Stream Health Monitor Dock**: a human pre-stream checklist and live stats

These run inside OBS all the time. The Producer is the version your agent can read and act on.

Need raw "do anything" OBS control too? Several general OBS MCP servers exist and can run beside this one. They can change any setting, including your mic.

## Develop
```bash
uv sync && uv run pytest -q   # tests run against a fake OBS (real v5 auth handshake)
```

## License
MIT. Copyright (c) 2026 Newport Capital, LLC. Built live on Model Citizen Studios by Mike Smith ([@MikeSmithShow](https://x.com/MikeSmithShow)).
