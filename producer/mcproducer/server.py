"""MCP server (stdio). Read tools: obs_status, preflight, health, scene_list.
Write tools (guarded, see actions.py): scene_switch, record_start/stop, stream_start/stop, clip_marker."""
from __future__ import annotations

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from . import __version__, actions, core
from .config import Config, load


READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
ENDS = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False)


def build(cfg: Config | None = None) -> MCPServer:
    cfg = cfg or load()
    mcp = MCPServer("model-citizen-producer", version=__version__, instructions=(
        "A careful producer for OBS. Run `preflight` before any recording or stream and tell the human "
        "about every fail and warn, with its fix. The human must talk during preflight's listen window so "
        "the mic level can be measured: say so before calling it. Use `health` while live. The write tools can "
        "switch scenes, start/stop recording and streaming, and drop clip markers, nothing else: the human's "
        "mic is never touched and the stream key is never read. record_start and stream_start refuse on a "
        "failing preflight; never pass `acknowledge` unless the human heard every failing check and said "
        "go anyway. Ask the human before stream_stop."))

    @mcp.tool(annotations=READ_ONLY)
    async def obs_status() -> dict:
        """Is OBS connected; versions; streaming/recording state + timecodes; current program scene."""
        return await core.status(cfg)

    @mcp.tool(annotations=READ_ONLY)
    async def preflight(listen_seconds: float = 5.0, expect_recording: bool = False) -> dict:
        """Read-only pre-show checklist: mic present/unmuted/fader/level, game audio below mic, output
        resolution + fps, required scenes, free disk, and (if expect_recording) that the recording timecode
        is moving. Ask the human to talk for the whole listen_seconds window (0 skips the level check).
        Returns ready=false if any check fails; each check carries a human-readable fix."""
        return await core.preflight(cfg, listen_seconds, expect_recording)

    @mcp.tool(annotations=READ_ONLY)
    async def health(window_seconds: float = 5.0) -> dict:
        """Live health over the last window_seconds (rates, not lifetime totals): render lag, encoder lag,
        network drops, fps vs target, CPU, frame render time, disk, recording stalled, bitrate.
        status is pass|warn|fail with an alerts list."""
        return await core.health(cfg, window_seconds)

    @mcp.tool(annotations=READ_ONLY)
    async def scene_list() -> dict:
        """Scenes in OBS, the current program scene, and which ones scene_switch may switch to."""
        return await actions.scene_list(cfg)

    @mcp.tool(annotations=WRITE)
    async def scene_switch(scene: str) -> dict:
        """Switch the program scene. Refuses scenes that don't exist or aren't in allowed_scenes."""
        return await actions.scene_switch(cfg, scene)

    @mcp.tool(annotations=WRITE)
    async def record_start(acknowledge: list[str] | None = None, listen_seconds: float = 0.0) -> dict:
        """Start recording. Runs preflight first and refuses on any fail unless `acknowledge` is exactly the
        list of failing check ids (only after the human heard them and said go). Then checks the recording
        timecode is actually moving; ok=false if it isn't."""
        return await actions.record_start(cfg, acknowledge, listen_seconds)

    @mcp.tool(annotations=ENDS)
    async def record_stop() -> dict:
        """Stop recording. Returns the file path OBS wrote."""
        return await actions.record_stop(cfg)

    @mcp.tool(annotations=WRITE)
    async def stream_start(acknowledge: list[str] | None = None, listen_seconds: float = 5.0) -> dict:
        """Go live. Runs preflight first (the human talks for listen_seconds) and refuses on any fail unless
        `acknowledge` is exactly the list of failing check ids, which you pass only after telling the human
        each one and hearing them say go anyway."""
        return await actions.stream_start(cfg, acknowledge, listen_seconds)

    @mcp.tool(annotations=ENDS)
    async def stream_stop(confirm: bool = False) -> dict:
        """End the stream. Refuses unless confirm=true; ask the human first."""
        return await actions.stream_stop(cfg, confirm)

    @mcp.tool(annotations=WRITE)
    async def clip_marker(label: str = "") -> dict:
        """Mark this moment for the clip editor: an OBS record chapter where supported (OBS 30.2+, Hybrid
        MP4) plus a line in markers.jsonl beside the recordings. Needs recording or streaming."""
        return await actions.clip_marker(cfg, label)

    return mcp


def main(config_path: str | None = None) -> None:
    build(load(config_path)).run()
