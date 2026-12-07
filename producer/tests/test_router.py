"""Voice command router: unit + end-to-end against the fake OBS and a fake host-app hooks API."""
import asyncio
import json

import pytest
from aiohttp import web

from mcproducer import router as R
from mcproducer.config import Config, load
from mcproducer.router import HttpHooks, Router, health_line, parse_label
from tests.fake_obs import PASSWORD, FakeOBS

SCENES = ["Starting Soon", "Live", "RL", "Just Chatting", "BRB", "Ending"]
WRITES = {"SetCurrentProgramScene", "StartRecord", "StopRecord", "StartStream", "StopStream", "CreateRecordChapter"}


@pytest.fixture(autouse=True)
def _pw(monkeypatch):
    monkeypatch.setenv("OBS_WS_PASSWORD", PASSWORD)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.t += s
        await asyncio.sleep(0)


class FakeHost:
    """The host app's local API (mute / unmute / shoutout skip), token-checked."""
    TOKEN = "tok-123"

    def __init__(self, tmp_path, skip_status=200):
        self.calls: list[str] = []
        self.skip_status = skip_status
        self.token_file = tmp_path / "api.token"
        self.token_file.write_text(self.TOKEN)

    async def __aenter__(self):
        app = web.Application()
        for name in ("mute", "unmute", "skip", "quiet", "talk"):
            app.router.add_post(f"/api/{name}", self._h(name))
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        await self.runner.cleanup()

    def _h(self, name):
        async def h(request):
            if request.headers.get("X-Token") != self.TOKEN:
                return web.Response(status=401)
            self.calls.append(name)
            return web.Response(status=self.skip_status if name == "skip" else 200)
        return h

    def hooks(self):
        return HttpHooks(f"http://127.0.0.1:{self.port}", str(self.token_file), "X-Token",
                         {"mute": "/api/mute", "unmute": "/api/unmute", "skip": "/api/skip",
                          "quiet": "/api/quiet", "talk": "/api/talk"})


def cfg_for(fake, **kw) -> Config:
    base = dict(port=fake.port, keychain_service="model-citizen-producer-test-none", wake_words=["Nova"],
                required_scenes=SCENES, scene_aliases={"rocket league": "RL", "chatting": "Just Chatting"},
                record_verify_s=0.5, health_window_s=0.3)
    base.update(kw)
    return Config(**base)


async def setup(tmp_path, *, live=False, recording=False, scene="Live", hooks=True, classify=None, **kw):
    """Start fake OBS (+ host API); returns (router, fake, host, clock, said)."""
    fake = await FakeOBS(PASSWORD).__aenter__()
    fake.state["scenes"] = SCENES
    fake.state["scene"] = scene
    fake.state["stream_active"] = live
    fake.state["rec_active"] = recording
    host = await FakeHost(tmp_path).__aenter__() if hooks else None
    clock, said = Clock(), []
    r = Router(cfg_for(fake, **kw), hooks=host.hooks() if host else None, classify=classify,
               on_say=said.append, now=clock, sleep=clock.sleep, log_dir=str(tmp_path / "logs"))
    return r, fake, host, clock, said


async def teardown(fake, host):
    await fake.__aexit__()
    if host:
        await host.__aexit__()


def writes(fake):
    return [rt for rt, _ in fake.requests if rt in WRITES]


def run(coro):
    return asyncio.run(coro)


# every no-wake-word phrase (tier 1 and 2), as the host says it
TIER1 = ["clip that", "mark that", "BRB", "be right back", "we're back", "stop talking", "you can talk"]
TIER2 = ["switch to RL", "start recording", "pause stream"]


# ---- the safety gate ------------------------------------------------------------------------------

def test_game_audio_saying_clip_that_never_fires(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path, recording=True)
        try:
            for src in ("game_audio", "chat", "cohost_tts", "stream_audio"):
                for text in ["Nova, clip that!", "Nova, end the stream"] + TIER1 + TIER2:
                    rep = await r.hear(text, source=src)
                    assert rep.status == "ignored", (src, text)
            # tier 3 never fires from the host mic without the wake word
            for text in ("end the stream", "stop recording", "hands off", "end it", "yes"):
                rep = await r.hear(text)
                assert rep.status == "not_command" and rep.intent is None
            assert writes(fake) == [] and host.calls == [] and said == []
        finally:
            await teardown(fake, host)
    run(go())


def test_own_voice_echo_is_ignored(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path, recording=True)
        try:
            r.heard_self("Great save. Nova, clip that!")               # mic bleed repeats her whole sentence
            rep = await r.hear("Nova, clip that")
            assert rep.status == "echo" and writes(fake) == []
            clock.t += 11                                       # echo window passed: the host's own words count
            rep = await r.hear("Nova, clip that")
            assert rep.status == "acted"
        finally:
            await teardown(fake, host)
    run(go())


def test_conversation_with_wake_word_is_not_a_command(tmp_path):
    calls = []

    async def classify(text, scenes):
        calls.append(text)
        return None, None

    async def go():
        r, fake, host, clock, said = await setup(tmp_path, classify=classify)
        try:
            for text in ("Nova, what a save that was", "Nova, how are you feeling today?", "Nova"):
                rep = await r.hear(text)
                assert rep.status == "not_command"
            assert calls == []                                  # no command word: the model isn't even asked
            assert writes(fake) == [] and said == []
        finally:
            await teardown(fake, host)
    run(go())


def test_never_list_has_no_code_path():
    assert not set(R.NEVER) & set(R.COMMANDS)
    for name in R.NEVER:
        assert not hasattr(Router, f"_do_{name}") and not hasattr(Router, f"_go_{name}")
    src = open(R.__file__).read()
    assert "stream_start" not in src.replace('"stream_start"', "")    # only named in NEVER
    assert "StartStream" not in src and "SetInput" not in src


# ---- commands -------------------------------------------------------------------------------------

def test_clip_that_marks_and_rate_limits(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path, recording=True)
        try:
            rep = await r.hear("Okay Nova, clip that.")
            assert rep.status == "acted" and rep.via == "phrase" and said == ["Clipped."]
            assert fake.state["chapters"] == ["voice clip"]
            rep = await r.hear("Nova, mark that")          # same command inside 10 s
            assert rep.status == "limited" and fake.state["chapters"] == ["voice clip"]
            clock.t += 10.5
            assert (await r.hear("Nova, mark it")).status == "acted"
            assert len(fake.state["chapters"]) == 2
        finally:
            await teardown(fake, host)
    run(go())


def test_clip_when_not_recording_says_so(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path)
        try:
            rep = await r.hear("Nova, clip that")
            assert rep.status == "refused" and said[-1] == "We're not recording."
        finally:
            await teardown(fake, host)
    run(go())


def test_brb_then_back_returns_to_the_previous_scene(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path, scene="RL")
        try:
            rep = await r.hear("Nova, put up my BRB screen")
            assert rep.status == "acted" and fake.state["scene"] == "BRB" and host.calls == ["mute"]
            rep = await r.hear("Nova, we're back")         # inside settle_s
            assert rep.status == "limited" and said[-1] == "One sec." and fake.state["scene"] == "BRB"
            clock.t += 3.1
            rep = await r.hear("Nova, we're back")
            assert rep.status == "acted" and fake.state["scene"] == "RL" and host.calls == ["mute", "unmute"]
        finally:
            await teardown(fake, host)
    run(go())


def test_back_without_brb_asks_once(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path, scene="Live")
        try:
            rep = await r.hear("Nova, we're back")
            assert rep.status == "ask" and "Live" in said[-1] and "RL" in said[-1]
            rep = await r.hear("RL")                            # bare answer, no wake word needed
            assert rep.status == "acted" and fake.state["scene"] == "RL"
        finally:
            await teardown(fake, host)
    run(go())


def test_scene_switch_aliases_and_ambiguity(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path)
        try:
            assert (await r.hear("Nova, switch to Rocket League")).status == "acted"
            assert fake.state["scene"] == "RL"
            clock.t += 11
            assert (await r.hear("Nova, cut to just chatting")).status == "acted"
            assert fake.state["scene"] == "Just Chatting"
            clock.t += 11
            rep = await r.hear("Nova, switch to the garage")  # no such scene: ask once
            assert rep.status == "ask"
            rep = await r.hear("the garage")
            assert rep.status == "refused" and said[-1] == "Didn't catch the scene."
            assert fake.state["scene"] == "Just Chatting"
        finally:
            await teardown(fake, host)
    run(go())


def test_switch_to_ending_needs_yes_and_silence_cancels(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path, live=True)
        try:
            rep = await r.hear("Nova, switch to Ending")
            assert rep.status == "confirm" and fake.state["scene"] == "Live"
            clock.t += 6                                        # no answer within confirm_s
            rep = await r.hear("yes")
            assert rep.intent is None and fake.state["scene"] == "Live"
            clock.t += 11
            await r.hear("Nova, switch to Ending")
            rep = await r.hear("Yes.")
            assert rep.status == "acted" and fake.state["scene"] == "Ending"
        finally:
            await teardown(fake, host)
    run(go())


def test_timed_out_or_cancelled_confirm_can_be_asked_again_right_away(tmp_path):
    """Rig's live test (Dec 1): RL, then Ending 3.5 s later, silence, ask again -> must ask, not
    go silent; and a repeat-limited command answers "One sec." (except clip)."""
    async def go():
        r, fake, host, clock, said = await setup(tmp_path, live=True)
        try:
            assert (await r.hear("Nova, switch to rocket league")).status == "acted"
            clock.t += 3.5                                  # past settle, inside repeat_s
            rep = await r.hear("Nova, switch to Ending")    # another scene: not rate-limited
            assert rep.status == "confirm"
            clock.t += 6                                    # silence: times out
            rep = await r.hear("Nova, switch to Ending")
            assert rep.status == "confirm", rep             # asks again, no silent limit
            rep = await r.hear("Nova, cancel")
            assert rep.status == "cancelled"
            rep = await r.hear("Nova, switch to Ending")
            assert rep.status == "confirm"
            assert (await r.hear("yes")).status == "acted" and fake.state["scene"] == "Ending"
            clock.t += 4
            await r.hear("Nova, skip that")
            said.clear()
            rep = await r.hear("Nova, skip that")
            assert rep.status == "limited" and said == ["One sec."]
            await r.hear("Nova, clip that")
            said.clear()
            rep = await r.hear("Nova, clip that")
            assert rep.status == "limited" and said == []   # double clip stays quiet
        finally:
            await teardown(fake, host)
    run(go())


def test_record_start_and_stop_confirms_only_while_live(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path)
        try:
            assert (await r.hear("Nova, start recording")).status == "acted"
            assert fake.state["rec_active"]
            rep = await r.hear("Nova, stop recording")       # not live: no confirm
            assert rep.status == "acted" and not fake.state["rec_active"]

            fake.state["rec_active"], fake.state["stream_active"] = True, True
            clock.t += 11
            rep = await r.hear("Nova, stop the recording")
            assert rep.status == "confirm" and fake.state["rec_active"]
            rep = await r.hear("no")
            assert rep.status == "cancelled" and fake.state["rec_active"]
            clock.t += 11
            await r.hear("Nova, stop recording")
            assert (await r.hear("yep")).status == "acted" and not fake.state["rec_active"]
        finally:
            await teardown(fake, host)
    run(go())


def test_record_start_refuses_on_red_preflight_and_names_it(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path)
        fake.state["video"]["outputWidth"], fake.state["video"]["outputHeight"] = 1280, 720
        try:
            rep = await r.hear("Nova, start recording")
            assert rep.status == "refused" and "output resolution" in said[-1]
            assert "StartRecord" not in writes(fake)
        finally:
            await teardown(fake, host)
    run(go())


def test_end_stream_two_step_then_countdown(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path, live=True, recording=True)
        try:
            rep = await r.hear("Nova, end the stream")
            assert rep.status == "confirm" and said[-1] == "End the stream? Say 'end it'."
            rep = await r.hear("yes")                           # "yes" is not enough
            assert rep.status == "confirm" and said[-1] == "Say 'end it' to end the stream."
            assert fake.state["stream_active"] and fake.state["scene"] == "Live"
            rep = await r.hear("End it.")
            assert rep.status == "acted" and fake.state["scene"] == "Ending"
            await r.wait_idle()
            assert not fake.state["stream_active"] and fake.state["rec_active"]  # recording keeps running
            assert said[-3:] == ["Ending in 10.", "5.", "We're off. Recording keeps running."]
        finally:
            await teardown(fake, host)
    run(go())


def test_cancel_during_countdown_keeps_the_stream(tmp_path):
    async def go():
        fake_sleep_gate = asyncio.Event()
        r, fake, host, clock, said = await setup(tmp_path, live=True, scene="RL")

        async def slow_sleep(s):                                # hold the countdown until we cancel
            await fake_sleep_gate.wait()
        r.sleep = slow_sleep
        try:
            await r.hear("Nova, end the stream")
            await r.hear("end it")
            assert fake.state["scene"] == "Ending"
            rep = await r.hear("cancel")
            assert rep.status == "cancelled" and said[-1] == "Cancelled. We're staying on."
            await asyncio.sleep(0.05)
            assert fake.state["stream_active"] and fake.state["scene"] == "RL"
            assert "StopStream" not in writes(fake)
        finally:
            await teardown(fake, host)
    run(go())


def test_end_stream_when_not_live(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path)
        try:
            rep = await r.hear("Nova, end the stream")
            assert rep.status == "refused" and said[-1] == "We're not live."
        finally:
            await teardown(fake, host)
    run(go())


def test_mute_unmute_skip_go_to_the_host_app_with_its_token(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path)
        try:
            assert (await r.hear("Nova, go quiet")).status == "acted"
            assert (await r.hear("Nova, mute")).status == "acted"       # mute is never rate-limited
            assert (await r.hear("Nova, unmute")).status == "acted"
            assert (await r.hear("Nova, skip that")).status == "acted"
            assert host.calls == ["mute", "mute", "unmute", "skip"]
            assert writes(fake) == []                                       # nothing went to OBS
        finally:
            await teardown(fake, host)
    run(go())


def test_skip_endpoint_missing_says_couldnt(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path)
        host.skip_status = 404
        try:
            rep = await r.hear("Nova, skip that")
            assert rep.status == "failed" and said[-1] == R.FAILED
        finally:
            await teardown(fake, host)
    run(go())


def test_no_hooks_configured(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path, hooks=False)
        try:
            rep = await r.hear("Nova, mute")
            assert rep.status == "refused" and said[-1] == "That's not wired up yet."
        finally:
            await teardown(fake, host)
    run(go())


def test_undo_reverses_the_last_scene_change(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path, scene="Live")
        try:
            await r.hear("Nova, switch to RL")
            rep = await r.hear("Nova, undo")
            assert rep.status == "cancelled" and fake.state["scene"] == "Live"
            rep = await r.hear("Nova, undo")
            assert rep.status == "refused" and said[-1] == "Nothing to undo."
            assert (await r.hear("no")).intent is None          # bare "no" in conversation does nothing
        finally:
            await teardown(fake, host)
    run(go())


def test_hands_off_disables_commands_but_not_mute(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path, recording=True)
        try:
            assert (await r.hear("Nova, hands off")).status == "acted"
            assert (await r.hear("Nova, clip that")).status == "disabled"
            assert (await r.hear("Nova, BRB")).status == "disabled"
            assert (await r.hear("Nova, mute")).status == "acted"
            assert writes(fake) == []
            r.hands_on()
            assert (await r.hear("Nova, clip that")).status == "acted"
        finally:
            await teardown(fake, host)
    run(go())


def test_health_line_only_uses_numbers_it_got(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path)
        try:
            rep = await r.hear("Nova, how's the stream?")
            assert rep.status == "acted"
            assert said[-1].startswith("Looking good:") and f"{rep.result['fps']:g} fps" in said[-1]
            assert writes(fake) == []
        finally:
            await teardown(fake, host)
    run(go())
    assert health_line({"status": "pass"}) == "Looking good."
    assert health_line({"status": "warn", "alerts": [{"detail": "render lag 3%"}]}) == "Heads up: render lag 3%."


def test_poll_is_not_set_up_yet(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path)
        try:
            rep = await r.hear("Nova, poll: tacos or pizza")
            assert rep.status == "refused" and said[-1] == "Polls aren't set up yet."
        finally:
            await teardown(fake, host)
    run(go())


def test_obs_down_says_couldnt(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path, recording=True)
        await fake.__aexit__()
        try:
            rep = await r.hear("Nova, clip that")
            assert rep.status == "failed" and said[-1] == R.FAILED
        finally:
            await host.__aexit__()
    run(go())


# ---- classifier -----------------------------------------------------------------------------------

def test_classifier_only_picks_from_the_list(tmp_path):
    answers = {"mark this moment for later": "clip", "flip it over to rocket league": "scene:RL",
               "start streaming for me": "stream_start", "mute my mic": "none"}

    async def complete(prompt):
        said = prompt.split("Said: ")[1].split("\n")[0].strip("'")
        return answers[said]

    async def go():
        r, fake, host, clock, said = await setup(tmp_path, recording=True, classify=R.make_classifier(complete))
        try:
            rep = await r.hear("Nova, mark this moment for later")
            assert rep.status == "acted" and rep.via == "model" and rep.intent == "clip"
            rep = await r.hear("Nova, flip it over to rocket league")
            assert rep.status == "acted" and fake.state["scene"] == "RL"
            for text in ("Nova, start streaming for me", "Nova, mute my mic"):
                rep = await r.hear(text)
                assert rep.status == "not_command"
            assert "StartStream" not in writes(fake)
        finally:
            await teardown(fake, host)
    run(go())


def test_parse_label():
    assert parse_label("clip", SCENES) == ("clip", None)
    assert parse_label(" `scene:rl` ", SCENES) == ("scene", "RL")
    assert parse_label("scene:Garage", SCENES) == (None, None)
    assert parse_label("stream_start", SCENES) == (None, None)
    assert parse_label("none", SCENES) == (None, None)
    assert parse_label("", SCENES) == (None, None)


# ---- log + config ---------------------------------------------------------------------------------

def test_every_command_is_logged(tmp_path):
    logs = []

    async def go():
        r, fake, host, clock, said = await setup(tmp_path, recording=True)
        r.on_log = logs.append
        try:
            await r.hear("Nova, clip that")
            await r.hear("Nova, clip that", source="game_audio")
            await r.hear("Nova, what a goal")                # conversation: not logged
        finally:
            await teardown(fake, host)
    run(go())
    assert [(e["status"], e["intent"], e["source"]) for e in logs] == [("acted", "clip", "host_mic"),
                                                                        ("ignored", None, "game_audio")]
    files = list((tmp_path / "logs").glob("router-*.jsonl"))
    assert len(files) == 1 and len(files[0].read_text().splitlines()) == 2
    assert json.loads(files[0].read_text().splitlines()[0])["said"] == ["Clipped."]


def test_router_config_loads_from_a_router_table(tmp_path):
    p = tmp_path / "producer.toml"
    p.write_text('[router]\nwake_words = ["Nova"]\nscene_aliases = { rl = "RL" }\n'
                 'hooks_url = "http://127.0.0.1:8765"\nhook_mute_path = "/api/cohost/mute"\n')
    cfg = load(p)
    assert cfg.wake_words == ["Nova"] and cfg.scene_aliases == {"rl": "RL"}
    h = HttpHooks.from_config(cfg)
    assert h and h.paths["mute"] == "/api/cohost/mute" and h.paths["skip"] == ""
    assert HttpHooks.from_config(Config()) is None


# ---- e2e: the out-of-process interface (mc-producer router --jsonl) ----------------------------------

def test_jsonl_cli_end_to_end(tmp_path):
    """What a host app sees over stdio: game audio never fires, the host's command does, conversation passes."""
    import os
    import sys

    async def go():
        async with FakeOBS(PASSWORD) as fake:
            fake.state["scenes"], fake.state["rec_active"] = SCENES, True
            cfg = tmp_path / "producer.toml"
            cfg.write_text(f'[obs]\nport = {fake.port}\nkeychain_service = "model-citizen-producer-test-none"\n'
                           f'[router]\nwake_words = ["Nova"]\nrouter_log_dir = "{tmp_path}/logs"\n'
                           f'voice_scenes = {json.dumps(SCENES)}\n')
            env = {**os.environ, "OBS_WS_PASSWORD": PASSWORD, "PRODUCER_CONFIG": str(cfg)}
            lines = [{"text": "Nova, clip that", "source": "game_audio"},
                     {"text": "clip that", "source": "game_audio"},
                     {"text": "Did you clip that last night?"},
                     {"text": "Nova, what a save"},
                     {"text": "Clip that!", "source": "host_mic"},
                     {"text": "BRB"}]
            p = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "mcproducer.cli", "router", "--jsonl", env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            out, err = await asyncio.wait_for(
                p.communicate("".join(json.dumps(x) + "\n" for x in lines).encode()), 30)
            assert p.returncode == 0, err.decode()
            msgs = [json.loads(x) for x in out.decode().splitlines()]
            replies = [m for m in msgs if "status" in m]
            assert [m["status"] for m in replies] == ["ignored", "ignored", "not_command", "not_command", "acted", "acted"]
            assert {"say": "Clipped."} in msgs and {"say": "BRB's up."} in msgs
            assert fake.state["chapters"] == ["voice clip"] and fake.state["scene"] == "BRB"
            assert "StartStream" not in [rt for rt, _ in fake.requests]
    run(go())


# ---- tiers: no wake word for normal commands -------------------------------------------------------

TIER1_INTENT = {"clip that": "clip", "mark that": "clip", "BRB": "brb", "be right back": "brb",
                "we're back": "back", "stop talking": "quiet", "you can talk": "talk"}


def test_each_tier1_phrase_fires_alone_and_starting_a_short_line(tmp_path):
    async def go():
        for text, intent in TIER1_INTENT.items():
            for said_as in (text, text.capitalize() + "!", f"Okay {text} please", f"{text} right now"):
                r, fake, host, clock, said = await setup(tmp_path, recording=True, scene="RL")
                try:
                    if intent == "back":
                        assert (await r.hear("BRB")).status == "acted"
                        clock.t += 3.1
                    rep = await r.hear(said_as)
                    assert rep.intent == intent and rep.via == "open", (said_as, rep)
                    assert rep.status == "acted", (said_as, rep.status, said)
                finally:
                    await teardown(fake, host)
    run(go())


EMBEDDED = [
    "Did you clip that last night?", "clip that?", "can you clip that?", "should we clip that one",
    "I said we should clip that one later on", "man I wish I could mark that on the map somehow",
    "I'll be right back after this match ends okay", "they said brb in chat earlier",
    "we're back in it now boys let's go", "you can talk to me about that later",
    "stop talking about the ranked grind man", "oh we're back?", "be right back?",
    "I want to switch to RL later", "should we switch to RL", "switch to RL?",
    "let's start recording after this game", "did you start recording", "pause stream?",
    "we should pause stream for a sec", "don't pause the stream", "remember to start recording",
    "switch to the other car", "switch to ending",
]


def test_tier1_only_starts_a_short_line(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path, recording=True)
        try:
            assert (await r.hear("clip that one right now guys")).status == "not_command"   # 6 words
            assert (await r.hear("clip that one right now")).status == "acted"              # 5 words
        finally:
            await teardown(fake, host)
    run(go())


def test_tier1_and_tier2_phrases_inside_sentences_or_questions_do_not_fire(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path, recording=True, scene="RL")
        try:
            for text in EMBEDDED:
                rep = await r.hear(text)
                assert rep.status == "not_command" and rep.intent is None, (text, rep.status, rep.intent)
                clock.t += 11
            assert writes(fake) == [] and host.calls == [] and said == []
        finally:
            await teardown(fake, host)
    run(go())


def test_each_tier2_phrase_fires_alone_and_undo_reverts_it(tmp_path):
    async def go():
        # switch to <scene>
        r, fake, host, clock, said = await setup(tmp_path, scene="Live")
        try:
            rep = await r.hear("Switch to RL")
            assert rep.status == "acted" and rep.via == "open" and fake.state["scene"] == "RL"
            rep = await r.hear("undo")
            assert rep.status == "cancelled" and fake.state["scene"] == "Live"
            assert (await r.hear("undo")).status == "not_command"     # nothing left: a bare word is talk
        finally:
            await teardown(fake, host)
        # start recording
        r, fake, host, clock, said = await setup(tmp_path, scene="Live")
        try:
            rep = await r.hear("start recording")
            assert rep.status == "acted" and fake.state["rec_active"]
            rep = await r.hear("undo that")
            assert rep.status == "cancelled" and not fake.state["rec_active"]
            assert said[-1] == "Undone. Recording stopped."
        finally:
            await teardown(fake, host)
        # pause stream = the BRB screen, co-host quiet; undo = back where we were, co-host talking
        r, fake, host, clock, said = await setup(tmp_path, live=True, scene="RL")
        try:
            rep = await r.hear("Pause stream")
            assert rep.status == "acted" and fake.state["scene"] == "BRB" and host.calls == ["mute"]
            assert said[-1] == "Paused."
            rep = await r.hear("undo")
            assert rep.status == "cancelled" and fake.state["scene"] == "RL"
            assert host.calls == ["mute", "unmute"] and fake.state["stream_active"]
        finally:
            await teardown(fake, host)
    run(go())


def test_brb_without_wake_word_can_be_undone(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path, scene="RL")
        try:
            assert (await r.hear("BRB")).status == "acted" and fake.state["scene"] == "BRB"
            assert (await r.hear("cancel that")).status == "cancelled"
            assert fake.state["scene"] == "RL" and host.calls == ["mute", "unmute"]
        finally:
            await teardown(fake, host)
    run(go())


def test_tier3_still_needs_wake_word_and_confirm(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path, live=True, recording=True)
        try:
            for text in ("end the stream", "stop recording", "hands off", "switch to Ending",
                         "All right, go ahead and stop the stream.", "I just said, go ahead and stop the stream.",
                         "how's the stream", "skip that", "mute"):
                assert (await r.hear(text)).status == "not_command", text
            rep = await r.hear("Nova, end the stream")
            assert rep.status == "confirm"
            rep = await r.hear("Nova, stop recording")
            assert rep.status == "confirm" and fake.state["rec_active"]
            assert writes(fake) == []
        finally:
            await teardown(fake, host)
    run(go())


def test_open_commands_off_means_wake_word_only(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path, recording=True, open_commands=False)
        try:
            for text in TIER1 + TIER2:
                assert (await r.hear(text)).status == "not_command", text
            assert writes(fake) == [] and host.calls == []
            assert (await r.hear("Nova, clip that")).status == "acted"
        finally:
            await teardown(fake, host)
    run(go())


def test_own_voice_saying_a_tier1_phrase_is_ignored(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path, recording=True, scene="RL")
        try:
            r.heard_self("Clip that! What a goal.")
            assert (await r.hear("clip that")).status == "echo"
            assert writes(fake) == []
        finally:
            await teardown(fake, host)
    run(go())


def test_stop_talking_is_a_mute_by_default(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path)
        try:
            assert (await r.hear("stop talking")).status == "acted" and host.calls == ["mute"]
            assert (await r.hear("you can talk")).status == "acted" and host.calls == ["mute", "unmute"]
        finally:
            await teardown(fake, host)
    run(go())


def test_quiet_mode_keeps_big_calls_and_undoes(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path, quiet_mode=True)
        try:
            rep = await r.hear("Stop talking")
            assert rep.status == "acted" and rep.intent == "quiet" and host.calls == ["quiet"]
            assert said[-1] == "Big calls only."
            assert (await r.hear("undo")).status == "cancelled" and host.calls == ["quiet", "talk"]
            await r.hear("stop talking")
            assert (await r.hear("you can talk again")).status == "acted"
            assert host.calls == ["quiet", "talk", "quiet", "talk"]
            assert (await r.hear("Nova, mute")).status == "acted" and host.calls[-1] == "mute"   # hard mute still there
            assert (await r.hear("Nova, hands off")).status == "acted"
            assert (await r.hear("stop talking")).status == "acted" and host.calls[-1] == "quiet"
            assert writes(fake) == []
        finally:
            await teardown(fake, host)
    run(go())


def test_pause_stream_stays_a_hard_mute_with_quiet_mode_on(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path, live=True, scene="RL", quiet_mode=True)
        try:
            assert (await r.hear("pause stream")).status == "acted" and host.calls == ["mute"]
        finally:
            await teardown(fake, host)
    run(go())


# ---- Gate Test 4 (Dec 3, live): every missed command, verbatim from bus.jsonl ----------------------

def test_gt4_quoted_command_in_her_line_is_not_echo(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path, recording=True, scene="RL")
        try:
            r.heard_self('I can\'t switch scenes myself, so say "BRB" or "switch to BRB" and Kit will do it.')
            clock.t += 8
            rep = await r.hear("Switch to BRB.")
            assert rep.status == "acted" and fake.state["scene"] == "BRB"
            clock.t += 31
            r.heard_self('Mike, that\'s a clip-worthy finish, five to two!')
            r.heard_self('Say "clip that" and Kit will grab it for you.')
            clock.t += 7
            rep = await r.hear("Clip that.")
            assert rep.status == "acted" and rep.intent == "clip"
        finally:
            await teardown(fake, host)
    run(go())


def test_gt4_short_own_line_still_echo(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path, recording=True, scene="RL")
        try:
            r.heard_self("Clip that. Huge.")
            assert (await r.hear("clip that")).status == "echo"
            r.heard_self("Say clip that.")                                # 2 of 3 words: under 80%
            clock.t += 11
            assert (await r.hear("clip that")).status == "acted"
        finally:
            await teardown(fake, host)
    run(go())


GT4_FIRES = [
    ("All right, switch to just chatting.", "scene", "Just Chatting"),
    ("Oh, switch to just chatting. That's what I said.", "scene", "Just Chatting"),
    ("Are go ahead and clip that, Nova.", "clip", None),
    ("Okay, well, clip that.", "clip", None),
    ("Kay. Clip that.", "clip", None),
    ("Clip that. Did you get it?", "clip", None),
    ("clip that, Nova", "clip", None),
]


def test_gt4_fillers_first_sentence_name_at_end_unknown_first_word(tmp_path):
    async def go():
        for text, intent, arg in GT4_FIRES:
            r, fake, host, clock, said = await setup(tmp_path, recording=True, scene="RL")
            try:
                rep = await r.hear(text)
                assert (rep.status, rep.intent) == ("acted", intent), (text, rep)
                if arg:
                    assert fake.state["scene"] == arg
            finally:
                await teardown(fake, host)
    run(go())


GT4_STAYS_TALK = [
    "Don't clip that.", "Never clip that.", "I clip that all the time.", "We're gonna clip that, you know, something cooler.",
    "Did you clip that? It was sick.", "So does that mean the clip is going to work? Or how does that work?",
    "Well, I think we're past clipping it.", "Can you clip?", "You switch to just chatting.",
    "Look at that. Clip that one right now guys please.", "Nice. Did you clip that?",
    "I told Nova to clip that yesterday.",
]


def test_gt4_loosening_does_not_open_conversation(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path, recording=True, scene="RL")
        try:
            for text in GT4_STAYS_TALK:
                rep = await r.hear(text)
                assert rep.intent is None, (text, rep.status, rep.intent)
                clock.t += 11
            assert writes(fake) == [] and host.calls == []
        finally:
            await teardown(fake, host)
    run(go())


def test_gt4_stop_the_stream_needs_name_and_spoken_confirm(tmp_path):
    async def go():
        r, fake, host, clock, said = await setup(tmp_path, live=True, recording=True)
        try:
            for text in ("All right, go ahead and stop the stream.", "I just said, go ahead and stop the stream."):
                assert (await r.hear(text)).status == "not_command", text
            rep = await r.hear("Uh, we were supposed to be past that. I shouldn't have to say your name. "
                               "But Nova, stop the stream.")
            assert rep.status == "confirm" and rep.intent == "end_stream" and said[-1] == "End the stream? Say 'end it'."
            assert writes(fake) == [] and fake.state["stream_active"]
            assert (await r.hear("no")).status == "cancelled"
            rep = await r.hear("go ahead and stop the stream, Nova")         # name at the end: same confirm
            assert rep.status == "confirm" and writes(fake) == []
        finally:
            await teardown(fake, host)
    run(go())
