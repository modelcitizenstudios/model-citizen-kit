"""Voice command router: a co-host acts as the producer, from the host's mic only.

    router = Router(cfg, hooks=HttpHooks.from_config(cfg), classify=make_classifier(my_fast_model))
    reply = await router.hear("Producer, clip that", source="host_mic")
    reply.status == "not_command"  ->  hand the text to the conversation as usual
    otherwise speak reply.lines (or pass on_say= to get each line as it happens, countdown included)

Rules (all enforced here, none left to a model):
  * Only source="host_mic" can trigger anything. Game audio, chat and the co-host's own speech are
    ignored; call heard_self(line) with every line the co-host speaks so mic bleed of her own voice
    can't fire a command.
  * Three tiers (open_commands = true, the default):
      1. No wake word: "clip that", "mark that", "BRB", "we're back", "stop talking", "you can talk".
         "Stop talking" / "you can talk" use the host app's quiet mode when quiet_mode = true (the
         co-host keeps one-word big calls), else they mute / unmute.
         They fire when the phrase is the whole utterance or starts a short one (<= 5 words) that
         isn't a question. "Did you clip that last night?" does nothing.
      2. No wake word, undoable: "switch to <scene>", "start recording", "pause stream" (the BRB
         screen). Only as the whole utterance, and a scene only if the name matches exactly one.
         A bare "undo" reverses it.
      3. Wake word + confirm: end the stream, stop recording, hands off. Every other command (health,
         skip, mute, poll, the end scene) also needs the wake word. A bare yes / "end it" / cancel
         counts only as the answer to a question the router just asked.
    open_commands = false: every command needs the wake word.
  * Fixed list. Phrases are matched first. Only when a phrase is close but not exact (it contains a
    command word) is the optional classifier asked, and it can only pick from the same list or "none".
  * Never: go live, the mic, the stream key, OBS settings. There is no code path to them here, and the
    Producer's OBS guard refuses them anyway.
  * Confirm first: switching to the end scene, stopping a recording while live, ending the stream
    (two steps: "say 'end it'", then a countdown that "cancel" stops).
  * "cancel" / "undo" / "no" reverses the last scene or mute change; "hands off" turns producer
    commands off until hands_on() is called (mute, unmute and cancel keep working).
  * Same command at most once per repeat_s; nothing for settle_s after a voice scene change.
  * Every heard command is logged (router-YYYYMMDD.jsonl + on_log).
"""
from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

import aiohttp

from . import actions, core
from .config import Config
from .obs import OBSError

HOST = "host_mic"

# the fixed list. Anything not here can't happen by voice.
COMMANDS = ("clip", "brb", "pause", "back", "mute", "unmute", "quiet", "talk", "scene", "health", "skip",
            "record_start", "record_stop", "end_stream", "poll")
NEVER = ("stream_start", "go_live", "mic", "stream_key", "settings")
EXEMPT = {"mute", "unmute", "quiet", "talk", "cancel", "confirm", "end_it", "hands_off", "health"}  # no repeat/settle limits
WHILE_HANDS_OFF = {"mute", "unmute", "quiet", "talk", "cancel", "confirm", "end_it"}
FAILED = "Couldn't — check Control Room."

_FILLER = {"ok", "okay", "kay", "hey", "um", "uh", "so", "yo", "alright", "and", "oh", "well", "now", "right",
           "ah", "hmm", "just", "but", "actually"}
# a leading word we don't know (STT garble: "Okay" heard as "Are") may be skipped, unless it changes
# who acts or negates: "don't clip that", "I clip that", "we're gonna clip that" stay conversation
_KEEP_FIRST = {"i", "i'm", "im", "we", "we're", "you", "you're", "they", "they're", "he", "she", "it", "it's",
               "don't", "dont", "do", "did", "didn't", "didnt", "never", "not", "no", "can't", "cant", "cannot",
               "won't", "wont", "will", "would", "should", "shouldn't", "could", "can", "to", "gonna", "if",
               "when", "why", "what", "how", "who", "where", "let", "that", "this", "is", "was"}
ECHO_COVER = 0.8        # Mike's line is her echo only if it covers this much of one of her sentences
_POLITE = re.compile(r"^(can you |could you |would you |go ahead and |please |let's |lets )+|( please| now)+$")
_KEYWORDS = re.compile(r"\b(clip|mark|brb|back|mute|quiet|switch|scene|cut|stream|record|recording|skip|"
                       r"end|poll|put up|screen|(go|over|flip|change) to)\b")

PHRASES: list[tuple[re.Pattern, str]] = [(re.compile(p), i) for p, i in [
    (r"^(clip|mark) (that|it|this)( one| moment)?$", "clip"),
    (r"^(brb|b r b|be right back|(put up|show) (the |my )?brb( screen| scene)?|brb (screen|scene))$", "brb"),
    (r"^(we'?re|we are|were) back$", "back"),
    (r"^(unmute|unmute yourself)$", "unmute"),
    (r"^(mute|mute yourself|go quiet|quiet|be quiet)$", "mute"),
    (r"^stop talking$", "quiet"),
    (r"^you can talk( again)?$", "talk"),
    (r"^pause (the )?(stream|show)$", "pause"),
    (r"^((how'?s|how is) the stream( doing| looking)?|stream (health|check))$", "health"),
    (r"^(skip (that|it|this)( one| shoutout)?|skip the shoutout)$", "skip"),
    (r"^(start|begin) (the )?recording$", "record_start"),
    (r"^stop (the )?recording$", "record_stop"),
    (r"^(end|stop) (the )?(stream|show)$", "end_stream"),
    (r"^(switch|go|cut|change)( over)? to (?P<scene>.+?)( scene)?$", "scene"),
    (r"^put up (the )?(?P<scene>.+?)( scene| screen)?$", "scene"),
    (r"^poll\b.*$", "poll"),
    (r"^hands off$", "hands_off"),
    (r"^(cancel|undo|no|nope|never ?mind|stop that|scratch that)$", "cancel"),
    (r"^(yes|yeah|yep|yup|do it|confirm|yes please)$", "confirm"),
    (r"^end it$", "end_it"),
]]


# tier 1: no wake word, the phrase starts a short utterance
OPEN_MAX_WORDS = 5
TIER1: list[tuple[re.Pattern, str]] = [(re.compile(p), i) for p, i in [
    (r"^(clip|mark) (that|it|this)\b", "clip"),
    (r"^(brb|b r b|be right back)\b", "brb"),
    (r"^(we'?re|we are) back\b", "back"),
    (r"^stop talking\b", "quiet"),
    (r"^you can talk\b", "talk"),
]]
# tier 2: no wake word, the whole utterance, undoable
TIER2: list[tuple[re.Pattern, str]] = [(re.compile(p), i) for p, i in [
    (r"^(switch|cut)( over)? to (?P<scene>.+?)( scene)?$", "scene"),
    (r"^(start|begin) (the )?recording$", "record_start"),
    (r"^pause (the )?(stream|show)$", "pause"),
]]
OPEN_UNDO = re.compile(r"^(undo|undo that|cancel that)$")


def norm(text: str) -> str:
    t = text.lower().replace("’", "'")
    t = re.sub(r"[^\w\s']", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _sentences(raw: str) -> list[str]:
    """Split on . ! ? keeping the mark, so a question can still be told apart."""
    return [x.strip() for x in re.split(r"(?<=[.!?])\s+", raw or "") if x.strip()]


def _lead(words: list[str]) -> int:
    """Index after up to two leading fillers; "all right" (how STT writes it) counts as one."""
    i = n = 0
    while i < len(words) and n < 2:
        if words[i] == "all" and i + 1 < len(words) and words[i + 1] == "right":
            i += 2
        elif words[i] in _FILLER:
            i += 1
        else:
            break
        n += 1
    return i


def _cands(t: str) -> list[str]:
    """What the command could be: fillers and politeness off; then once more without one unknown first word."""
    words = t.split()
    words = words[_lead(words):]
    out = [_POLITE.sub("", " ".join(words)).strip()]
    if len(words) > 1 and words[0] not in _KEEP_FIRST:
        rest = words[1:]
        out.append(_POLITE.sub("", " ".join(rest[_lead(rest):])).strip())
    return [c for c in out if c]


def _match(text: str) -> tuple[str | None, str | None]:
    t = _POLITE.sub("", text).strip()
    for rx, intent in PHRASES:
        m = rx.match(t)
        if m:
            return intent, (m.groupdict().get("scene") or None)
    return None, None


# ---- classifier (optional, provider-neutral) -------------------------------------------------------

def classify_prompt(text: str, scenes: list[str]) -> str:
    labels = [c for c in COMMANDS if c != "scene"] + [f"scene:{s}" for s in scenes] + ["none"]
    return ("A streamer said this to their co-host. If it is one of these producer commands, answer with "
            "the label only. If it is conversation, a question, or you are not sure, answer none.\n"
            f"Labels: {', '.join(labels)}\n"
            "clip = mark this moment; brb = put up the be-right-back screen; pause = pause the stream "
            "(same screen); back = return from the break; "
            "mute/unmute = the co-host's own voice; quiet/talk = the co-host stops / resumes chatting; health = how the stream is doing; skip = skip the current "
            "shoutout; record_start/record_stop = recording; end_stream = end the stream; poll = start a poll.\n"
            f"Said: {text!r}\nLabel:")


def parse_label(out: str, scenes: list[str]) -> tuple[str | None, str | None]:
    """Validate a classifier answer against the fixed list. Anything else -> (None, None)."""
    s = (out or "").strip().strip("`'\". \n").splitlines()[0].strip() if (out or "").strip() else ""
    if s.lower().startswith("scene:"):
        name = s.split(":", 1)[1].strip()
        hit = [x for x in scenes if x.lower() == name.lower()]
        return ("scene", hit[0]) if hit else (None, None)
    s = s.lower()
    return (s, None) if s in COMMANDS and s != "scene" else (None, None)


def make_classifier(complete: Callable[[str], Awaitable[str]]):
    """Wrap any `async complete(prompt) -> str` (a fast model, thinking off) as a router classifier."""
    async def classify(text: str, scenes: list[str]) -> tuple[str | None, str | None]:
        return parse_label(await complete(classify_prompt(text, scenes)), scenes)
    return classify


# ---- hooks into the host app (co-host mute, shoutout skip) -----------------------------------------

class HttpHooks:
    """POSTs to the host app's local API with a token header. Paths come from config."""

    def __init__(self, base_url: str, token_file: str, header: str, paths: dict[str, str], timeout_s: float = 2.0):
        self.base, self.token_file, self.header, self.paths = base_url.rstrip("/"), token_file, header, paths
        self.timeout = aiohttp.ClientTimeout(total=timeout_s)

    @classmethod
    def from_config(cls, cfg: Config) -> "HttpHooks | None":
        if not cfg.hooks_url:
            return None
        return cls(cfg.hooks_url, cfg.hooks_token_file, cfg.hooks_token_header,
                   {"mute": cfg.hook_mute_path, "unmute": cfg.hook_unmute_path, "skip": cfg.hook_skip_path,
                    "quiet": cfg.hook_quiet_path, "talk": cfg.hook_talk_path})

    async def call(self, name: str) -> dict:
        path = self.paths.get(name)
        if not path:
            return {"ok": False, "error": f"{name} is not wired (no hook path in config)"}
        try:
            token = Path(self.token_file).expanduser().read_text().strip() if self.token_file else ""
        except OSError as e:
            return {"ok": False, "error": f"can't read the hooks token file ({e.strerror})"}
        try:
            async with aiohttp.ClientSession(timeout=self.timeout) as s:
                async with s.post(self.base + path, headers={self.header: token} if token else {}) as r:
                    return {"ok": r.status < 300, "status": r.status}
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            return {"ok": False, "error": f"host app not reachable ({type(e).__name__})"}


# ---- router ----------------------------------------------------------------------------------------

@dataclass
class Reply:
    heard: str
    source: str
    status: str = "not_command"   # not_command | ignored | echo | acted | confirm | ask | cancelled |
                                  # refused | failed | limited | disabled
    intent: str | None = None
    arg: str | None = None
    via: str | None = None        # phrase | model
    lines: list[str] = field(default_factory=list)
    result: dict | None = None


@dataclass
class _Pending:
    kind: str                     # confirm | end_it | ask_scene
    intent: str
    arg: str | None
    until: float
    options: list[str] = field(default_factory=list)
    key: str = ""                 # the repeat-limit key of the command that asked


def _rkey(intent: str, arg: str | None) -> str:
    """Repeat-limit key: per command, and per target for scene switches (RL then Ending is fine)."""
    return f"scene:{norm(arg or '')}" if intent == "scene" else intent


class Router:
    def __init__(self, cfg: Config, *, hooks: HttpHooks | None = None, classify=None,
                 on_say: Callable[[str], object] | None = None, on_log: Callable[[dict], object] | None = None,
                 now: Callable[[], float] = time.monotonic, sleep=asyncio.sleep, log_dir: str | None = None):
        self.cfg, self.hooks, self.classify = cfg, hooks, classify
        self.on_say, self.on_log, self.now, self.sleep = on_say, on_log, now, sleep
        self.log_dir = Path(log_dir or cfg.router_log_dir).expanduser()
        self.wake = [norm(w) for w in cfg.wake_words if norm(w)]
        self.scenes = list(cfg.voice_scenes or cfg.allowed_scenes or cfg.required_scenes)
        self.aliases = {norm(k): v for k, v in cfg.scene_aliases.items()}
        self.enabled = True
        self.pending: _Pending | None = None
        self.countdown: asyncio.Task | None = None
        self.last: dict[str, float] = {}
        self._key = ""                      # repeat-limit key of the command being run
        self.settle_until = 0.0
        self.before_brb: str | None = None
        self.undo: tuple[str, str | None, float] | None = None   # (kind, value, at)
        self.self_lines: list[tuple[float, str]] = []
        self._lock = asyncio.Lock()
        self._reply: Reply | None = None
        self.before_end: str | None = None
        self.muted_for_brb = False
        assert not set(NEVER) & set(COMMANDS)

    # -- public ------------------------------------------------------------------------------------
    def heard_self(self, line: str) -> None:
        """Record a line the co-host just spoke (self-echo guard), one entry per sentence."""
        t = self.now()
        self.self_lines = [(a, s) for a, s in self.self_lines if t - a < 15] + \
            [(t, norm(x)) for x in _sentences(line) if norm(x)]

    def hands_on(self) -> None:
        self.enabled = True

    async def hear(self, text: str, source: str = HOST) -> Reply:
        async with self._lock:
            r = Reply(heard=text, source=source)
            self._reply = r
            try:
                await self._hear(r)
            finally:
                self._reply = None
            if r.intent or r.status == "echo" or (r.status == "ignored" and self._wake(text) is not None):
                self._log(r)
            return r

    async def wait_idle(self) -> None:
        if self.countdown:
            try:
                await self.countdown
            except asyncio.CancelledError:
                pass

    # -- parsing -----------------------------------------------------------------------------------
    def _strip_wake(self, t: str) -> str | None:
        """The rest of one sentence if it starts (after fillers) or ends with the wake word."""
        words = t.split()
        rest = " ".join(words[_lead(words):])
        for w in self.wake:
            if rest == w or rest.startswith(w + " "):
                return rest[len(w):].strip()
            if t.endswith(" " + w):                 # "go ahead and clip that, Jessica"
                return t[:-len(w)].strip()
        return None

    def _wake(self, raw: str) -> str | None:
        """The first sentence that carries the wake word, minus the wake word."""
        for x in _sentences(raw):
            rest = self._strip_wake(norm(x))
            if rest is not None:
                return rest
        return None

    def _open(self, raw: str) -> tuple[str | None, str | None]:
        """Tier 1 / tier 2 match without a wake word, on the first sentence. Anything doubtful is conversation."""
        sents = _sentences(raw)
        while len(sents) > 1 and all(w in _FILLER or w == "all" for w in norm(sents[0]).split()):
            sents = sents[1:]                       # "Kay. Clip that.": a filler on its own isn't the sentence
        first = (sents or [""])[0]
        if not self.cfg.open_commands or "?" in first:
            return None, None
        for u in _cands(norm(first)):
            hit = self._open_one(u)
            if hit[0]:
                return hit
        return None, None

    def _open_one(self, u: str) -> tuple[str | None, str | None]:
        if OPEN_UNDO.match(u):
            fresh = self.undo and self.now() - self.undo[2] <= self.cfg.undo_s
            return ("cancel", None) if fresh else (None, None)
        if len(u.split()) <= OPEN_MAX_WORDS:
            for rx, intent in TIER1:
                if rx.match(u):
                    if intent == "back" and not self.before_brb:
                        return None, None          # "we're back in it!" mid-game: no BRB is up
                    return intent, None
        for rx, intent in TIER2:
            m = rx.match(u)
            if m:
                if intent != "scene":
                    return intent, None
                hits = self._resolve(m["scene"])
                if len(hits) == 1 and hits[0] != self.cfg.end_scene:
                    return "scene", hits[0]
                return None, None
        return None, None

    def _is_echo(self, t: str) -> bool:
        """Mic bleed repeats most of one of her sentences; two words she quoted ("say 'clip that'") aren't echo."""
        now, tw = self.now(), len(t.split())
        for a, s in self.self_lines:
            if now - a >= 10 or not s or not t:
                continue
            if f" {s} " in f" {t} " or (f" {t} " in f" {s} " and tw >= ECHO_COVER * len(s.split())):
                return True
        return False

    async def _hear(self, r: Reply) -> None:
        if r.source != HOST:
            r.status = "ignored"
            return
        t = norm(r.heard)
        if self._is_echo(t):
            r.status = "echo"
            return
        if self.pending and self.now() > self.pending.until:     # silence = cancel
            self._log(Reply(heard="", source="timer", status="cancelled", intent=self.pending.intent,
                            arg=self.pending.arg))
            self._forget(self.pending)
            self.pending = None
        rest = self._wake(r.heard)
        if rest is None:
            # no wake word: an answer to a question we just asked ...
            if self.pending or self.countdown:
                first = norm((_sentences(r.heard) or [""])[0])
                intent, arg = _match(t)
                if not intent:
                    intent, arg = _match(first)
                if self.pending and self.pending.kind == "ask_scene" and not intent:
                    intent, arg = "scene", t
                if intent in ("confirm", "end_it", "cancel", "scene"):
                    r.via = "phrase"
                    return await self._dispatch(r, intent, arg)
            # ... or a tier 1 / tier 2 command
            intent, arg = self._open(r.heard)
            if intent:
                r.via = "open"
                await self._dispatch(r, intent, arg)
            return
        if not rest:
            return
        intent = arg = None
        for c in _cands(rest) or [rest]:
            intent, arg = _match(c)
            if intent:
                rest = c
                break
        r.via = "phrase" if intent else None
        if not intent and self.classify and _KEYWORDS.search(rest):
            try:
                intent, arg = await self.classify(rest, self.scenes)
            except Exception:  # noqa: BLE001 - a failed classifier means "not a command"
                intent, arg = None, None
            r.via = "model" if intent else None
            if intent not in COMMANDS:
                intent, arg = None, None
        if not intent:
            return                                              # conversation: not ours
        await self._dispatch(r, intent, arg)

    # -- dispatch ----------------------------------------------------------------------------------
    async def _say(self, line: str) -> None:
        if self._reply is not None:
            self._reply.lines.append(line)
        if self.on_say:
            out = self.on_say(line)
            if inspect.isawaitable(out):
                await out

    async def _dispatch(self, r: Reply, intent: str, arg: str | None) -> None:
        r.intent, r.arg = intent, arg
        now = self.now()
        if not self.enabled and intent not in WHILE_HANDS_OFF:
            r.status = "disabled"
            return
        if intent in ("confirm", "end_it", "cancel"):
            return await self._control(r, intent)
        answering = bool(self.pending and self.pending.kind == "ask_scene" and intent == "scene")
        if self.pending and not answering:                      # a new command drops an open question
            self.pending = None
        if intent not in EXEMPT and not answering:
            if now < self.settle_until:
                r.status = "limited"
                await self._say("One sec.")
                return
            if now - self.last.get(_rkey(intent, arg), -1e9) < self.cfg.repeat_s:
                r.status = "limited"
                if intent != "clip":        # a double "clip that" is normal; anything else, answer
                    await self._say("One sec.")
                return
        if intent == "hands_off":
            self.enabled = False
            self.pending = None
            r.status = "acted"
            await self._say("Hands off.")
            return
        self._key = _rkey(intent, arg)
        self.last[self._key] = now
        await getattr(self, f"_do_{intent}")(r, arg)

    def _forget(self, p: _Pending) -> None:
        """A confirm that was never given doesn't count toward the repeat limit."""
        if p.key:
            self.last.pop(p.key, None)

    async def _control(self, r: Reply, intent: str) -> None:
        p = self.pending
        if intent == "cancel":
            if self.countdown and not self.countdown.done():
                self.countdown.cancel()
                self.countdown = None
                r.status = "cancelled"
                back = self.before_end
                if back:
                    await self._switch(back)
                await self._say("Cancelled. We're staying on.")
                return
            if p:
                self._forget(p)
                self.pending = None
                r.status = "cancelled"
                await self._say("Okay, not doing it.")
                return
            return await self._undo(r)
        if not p:
            return
        if intent == "confirm" and p.kind == "confirm" or intent == "end_it" and p.kind == "end_it":
            self.pending = None
            r.intent, r.arg = p.intent, p.arg
            await getattr(self, f"_go_{p.intent}")(r, p.arg)
        elif intent == "confirm" and p.kind == "end_it":
            r.status = "confirm"
            await self._say("Say 'end it' to end the stream.")

    def _ask(self, kind: str, intent: str, arg: str | None, options: list[str] | None = None) -> None:
        self.pending = _Pending(kind, intent, arg, self.now() + self.cfg.confirm_s, options or [],
                                key=self._key)

    async def _fail(self, r: Reply, result: dict) -> None:
        r.status, r.result = "failed", result
        await self._say(FAILED)

    # -- OBS helpers ---------------------------------------------------------------------------------
    async def _outputs(self) -> dict:
        try:
            async with core._client(self.cfg) as obs:
                rec, st, sc = await asyncio.gather(obs.req("GetRecordStatus"), obs.req("GetStreamStatus"),
                                                   obs.req("GetCurrentProgramScene"))
        except OBSError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "recording": bool(rec.get("outputActive")), "live": bool(st.get("outputActive")),
                "scene": sc.get("currentProgramSceneName")}

    async def _switch(self, scene: str) -> dict:
        res = await actions.scene_switch(self.cfg, scene)
        if res.get("ok"):
            self.settle_until = self.now() + self.cfg.settle_s
        return res

    def _resolve(self, spoken: str) -> list[str]:
        s = norm(spoken)
        s = re.sub(r"^(the|my) ", "", s)
        s = re.sub(r" (scene|screen)$", "", s)
        if s in self.aliases:
            return [self.aliases[s]]
        exact = [x for x in self.scenes if norm(x) == s]
        if exact:
            return exact
        return [x for x in self.scenes if s and (norm(x).startswith(s) or s in norm(x).split())]

    # -- commands ------------------------------------------------------------------------------------
    async def _do_clip(self, r: Reply, _arg) -> None:
        await self._say("Clipped.")
        res = await actions.clip_marker(self.cfg, "voice clip")
        r.result = res
        if res.get("ok"):
            r.status = "acted"
        elif res.get("refused"):
            r.status = "refused"
            await self._say("We're not recording.")
        else:
            await self._fail(r, res)

    async def _scene_to(self, r: Reply, scene: str, ack: str, remember_brb: bool = False) -> None:
        out = await self._outputs()
        before = out.get("scene") if out.get("ok") else None
        await self._say(ack)
        res = await self._switch(scene)
        r.result = res
        if not res.get("ok"):
            return await self._fail(r, res)
        r.status = "acted"
        prev = res.get("from") or before
        if remember_brb and prev and prev != scene:
            self.before_brb = prev
        if prev and prev != scene:
            self.undo = ("scene", prev, self.now())

    async def _do_brb(self, r: Reply, _arg, ack: str = "BRB's up.") -> None:
        await self._scene_to(r, self.cfg.brb_scene, ack, remember_brb=True)
        if r.status != "acted":
            return
        if self.hooks:
            res = await self.hooks.call("mute")       # the co-host goes quiet on the break
            self.muted_for_brb = bool(res.get("ok"))
        if self.before_brb:
            self.undo = ("brb", self.before_brb, self.now())

    async def _do_pause(self, r: Reply, _arg) -> None:
        await self._do_brb(r, None, "Paused.")

    async def _do_back(self, r: Reply, _arg) -> None:
        target = self.before_brb
        if not target:
            opts = [s for s in self.scenes if s not in (self.cfg.brb_scene, self.cfg.end_scene)][:3]
            r.status = "ask"
            self._ask("ask_scene", "scene", None, opts)
            await self._say(f"{' or '.join(opts)}?" if opts else "Which scene?")
            return
        await self._scene_to(r, target, "Welcome back.")
        if r.status == "acted":
            self.before_brb = None
            if self.hooks and self.muted_for_brb:
                await self.hooks.call("unmute")
            self.muted_for_brb = False

    async def _do_scene(self, r: Reply, spoken: str | None) -> None:
        p = self.pending if self.pending and self.pending.kind == "ask_scene" else None
        hits = self._resolve(spoken or "")
        if p:
            hits = [h for h in hits if not p.options or h in p.options] or hits
        if len(hits) != 1:
            if p:                                   # asked once already: drop it
                self.pending = None
                r.status = "refused"
                await self._say("Didn't catch the scene.")
                return
            r.status = "ask"
            opts = hits[:3] if hits else [s for s in self.scenes][:3]
            self._ask("ask_scene", "scene", None, opts)
            await self._say(f"{' or '.join(opts)}?" if opts else "Which scene?")
            return
        self.pending = None
        scene = hits[0]
        r.arg = scene
        if scene == self.cfg.brb_scene:
            return await self._do_brb(r, None)
        if scene == self.cfg.end_scene:
            r.status = "confirm"
            self._ask("confirm", "scene", scene)
            await self._say(f"Switch to {scene}? Say yes.")
            return
        await self._scene_to(r, scene, f"{scene}.")

    async def _go_scene(self, r: Reply, scene: str) -> None:
        await self._scene_to(r, scene, f"{scene}.")

    async def _hook(self, r: Reply, name: str, ack: str) -> None:
        if not self.hooks:
            r.status = "refused"
            await self._say("That's not wired up yet.")
            return
        await self._say(ack)
        res = await self.hooks.call(name)
        r.result = res
        if not res.get("ok"):
            return await self._fail(r, res)
        r.status = "acted"
        if name in ("mute", "unmute", "quiet", "talk"):
            if name in ("mute", "unmute"):
                self.muted_for_brb = False            # a manual mute/unmute wins over the BRB one
            self.undo = (name, None, self.now())

    async def _do_mute(self, r: Reply, _arg) -> None:
        await self._hook(r, "mute", "Going quiet.")

    async def _do_unmute(self, r: Reply, _arg) -> None:
        await self._hook(r, "unmute", "I'm back.")

    async def _do_quiet(self, r: Reply, _arg) -> None:
        """"Stop talking": the host app's quiet mode (big calls only) if quiet_mode is on, else a mute."""
        if self.cfg.quiet_mode:
            await self._hook(r, "quiet", "Big calls only.")
        else:
            await self._do_mute(r, None)

    async def _do_talk(self, r: Reply, _arg) -> None:
        if self.cfg.quiet_mode:
            await self._hook(r, "talk", "I'm back.")
        else:
            await self._do_unmute(r, None)

    async def _do_skip(self, r: Reply, _arg) -> None:
        await self._hook(r, "skip", "Skipped.")

    async def _do_health(self, r: Reply, _arg) -> None:
        h = await core.health(self.cfg, self.cfg.health_window_s)
        r.result = {k: h.get(k) for k in ("status", "fps", "target_fps", "cpu_pct", "network_drop_pct",
                                          "render_lag_pct", "encoder_lag_pct", "recording", "streaming")}
        if not h.get("connected"):
            return await self._fail(r, {"error": h.get("error")})
        r.status = "acted"
        await self._say(health_line(h))

    async def _do_record_start(self, r: Reply, _arg) -> None:
        await self._say("Starting the recording.")
        res = await actions.record_start(self.cfg, None, 0.0)
        r.result = {k: v for k, v in res.items() if k != "preflight"}
        if res.get("ok"):
            r.status = "acted"
            if res.get("already_recording"):
                await self._say("Already recording.")
            else:
                self.undo = ("record", None, self.now())
        elif res.get("fails"):
            r.status = "refused"
            await self._say("Can't. Preflight: " + ", ".join(f.replace("_", " ") for f in res["fails"]) + ".")
        else:
            await self._fail(r, r.result)

    async def _do_record_stop(self, r: Reply, _arg) -> None:
        out = await self._outputs()
        if not out.get("ok"):
            return await self._fail(r, out)
        if not out["recording"]:
            r.status = "refused"
            await self._say("We're not recording.")
            return
        if out["live"]:
            r.status = "confirm"
            self._ask("confirm", "record_stop", None)
            await self._say("We're live. Stop recording? Say yes.")
            return
        await self._go_record_stop(r, None)

    async def _go_record_stop(self, r: Reply, _arg) -> None:
        await self._say("Stopping the recording.")
        res = await actions.record_stop(self.cfg)
        r.result = res
        if not res.get("ok"):
            return await self._fail(r, res)
        r.status = "acted"

    async def _do_end_stream(self, r: Reply, _arg) -> None:
        out = await self._outputs()
        if not out.get("ok"):
            return await self._fail(r, out)
        if not out["live"]:
            r.status = "refused"
            await self._say("We're not live.")
            return
        r.status = "confirm"
        self._ask("end_it", "end_stream", None)
        await self._say("End the stream? Say 'end it'.")

    async def _go_end_stream(self, r: Reply, _arg) -> None:
        out = await self._outputs()
        self.before_end = out.get("scene") if out.get("ok") else None
        res = await self._switch(self.cfg.end_scene)
        r.result = res
        if not res.get("ok"):
            return await self._fail(r, res)
        r.status = "acted"
        await self._say(f"Ending in {self.cfg.countdown_s:g}.")
        self.countdown = asyncio.create_task(self._countdown())

    async def _countdown(self) -> None:
        cd = self.cfg.countdown_s
        if cd > 5:
            await self.sleep(cd - 5)
            await self._say_async("5.")
            await self.sleep(5)
        else:
            await self.sleep(cd)
        res = await actions.stream_stop(self.cfg, confirm=True)
        ok = bool(res.get("ok"))
        await self._say_async("We're off. Recording keeps running." if ok else FAILED)
        self._log(Reply(heard="", source="timer", status="acted" if ok else "failed", intent="end_stream",
                        result=res))
        self.countdown = None

    async def _say_async(self, line: str) -> None:
        if self.on_say:
            out = self.on_say(line)
            if inspect.isawaitable(out):
                await out

    async def _do_poll(self, r: Reply, _arg) -> None:
        r.status = "refused"
        await self._say("Polls aren't set up yet.")

    async def _undo(self, r: Reply) -> None:
        u = self.undo
        if not u or self.now() - u[2] > self.cfg.undo_s:
            r.status = "refused"
            await self._say("Nothing to undo.")
            return
        self.undo = None
        kind, value, _ = u
        r.status, r.arg = "cancelled", kind
        if kind in ("scene", "brb"):
            await self._say("Undone.")
            res = await self._switch(value)
            r.result = res
            if not res.get("ok"):
                return await self._fail(r, res)
            if kind == "brb":
                self.before_brb = None
                if self.hooks and self.muted_for_brb:
                    await self.hooks.call("unmute")
                self.muted_for_brb = False
            return
        if kind == "record":
            res = await actions.record_stop(self.cfg)
            r.result = res
            if not res.get("ok"):
                return await self._fail(r, res)
            await self._say("Undone. Recording stopped.")
            return
        if self.hooks:
            res = await self.hooks.call({"mute": "unmute", "unmute": "mute", "quiet": "talk", "talk": "quiet"}[kind])
            r.result = res
            if not res.get("ok"):
                return await self._fail(r, res)
            await self._say("Undone.")

    # -- log -----------------------------------------------------------------------------------------
    def _log(self, r: Reply) -> None:
        res = r.result or {}
        entry = {"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "heard": r.heard, "source": r.source,
                 "status": r.status, "intent": r.intent, "arg": r.arg, "via": r.via, "said": r.lines,
                 "result": {k: res[k] for k in ("ok", "refused", "error", "fails", "scene", "chapter")
                            if k in res} or None}
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            with (self.log_dir / f"router-{time.strftime('%Y%m%d')}.jsonl").open("a") as f:
                f.write(json.dumps(entry) + "\n")
        except OSError:
            pass
        if self.on_log:
            try:
                self.on_log(entry)
            except Exception:  # noqa: BLE001 - logging must never break a command
                pass


def health_line(h: dict) -> str:
    """One spoken line, only numbers the health check returned."""
    bits = []
    if h.get("fps") is not None:
        bits.append(f"{h['fps']:g} fps")
    if h.get("network_drop_pct") is not None:
        bits.append(f"{h['network_drop_pct']:g}% dropped")
    if h.get("cpu_pct") is not None:
        bits.append(f"CPU {h['cpu_pct']:.0f}%")
    tail = ", ".join(bits)
    if h.get("status") == "pass":
        return f"Looking good: {tail}." if tail else "Looking good."
    alerts = h.get("alerts") or []
    first = alerts[0]["detail"] if alerts else "check Control Room"
    return f"Heads up: {first}."
