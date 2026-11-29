"""Health: rates over a short window, not lifetime totals.

A lifetime 0.4% can hide a 20% spike happening right now. Two samples, window_seconds apart.
Read-only.
"""
from __future__ import annotations

import asyncio
import time

from .checks import FAIL, PASS, WARN
from .config import Config
from .obs import OBS


async def sample(obs: OBS) -> dict:
    stats, stream, rec, video = await asyncio.gather(
        obs.req("GetStats"), obs.req("GetStreamStatus"), obs.req("GetRecordStatus"), obs.req("GetVideoSettings"))
    return {"t": time.monotonic(), "stats": stats, "stream": stream, "rec": rec, "video": video}


def _pct(d_bad: float, d_total: float) -> float | None:
    return round(100 * d_bad / d_total, 2) if d_total > 0 else None


def _level(pct: float | None, cfg: Config) -> str:
    if pct is None:
        return PASS
    return FAIL if pct > cfg.lag_fail_pct else WARN if pct > cfg.lag_warn_pct else PASS


def evaluate(a: dict, b: dict, cfg: Config) -> dict:
    sa, sb = a["stats"], b["stats"]
    st_a, st_b = a["stream"], b["stream"]
    dt = b["t"] - a["t"]
    v = b["video"]
    target_fps = v["fpsNumerator"] / v["fpsDenominator"] if v.get("fpsDenominator") else None
    streaming, recording = bool(st_b.get("outputActive")), bool(b["rec"].get("outputActive"))

    render = _pct(sb["renderSkippedFrames"] - sa["renderSkippedFrames"],
                  sb["renderTotalFrames"] - sa["renderTotalFrames"])
    encode = _pct(sb["outputSkippedFrames"] - sa["outputSkippedFrames"],
                  sb["outputTotalFrames"] - sa["outputTotalFrames"])
    net = kbps = None
    if streaming and st_a.get("outputActive"):
        net = _pct((st_b.get("outputSkippedFrames") or 0) - (st_a.get("outputSkippedFrames") or 0),
                   (st_b.get("outputTotalFrames") or 0) - (st_a.get("outputTotalFrames") or 0))
        if dt > 0:
            kbps = round(((st_b.get("outputBytes") or 0) - (st_a.get("outputBytes") or 0)) * 8 / 1000 / dt)

    alerts: list[dict] = []

    def alert(id_, level, detail, fix=""):
        if level != PASS:
            alerts.append({"id": id_, "status": level, "detail": detail, "fix": fix})

    alert("render_lag", _level(render, cfg), f"{render}% frames missed by the renderer (GPU)",
          "Lower the canvas/scene load: fewer or lighter browser sources, cap their fps; check the GPU")
    alert("encoder_lag", _level(encode, cfg), f"{encode}% frames skipped by the encoder",
          "Use a hardware encoder or a faster preset; lower output resolution or fps")
    alert("network_drops", _level(net, cfg), f"{net}% frames dropped on the network",
          "Lower the stream bitrate; use wired ethernet")
    if streaming and st_b.get("outputReconnecting"):
        alert("network_drops", FAIL, "stream is reconnecting", "Check the network; OBS is retrying")
    fps = sb.get("activeFps")
    if target_fps and fps is not None and fps < 0.95 * target_fps:
        alert("fps", WARN, f"{fps:.1f} fps (target {target_fps:g})", "Something is overloading OBS; see the lag alerts")
    cpu = sb.get("cpuUsage")
    if cpu is not None and cpu > cfg.cpu_warn_pct:
        alert("cpu", WARN, f"OBS CPU {cpu:.0f}%", "Close other heavy apps or lower encoder load")
    frt, budget = sb.get("averageFrameRenderTime"), (1000 / target_fps if target_fps else None)
    if frt is not None and budget and frt > budget:
        alert("render_time", WARN, f"frame render {frt:.1f} ms (budget {budget:.1f} ms)",
              "Scene too heavy for the frame rate; simplify sources")
    mb = sb.get("availableDiskSpace")
    gb = mb / 1024 if mb is not None else None
    if gb is not None and gb < cfg.min_free_gb:
        alert("disk", FAIL if gb < cfg.warn_free_gb else WARN, f"{gb:.0f} GB free", "Free up disk space")
    if recording and a["rec"].get("outputActive") and not b["rec"].get("outputPaused") \
            and (b["rec"].get("outputDuration") or 0) <= (a["rec"].get("outputDuration") or 0):
        alert("recording_stalled", FAIL, f"recording timecode stuck at {b['rec'].get('outputTimecode')}",
              "Stop and restart the recording; check the disk and the encoder")

    status = FAIL if any(x["status"] == FAIL for x in alerts) else WARN if alerts else PASS
    return {
        "status": status, "window_s": round(dt, 2), "alerts": alerts,
        "streaming": streaming, "recording": recording,
        "stream_timecode": st_b.get("outputTimecode") if streaming else None,
        "record_timecode": b["rec"].get("outputTimecode") if recording else None,
        "render_lag_pct": render, "encoder_lag_pct": encode, "network_drop_pct": net, "kbps": kbps,
        "fps": round(fps, 1) if fps is not None else None, "target_fps": target_fps,
        "cpu_pct": round(cpu, 1) if cpu is not None else None,
        "memory_mb": round(sb.get("memoryUsage") or 0), "frame_render_ms": round(frt, 2) if frt is not None else None,
        "disk_free_gb": round(gb, 1) if gb is not None else None,
        "lifetime": {"render_skipped": sb.get("renderSkippedFrames"), "render_total": sb.get("renderTotalFrames"),
                     "encoder_skipped": sb.get("outputSkippedFrames"), "encoder_total": sb.get("outputTotalFrames")},
    }


async def health(obs: OBS, cfg: Config, window_seconds: float = 5.0) -> dict:
    a = await sample(obs)
    await asyncio.sleep(max(window_seconds, 0.5))
    return evaluate(a, await sample(obs), cfg)
