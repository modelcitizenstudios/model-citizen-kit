# Changelog

## Unreleased
- **Voice command router** (`mcproducer.router`, `mc-producer router`): a co-host acts as the producer from the host's mic only. Wake word, a fixed list of nine commands (clip, BRB, back, mute/unmute, scene, stream health, skip shoutout, record start/stop, end stream), confirm-first for the end scene, stopping a recording while live and ending the stream (two steps + a cancellable countdown), cancel/undo, hands off, rate limits, self-echo guard, optional classifier that can only pick from the list, JSONL action log. 28 tests (incl. an end-to-end run of `mc-producer router --jsonl`), including "game audio saying 'clip that' never fires". Not yet tested on a live setup.
  - Live no-stream test on real OBS: 13/13 checks pass. Fixed from it: a confirm that times out or is cancelled no longer counts toward the repeat limit; a repeat-limited command answers "One sec." (a double "clip that" stays quiet); the repeat limit for scene switches is per target scene.
- **Router tiers:** everyday commands need no wake word. Tier 1 ("clip that", "mark that", "BRB", "we're back", "stop talking", "you can talk") fires as the whole line or the start of a short one (5 words or fewer) that isn't a question. Tier 2 ("switch to <scene>", "start recording", "pause stream") fires as the whole line only, and a bare "undo" reverses it. Tier 3 (end the stream, stop recording, hands off) still needs the wake word and a confirm. `open_commands = false` restores wake-word-only. New "pause stream" command (BRB screen + co-host muted). `quiet_mode = true` sends "stop talking" / "you can talk" to the host app's quiet-mode hook (the co-host keeps short calls on big moments) instead of a mute. 40 router tests.
- **Router fixes from a live test** (every missed command in the session log replayed: 0 of 7 fired before, 7 of 7 after, no new false fires on the other 42 lines):
  - The self-echo guard counts a line as echo only if it covers at least 80% of one of the co-host's sentences. Before, a co-host tip like "say 'clip that'" blocked the host's own "clip that".
  - "All right" (two words) and more fillers ("well", "kay", "just", "but"...) are skipped.
  - Tiers 1 and 2 read the first sentence only, so "switch to RL. That's what I said." fires.
  - The wake word also works at the end of a sentence ("clip that, Producer") or at the start of a later one.
  - One unknown first word is skipped (speech-to-text garble), unless it's a subject, a negation or a question word.
  - "stop the stream" is the same as "end the stream": still wake word + "end it".
  - 45 router tests.
- **Gate scorecard** (`mcproducer.scorecard`, `mc-producer scorecard`): scores a recorded co-host session against hand labels, one section per gate line (calls hit/late/missed/wrong, invented-fact flags, quiet gaps, remarks/min, repeats, the host's first-word latency, commands fired/correct). Replay clock drift is interpolated; live sessions align on the logged recording start (`session.json` record_t0), else the OBS file name. A live session is only scored against labels of its own recording, and a replay never fits a label file by chance (most detector anchors must agree). 20 tests.

## v0.1.0 (unreleased)
First release of the Model Citizen Kit: the **Producer**, an MCP server for OBS.

- Read tools: `obs_status`, `preflight` (mic present / unmuted / fader / live level, game below mic, output resolution, fps, required scenes, disk, recording timecode), `health` (windowed render lag, encoder lag, network drops, fps, CPU, frame time, disk, stalled recording, bitrate), `scene_list`.
- Write tools: `scene_switch`, `record_start` / `record_stop`, `stream_start` (preflight gate with exact acknowledgement), `stream_stop` (needs confirm), `clip_marker` (OBS chapter + `markers.jsonl`).
- Guard in the client: six allowed write requests, protected mic, stream key never read or set.
- CLI `mc-producer` for every tool. 39 tests against a fake OBS.
- Verified live on OBS 33.0.3 / websocket 5.7.6: status, scenes, scene switch, record start (timecode moving), clip marker (chapter written to a Hybrid MOV recording), record stop.
