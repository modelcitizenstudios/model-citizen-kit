"""mc-producer serve | status | preflight | health | scenes | scene | record-start | record-stop |
stream-start | stream-stop | marker | router"""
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


async def _router_loop(cfg, jsonl: bool) -> int:
    """Interactive: each line is what the host said. Start a line with '@game_audio ' (or any
    '@source ') to send it from another source. Ctrl-D quits."""
    from dataclasses import asdict

    from .router import HOST, HttpHooks, Router

    def say(line: str) -> None:
        print(json.dumps({"say": line}) if jsonl else f"   says: {line}", flush=True)

    r = Router(cfg, hooks=HttpHooks.from_config(cfg), on_say=say)
    if not jsonl:
        print(f"wake words: {', '.join(cfg.wake_words)} · scenes: {', '.join(r.scenes) or '(any)'} · "
              f"hooks: {'on' if r.hooks else 'off'} · log: {r.log_dir}/router-*.jsonl", file=sys.stderr)
    loop = asyncio.get_running_loop()
    while True:
        if not jsonl:
            print("host> ", end="", flush=True, file=sys.stderr)
        line = await loop.run_in_executor(None, sys.stdin.readline)
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        if jsonl:
            try:
                msg = json.loads(line)
                text, source = str(msg.get("text", "")), str(msg.get("source", HOST))
            except (ValueError, AttributeError):
                print(json.dumps({"error": "bad json"}), flush=True)
                continue
        else:
            source = HOST
            if line.startswith("@"):
                source, _, line = line[1:].partition(" ")
            text = line
        if source == "self":            # what the co-host just said (echo guard)
            r.heard_self(text)
            continue
        rep = await r.hear(text, source)
        if jsonl:
            d = asdict(rep)
            d.pop("lines")              # already sent as {"say"} lines
            print(json.dumps(d), flush=True)
        else:
            print(f"   [{rep.status}{' ' + rep.intent if rep.intent else ''}"
                  f"{' ' + rep.arg if rep.arg else ''}{' via ' + rep.via if rep.via else ''}]", flush=True)
    await r.wait_idle()
    return 0


def _scorecard(a) -> int:
    from pathlib import Path

    from .scorecard import build as build_card
    d = Path(a.session).expanduser()
    if not (d / "turns.jsonl").exists():
        print(f"no turns.jsonl in {d}", file=sys.stderr)
        return 2
    md, res = build_card(d, [Path(p).expanduser() for p in a.labels],
                         router_log=Path(a.router_log).expanduser() if a.router_log else None,
                         events_path=Path(a.events).expanduser() if a.events else None,
                         offset=a.offset, game=a.game)
    if a.out:
        out = Path(a.out).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(md)
        out.with_suffix(".json").write_text(json.dumps(res, indent=1, default=str) + "\n")
        print(f"wrote {out}")
    else:
        print(md)
    return 0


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
    rt = sub.add_parser("router", help="voice command router: type what the host says, or --jsonl on stdin")
    rt.add_argument("--jsonl", action="store_true",
                    help='read {"text", "source"} lines, write one JSON reply per line (+ {"say"} lines)')
    gs = sub.add_parser("scorecard", help="independent gate scorecard (C1-C7 + commands) for a "
                        "co-host session dir; no OBS")
    gs.add_argument("session", help="session dir with turns.jsonl, events.jsonl, timestamps.csv")
    gs.add_argument("--labels", action="append", default=[], metavar="JSONL",
                    help="hand labels (repeatable; the one that lines up with the session is used)")
    gs.add_argument("--router-log", help="default: ~/.model-citizen-producer/router-<day>.jsonl")
    gs.add_argument("--events", help="detector event log (default: <session>/events.jsonl)")
    gs.add_argument("--offset", type=float, help="wall clock = label t + OFFSET (skip auto-align)")
    gs.add_argument("--game", choices=["rl", "gta"], default="rl")
    gs.add_argument("--out", help="write the markdown here (and <out>.json) instead of stdout")
    a = ap.parse_args(argv)
    if a.cmd == "scorecard":
        return _scorecard(a)
    cfg = load(a.config)
    if a.cmd == "router":
        return asyncio.run(_router_loop(cfg, a.jsonl))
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
