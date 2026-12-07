# Model Citizen Producer

**A careful producer for OBS that your AI agent can talk to.**

An MCP server that lets Claude (or any MCP client) check your OBS setup before you record or go live and watch it while you're on. It's the first piece of the [Model Citizen Kit](../README.md) (MIT).

> Status: v0.1. Read tools (`obs_status`, `preflight`, `health`, `scene_list`) and guarded write tools (`scene_switch`, `record_start`/`record_stop`, a gated `stream_start`, `stream_stop`, `clip_marker`). A run sheet and a dashboard come next.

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
- **Change anything it doesn't need to.** Read tools send only `Get*` requests. Write tools can send exactly six requests: switch the program scene, start/stop recording, start/stop streaming, add a record chapter. Anything else (audio, sources, filters, settings, profiles) is refused in the client.
- **Go live on a red light.** `stream_start` and `record_start` run preflight first and refuse on any fail, unless the caller passes back the exact list of failing check ids as `acknowledge`. The server tells the agent to do that only after the human heard each one and said go.
- **End your stream by accident.** `stream_stop` refuses without `confirm=true`.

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
uv run mc-producer scenes
uv run mc-producer scene BRB
uv run mc-producer record-start           # refuses on a red preflight; --ack <check_id> per fail to override
uv run mc-producer marker "great save"
uv run mc-producer stream-stop --yes
uv run mc-producer router                # type voice commands (see Voice commands)
uv run mc-producer scorecard SESSION_DIR --labels labels.jsonl   # gate scorecard (no OBS)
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
| `scene_list` | | scenes, current scene, the ones `scene_switch` may use |
| `scene_switch` | `scene` | switches the program scene; refuses unknown scenes and scenes outside `allowed_scenes` |
| `record_start` | `acknowledge=[]`, `listen_seconds=0` | preflight gate, then starts and checks the timecode is moving (`ok=false` if it isn't) |
| `record_stop` | | stops; returns the file path |
| `stream_start` | `acknowledge=[]`, `listen_seconds=5` | preflight gate, then goes live and checks the output is active |
| `stream_stop` | `confirm=false` | ends the stream only with `confirm=true` |
| `clip_marker` | `label` | OBS record chapter where supported (OBS 30.2+, Hybrid MP4 or Hybrid MOV) + a line in `markers.jsonl` beside your recordings |

## Voice commands (router)
Your co-host can act as the producer: the host says "clip that" and it happens. `mcproducer.router` takes speech-to-text from **the host's mic only** and maps it to a fixed list in three tiers. Everyday commands need no wake word, and anything that ends or stops something needs the wake word and a confirm. Tested live on OBS without streaming; the no-wake-word tiers are new and haven't run live yet.

| Tier | Say | Does | Wake word | Confirm / undo |
|---|---|---|---|---|
| 1 | "clip that" / "mark that" | `clip_marker` | no | — |
| 1 | "BRB" / "be right back" | BRB scene (+ co-host mute hook) | no | "undo" |
| 1 | "we're back" | the scene before BRB (only while BRB is up) | no | — |
| 1 | "stop talking" / "you can talk" | your co-host app's mute / unmute hook (its own voice only); with `quiet_mode = true`, its quiet-mode hook instead (it keeps short calls on big moments) | no | "undo" |
| 2 | "switch to <scene>" | `scene_switch` from `voice_scenes` + `scene_aliases` (one exact match) | no | "undo" |
| 2 | "start recording" | `record_start` (refuses on a red preflight and names it) | no | "undo" stops it |
| 2 | "pause stream" | BRB scene + co-host mute (the stream keeps running) | no | "undo" |
| 3 | "end the stream" / "stop the stream" | end scene, 10 s countdown, `stream_stop` | yes | two steps: "say 'end it'"; "cancel" stops the countdown |
| 3 | "stop recording" | `record_stop` | yes | "yes", while live |
| 3 | "hands off" | turns commands off until `hands_on()` | yes | — |
| — | "switch to <end scene>", "how's the stream?", "skip that", "mute" / "unmute", "put up the BRB screen" | as named | yes | end scene: "yes" |

- **Tier 1** fires when the phrase is the whole line or starts a short one (5 words or fewer) that isn't a question. "Clip that!" and "okay clip that please" fire; "did you clip that last night?" and "should we clip that one" don't.
- **Tier 2** fires only when the whole sentence is the command, and a scene only when the name matches exactly one voice scene. A bare "undo" / "undo that" / "cancel that" reverses it within `undo_s`.
- **How a line is read:** only the first sentence counts for tiers 1 and 2 ("Oh, switch to RL. That's what I said." fires; "Clip that? ..." doesn't). Up to two fillers in front are skipped ("all right", "okay", "well", "so", "uh"...), and so is one unknown first word (speech-to-text often garbles "Okay"), unless it's a subject, a negation or a question word: "don't clip that", "I clip that", "we're gonna clip that" stay conversation.
- **Everything works with the wake word too**, at the start of any sentence or at the end of one ("Producer, clip that", "go ahead and clip that, Producer"). Set `open_commands = false` to require it for every command.
- **Sources:** only `source="host_mic"` acts. Game audio, chat and the co-host's own voice never do; pass every line the co-host speaks to `heard_self()` so mic bleed of its own voice can't fire a command. A line counts as echo only if it covers at least 80% of one of the co-host's sentences from the last 10 s: if the co-host says "say 'clip that' and I'll grab it", the host saying "clip that" still works. Tier 1 and 2 trust that the host's mic doesn't pick up game audio: use headphones, or `open_commands = false`.
- **Answers:** a bare "yes", "end it" or "cancel" counts only as the answer to a question the router just asked. Silence for `confirm_s` = cancel.
- **Phrases first.** If a line has a command word but no exact phrase, an optional classifier you supply (`make_classifier(your_fast_model)`) may pick from the same list or `none`. Lines without a command word come back `not_command`: that's conversation, hand it to your co-host as usual.
- **Never by voice:** go live, the mic, the stream key, OBS settings. There is no code path for them, and the OBS guard refuses them anyway.
- "cancel" / "undo" reverses the last scene, BRB, mute or recording start; "hands off" turns commands off until `hands_on()` (mute and cancel still work). Same command at most once per 10 s; nothing for 3 s after a voice scene change.
- Every command is logged to `~/.model-citizen-producer/router-YYYYMMDD.jsonl` (and `on_log`).

```python
from mcproducer.config import load
from mcproducer.router import Router, HttpHooks, make_classifier
cfg = load()
router = Router(cfg, hooks=HttpHooks.from_config(cfg), on_say=speak)   # speak(line) = your TTS
reply = await router.hear(transcript, source="host_mic")
if reply.status == "not_command":
    ...  # normal conversation
```
Try it by typing: `uv run mc-producer router` (start a line with `@game_audio ` to send it from another source). Another process can drive it over stdio: `mc-producer router --jsonl` reads `{"text", "source"}` lines and writes one JSON reply per line plus `{"say"}` lines. Config: the `[router]` table in `examples/producer.toml`.

## Score a co-host session (gate scorecard)
`mc-producer scorecard <session dir> --labels labels.jsonl [--out card.md]` scores a recorded co-host commentary session against hand labels made by someone who watched the recording. Ground truth is the labels, never the co-host app's own detector. No OBS needed.

It reads the session's `turns.jsonl` (every line the co-host said, with first-word time and the facts it was given), the detector's `events.jsonl`, `timestamps.csv`, `barge.json`, and the router's action log, then writes one markdown section per gate line:

| Line | Measured |
|---|---|
| C1 sees the game | detector recall vs labels; ≥1 fps when the log has `stats` rows |
| C2 calls moments | each labelled key moment: hit (first word ≤ 3 s), late (≤ 10 s), missed, wrong (e.g. goal for vs against) |
| C3 accurate | flags numbers it wasn't given, scores and team colours that disagree with the labels |
| C4 quiet-time colour | longest stretch of play with nobody talking (bar 45 s), HUD read-outs |
| C5 conversation | the host's turns: median first word, dead air, repeated questions, yields |
| C6 rate + taste | remarks per minute, repeated lines, family mentions |
| C7 on stream | voice-page acks, on-air flags, plus the reviewer's checks from the label meta |
| Commands | router entries from this session's mic: fired, correct vs `command` labels, false fires, any non-host source |

Each line is PASS, FAIL or REVIEW (the logs can't settle it). Automatic flags go to the reviewer; they are not a verdict. Labels are JSONL in recording seconds: a `meta` row (`video`, `labelled_span`, `mike_team` spans with `team` and `scoreboard_side`, optional `c7`), then rows like `{"t": 87.9, "type": "goal", "data": {"team": "orange", "score_left": 1, "score_right": 0}}` or `{"t": 312.0, "type": "command", "data": {"intent": "clip"}}`. Replays of a recording align by the detector's media time; live sessions by `session.json` `record_t0` (when the host app started the recording), else the OBS recording file name. `--offset` overrides both. Pass several `--labels` files and the one that lines up is used.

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
