# Changelog

## v0.1.0 (unreleased)
First release of the Model Citizen Kit: the **Producer**, an MCP server for OBS.

- Read tools: `obs_status`, `preflight` (mic present / unmuted / fader / live level, game below mic, output resolution, fps, required scenes, disk, recording timecode), `health` (windowed render lag, encoder lag, network drops, fps, CPU, frame time, disk, stalled recording, bitrate), `scene_list`.
- Write tools: `scene_switch`, `record_start` / `record_stop`, `stream_start` (preflight gate with exact acknowledgement), `stream_stop` (needs confirm), `clip_marker` (OBS chapter + `markers.jsonl`).
- Guard in the client: six allowed write requests, protected mic, stream key never read or set.
- CLI `mc-producer` for every tool. 39 tests against a fake OBS.
- Verified live on OBS 33.0.3 / websocket 5.7.6: status, scenes, scene switch, record start (timecode moving), clip marker (chapter written to a Hybrid MOV recording), record stop.
