"""Independent gate scorecard for a co-host commentary session.

    mc-producer scorecard <session dir> --labels labels.jsonl [--router-log F] [--out card.md]

Reads the host app's session logs (turns.jsonl, the event detector's events.jsonl, commentary.jsonl,
timestamps.csv, barge.json), the voice router's action log, and hand labels made by a reviewer
who watched the recording. Writes a markdown scorecard for every gate line C1-C7 plus voice
commands.

Ground truth is the hand labels, never the host app's own detector: a moment counts as called only
if a spoken line lands near the *labelled* time. The automatic checks (numbers she wasn't given,
wrong scores, wrong team colour, repeats) are flags for the reviewer, not a verdict; the reviewer
and the human decide. Nothing here reads or writes OBS.

Label file (JSONL, times in seconds of the recording):
    {"type": "meta", "video": ".../2026-12-01 15-20-57.mov", "labelled_span": [0, 583.5],
     "mike_team": {"match1": {"span": [41, 535], "team": "orange", "scoreboard_side": "left"}},
     "c7": {"voice_on_stream": true, "captions": true, "ai_label": true}}      # c7 optional
    {"t": 87.9, "type": "goal", "data": {"team": "orange", "score_left": 1, "score_right": 0}}
    {"t": 59.1, "type": "demo", "data": {"mike": "demolished"}}
    {"t": 312.0, "type": "command", "data": {"intent": "clip"}}                # what the host said
"""
from __future__ import annotations

import csv
import difflib
import json
import re
import statistics
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

# ---- gate bars (core showcase gate v1) ----
CALL_HIT_S = 3.0        # C2: first word <= 3 s after the moment
CALL_WINDOW_S = 10.0    # a line up to 10 s later still counts, as "late"
CALL_PCT = 0.80
QUIET_S = 45.0          # C4: a remark at least every ~45 s of play
RATE_MAX_PER_MIN = 4.0  # C6: <= ~1 remark / 15 s
MIKE_TTFW_S = 3.0       # C5: median first word
DEAD_AIR_S = 5.0        # C5: no word this long after Mike's last word = dead air
CONSENSUS_FRAC = 0.6    # share of detector anchors a consensus fit must match
MISREADS_PER_20 = 1     # C3

# Key moments per game (C2). Everything else labelled is reported but not scored.
KEY = {
    "rl": {"goal", "save", "demo", "match_end", "overtime", "match_start", "whiff"},
    "gta": {"wasted", "busted", "wanted_up", "wanted_down", "wanted", "crash", "escape"},
}
# detector event type -> label type
DET2LABEL = {"goal_for": "goal", "goal_against": "goal", "match_start": "match_start",
             "kickoff": "kickoff", "replay_start": "replay_start", "replay_end": "replay_end",
             "match_end": "match_end", "save": "save", "shot": "shot", "demo": "demo",
             "demo_for": "demo", "demo_against": "demo", "assist": "assist",
             "overtime": "overtime"}
ANCHORS = {"goal", "kickoff", "replay_start", "match_end"}

WORDS = re.compile(r"[a-z0-9']+")   # "player750611" stays one token (a name, not a number)
_NUMW = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
         "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen",
         "nineteen", "twenty"]
NUMWORD = {w: i for i, w in enumerate(_NUMW)} | {"nil": 0, "nothing": 0}
TALK = {  # words that show a line is about a moment of this type
    "goal": r"goal|scor|in the net|into the net|puts? it (in|away)|buries|finish|equali[sz]|level"
            r"|lead|\d+\s*(-|to)\s*\d+|\b(" + "|".join(_NUMW) + r")[- ](to|nil|" + "|".join(_NUMW) + ")",
    "save": r"\bsav(e|ed|es|ing)\b|stop(s|ped)?\b|denied|deny|block|kept it out",
    "demo": r"demo|demolish|blew (him|her|them|you) up|blown up|explod|wreck|flatten",
    "match_end": r"match over|game over|that's the (game|match)|\bwin\b|\bwon\b|\blost\b|\bloss\b"
                 r"|final|forfeit|victory|defeat",
    "match_start": r"kick ?off|new match|match (is )?start|here we go|first touch|underway",
    "overtime": r"overtime|\bot\b",
    "whiff": r"whiff|miss(ed)?\b|air ?ball",
    "wasted": r"wasted|dead|died", "busted": r"busted|arrest|cuffed",
    "wanted": r"wanted|stars?|cops|police", "wanted_up": r"wanted|stars?|cops|police",
    "wanted_down": r"wanted|lost them|stars?|clear", "crash": r"crash|wreck|smash|hit",
    "escape": r"escape|lost them|got away|clear",
}
FAMILY = re.compile(r"\b(mom|mum|mother|dad|father|wife|husband|kids?|children|son|daughter|"
                    r"family|sister|brother|grandma|grandpa|girlfriend|boyfriend)\b", re.I)
HUD = re.compile(r"\b(boost|clock|timer|seconds? (left|remaining)|minutes? (left|remaining))\b", re.I)
_NUM = r"(?:\d+|" + "|".join(_NUMW) + r"|thirty|forty|fifty)"
HUD_READ = re.compile(  # reading the HUD out: a number + boost/clock words, a score, "tied at"
    _NUM + r"(?:[- ]" + _NUM + r")?\s+(?:minutes?|seconds?|left|boost|on the clock)\b"
    r"|\bboost (?:at|of|is) " + _NUM + r"|\btied at\b|\b\d+:\d\d\b", re.I)
COLOR = re.compile(r"\b(you(?:'re| are)|your (?:team|car|side) (?:is|are)?)\s*(?:on\s*)?"
                   r"(?:the\s*)?(blue|orange)\b", re.I)
SCORE = re.compile(r"\b(\d+|" + "|".join(NUMWORD) + r")\s*(?:-|to|–)\s*(\d+|" +
                   "|".join(NUMWORD) + r")\b", re.I)


# ---------------------------------------------------------------- loading
def _jsonl(p: Path | None) -> list[dict]:
    if not p or not p.exists():
        return []
    rows = []
    for line in p.read_text().splitlines():
        line = line.strip()
        if line:
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return rows


def _num(s: str) -> int | None:
    s = s.lower()
    if s.isdigit():
        return int(s)
    return NUMWORD.get(s)


_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50}
_COMPOUND = re.compile(r"\b(twenty|thirty|forty|fifty)(?:[- ](one|two|three|four|five|six|seven|"
                       r"eight|nine))?\b", re.I)


def numbers(text: str, clock_round: bool = False) -> set[int]:
    text = _COMPOUND.sub(lambda m: str(_TENS[m[1].lower()] + (NUMWORD[m[2].lower()] if m[2]
                                                                else 0)), text or "")
    out = set()
    if clock_round:   # "2:59" may be said as "three minutes"
        for m in re.finditer(r"\b(\d+):(\d\d)\b", text or ""):
            out.update({int(m[1]) + 1, int(m[2]) // 10 * 10, round(int(m[2]) / 10) * 10})
    for w in WORDS.findall((text or "").lower()):
        n = _num(w)
        if n is not None and w != "one":   # "one" is usually a pronoun ("that one")
            out.add(n)
    return out


@dataclass
class Line:
    wall: float            # her first word (or log time when no first word was logged)
    text: str
    speaker: str           # event | silence | mike | coach | ...
    facts: str             # what she was given ("in")
    det: dict | None       # the detector event this turn answered, if any
    ttfw_ms: float | None
    timed: bool            # wall is a real first-word time


@dataclass
class Moment:
    t: float               # recording seconds
    wall: float
    type: str
    data: dict
    key: bool
    calls: list = field(default_factory=list)   # (Line, delay_s)


@dataclass
class Session:
    path: Path
    turns: list[dict]
    events: list[dict]
    commentary: list[dict]
    rows: list[dict]
    barges: list
    lines: list[Line]
    mike: list[dict]
    start: float
    end: float


def load_session(d: Path, events_path: Path | None = None) -> Session:
    turns = _jsonl(d / "turns.jsonl")
    events = _jsonl(events_path or d / "events.jsonl")
    commentary = _jsonl(d / "commentary.jsonl")
    rows = []
    if (d / "timestamps.csv").exists():
        with (d / "timestamps.csv").open() as f:
            rows = list(csv.DictReader(f))
    try:
        barges = json.loads((d / "barge.json").read_text())
    except (OSError, ValueError):
        barges = []
    lines, mike = [], []
    for t in turns:
        sp = t.get("speaker", "")
        if sp == "mike":
            mike.append(t)
        out = (t.get("out") or "").strip()
        if not out or t.get("handled"):   # router acks ("Clipped.") are scored under commands
            continue
        fw = t.get("t_first_word")
        lines.append(Line(wall=float(fw if fw else t.get("ts", 0)), text=out, speaker=sp,
                          facts=t.get("in") or "", det=t.get("eyes_event"),
                          ttfw_ms=t.get("ttfw_ms"), timed=bool(fw)))
    lines.sort(key=lambda x: x.wall)
    walls = ([float(t["ts"]) for t in turns if t.get("ts")] +
             [float(e["wall"]) for e in events if e.get("wall")] +
             [float(c["wall"]) for c in commentary if c.get("wall")] + [x.wall for x in lines])
    start, end = (min(walls), max(walls)) if walls else (0.0, 0.0)
    return Session(d, turns, events, commentary, rows, barges, lines, mike, start, end)


# ---------------------------------------------------------------- labels + alignment
@dataclass
class Labels:
    path: Path
    meta: dict
    rows: list[dict]

    def team_at(self, t: float) -> tuple[str | None, str | None]:
        for m in (self.meta.get("mike_team") or {}).values():
            a, b = m.get("span", [0, 0])
            if a - 5 <= t <= b + 5:
                return m.get("team"), m.get("scoreboard_side")
        return None, None

    def score_at(self, t: float) -> tuple[int, int] | None:
        """(mike, them) from the last labelled goal at or before t in the same match."""
        team, side = self.team_at(t)
        if not team:
            return None
        span = next((m["span"] for m in self.meta["mike_team"].values()
                     if m.get("span", [0, 0])[0] - 5 <= t <= m.get("span", [0, 0])[1] + 5), None)
        last = None
        for r in self.rows:
            if r["type"] == "goal" and r["t"] <= t + 0.5 and (not span or r["t"] >= span[0] - 5):
                last = r
        if not last:
            return None
        d = last["data"]
        if "score_left" not in d:
            return None
        left, right = d["score_left"], d["score_right"]
        return (left, right) if side == "left" else (right, left)


def load_labels(p: Path) -> Labels:
    rows = _jsonl(p)
    meta = next((r for r in rows if r.get("type") == "meta"), {})
    rows = sorted((r for r in rows if r.get("type") != "meta" and "t" in r), key=lambda r: r["t"])
    # the opening kickoff of each match is a key moment ("match_start")
    spans = [m.get("span") for m in (meta.get("mike_team") or {}).values() if m.get("span")]
    for a, b in spans:
        first = next((r for r in rows if r["type"] == "kickoff" and a - 5 <= r["t"] <= b), None)
        # an opening kickoff: no goal before it, and the next goal (if any) makes it 1-0
        nxt = first and next((g for g in rows if g["type"] == "goal" and first["t"] <= g["t"] <= b),
                             None)
        opening = first and not any(g["type"] == "goal" and a - 5 <= g["t"] < first["t"]
                                    for g in rows) and \
            (nxt is None or nxt["data"].get("score_left", 0) + nxt["data"].get("score_right", 0) == 1)
        if opening and not any(r["type"] == "match_start" and abs(r["t"] - first["t"]) < 1
                             for r in rows):
            rows.append({"t": first["t"], "type": "match_start", "data": {}, "derived": True})
    rows.sort(key=lambda r: r["t"])
    return Labels(p, meta, rows)


class Clock:
    """Recording time <-> wall clock. Live: a constant offset. Replay: interpolated from the
    detector's (media time, wall) pairs, because a replay reader can fall behind real time."""

    def __init__(self, pairs: list[tuple[float, float]]) -> None:
        pts, hi = [], float("-inf")
        for t, w in sorted(pairs):
            hi = max(hi, w)
            pts.append((t, hi))
        self.pts = pts

    @classmethod
    def const(cls, off: float) -> "Clock":
        return cls([(0.0, off)])

    @staticmethod
    def _interp(x: float, pts: list[tuple[float, float]]) -> float:
        if len(pts) == 1 or x <= pts[0][0]:
            return x + (pts[0][1] - pts[0][0])
        if x >= pts[-1][0]:
            return x + (pts[-1][1] - pts[-1][0])
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
            if x0 <= x <= x1:
                return y0 if x1 == x0 else y0 + (y1 - y0) * (x - x0) / (x1 - x0)
        return x + (pts[-1][1] - pts[-1][0])

    def w(self, t: float) -> float:
        return self._interp(t, self.pts)

    def t(self, w: float) -> float:
        return self._interp(w, [(b, a) for a, b in self.pts])

    @property
    def offset(self) -> float:
        return self.pts[0][1] - self.pts[0][0]

    @property
    def drift(self) -> float:
        offs = [w - t for t, w in self.pts]
        return max(offs) - min(offs)


def _anchor_matches(dets: list[tuple[float, str]], labs: list[dict], off: float,
                    tol: float = 1.5) -> list[float]:
    res = []
    for t, typ in dets:
        best = None
        for r in labs:
            if r["type"] == typ:
                d = t - off - r["t"]
                if abs(d) <= tol and (best is None or abs(d) < abs(best)):
                    best = d
        if best is not None:
            res.append(best)
    return res


def align(s: Session, lab: Labels, offset: float | None = None) -> tuple[Clock | None, str, int]:
    """-> (recording<->wall clock, method, anchors matched)."""
    if offset is not None:
        return Clock.const(offset), "given (--offset)", 0
    labs = [r for r in lab.rows if r["type"] in ANCHORS]
    ev = [e for e in s.events if DET2LABEL.get(e.get("type")) in ANCHORS and "wall" in e]
    # 1) replay of a recording: the detector's t is media time already
    media = _anchor_matches([(float(e["t"]), DET2LABEL[e["type"]]) for e in ev], labs, 0.0)
    if len(media) >= 3 and abs(statistics.median(media)) < 1.5:
        clk = Clock([(float(e["t"]), float(e["wall"])) for e in s.events if "wall" in e])
        return clk, "replay (detector media time = recording time)", len(media)
    # a live session is scored only against labels of ITS recording
    rec = _session_recording(s)
    vid = str(lab.meta.get("video", ""))
    if rec and vid and Path(vid).name != rec:
        return None, f"labels are for {Path(vid).name}, session recorded {rec}", 0
    # 2) live: the host app logged when it started the recording (wall clock at recording t = 0)
    try:
        t0 = json.loads((s.path / "session.json").read_text()).get("record_t0")
    except (OSError, ValueError):
        t0 = None
    vstart = _name_time(vid)
    if t0 and vstart is not None and abs(vstart - float(t0)) > 120:
        return None, "labels are for another recording (file time vs record_t0)", 0
    if t0:
        got = _anchor_matches([(float(e["wall"]), DET2LABEL[e["type"]]) for e in ev], labs,
                              float(t0), tol=6.0)
        return Clock.const(float(t0)), "session.json record_t0 (recording start)", len(got)
    # 3) live: recording start from the OBS file name ("2026-12-01 15-20-57.mov", local time)
    m = re.search(r"(\d{4}-\d\d-\d\d) (\d\d)-(\d\d)-(\d\d)", str(lab.meta.get("video", "")))
    if m:
        start = datetime.strptime(f"{m[1]} {m[2]}:{m[3]}:{m[4]}", "%Y-%m-%d %H:%M:%S").timestamp()
        got = _anchor_matches([(float(e["wall"]), DET2LABEL[e["type"]]) for e in ev], labs, start,
                              tol=6.0)
        if len(got) >= 2 or not ev:
            return Clock.const(start), "recording file name (OBS start time, ±1 s)", len(got)
    # 4) consensus: the offset most detector anchors agree on
    best = (None, 0)
    for e in ev:
        for r in labs:
            if r["type"] == DET2LABEL[e["type"]]:
                cand = float(e["wall"]) - r["t"]
                n = _anchor_matches([(float(x["wall"]), DET2LABEL[x["type"]]) for x in ev], labs,
                                    cand)
                if len(n) > best[1]:
                    best = (cand + statistics.median(n), len(n))
    # a chance fit lines up a handful of goals/kickoffs on any recording: demand most anchors agree
    if best[1] >= max(3, CONSENSUS_FRAC * len(ev)):
        return Clock.const(best[0]), "detector-anchor consensus (latency measured from detection)", best[1]
    return None, "could not align labels to this session", 0


def _session_recording(s: Session) -> str:
    """File name of the recording this session made (live sessions write recording.txt)."""
    try:
        return Path((s.path / "recording.txt").read_text().strip()).name
    except OSError:
        return ""


def _name_time(video: str) -> float | None:
    m = re.search(r"(\d{4}-\d\d-\d\d) (\d\d)-(\d\d)-(\d\d)", video)
    if not m:
        return None
    return datetime.strptime(f"{m[1]} {m[2]}:{m[3]}:{m[4]}", "%Y-%m-%d %H:%M:%S").timestamp()


def pick_labels(s: Session, paths: list[Path], offset: float | None):
    best = None
    for p in paths:
        lab = load_labels(p)
        off, how, n = align(s, lab, offset)
        if off is None:
            continue
        lo, hi = off.t(s.start), off.t(s.end)
        inside = sum(1 for r in lab.rows if lo <= r["t"] <= hi)
        rank = 0 if how.startswith("given") else 3 if how.startswith("replay") else \
            2 if how.startswith(("recording", "session.json")) else 1
        score = (rank, n, inside)
        if best is None or score > best[0]:
            best = (score, lab, off, how, n)
    return best[1:] if best else (None, None, "no label file aligned", 0)


# ---------------------------------------------------------------- checks
def _talks_about(line: Line, typ: str) -> bool:
    if line.det and DET2LABEL.get(line.det.get("type")) == typ:
        return True
    if typ == "match_start" and line.det and line.det.get("type") == "kickoff":
        return True
    pat = TALK.get(typ)
    return bool(pat and re.search(pat, line.text, re.I))


def score_moments(s: Session, lab: Labels, off: Clock, game: str) -> list[Moment]:
    lo, hi = off.t(s.start), off.t(s.end)
    span = lab.meta.get("labelled_span") or [lo, hi]
    out = []
    for r in lab.rows:
        if not (max(lo, span[0]) <= r["t"] <= min(hi, span[1])) or r["type"] in ("command",):
            continue
        typ = r["type"]
        if typ in ("save", "demo") and not _mike_involved(r):
            key = False
        else:
            key = typ in KEY[game]
        mo = Moment(r["t"], off.w(r["t"]), typ, r.get("data", {}), key)
        for ln in s.lines:
            dt = ln.wall - mo.wall
            if -1.0 <= dt <= CALL_WINDOW_S and _talks_about(ln, typ):
                mo.calls.append((ln, dt))
        out.append(mo)
    return out


def _mike_involved(r: dict) -> bool:
    d = r.get("data", {})
    return bool(d.get("by") == "mike" or d.get("mike") or d.get("mike_scored") is not None
                or not d)


def fact_flags(s: Session, lab: Labels | None, off: Clock | None) -> list[tuple[Line, str]]:
    flags = []
    for ln in s.lines:
        if ln.speaker == "coach":   # fixed lines with numbers from the stats log
            continue
        given = numbers(ln.facts, clock_round=True)
        extra = sorted(numbers(ln.text) - given)
        if extra:
            flags.append((ln, f"number(s) {extra} not in what she was given"
                              + (" (boost/clock)" if HUD.search(ln.text) else "")))
        if lab is None or off is None:
            continue
        t = off.t(ln.wall)
        team, _ = lab.team_at(t)
        for m in COLOR.finditer(ln.text):
            if team and m.group(2).lower() != team:
                flags.append((ln, f"says Mike is {m.group(2).lower()}; labels: {team}"))
        truth = lab.score_at(t)
        for m in SCORE.finditer(ln.text):
            a, b = _num(m.group(1)), _num(m.group(2))
            if a is None or b is None or a > 20 or b > 20:
                continue
            if truth and sorted((a, b)) != sorted(truth):
                flags.append((ln, f"score {a}-{b}; labels: Mike {truth[0]}-{truth[1]}"))
    return flags


def _similar(a: str, b: str) -> float:
    na, nb = " ".join(WORDS.findall(a.lower())), " ".join(WORDS.findall(b.lower()))
    return difflib.SequenceMatcher(None, na, nb).ratio()


def repeats(texts: list[tuple[float, str]], cut: float = 0.85) -> list[tuple[str, str]]:
    out = []
    for i, (_, a) in enumerate(texts):
        for _, b in texts[:i]:
            if _similar(a, b) >= cut:
                out.append((b, a))
                break
    return out


def play_intervals(s: Session, lab: Labels | None, off: Clock | None) -> list[tuple[float, float]]:
    if lab is None:
        off = None
    """Spans of live play (kickoff -> goal / match end / menu) on the game clock: recording
    seconds when labels are aligned (a stalled replay must not count as quiet play), else wall
    seconds from the detector's mode changes. Map times in with game_time()."""
    spans = []
    lo, hi = game_time(s.start, off), game_time(s.end, off)
    if lab is not None and off is not None:
        stops = {"goal", "match_end", "menu_start", "replay_start"}
        rows = lab.rows
        for i, r in enumerate(rows):
            if r["type"] == "kickoff":
                end = next((x["t"] for x in rows[i + 1:] if x["type"] in stops | {"kickoff"}),
                           None)
                if end is None:
                    end = (lab.meta.get("labelled_span") or [0, r["t"]])[1]
                spans.append((r["t"], end))
    else:
        cur = None
        for e in s.events:
            if e.get("type") != "mode" or "wall" not in e:
                continue
            to = e.get("data", {}).get("to")
            if to == "play" and cur is None:
                cur = float(e["wall"])
            elif to != "play" and cur is not None:
                spans.append((cur, float(e["wall"])))
                cur = None
        if cur is not None:
            spans.append((cur, s.end))
    return [(max(a, lo), min(b, hi)) for a, b in spans if min(b, hi) > max(a, lo)]


def game_time(wall: float, off: Clock | None) -> float:
    return off.t(wall) if off is not None else wall


def quiet_gaps(spans, speech: list[float]) -> list[tuple[float, float]]:
    """Gaps (start wall, play seconds) with no speech, counted in play time only."""
    gaps = []
    for a, b in spans:
        pts = [a] + sorted(p for p in speech if a < p < b) + [b]
        for x, y in zip(pts, pts[1:]):
            gaps.append((x, y - x))
    return gaps


# ---------------------------------------------------------------- router
def router_entries(path: Path | None, start: float, end: float) -> list[dict]:
    out = []
    for e in _jsonl(path):
        try:
            w = datetime.strptime(e["t"], "%Y-%m-%dT%H:%M:%S%z").timestamp()
        except (KeyError, ValueError):
            continue
        if start - 2 <= w <= end + 2:
            e["wall"] = w
            out.append(e)
    return out


def _norm(t: str) -> str:
    return " ".join(WORDS.findall((t or "").lower()))


def split_router(entries: list[dict], mike: list[dict]) -> tuple[list[dict], list[dict]]:
    """-> (entries from this session's mic, entries from another router client).

    The router log is shared by every client on the machine (a manual test, another session),
    so an entry belongs to this session only if one of its Mike turns heard the same words
    within 15 s. A confirm timeout ("timer") follows the entry it belongs to."""
    heard = [(_norm(t.get("in", "")), float(t.get("t_mike_end") or t.get("ts") or 0))
             for t in mike]
    ours, other, last = [], [], None
    for e in entries:
        if e.get("source") == "timer":
            (ours if last is not None and 0 <= e["wall"] - last <= 15 else other).append(e)
            continue
        if any(h == _norm(e.get("heard", "")) and abs(w - e["wall"]) <= 15 for h, w in heard):
            ours.append(e)
            last = e["wall"]
        else:
            other.append(e)
    return ours, other


def default_router_log(s: Session) -> Path | None:
    if not s.start:
        return None
    day = datetime.fromtimestamp(s.start).strftime("%Y%m%d")
    p = Path("~/.model-citizen-producer").expanduser() / f"router-{day}.jsonl"
    return p if p.exists() else None


# ---------------------------------------------------------------- report
def _v(ok: bool | None) -> str:
    return {True: "**PASS**", False: "**FAIL**", None: "**REVIEW**"}[ok]


def _clock(w: float) -> str:
    return datetime.fromtimestamp(w).strftime("%H:%M:%S") if w else "—"


def _q(text: str, n: int = 90) -> str:
    text = text.replace("|", "/").replace("\n", " ")
    return text if len(text) <= n else text[: n - 1] + "…"


def build(session_dir: Path, label_paths: list[Path], *, router_log: Path | None = None,
          events_path: Path | None = None, offset: float | None = None,
          game: str = "rl") -> tuple[str, dict]:
    s = load_session(session_dir, events_path)
    lab, off, how, anchors = pick_labels(s, label_paths, offset) if label_paths else \
        (None, None, "no labels given", 0)
    mins = max((s.end - s.start) / 60, 1e-9)
    res: dict = {"session": str(session_dir), "start": _clock(s.start), "end": _clock(s.end),
                 "minutes": round(mins, 1), "labels": str(lab.path) if lab else None,
                 "alignment": how, "anchors": anchors}
    md = [f"# Gate scorecard: `{session_dir.name}`", "",
          "Independent score (Kit `mc-producer scorecard`; ground truth = hand labels, not the "
          "host app's detector). Auto flags are for the reviewer; the reviewer and Michael decide.",
          "",
          f"- Session: {_clock(s.start)}–{_clock(s.end)} ({mins:.1f} min), "
          f"{len(s.lines)} lines from her, {len(s.mike)} Mike turns",
          f"- Labels: `{lab.path.name if lab else '—'}`"
          + (f" ({Path(str(lab.meta.get('video', ''))).name})" if lab else ""),
          f"- Alignment: {how}" + (f", {anchors} anchors matched" if anchors else "")
          + (f", replay clock drift {off.drift:.1f} s (interpolated)" if off is not None
             and off.drift > 0.05 else ""), ""]
    head = len(md)
    verdict: dict[str, bool | None] = {}

    # C1 ---------------------------------------------------------------
    det = [e for e in s.events if e.get("type") != "mode" and "wall" in e]
    walls = sorted(float(e["wall"]) for e in s.events if "wall" in e)
    spans = play_intervals(s, lab, off)
    gaps = []                       # longest stretch of play with no detector log entry
    for a, b in spans:
        pts = [a] + sorted(g for g in (game_time(w, off if lab else None) for w in walls)
                           if a < g < b) + [b]
        gaps += [y - x for x, y in zip(pts, pts[1:])]
    stats = [e for e in s.events if e.get("type") == "stats"]
    fps = [float(e.get("data", {}).get("fps_done", 0)) for e in stats]
    c1 = {"detector_events": len(det), "longest_gap_s": round(max(gaps), 1) if gaps else None,
          "first_event_after_start_s": round(walls[0] - s.start, 1) if walls else None,
          "fps_min": min(fps) if fps else None}
    recall = {}
    if lab is not None and off is not None:
        lo, hi = off.t(s.start), off.t(s.end)
        for r in lab.rows:
            if lo <= r["t"] <= hi and r["type"] in DET2LABEL.values():
                hit = any(DET2LABEL.get(e["type"]) == r["type"] and
                          -1.0 <= float(e["wall"]) - off.w(r["t"]) <= 3.0 for e in det)
                a, b = recall.get(r["type"], (0, 0))
                recall[r["type"]] = (a + hit, b + 1)
    c1["detector_recall_vs_labels"] = {k: f"{a}/{b}" for k, a_b in recall.items()
                                       for a, b in [a_b]}
    verdict["C1"] = (None if not fps else min(fps) >= 1.0) if walls else False
    md += ["## C1 Sees the game continuously (≥1 fps during play)", "",
           f"{_v(verdict['C1'])} · detector events {len(det)}, longest stretch of play with no "
           f"detector log entry {c1['longest_gap_s']} s, first entry "
           f"{c1['first_event_after_start_s']} s after session start.",
           ("- Frame rate: min " + f"{min(fps):g} fps over {len(stats)} stats rows" if fps else
            "- Frame rate is not in the session log, so ≥1 fps can't be proven from logs. "
            "Ask: log `{\"type\": \"stats\", \"data\": {\"fps_done\": …}}` into events.jsonl "
            "every ~10 s. Until then the reviewer confirms C1 from the recording."),
           "- Detector vs hand labels (hit within −1…+3 s): " +
           (", ".join(f"{k} {v}" for k, v in sorted(c1["detector_recall_vs_labels"].items()))
            or "no labels in this window"), ""]
    res["C1"] = c1

    # C2 ---------------------------------------------------------------
    moments = score_moments(s, lab, off, game) if lab is not None and off is not None else []
    keys = [m for m in moments if m.key]
    hit = [m for m in keys if m.calls and min(d for _, d in m.calls) <= CALL_HIT_S]
    late = [m for m in keys if m.calls and m not in hit]
    missed = [m for m in keys if not m.calls]
    wrong = []
    for m in keys:
        if m.type == "goal" and lab:
            team, _ = lab.team_at(m.t)
            truth = "goal_for" if m.data.get("team") == team else "goal_against"
            for ln, _ in m.calls:
                if ln.det and ln.det.get("type") in ("goal_for", "goal_against") \
                        and ln.det["type"] != truth:
                    wrong.append((m, ln, f"called as {ln.det['type']}, labels say {truth}"))
    pct = len(hit) / len(keys) if keys else None
    verdict["C2"] = None if pct is None else pct >= CALL_PCT and not wrong
    lat = [min(d for _, d in m.calls) for m in keys if m.calls]
    res["C2"] = {"key_moments": len(keys), "hit_le_3s": len(hit), "late": len(late),
                 "missed": len(missed), "wrong": len(wrong),
                 "pct": round(pct, 3) if pct is not None else None,
                 "median_first_word_s": round(statistics.median(lat), 2) if lat else None}
    md += ["## C2 Calls real moments unprompted (≥80% within 3 s)", "",
           f"{_v(verdict['C2'])} · key moments {len(keys)}: **hit {len(hit)}** (≤3 s), "
           f"late {len(late)}, missed {len(missed)}, wrong {len(wrong)} → "
           f"{'—' if pct is None else f'{pct:.0%}'}; median first word "
           f"{res['C2']['median_first_word_s']} s after the labelled moment.", ""]
    if keys:
        md += ["| rec t | moment | result | first word | her line |", "|---|---|---|---|---|"]
        for m in keys:
            if m.calls:
                ln, d = min(m.calls, key=lambda c: c[1])
                r = "hit" if d <= CALL_HIT_S else "LATE"
                md.append(f"| {m.t:.1f} | {_desc(m, lab)} | {r} | +{d:.1f} s | {_q(ln.text)} |")
            else:
                md.append(f"| {m.t:.1f} | {_desc(m, lab)} | **MISSED** | — | |")
        md.append("")
    for m, ln, why in wrong:
        md.append(f"- WRONG at {m.t:.1f}: {why}: “{_q(ln.text)}”")
    other = [m for m in moments if not m.key and m.type not in ("menu_start", "menu_end",
                                                                  "replay_end")]
    if other:
        by: dict[str, list[int]] = {}
        for m in other:
            by.setdefault(m.type, [0, 0])
            by[m.type][0] += bool(m.calls)
            by[m.type][1] += 1
        md.append("- Not scored (context): " + ", ".join(f"{k} {a}/{b} mentioned"
                                                         for k, (a, b) in sorted(by.items())))
    md += ["- Key moments: " + ", ".join(sorted(KEY[game])) + " (saves/demos only when Mike is "
           "involved; match_start = the opening kickoff). Ordinary kickoffs and replays are "
           "context, not scored.", ""]

    # C3 ---------------------------------------------------------------
    flags = fact_flags(s, lab, off)
    misreads = len(wrong)
    allowed = max(1, int(mins / 20 * MISREADS_PER_20 + 0.999)) if mins >= 20 else MISREADS_PER_20
    verdict["C3"] = None if flags else (misreads <= allowed if lab else None)
    res["C3"] = {"invented_fact_flags": len(flags), "misreads": misreads}
    md += ["## C3 Accurate (0 invented facts; ≤1 misread / 20 min)", "",
           f"{_v(verdict['C3'])} · {len(flags)} invented-fact flag(s), {misreads} misread(s) "
           "found automatically. Every line is listed in the appendix for the reviewer.", ""]
    for ln, why in flags:
        md.append(f"- {_clock(ln.wall)} {why}: “{_q(ln.text, 140)}”")
    if flags:
        md.append("")
    md += ["- Checked automatically: numbers not in her input, boost/clock numbers, score vs the "
           "labelled score, Mike's team colour vs labels. Not checkable from logs: claims about "
           "what the frames show (positions, \"off the wall\") → reviewer.", ""]

    # C4 ---------------------------------------------------------------
    play_s = sum(b - a for a, b in spans)
    gclk = off if lab is not None else None
    speech = [game_time(w, gclk) for w in [ln.wall for ln in s.lines] +
              [float(t.get("t_mike_end") or t.get("ts", 0)) for t in s.mike]]
    gaps4 = quiet_gaps(spans, speech)
    long_gaps = [g for g in gaps4 if g[1] > QUIET_S]
    quiet_lines = [ln for ln in s.lines if ln.speaker == "silence"]
    hud = [ln for ln in quiet_lines if HUD_READ.search(ln.text) or SCORE.search(ln.text)]
    verdict["C4"] = (None if play_s < QUIET_S or (hud and not long_gaps) else not long_gaps) \
        if spans else None
    res["C4"] = {"play_min": round(play_s / 60, 1), "gaps_over_45s": len(long_gaps),
                 "longest_quiet_s": round(max((g for _, g in gaps4), default=0), 1),
                 "quiet_remarks": len(quiet_lines), "hud_narration": len(hud)}
    md += ["## C4 Colour when it's quiet (a remark every ~45 s of play; no HUD narration)", "",
           f"{_v(verdict['C4'])} · play {play_s / 60:.1f} min "
           f"({'labels' if lab else 'detector modes'}), longest stretch with nobody talking "
           f"{res['C4']['longest_quiet_s']} s of play, {len(long_gaps)} over 45 s; "
           f"{len(quiet_lines)} quiet-time remark(s), {len(hud)} reading the HUD/numbers.", ""]
    if play_s < QUIET_S:
        md += ["- Too little play in this session to judge C4.", ""]
    for w, g in long_gaps:
        md.append(f"- quiet {g:.0f} s of play from {_clock(gclk.w(w) if gclk else w)}"
                  + (f" (recording {w:.0f} s)" if gclk else ""))
    for ln in hud:
        md.append(f"- HUD: “{_q(ln.text)}”")

    # C5 ---------------------------------------------------------------
    handled = [t for t in s.mike if t.get("handled")]
    talk = [t for t in s.mike if not t.get("handled")]
    ttfw = [float(t["ttfw_ms"]) / 1000 for t in talk if t.get("ttfw_ms")]
    dead = []
    for t in talk:
        end = float(t.get("t_mike_end") or t.get("ts", 0))
        if t.get("ttfw_ms"):
            if float(t["ttfw_ms"]) / 1000 > DEAD_AIR_S:
                dead.append(t)
        elif not any(0 <= ln.wall - end <= DEAD_AIR_S for ln in s.lines):
            if not (t.get("meta") or {}).get("wait"):
                dead.append(t)
    qs = [(ln.wall, q) for ln in s.lines for q in re.findall(r"[^.?!]*\?", ln.text)
          if len(q.split()) >= 4]
    rq = repeats(qs, 0.8)
    barged = sum(1 for r in s.rows if r.get("barged") == "1") + len(s.barges)
    med = statistics.median(ttfw) if ttfw else None
    verdict["C5"] = None if not talk else (not dead and not rq and med is not None
                                           and med <= MIKE_TTFW_S)
    res["C5"] = {"mike_turns": len(talk), "router_handled": len(handled),
                 "median_first_word_s": round(med, 2) if med is not None else None,
                 "dead_air": len(dead), "repeated_questions": len(rq), "yields": barged}
    md += ["## C5 Conversation while playing (0 repeated questions, 0 dead air, median ≤3 s)", "",
           f"{_v(verdict['C5'])} · Mike turns {len(talk)} (+{len(handled)} handled by the router), "
           f"median first word {'—' if med is None else f'{med:.2f} s'}, dead air {len(dead)}, "
           f"repeated questions {len(rq)}, yields to Mike {barged}.", ""]
    if not talk:
        md += ["- No Mike turns in this session (replay/dry run): C5 isn't tested here.", ""]
    for t in dead:
        md.append(f"- dead air after: “{_q(t.get('in', ''))}”")
    for a, b in rq:
        md.append(f"- repeat: “{_q(a)}” → “{_q(b)}”")

    # C6 ---------------------------------------------------------------
    per_min_play = len(s.lines) / (play_s / 60) if play_s else None
    per_min = len(s.lines) / mins
    gaps6 = [b.wall - a.wall for a, b in zip(s.lines, s.lines[1:])]
    rep6 = repeats([(ln.wall, ln.text) for ln in s.lines])
    fam = [ln for ln in s.lines if FAMILY.search(ln.text)]
    verdict["C6"] = (per_min <= RATE_MAX_PER_MIN and not rep6 and not fam)
    res["C6"] = {"lines": len(s.lines), "per_min": round(per_min, 2),
                 "per_min_play": round(per_min_play, 2) if per_min_play else None,
                 "avg_gap_s": round(statistics.mean(gaps6), 1) if gaps6 else None,
                 "repeats": len(rep6), "family_flags": len(fam)}
    md += ["## C6 Rate + taste (≤ ~1 remark / 15 s; no repeats; roast the play, not the family)",
           "",
           f"{_v(verdict['C6'])} · {len(s.lines)} lines, {per_min:.1f}/min over the session"
           + (f", {per_min_play:.1f}/min of play" if per_min_play else "")
           + f" (bar ≤ {RATE_MAX_PER_MIN:g}/min), average {res['C6']['avg_gap_s']} s apart; "
           f"repeats {len(rep6)}; family mentions {len(fam)}.", ""]
    for a, b in rep6:
        md.append(f"- repeat: “{_q(a)}” → “{_q(b)}”")
    for ln in fam:
        md.append(f"- family: “{_q(ln.text)}”")

    # C7 ---------------------------------------------------------------
    turn_rows = [r for r in s.rows if r.get("kind") == "turn" and r.get("chars") not in ("", "0")]
    acked = [r for r in turn_rows if r.get("page_lead_ms")]
    on_air = [r for r in turn_rows if r.get("on_air") == "1"]
    c7 = lab.meta.get("c7") if lab else None
    dry = turn_rows and not on_air and not acked
    if c7:
        verdict["C7"] = all(bool(c7.get(k)) for k in ("voice_on_stream", "captions", "ai_label"))
    else:
        verdict["C7"] = None
    res["C7"] = {"lines": len(turn_rows), "voice_page_acked": len(acked), "on_air": len(on_air),
                 "reviewer": c7}
    md += ["## C7 On stream (voice on stream + recording, captions, AI label)", "",
           f"{_v(verdict['C7'])} · {len(acked)}/{len(turn_rows)} lines acked by an OBS voice "
           f"page, {len(on_air)} on air."
           + (" Dry run (no OBS): C7 not tested." if dry else ""),
           "- Reviewer: " + (", ".join(f"{k} {'yes' if v else 'NO'}" for k, v in c7.items())
                             if c7 else "add `\"c7\": {\"voice_on_stream\": …, \"captions\": …, "
                             "\"ai_label\": …}` to the label meta after watching the recording."),
           ""]

    # commands ---------------------------------------------------------
    rpath = router_log or default_router_log(s)
    rlog, other_clients = split_router(router_entries(rpath, s.start, s.end), s.mike)
    acted = [e for e in rlog if e.get("status") == "acted"]
    bad_src = [e for e in acted if e.get("source") != "host_mic"]
    said = [r for r in (lab.rows if lab else []) if r["type"] == "command"
            and off is not None and s.start - 2 <= off.w(r["t"]) <= s.end + 2]
    correct, wrong_c, false_fire, used = [], [], [], set()
    for r in said:
        w = off.w(r["t"])
        m = next((e for e in rlog if id(e) not in used and abs(e["wall"] - w) <= 6
                  and e.get("status") not in ("not_command", "ignored", "echo")), None)
        if m is None:
            wrong_c.append((r, None))
            continue
        used.add(id(m))
        want = r.get("data", {}).get("intent")
        (correct if m.get("intent") == want else wrong_c).append((r, m))
    if said:
        false_fire = [e for e in acted if id(e) not in used]
    res["commands"] = {"router_log": str(rpath) if rpath else None, "entries": len(rlog),
                       "other_clients": len(other_clients), "fired": len(acted), "non_host_fired": len(bad_src),
                       "labelled": len(said), "correct": len(correct),
                       "wrong_or_missed": len(wrong_c), "false_fires": len(false_fire)}
    ok_cmd = (not bad_src and (not said or (not wrong_c and not false_fire))) if rlog or said \
        else None
    md += ["## Voice commands (core build [3])", "",
           f"{_v(ok_cmd)} · router log `{rpath.name if rpath else 'none found'}`: "
           f"{len(rlog)} entries from this session's mic, {len(acted)} fired, "
           f"{len(bad_src)} fired from a non-host source (must be 0)."
           + (f" Labelled commands {len(said)}: correct {len(correct)}, wrong/missed "
              f"{len(wrong_c)}, false fires {len(false_fire)}." if said else
              " No `command` labels, so correctness isn't scored.")
           + (f" ({len(other_clients)} other entries in the same minutes came from another "
              "router client, e.g. a manual test, and are not counted.)" if other_clients else ""),
           ""]
    if rlog:
        md += ["| time | heard | status | intent |", "|---|---|---|---|"]
        md += [f"| {_clock(e['wall'])} | {_q(e.get('heard', ''), 60)} | {e.get('status')} | "
               f"{e.get('intent') or ''} |" for e in rlog]
        md.append("")

    # summary + appendix ------------------------------------------------
    res["verdict"] = {k: v for k, v in verdict.items()}
    res["verdict"]["commands"] = ok_cmd
    summary = ["## Summary", "", "| line | auto | key numbers |", "|---|---|---|",
               f"| C1 sees | {_v(verdict['C1'])} | detector recall "
               + (", ".join(f"{k} {v}" for k, v in sorted(c1['detector_recall_vs_labels'].items()))
                  or "—") + " |",
               f"| C2 calls | {_v(verdict['C2'])} | hit {len(hit)}/{len(keys)}, late {len(late)}, "
               f"missed {len(missed)}, wrong {len(wrong)} |",
               f"| C3 accurate | {_v(verdict['C3'])} | {len(flags)} invented-fact flags, "
               f"{misreads} misreads |",
               f"| C4 quiet | {_v(verdict['C4'])} | longest quiet {res['C4']['longest_quiet_s']} s, "
               f"{len(long_gaps)} over 45 s |",
               f"| C5 conversation | {_v(verdict['C5'])} | {len(talk)} Mike turns, median "
               f"{'—' if med is None else f'{med:.2f} s'}, dead air {len(dead)}, repeats {len(rq)} |",
               f"| C6 rate/taste | {_v(verdict['C6'])} | {per_min:.1f}/min, repeats {len(rep6)} |",
               f"| C7 on stream | {_v(verdict['C7'])} | {len(acked)}/{len(turn_rows)} voice acks |",
               f"| commands | {_v(ok_cmd)} | {len(acted)} fired, {len(correct)}/{len(said)} "
               "correct |", "",
               "**REVIEW** = logs can't settle it; the reviewer marks it from the recording.", ""]
    md[head:head] = summary
    md += ["## Appendix: every line she said", "", "| time | kind | first word | line |",
           "|---|---|---|---|"]
    md += [f"| {_clock(ln.wall)} | {ln.speaker} | "
           f"{'' if ln.ttfw_ms is None else f'{ln.ttfw_ms:.0f} ms'} | {_q(ln.text, 160)} |"
           for ln in s.lines]
    return "\n".join(md) + "\n", res


def _desc(m: Moment, lab: Labels | None) -> str:
    d = m.data
    if m.type == "goal" and lab:
        team, _ = lab.team_at(m.t)
        who = "for Mike" if d.get("team") == team else "against"
        sc = lab.score_at(m.t + 0.1)
        return f"goal {who}" + (f" ({sc[0]}-{sc[1]})" if sc else "")
    if m.type in ("save", "demo"):
        return f"{m.type} ({d.get('by') or d.get('mike') or ''})"
    if m.type == "match_end":
        return f"match end ({d.get('result', '')} {d.get('final', '')})".replace(" )", ")")
    return m.type
