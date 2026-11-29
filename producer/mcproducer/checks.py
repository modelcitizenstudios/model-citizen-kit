"""Preflight: read-only checks before you record or go live. Never changes OBS.

Each check returns {id, status: pass|warn|fail|skip, detail, fix}. `ready` = no fail.
The evaluators are pure functions so they can be tested without OBS.
"""
from __future__ import annotations

import asyncio
import math
from dataclasses import asdict, dataclass, field

from .config import Config
from .obs import OBS, OBSError

PASS, WARN, FAIL, SKIP = "pass", "warn", "fail", "skip"
NEG_INF_DB = -100.0  # OBS reports a fader at -inf as about -100 dB


@dataclass
class Check:
    id: str
    status: str
    detail: str
    fix: str = ""


@dataclass
class Report:
    ready: bool
    checks: list[Check] = field(default_factory=list)
    obs: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        counts = {s: sum(c.status == s for c in self.checks) for s in (PASS, WARN, FAIL, SKIP)}
        return {"ready": self.ready, "summary": counts, "obs": self.obs,
                "checks": [asdict(c) for c in self.checks]}


def _db(x: float) -> str:
    return "-inf" if x == -math.inf or x <= NEG_INF_DB else f"{x:.1f} dB"


# ---- pure evaluators -------------------------------------------------------------------------

def eval_mic_unmuted(name: str, muted: bool) -> Check:
    if muted:
        return Check("mic_unmuted", FAIL, f"{name} is muted in OBS: your voice won't be recorded",
                     f"Unmute {name} in the OBS audio mixer yourself (the Producer never changes your mic)")
    return Check("mic_unmuted", PASS, f"{name} is unmuted")


def eval_mic_fader(name: str, fader_db: float, cfg: Config) -> Check:
    if fader_db <= NEG_INF_DB:
        return Check("mic_fader", FAIL, f"{name} fader is at -inf", f"Raise the {name} fader in OBS")
    if fader_db < cfg.mic_fader_warn_db:
        return Check("mic_fader", WARN, f"{name} fader at {_db(fader_db)} (low)",
                     f"Raise the {name} fader toward 0 dB in OBS")
    return Check("mic_fader", PASS, f"{name} fader at {_db(fader_db)}")


def eval_mic_level(name: str, peak_db: float | None, listened_s: float, cfg: Config) -> Check:
    if listened_s <= 0:
        return Check("mic_level", SKIP, "not measured (listen_seconds=0)")
    if peak_db is None or peak_db < cfg.mic_silent_db:
        return Check("mic_level", FAIL, f"{name} silent for {listened_s:.0f} s "
                     f"(peak {_db(peak_db if peak_db is not None else -math.inf)})",
                     "Talk during the check. Still silent: check the mic's own mute button, the cable, "
                     "and the OBS input device")
    if peak_db > cfg.mic_clip_db:
        return Check("mic_level", FAIL, f"{name} clipping (peak {_db(peak_db)})",
                     "Turn the mic gain down or sit further back")
    if peak_db > cfg.mic_pass_max_db:
        return Check("mic_level", WARN, f"{name} hot (peak {_db(peak_db)}, target "
                     f"{cfg.mic_pass_min_db:.0f} to {cfg.mic_pass_max_db:.0f})", "Lower the mic gain a little")
    if peak_db < cfg.mic_pass_min_db:
        status = WARN if peak_db >= cfg.mic_quiet_db else FAIL
        return Check("mic_level", status, f"{name} too quiet (peak {_db(peak_db)}, target "
                     f"{cfg.mic_pass_min_db:.0f} to {cfg.mic_pass_max_db:.0f})",
                     "Raise the mic gain or move closer to the mic")
    return Check("mic_level", PASS, f"{name} peak {_db(peak_db)} while talking")


def eval_game_below_mic(name: str, fader_db: float | None, cfg: Config) -> Check:
    if fader_db is None:
        return Check("game_below_mic", SKIP, f"no '{name}' input in OBS")
    if fader_db > cfg.game_max_fader_db:
        return Check("game_below_mic", WARN, f"{name} fader at {_db(fader_db)}: game may drown the voice",
                     f"Lower {name} to {cfg.game_max_fader_db:.0f} dB or below")
    return Check("game_below_mic", PASS, f"{name} fader at {_db(fader_db)}")


def eval_video(v: dict, cfg: Config) -> list[Check]:
    w, h = v.get("outputWidth"), v.get("outputHeight")
    fps = v["fpsNumerator"] / v["fpsDenominator"] if v.get("fpsDenominator") else None
    fps_s = f"{fps:g}" if fps else "?"
    out = []
    if h is None or h < cfg.min_height:
        out.append(Check("output_resolution", FAIL, f"output {w}x{h} (canvas {v.get('baseWidth')}x"
                         f"{v.get('baseHeight')}), below {cfg.min_height}p",
                         f"OBS → Settings → Video: set Output (Scaled) Resolution to {cfg.min_height}p or higher"))
    else:
        out.append(Check("output_resolution", PASS, f"output {w}x{h}@{fps_s}"))
    if cfg.fps is None:
        out.append(Check("fps", SKIP, f"{fps_s} fps (no target set)"))
    elif fps is None or abs(fps - cfg.fps) > 0.5:
        out.append(Check("fps", WARN, f"{fps_s} fps, target {cfg.fps}",
                         f"OBS → Settings → Video: set Common FPS Values to {cfg.fps}"))
    else:
        out.append(Check("fps", PASS, f"{fps_s} fps"))
    return out


def eval_scenes(scenes: list[str], cfg: Config) -> Check:
    if not cfg.required_scenes:
        return Check("scenes_present", SKIP, f"{len(scenes)} scenes (none required in config)")
    missing = [s for s in cfg.required_scenes if s not in scenes]
    if missing:
        return Check("scenes_present", FAIL, f"missing scene(s): {', '.join(missing)}",
                     "Create them in OBS (Scenes panel → +), names must match exactly")
    return Check("scenes_present", PASS, f"all {len(cfg.required_scenes)} required scenes present")


def eval_disk(free_gb: float | None, rec_dir: str | None, cfg: Config) -> Check:
    if free_gb is None:
        return Check("disk_space", FAIL, f"can't read free space for {rec_dir or 'the record folder'}",
                     "OBS → Settings → Output → Recording Path: pick a folder that exists")
    where = f" in {rec_dir}" if rec_dir else ""
    if free_gb < cfg.warn_free_gb:
        return Check("disk_space", FAIL, f"{free_gb:.0f} GB free{where}",
                     f"Free up space; aim for {cfg.min_free_gb:.0f} GB+ (1080p60 ≈ 5–10 GB/hour)")
    if free_gb < cfg.min_free_gb:
        return Check("disk_space", WARN, f"{free_gb:.0f} GB free{where} (target {cfg.min_free_gb:.0f} GB)",
                     "Free up space before a long recording")
    return Check("disk_space", PASS, f"{free_gb:.0f} GB free{where}")


def eval_recording(r1: dict, r2: dict) -> Check:
    if not r2.get("outputActive"):
        return Check("recording_active", FAIL, "OBS is not recording", "Start recording in OBS")
    if r2.get("outputPaused"):
        return Check("recording_active", FAIL, "recording is paused", "Resume the recording in OBS")
    if (r2.get("outputDuration") or 0) <= (r1.get("outputDuration") or 0):
        return Check("recording_active", FAIL, f"recording timecode stuck at {r2.get('outputTimecode')}",
                     "Stop and restart the recording; check the disk and the encoder")
    return Check("recording_active", PASS, f"recording, timecode {r2.get('outputTimecode')} and moving")


# ---- the run ---------------------------------------------------------------------------------

async def _maybe(coro):
    try:
        return await coro
    except OBSError:
        return None


async def preflight(obs: OBS, cfg: Config, listen_seconds: float = 5.0,
                    expect_recording: bool = False) -> Report:
    """Run all checks. If listen_seconds > 0 the client must have been opened with meters=True."""
    checks = [Check("obs_connected", PASS, f"OBS {obs.version.get('obs')}, websocket {obs.version.get('websocket')}")]
    mic = cfg.mic_input
    inputs = await obs.req("GetInputList")
    names = {i["inputName"] for i in inputs.get("inputs", [])}

    if mic not in names:
        checks.append(Check("mic_present", FAIL, f"no input named '{mic}' in OBS",
                            f"Add your mic as an audio input in OBS, or set mic_input in producer.toml "
                            f"(inputs: {', '.join(sorted(names)) or 'none'})"))
    else:
        checks.append(Check("mic_present", PASS, f"'{mic}' found"))
        muted = (await obs.req("GetInputMute", {"inputName": mic}))["inputMuted"]
        checks.append(eval_mic_unmuted(mic, bool(muted)))
        checks.append(eval_mic_fader(mic, (await obs.req("GetInputVolume", {"inputName": mic}))["inputVolumeDb"], cfg))

    game = cfg.game_input
    if game:
        g = await _maybe(obs.req("GetInputVolume", {"inputName": game})) if game in names else None
        checks.append(eval_game_below_mic(game, g["inputVolumeDb"] if g else None, cfg))

    video, scenes, stats, rdir, rec1 = await asyncio.gather(
        obs.req("GetVideoSettings"), obs.req("GetSceneList"), obs.req("GetStats"),
        _maybe(obs.req("GetRecordDirectory")), obs.req("GetRecordStatus"))
    checks += eval_video(video, cfg)
    scene_names = [s["sceneName"] for s in reversed(scenes.get("scenes", []))]  # OBS lists bottom-up
    checks.append(eval_scenes(scene_names, cfg))
    mb = stats.get("availableDiskSpace")
    checks.append(eval_disk(mb / 1024 if mb is not None else None,
                            rdir.get("recordDirectory") if rdir else None, cfg))

    # timed part: listen to the mic and/or watch the record timecode move
    wait = max(listen_seconds if mic in names else 0, 1.5 if expect_recording else 0)
    if wait:
        obs.reset_peaks()
        await asyncio.sleep(wait)
    if mic in names:
        checks.append(eval_mic_level(mic, obs.peaks_db.get(mic) if obs.meters else None,
                                     listen_seconds if obs.meters else 0, cfg))
    if expect_recording:
        checks.append(eval_recording(rec1, await obs.req("GetRecordStatus")))

    order = ["obs_connected", "mic_present", "mic_unmuted", "mic_fader", "mic_level", "game_below_mic",
             "output_resolution", "fps", "scenes_present", "disk_space", "recording_active"]
    checks.sort(key=lambda c: order.index(c.id))
    return Report(ready=not any(c.status == FAIL for c in checks), checks=checks,
                  obs={**obs.version, "scene": scenes.get("currentProgramSceneName"),
                       "scenes": scene_names, "recording": bool(rec1.get("outputActive"))})
