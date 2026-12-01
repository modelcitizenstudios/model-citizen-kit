# Model Citizen Kit

**Open-source tools for AI that plays games and runs the show around it.**

The Model Citizen Kit is the toolbox behind Model Citizen Studios, the live show where a human host and an AI co-host play games on stream. Everything here is game-agnostic, runs on your own machine, and is MIT licensed.

> **Status: v0.1.0.** Two tools ship today: the **Producer** and **Clips**. More pieces land as we pull them out of our own rig and clean them up.

## What's in v0

| Piece | What it does | Status |
|---|---|---|
| [**Producer**](producer/) | An MCP server for OBS. Your agent (Claude or any MCP client) runs a preflight before you record or go live, watches stream health while you're on, switches scenes, starts and stops recording and streaming behind a preflight gate, and drops clip markers. It refuses to touch your mic or read your stream key. | **v0.1:** 4 read tools + 6 guarded write tools, 39 tests |
| [**Clips**](https://github.com/modelcitizenstudios/model-citizen-clips) | Turns your own stream recordings into vertical, captioned clips with the AI disclosure built in. Reads your AI player's event log to find the moments, and a human approves every clip. Its own repo. | **v0.1.0**, 29 tests |

### Producer, in one screen
- **Preflight:** mic present, unmuted, fader up, real level while you talk; game audio below the mic; output resolution and fps; required scenes exist; disk space; recording timecode actually moving.
- **Health:** render lag, encoder lag and network drops as **rates over the last few seconds**, not lifetime totals, plus fps, CPU, frame time, disk, stalled recording and bitrate.
- **Scenes, recording, streaming, markers:** `scene_switch`, `record_start`/`record_stop` (checks the timecode is actually moving), `stream_start` (gated on preflight), `stream_stop` (needs `confirm`), `clip_marker` (OBS chapter + `markers.jsonl`).
- **Guard rails, in the client:** write tools can send six OBS requests and nothing else. Requests that change your mic are refused before they reach OBS. The stream key request is blocked.
- Every check returns `{id, status, detail, fix}`. The `fix` is a sentence a person can act on.

## Quickstart (Producer)

You need OBS 28+, Python 3.11+ and [uv](https://docs.astral.sh/uv/).

1. In OBS: **Tools → WebSocket Server Settings**. Enable it and set a password.
2. Clone and install:
   ```bash
   git clone https://github.com/modelcitizenstudios/model-citizen-kit.git
   cd model-citizen-kit/producer
   uv sync
   ```
3. Give it the OBS websocket password. Pick one:
   - env var: `export OBS_WS_PASSWORD=...`
   - macOS Keychain: `security add-generic-password -U -s model-citizen-producer -a obs-websocket -w` (leave `-w` empty and macOS prompts, so the password stays out of shell history)
4. Check it can see OBS:
   ```bash
   uv run mc-producer status
   uv run mc-producer preflight   # talk for 5 seconds during the mic check
   ```
5. Add it to Claude Code:
   ```bash
   claude mcp add producer -- uv --directory "$PWD" run mc-producer serve
   ```
   Then ask: *"Run preflight, I'll talk for the mic check."*

Config (scene names, mic input name, thresholds): copy `producer/examples/producer.toml` to `producer/producer.toml`. Every key is optional. Full docs: [producer/README.md](producer/README.md).

## What's coming
Pulled from our own rig, made game-agnostic, one piece at a time:

1. **Producer:** run sheet (segments, timers, scene per segment) and a local dashboard.
2. **Virtual controller:** a merged gamepad your agent drives, with a hardware kill switch.
3. **Eyes:** capture card / window capture and HUD-reading helpers.
4. **Reflexes + brain loop:** a mini-game solver interface, a stuck watchdog, and a loop with swappable model providers.
5. **Voice → OBS + captions.**
6. **An example game profile** for an open game (Minecraft or a demo).

## What stays private
This repo is the plumbing. These never go in it:

- **The AI co-host.** Persona, prompts, voice and memory are the show's product.
- **Keys and secrets.** No API keys, `.env` files, OBS passwords or stream keys, ever. Passwords come from env or the OS keychain at runtime.
- **Game-specific code** for commercial games. The kit works from pixels and controller input only; game profiles here are for open games.
- **Recordings and logs** from our streams.

## Safety model
- Local only. MCP runs over stdio; nothing listens on the network.
- Read tools never change OBS. Write tools are six named OBS requests, and the human's audio is never one of them.
- An agent can't go live on a red light without naming every red item it's overriding.

## Security
Found a way around a guard (mic, stream key, read-only)? Please open a private security advisory on this repo instead of a public issue.

## Community
Builders hang out in **#builders** on the Model Citizen Discord: https://discord.gg/tBuKvqnmYE. Ask questions, show what you built, tell us what to pull out of the rig next.

## Contributing
Issues and PRs welcome. Keep the kit game-agnostic, and keep the guard rails: no tool that changes the human's audio or reads a stream key. Run the tests before you open a PR:
```bash
cd producer && uv sync && uv run pytest -q
```

## Credits
Built live on Model Citizen Studios by **Mike Smith** ([@MikeSmithShow](https://x.com/MikeSmithShow) on X, [obviouslyiam](https://github.com/obviouslyiam) on GitHub).

## License
[MIT](LICENSE). Copyright (c) 2026 Newport Capital, LLC.
