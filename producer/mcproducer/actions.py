"""Write tools: scenes, recording, a gated go-live, clip markers.

Every write goes through a client whose guard allows only obs.WRITE_REQUESTS, never names the
protected mic, and never touches the stream key. Each function returns a dict and never raises.

Gates:
  * record_start and stream_start run preflight first. On any fail they refuse unless the caller
    passes `acknowledge` = exactly the list of failing check ids (the agent version of "type GO LIVE").
  * record_start then watches the recording timecode actually move.
  * stream_stop needs confirm=True.
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from . import core, secrets
from .config import Config
from .obs import OBS, OBSError, WRITE_REQUESTS


def _writer(cfg: Config) -> OBS:
    return OBS(cfg.url, lambda: secrets.password(cfg), read_only=False, protected=cfg.protected,
               timeout_s=cfg.timeout_s)


def _err(action: str, e: Exception, cfg: Config) -> dict:
    return {"ok": False, "action": action, **core._down(e, cfg)}


def _scene_names(scene_list: dict) -> list[str]:
    return [s["sceneName"] for s in reversed(scene_list.get("scenes", []))]  # OBS lists bottom-up


def _fails(report: dict) -> list[str]:
    return sorted(c["id"] for c in report.get("checks", []) if c["status"] == "fail")


async def _gate(cfg: Config, action: str, acknowledge: list[str] | None, listen_seconds: float) -> dict | None:
    """Run preflight. None = clear to proceed; otherwise the refusal to return."""
    report = await core.preflight(cfg, listen_seconds)
    fails = _fails(report)
    if not report.get("connected", True) or "obs_connected" in fails:
        return {"ok": False, "action": action, "refused": "OBS not reachable", "preflight": report}
    if fails and sorted(set(acknowledge or [])) != fails:
        return {"ok": False, "action": action,
                "refused": f"preflight has {len(fails)} fail(s): {', '.join(fails)}. Fix them, or tell the "
                           f"human each one and, only if they say go anyway, call again with "
                           f"acknowledge={fails}",
                "fails": fails, "preflight": report}
    return None


async def scene_list(cfg: Config) -> dict:
    try:
        async with core._client(cfg) as obs:
            sl = await obs.req("GetSceneList")
    except OBSError as e:
        return _err("scene_list", e, cfg)
    names = _scene_names(sl)
    return {"ok": True, "current": sl.get("currentProgramSceneName"), "scenes": names,
            "allowed": [n for n in names if not cfg.allowed_scenes or n in cfg.allowed_scenes]}


async def scene_switch(cfg: Config, scene: str) -> dict:
    if cfg.allowed_scenes and scene not in cfg.allowed_scenes:
        return {"ok": False, "action": "scene_switch",
                "refused": f"'{scene}' is not in allowed_scenes ({', '.join(cfg.allowed_scenes)})"}
    try:
        async with _writer(cfg) as obs:
            sl = await obs.req("GetSceneList")
            names = _scene_names(sl)
            if scene not in names:
                return {"ok": False, "action": "scene_switch",
                        "refused": f"no scene named '{scene}' (scenes: {', '.join(names)})"}
            before = sl.get("currentProgramSceneName")
            if before != scene:
                await obs.req("SetCurrentProgramScene", {"sceneName": scene})
            now = (await obs.req("GetCurrentProgramScene")).get("currentProgramSceneName")
    except OBSError as e:
        return _err("scene_switch", e, cfg)
    return {"ok": now == scene, "action": "scene_switch", "from": before, "scene": now}


async def _watch_record(obs: OBS, seconds: float) -> dict:
    """Wait for the recording to be active with a moving timecode, up to `seconds`."""
    deadline = time.monotonic() + max(seconds, 0.5)
    first = None
    last: dict = {}
    while time.monotonic() < deadline:
        last = await obs.req("GetRecordStatus")
        if last.get("outputActive"):
            if first is None:
                first = last
            elif last.get("outputDuration", 0) > first.get("outputDuration", 0):
                return {"moving": True, "timecode": last.get("outputTimecode")}
        await asyncio.sleep(0.25)
    return {"moving": False, "active": bool(last.get("outputActive")), "timecode": last.get("outputTimecode")}


async def record_start(cfg: Config, acknowledge: list[str] | None = None, listen_seconds: float = 0.0) -> dict:
    if refusal := await _gate(cfg, "record_start", acknowledge, listen_seconds):
        return refusal
    try:
        async with _writer(cfg) as obs:
            if (await obs.req("GetRecordStatus")).get("outputActive"):
                return {"ok": True, "action": "record_start", "already_recording": True}
            await obs.req("StartRecord")
            w = await _watch_record(obs, cfg.record_verify_s)
    except OBSError as e:
        return _err("record_start", e, cfg)
    if not w["moving"]:
        return {"ok": False, "action": "record_start", "started": True, **w,
                "problem": "OBS says it started but the recording timecode is not moving",
                "fix": "Check OBS now: Settings → Output → Recording (path, encoder) and the OBS log. "
                       "Tell the human before going on."}
    return {"ok": True, "action": "record_start", **w}


async def record_stop(cfg: Config) -> dict:
    try:
        async with _writer(cfg) as obs:
            if not (await obs.req("GetRecordStatus")).get("outputActive"):
                return {"ok": True, "action": "record_stop", "was_recording": False}
            r = await obs.req("StopRecord")
    except OBSError as e:
        return _err("record_stop", e, cfg)
    return {"ok": True, "action": "record_stop", "output_path": r.get("outputPath")}


async def stream_start(cfg: Config, acknowledge: list[str] | None = None, listen_seconds: float = 5.0) -> dict:
    if refusal := await _gate(cfg, "stream_start", acknowledge, listen_seconds):
        return refusal
    try:
        async with _writer(cfg) as obs:
            if (await obs.req("GetStreamStatus")).get("outputActive"):
                return {"ok": True, "action": "stream_start", "already_live": True}
            await obs.req("StartStream")
            live = False
            for _ in range(int(max(cfg.record_verify_s, 0.5) / 0.25) + 1):
                if (await obs.req("GetStreamStatus")).get("outputActive"):
                    live = True
                    break
                await asyncio.sleep(0.25)
    except OBSError as e:
        return _err("stream_start", e, cfg)
    if not live:
        return {"ok": False, "action": "stream_start", "started": True,
                "problem": "OBS accepted StartStream but the stream output is not active",
                "fix": "Check OBS's stream settings and connection; tell the human."}
    return {"ok": True, "action": "stream_start", "live": True, "acknowledged": sorted(acknowledge or [])}


async def stream_stop(cfg: Config, confirm: bool = False) -> dict:
    if not confirm:
        return {"ok": False, "action": "stream_stop",
                "refused": "ending the stream needs confirm=true; ask the human first"}
    try:
        async with _writer(cfg) as obs:
            if not (await obs.req("GetStreamStatus")).get("outputActive"):
                return {"ok": True, "action": "stream_stop", "was_live": False}
            await obs.req("StopStream")
    except OBSError as e:
        return _err("stream_stop", e, cfg)
    return {"ok": True, "action": "stream_stop", "live": False}


async def clip_marker(cfg: Config, label: str = "") -> dict:
    """Mark this moment: an OBS record chapter where supported + a line in markers.jsonl."""
    label = (label or "marker").strip()[:200]
    try:
        async with _writer(cfg) as obs:
            rec, stream = await asyncio.gather(obs.req("GetRecordStatus"), obs.req("GetStreamStatus"))
            recording, live = bool(rec.get("outputActive")), bool(stream.get("outputActive"))
            if not (recording or live):
                return {"ok": False, "action": "clip_marker", "refused": "not recording or streaming"}
            chapter: bool | str = False
            if recording:
                try:
                    await obs.req("CreateRecordChapter", {"chapterName": label})
                    chapter = True
                except OBSError as e:  # OBS < 30.2 or a format without chapters (needs Hybrid MP4/MOV)
                    chapter = f"not supported here ({e})"
            folder = cfg.markers_dir
            if not folder:
                d = await obs.req("GetRecordDirectory")
                folder = d.get("recordDirectory")
    except OBSError as e:
        return _err("clip_marker", e, cfg)
    entry = {"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "label": label,
             "record_timecode": rec.get("outputTimecode") if recording else None,
             "stream_timecode": stream.get("outputTimecode") if live else None}
    sidecar = None
    if folder:
        try:
            path = Path(folder).expanduser() / "markers.jsonl"
            with path.open("a") as f:
                f.write(json.dumps(entry) + "\n")
            sidecar = str(path)
        except OSError as e:
            sidecar = f"could not write ({e})"
    return {"ok": True, "action": "clip_marker", **entry, "chapter": chapter, "sidecar": sidecar}


assert {"SetCurrentProgramScene", "StartRecord", "StopRecord", "StartStream", "StopStream",
        "CreateRecordChapter"} == WRITE_REQUESTS
