"""mc-producer serve | status | preflight | health | scenes | scene | record-start | record-stop |
stream-start | stream-stop | marker"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys

from . import actions, core
from .config import load

ICON = {"pass": "●", "warn": "▲", "fail": "✖", "skip": "○"}


def _print_preflight(r: dict) -> None:
    for c in r.get("checks", []):
        print(f"{ICON[c['status']]} {c['status'].upper():4} {c['id']:18} {c['detail']}")
        if c.get("fix") and c["status"] in ("warn", "fail"):
            print(f"{'':25}fix: {c['fix']}")
    print("\nREADY" if r.get("ready") else "\nNOT READY")


def _print_health(r: dict) -> None:
    if not r.get("connected"):
        print(f"✖ {r.get('error')}")
        return
    f = lambda v, u="%": "—" if v is None else f"{v}{u}"  # noqa: E731
    print(f"{r['status'].upper()}  window {r['window_s']} s  rec {r['record_timecode'] or 'off'}  "
          f"live {r['stream_timecode'] or 'off'}")
    print(f"render lag {f(r['render_lag_pct'])}  encoder lag {f(r['encoder_lag_pct'])}  "
          f"net drops {f(r['network_drop_pct'])}  fps {r['fps']}/{r['target_fps']}  cpu {f(r['cpu_pct'])}  "
          f"render {f(r['frame_render_ms'], ' ms')}  disk {f(r['disk_free_gb'], ' GB')}")
    for a in r["alerts"]:
        print(f"{ICON[a['status']]} {a['id']}: {a['detail']}  (fix: {a['fix']})")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="mc-producer")
    ap.add_argument("--config")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="run the MCP server on stdio")
    sub.add_parser("status")
    p = sub.add_parser("preflight")
    p.add_argument("--listen", type=float, default=5.0, help="seconds to listen to the mic (talk!)")
    p.add_argument("--expect-recording", action="store_true")
    p.add_argument("--json", action="store_true")
    h = sub.add_parser("health")
    h.add_argument("--window", type=float, default=5.0)
    h.add_argument("--json", action="store_true")
    sub.add_parser("scenes")
    sc = sub.add_parser("scene", help="switch the program scene")
    sc.add_argument("name")
    for name in ("record-start", "stream-start"):
        w = sub.add_parser(name, help="runs preflight first; refuses on any fail unless every fail id is --ack'ed")
        w.add_argument("--ack", action="append", default=[], metavar="CHECK_ID")
        w.add_argument("--listen", type=float, default=0.0 if name == "record-start" else 5.0)
    sub.add_parser("record-stop")
    ss = sub.add_parser("stream-stop")
    ss.add_argument("--yes", action="store_true", help="required: really end the stream")
    m = sub.add_parser("marker", help="drop a clip marker")
    m.add_argument("label", nargs="?", default="")
    a = ap.parse_args(argv)
    cfg = load(a.config)
    if a.cmd == "serve":
        from .server import build
        build(cfg).run()
        return 0
    if a.cmd == "status":
        print(json.dumps(asyncio.run(core.status(cfg)), indent=2))
        return 0
    if a.cmd == "preflight":
        if a.listen > 0 and not a.json:
            print(f"Listening to the mic for {a.listen:g} s: talk normally now…", file=sys.stderr)
        r = asyncio.run(core.preflight(cfg, a.listen, a.expect_recording))
        print(json.dumps(r, indent=2)) if a.json else _print_preflight(r)
        return 0 if r.get("ready") else 1
    writes = {"scenes": lambda: actions.scene_list(cfg),
              "scene": lambda: actions.scene_switch(cfg, a.name),
              "record-start": lambda: actions.record_start(cfg, a.ack, a.listen),
              "record-stop": lambda: actions.record_stop(cfg),
              "stream-start": lambda: actions.stream_start(cfg, a.ack, a.listen),
              "stream-stop": lambda: actions.stream_stop(cfg, a.yes),
              "marker": lambda: actions.clip_marker(cfg, a.label)}
    if a.cmd in writes:
        r = asyncio.run(writes[a.cmd]())
        print(json.dumps(r, indent=2))
        return 0 if r.get("ok") else 1
    r = asyncio.run(core.health(cfg, a.window))
    print(json.dumps(r, indent=2)) if a.json else _print_health(r)
    return 0 if r.get("status") != "fail" else 1


if __name__ == "__main__":
    sys.exit(main())
