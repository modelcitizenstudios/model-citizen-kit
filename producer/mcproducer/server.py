"""MCP server (stdio). Week 1 tools are read-only: obs_status, preflight, health."""
from __future__ import annotations

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from . import __version__, core
from .config import Config, load


READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)


def build(cfg: Config | None = None) -> MCPServer:
    cfg = cfg or load()
    mcp = MCPServer("model-citizen-producer", version=__version__, instructions=(
        "A careful producer for OBS. Run `preflight` before any recording or stream and tell the human "
        "about every fail and warn, with its fix. The human must talk during preflight's listen window so "
        "the mic level can be measured: say so before calling it. Use `health` while live. These tools never "
        "change OBS; the human's mic is never touched and the stream key is never read."))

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

    return mcp


def main(config_path: str | None = None) -> None:
    build(load(config_path)).run()
