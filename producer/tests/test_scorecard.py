"""Gate scorecard: synthetic sessions with known answers. No OBS."""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from mcproducer.scorecard import Clock, build, numbers, split_router

T0 = 1_800_000_000.0     # wall clock at recording t = 0 (replay sessions)


def _w(p: Path, rows) -> None:
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))


def labels(tmp: Path, rows, meta=None, name="labels.jsonl") -> Path:
    m = {"type": "meta", "video": "/x/rec.mov", "labelled_span": [0, 600],
         "mike_team": {"match1": {"span": [0, 600], "team": "orange", "scoreboard_side": "left"}}}
    m.update(meta or {})
    p = tmp / name
    _w(p, [m] + rows)
    return p


def det(i, t, typ, data=None, drift=0.0):
    return {"id": i, "t": t, "type": typ, "conf": 0.9, "data": data or {}, "wall": T0 + t + drift}


def line(t_word, out, facts="", speaker="event", ev=None, ttfw=800):
    return {"ts": t_word - 1, "speaker": speaker, "in": facts, "out": out, "t_first_word": t_word,
            "ttfw_ms": ttfw, "eyes_event": ev}


def session(tmp: Path, turns, events, rows=None) -> Path:
    d = tmp / "sess"
    d.mkdir(exist_ok=True)
    _w(d / "turns.jsonl", turns)
    _w(d / "events.jsonl", events)
    _w(d / "commentary.jsonl", [])
    (d / "barge.json").write_text("[]")
    if rows:
        cols = list(rows[0])
        (d / "timestamps.csv").write_text(",".join(cols) + "\n" + "".join(
            ",".join(str(r.get(c, "")) for c in cols) + "\n" for r in rows))
    return d


GOALS = [
    {"t": 10.0, "type": "kickoff", "data": {}},
    {"t": 40.0, "type": "goal", "data": {"team": "orange", "score_left": 1, "score_right": 0}},
    {"t": 60.0, "type": "kickoff", "data": {}},
    {"t": 100.0, "type": "goal", "data": {"team": "blue", "score_left": 1, "score_right": 1}},
    {"t": 120.0, "type": "kickoff", "data": {}},
    {"t": 150.0, "type": "save", "data": {"by": "mike"}},
    {"t": 200.0, "type": "goal", "data": {"team": "orange", "score_left": 2, "score_right": 1}},
]
EVENTS = [det(0, 0.0, "mode", {"to": "countdown"}), det(1, 10.2, "kickoff"), det(2, 40.4, "goal_for"), det(3, 60.2, "kickoff"),
          det(4, 100.5, "goal_against"), det(5, 120.1, "kickoff"), det(6, 200.3, "goal_for"),
          det(7, 230.0, "mode", {"to": "menu"})]


def test_calls_scored_against_labels_not_the_detector(tmp_path):
    turns = [
        line(T0 + 41.5, "One-nil, lovely finish.", "GOAL for Mike's team. score: 1, 0",
             ev=EVENTS[2]),                                                # hit (+1.5 s)
        line(T0 + 105.0, "That goal against stings.", "GOAL AGAINST. score 1 1"),  # late (+5 s)
        line(T0 + 151.0, "Big save there."),            # hit: the detector never saw the save
        # goal at 200: the detector fired, she said nothing -> missed
    ]
    d = session(tmp_path, turns, EVENTS)
    md, res = build(d, [labels(tmp_path, GOALS)])
    c2 = res["C2"]
    # key: match_start 10 (missed), goal 40 (hit), goal 100 (late), save 150 (hit), goal 200
    assert (c2["key_moments"], c2["hit_le_3s"], c2["late"], c2["missed"]) == (5, 2, 1, 2)
    assert res["verdict"]["C2"] is False
    assert "**MISSED**" in md and "LATE" in md
    assert res["alignment"].startswith("replay")


def test_opening_kickoff_is_a_key_moment_only_at_0_0(tmp_path):
    d = session(tmp_path, [line(T0 + 11.0, "Kickoff, here we go.")], EVENTS)
    _, res = build(d, [labels(tmp_path, GOALS)])
    # key: match_start(10), goal 40, goal 100, save 150, goal 200
    assert res["C2"]["key_moments"] == 5
    mid = [dict(r) for r in GOALS]
    mid[1] = {"t": 40.0, "type": "goal", "data": {"team": "orange", "score_left": 4,
                                                  "score_right": 2}}
    _, res2 = build(d, [labels(tmp_path, mid, name="mid.jsonl")])
    assert res2["C2"]["key_moments"] == 4        # recording starts mid-match: no match_start


def test_wrong_goal_direction_is_a_misread(tmp_path):
    ev = det(2, 40.4, "goal_against")
    d = session(tmp_path, [line(T0 + 41.0, "Ouch, they scored.", ev=ev)],
                [EVENTS[0], EVENTS[1], ev, EVENTS[3], EVENTS[5]])
    md, res = build(d, [labels(tmp_path, GOALS)])
    assert res["C2"]["wrong"] == 1 and res["C3"]["misreads"] == 1
    assert "labels say goal_for" in md


def test_invented_numbers_scores_and_colours_are_flagged(tmp_path):
    turns = [
        line(T0 + 45.0, "Two-nil now, with 80 boost.", "score: Mike's team 1, other 0"),
        line(T0 + 46.0, "You're blue this time.", "score 1 0"),
        line(T0 + 47.0, "Rover750611 is all over it, one minute thirty-three left.",
             "clock 1:33"),                                       # name + compound: no flag
        line(T0 + 48.0, "Under three minutes left.", "clock 2:59"),  # rounding: no flag
    ]
    d = session(tmp_path, turns, EVENTS)
    md, res = build(d, [labels(tmp_path, GOALS)])
    text = md.split("## C3")[1].split("## C4")[0]
    assert "[2, 80]" in text and "(boost/clock)" in text
    assert "score 2-0; labels: Mike 1-0" in text
    assert "says Mike is blue; labels: orange" in text
    assert "Rover" not in text and "Under three" not in text
    assert res["C3"]["invented_fact_flags"] == 3
    assert res["verdict"]["C3"] is None          # flags go to the reviewer


def test_numbers_helper():
    assert numbers("thirty-three and two to one") == {33, 2}     # "one" is a pronoun
    assert numbers("clock 2:59", clock_round=True) == {2, 59, 3, 50, 60}
    assert 30 in numbers("clock 3:34", clock_round=True)        # "three-thirty left"
    assert numbers("abc123 zero") == {0}


def test_quiet_gap_over_45s_of_play_fails_c4(tmp_path):
    lab = [{"t": 0.0, "type": "kickoff", "data": {}},
           {"t": 120.0, "type": "goal", "data": {"team": "orange", "score_left": 1,
                                                 "score_right": 0}}]
    ev = [det(1, 0.2, "kickoff"), det(2, 120.3, "goal_for"), det(3, 60.0, "kickoff"),
          det(4, 125.0, "replay_start")]
    d = session(tmp_path, [line(T0 + 10, "Nice touch."), line(T0 + 100, "Good rotation."),
                           line(T0 + 121, "Goal! One-nil.", "score 1 0")], ev)
    md, res = build(d, [labels(tmp_path, lab + [{"t": 60.0, "type": "kickoff", "data": {}},
                                                {"t": 125.0, "type": "replay_start",
                                                 "data": {}}])])
    assert res["C4"]["gaps_over_45s"] == 1 and res["C4"]["longest_quiet_s"] == 50.0
    assert res["verdict"]["C4"] is False


def test_rate_repeats_and_family_fail_c6(tmp_path):
    many = [line(T0 + 10 + i * 5, f"Line number {chr(97 + i)} about the play, nothing else.",
                 speaker="silence") for i in range(12)]
    many.append(line(T0 + 80, "Line number a about the play, nothing else.", speaker="silence"))
    many.append(line(T0 + 85, "Your mom drives better.", speaker="silence"))
    d = session(tmp_path, many, EVENTS)
    md, res = build(d, [labels(tmp_path, GOALS)])
    assert res["C6"]["repeats"] >= 1 and res["C6"]["family_flags"] == 1
    assert res["verdict"]["C6"] is False


def test_mike_turns_latency_dead_air_and_repeated_questions(tmp_path):
    turns = [
        {"ts": T0 + 20, "speaker": "mike", "in": "what do you think", "out": "Bold choice.",
         "t_mike_end": T0 + 19, "t_first_word": T0 + 20.2, "ttfw_ms": 1200},
        {"ts": T0 + 30, "speaker": "mike", "in": "anyway", "out": "What car do you drive now?",
         "t_mike_end": T0 + 29, "t_first_word": T0 + 31, "ttfw_ms": 2000},
        {"ts": T0 + 50, "speaker": "mike", "in": "a Honda", "out": "",
         "t_mike_end": T0 + 49, "t_first_word": None, "ttfw_ms": None},          # dead air
        {"ts": T0 + 70, "speaker": "mike", "in": "ok", "out": "So what car do you drive now?",
         "t_mike_end": T0 + 69, "t_first_word": T0 + 73, "ttfw_ms": 4000},
        {"ts": T0 + 90, "speaker": "mike", "in": "Nova, clip that", "out": "",
         "handled": "router acted clip"},
    ]
    d = session(tmp_path, turns, EVENTS)
    md, res = build(d, [labels(tmp_path, GOALS)])
    c5 = res["C5"]
    assert c5["mike_turns"] == 4 and c5["router_handled"] == 1
    assert c5["median_first_word_s"] == 2.0 and c5["dead_air"] == 1
    assert c5["repeated_questions"] == 1
    assert res["verdict"]["C5"] is False


def test_router_entries_split_by_session_mic_and_scored_against_labels(tmp_path):
    def iso(w):
        return datetime.fromtimestamp(w).astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")
    turns = [{"ts": T0 + 90, "speaker": "mike", "in": "Nova, clip that", "out": "",
              "t_mike_end": T0 + 90, "handled": "router acted clip"},
             {"ts": T0 + 130, "speaker": "mike", "in": "Nova, BRB", "out": "",
              "t_mike_end": T0 + 130, "handled": "router acted brb"}]
    log = tmp_path / "router.jsonl"
    _w(log, [
        {"t": iso(T0 + 90), "heard": "Nova, clip that", "source": "host_mic", "status": "acted",
         "intent": "clip"},
        {"t": iso(T0 + 130), "heard": "Nova, BRB", "source": "host_mic", "status": "acted",
         "intent": "brb"},
        {"t": iso(T0 + 140), "heard": "Nova, switch to RL", "source": "host_mic",
         "status": "acted", "intent": "scene"},                       # another client: not ours
        {"t": iso(T0 + 150), "heard": "Nova, clip that", "source": "game_audio",
         "status": "ignored", "intent": None},                        # another client
    ])
    lab = GOALS + [{"t": 90.0, "type": "command", "data": {"intent": "clip"}},
                   {"t": 130.0, "type": "command", "data": {"intent": "mute"}}]
    d = session(tmp_path, turns, EVENTS)
    md, res = build(d, [labels(tmp_path, lab)], router_log=log)
    c = res["commands"]
    assert (c["entries"], c["other_clients"], c["fired"], c["non_host_fired"]) == (2, 2, 2, 0)
    assert (c["labelled"], c["correct"], c["wrong_or_missed"]) == (2, 1, 1)
    assert res["verdict"]["commands"] is False
    assert "another router client" in md


def test_replay_clock_drift_is_interpolated():
    clk = Clock([(0.0, 100.0), (100.0, 200.0), (200.0, 330.0)])   # reader fell 30 s behind
    assert clk.w(50) == 150.0 and clk.w(150) == 265.0 and clk.w(300) == 430.0
    assert clk.t(265.0) == 150.0
    assert clk.drift == 30.0


def test_live_session_aligns_from_the_recording_file_name(tmp_path):
    start = datetime(2026, 12, 2, 19, 5, 0).timestamp()
    live = [dict(det(1, 0, "kickoff"), t=5000.0 + 10.2, wall=start + 10.6),
            dict(det(2, 0, "goal_for"), t=5000.0 + 40.4, wall=start + 40.9)]
    d = session(tmp_path, [line(start + 42.0, "One-nil!", "score 1 0", ev=live[1])], live)
    lab = labels(tmp_path, GOALS[:2], {"video": "/m/2026-12-02 19-05-00.mov"})
    md, res = build(d, [lab])
    assert res["alignment"].startswith("recording file name")
    assert res["C2"]["hit_le_3s"] >= 1


def test_picks_the_label_file_that_matches(tmp_path):
    other = labels(tmp_path, [{"t": 300.0 + r["t"], **{k: v for k, v in r.items() if k != "t"}}
                              for r in GOALS], name="other.jsonl")
    right = labels(tmp_path, GOALS, name="right.jsonl")
    d = session(tmp_path, [line(T0 + 41.5, "One-nil.", "1 0")], EVENTS)
    _, res = build(d, [other, right])
    assert res["labels"].endswith("right.jsonl")


def test_c7_dry_run_and_reviewer_marks(tmp_path):
    rows = [{"kind": "turn", "chars": 20, "on_air": 0, "page_lead_ms": ""}]
    d = session(tmp_path, [line(T0 + 41.5, "One-nil.", "1 0")], EVENTS, rows)
    md, res = build(d, [labels(tmp_path, GOALS)])
    assert res["verdict"]["C7"] is None and "Dry run" in md
    lab = labels(tmp_path, GOALS, {"c7": {"voice_on_stream": True, "captions": True,
                                          "ai_label": False}}, name="c7.jsonl")
    _, res2 = build(d, [lab])
    assert res2["verdict"]["C7"] is False


def test_no_labels_still_writes_a_card(tmp_path):
    d = session(tmp_path, [line(T0 + 41.5, "One-nil.", "1 0")], EVENTS)
    md, res = build(d, [])
    assert res["alignment"] == "no labels given" and res["verdict"]["C2"] is None
    assert "## C7" in md


def test_cli_writes_markdown_and_json(tmp_path):
    d = session(tmp_path, [line(T0 + 41.5, "One-nil.", "1 0")], EVENTS)
    lab = labels(tmp_path, GOALS)
    out = tmp_path / "cards" / "s.md"
    r = subprocess.run([sys.executable, "-m", "mcproducer.cli", "scorecard", str(d), "--labels",
                        str(lab), "--router-log", str(tmp_path / "none.jsonl"), "--out", str(out)],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert out.read_text().startswith("# Gate scorecard")
    assert json.loads(out.with_suffix(".json").read_text())["C2"]["key_moments"] == 5
    bad = subprocess.run([sys.executable, "-m", "mcproducer.cli", "scorecard", str(tmp_path)],
                         capture_output=True, text=True, timeout=60)
    assert bad.returncode == 2


def test_hud_readouts_in_quiet_remarks_go_to_review(tmp_path):
    turns = [line(T0 + 15, "Grab a boost pad before the next push.", speaker="silence"),
             line(T0 + 30, "Up one with four minutes left.", "clock 4:00", speaker="silence")]
    d = session(tmp_path, turns, EVENTS)
    md, res = build(d, [labels(tmp_path, GOALS)])
    assert res["C4"]["hud_narration"] == 1 and "Up one with four" in md
    assert "boost pad" not in md.split("## C4")[1].split("## C5")[0]


def test_live_session_prefers_record_t0(tmp_path):
    start = datetime(2026, 12, 2, 19, 5, 0).timestamp()
    live = [dict(det(1, 0, "kickoff"), t=5000.0 + 10.2, wall=start + 2 + 10.6),
            dict(det(2, 0, "goal_for"), t=5000.0 + 40.4, wall=start + 2 + 40.9)]
    d = session(tmp_path, [line(start + 2 + 42.0, "One-nil!", "score 1 0", ev=live[1])], live)
    (d / "session.json").write_text(json.dumps({"record_t0": start + 2, "started": start}))
    lab = labels(tmp_path, GOALS[:2], {"video": "/m/2026-12-02 19-05-00.mov"})  # file name 2 s off
    md, res = build(d, [lab])
    assert res["alignment"].startswith("session.json record_t0")
    assert res["C2"]["hit_le_3s"] == 1


def test_live_session_only_takes_labels_of_its_own_recording(tmp_path):
    start = datetime(2026, 12, 2, 11, 5, 0).timestamp()
    live = [dict(det(1, 0, "kickoff"), t=5000.0 + 10.2, wall=start + 10.6),
            dict(det(2, 0, "goal_for"), t=5000.0 + 40.4, wall=start + 40.9)]
    d = session(tmp_path, [line(start + 42.0, "One-nil!", "score 1 0", ev=live[1])], live)
    (d / "session.json").write_text(json.dumps({"record_t0": start, "started": start}))
    (d / "recording.txt").write_text("/m/2026-12-02 11-05-00.mov\n")
    yesterday = labels(tmp_path, GOALS[:2], {"video": "/m/2026-12-01 20-12-29.mov"}, name="C.jsonl")
    _, res = build(d, [yesterday])
    assert res["labels"] is None and res["verdict"]["C2"] is None
    own = labels(tmp_path, GOALS[:2], {"video": "/m/2026-12-02 11-05-00.mov"}, name="G1.jsonl")
    _, res = build(d, [yesterday, own])
    assert res["labels"].endswith("G1.jsonl") and res["C2"]["hit_le_3s"] == 1


def test_record_t0_ignores_labels_whose_file_time_is_another_recording(tmp_path):
    start = datetime(2026, 12, 2, 11, 5, 0).timestamp()
    live = [dict(det(1, 0, "kickoff"), t=5000.0 + 10.2, wall=start + 10.6)]
    d = session(tmp_path, [line(start + 12.0, "Here we go.")], live)
    (d / "session.json").write_text(json.dumps({"record_t0": start, "started": start}))
    other = labels(tmp_path, GOALS, {"video": "/m/2026-12-01 20-12-29.mov"})
    _, res = build(d, [other])
    assert res["labels"] is None


def test_replay_of_an_unlabelled_video_does_not_fit_by_chance(tmp_path):
    # 10 detector anchors; only 3 happen to line up with the label file at one offset
    ts = [500.0, 530.0, 560.0, 610.0, 655.0, 700.0, 745.0, 790.0, 860.0, 905.0]
    ev = [det(i, t, "kickoff") for i, t in enumerate(ts)]
    chance = [{"t": t - 490.0, "type": "kickoff", "data": {}} for t in ts[:3]] + \
             [{"t": 400.0 + 37 * i, "type": "kickoff", "data": {}} for i in range(5)]
    d = session(tmp_path, [line(T0 + 501.0, "Kickoff.")], ev)
    _, res = build(d, [labels(tmp_path, chance, {"labelled_span": [0, 1000]})])
    assert res["labels"] is None


def test_router_acks_in_turns_are_not_commentary(tmp_path):
    acks = [dict(line(T0 + 20 + 5 * i, "Clipped.", speaker="mike"), handled="router: clip",
                 row={"kind": "command"}) for i in range(4)]
    d = session(tmp_path, [line(T0 + 41.5, "One-nil.", "1 0")] + acks, EVENTS)
    md, res = build(d, [labels(tmp_path, GOALS)])
    assert res["C6"]["repeats"] == 0
    assert res["C5"]["router_handled"] == 4 and res["C5"]["mike_turns"] == 0
    assert "Clipped." not in md.split("## Appendix")[0]
