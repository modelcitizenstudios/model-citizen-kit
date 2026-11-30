import asyncio
import math

import pytest

from mcproducer import actions, checks, core
from mcproducer.config import Config, load
from mcproducer.obs import OBS, WRITE_REQUESTS, GuardError, guard
from tests.fake_obs import PASSWORD, FakeOBS


def cfg_for(fake, **kw) -> Config:
    base = dict(port=fake.port, keychain_service="model-citizen-producer-test-none",
                required_scenes=["Starting Soon", "Live", "BRB", "Ending"], fps=60)
    base.update(kw)
    return Config(**base)


@pytest.fixture(autouse=True)
def _pw(monkeypatch):
    monkeypatch.setenv("OBS_WS_PASSWORD", PASSWORD)


def run(coro):
    return asyncio.run(coro)


def by_id(report):
    return {c["id"]: c for c in report["checks"]}


async def _with_fake(fn, setup=None, password=PASSWORD):
    async with FakeOBS(password) as fake:
        if setup:
            setup(fake.state)
        return await fn(fake), fake


# ---- guard -------------------------------------------------------------------------------------

def test_guard_blocks_stream_key_even_when_writes_allowed():
    for rt in ("GetStreamServiceSettings", "SetStreamServiceSettings"):
        with pytest.raises(GuardError, match="stream key"):
            guard(rt, {}, read_only=False, protected=set())


def test_guard_read_only_blocks_writes():
    with pytest.raises(GuardError, match="read-only"):
        guard("SetCurrentProgramScene", {"sceneName": "Live"}, read_only=True, protected=set())
    guard("GetInputMute", {"inputName": "Mic/Aux"}, read_only=True, protected={"Mic/Aux"})  # reads are fine


def test_guard_protects_mic_even_when_writes_allowed():
    for rt, data in [("SetInputMute", {"inputName": "Mic/Aux", "inputMuted": True}),
                     ("ToggleInputMute", {"inputName": "Mic/Aux"}),
                     ("SetInputVolume", {"inputName": "Mic/Aux", "inputVolumeDb": -100}),
                     ("SetSourceFilterEnabled", {"sourceName": "Mic/Aux", "filterName": "x", "filterEnabled": False}),
                     ("RemoveInput", {"inputName": "Mic/Aux"})]:
        with pytest.raises(GuardError, match="protected"):
            guard(rt, data, read_only=False, protected={"Mic/Aux"})
    guard("SetCurrentProgramScene", {"sceneName": "Live"}, read_only=False, protected={"Mic/Aux"})


def test_guarded_request_never_reaches_obs():
    async def go(fake):
        async with OBS(f"ws://127.0.0.1:{fake.port}", lambda: PASSWORD, protected={"Mic/Aux"}) as obs:
            with pytest.raises(GuardError):
                await obs.req("SetInputMute", {"inputName": "Mic/Aux", "inputMuted": True})
            with pytest.raises(GuardError):
                await obs.req("GetStreamServiceSettings")
    _, fake = run(_with_fake(go))
    sent = [rt for rt, _ in fake.requests]
    assert "SetInputMute" not in sent and "GetStreamServiceSettings" not in sent


def test_core_clients_are_read_only():
    c = core._client(Config())
    assert c.read_only and "Mic/Aux" in c.protected


# ---- connection ------------------------------------------------------------------------------

def test_bad_password_reported(monkeypatch):
    monkeypatch.setenv("OBS_WS_PASSWORD", "wrong")
    r, _ = run(_with_fake(lambda f: core.status(cfg_for(f))))
    assert r["connected"] is False and "password" in r["error"]
    assert "wrong" not in str(r)


def test_obs_down():
    r = run(core.preflight(Config(port=1, timeout_s=1), listen_seconds=0))
    assert r["ready"] is False and r["checks"][0]["id"] == "obs_connected"


def test_status_and_no_password_server():
    r, _ = run(_with_fake(lambda f: core.status(cfg_for(f)), password=None))
    assert r["connected"] and r["scene"] == "Live" and r["obs"] == "31.1.0"


# ---- preflight -------------------------------------------------------------------------------

def test_preflight_all_green():
    r, fake = run(_with_fake(lambda f: core.preflight(cfg_for(f), listen_seconds=0.3)))
    ids = by_id(r)
    assert r["ready"], r
    assert all(c["status"] == "pass" for c in r["checks"]), r["checks"]
    assert set(ids) == {"obs_connected", "mic_present", "mic_unmuted", "mic_fader", "mic_level", "game_below_mic",
                        "output_resolution", "fps", "scenes_present", "disk_space"}
    assert all(rt.startswith("Get") for rt, _ in fake.requests)


def test_preflight_muted_mic_fails():
    def setup(s):
        s["inputs"]["Mic/Aux"]["muted"] = True
    r, _ = run(_with_fake(lambda f: core.preflight(cfg_for(f), listen_seconds=0.3), setup))
    ids = by_id(r)
    assert not r["ready"]
    assert ids["mic_unmuted"]["status"] == "fail" and "never changes your mic" in ids["mic_unmuted"]["fix"]
    assert ids["mic_level"]["status"] == "fail"  # muted → silent on the meter


def test_preflight_missing_mic_and_scenes_and_low_res_and_disk():
    def setup(s):
        s["inputs"] = {"Desktop Audio": s["inputs"]["Desktop Audio"]}
        s["scenes"] = ["Live"]
        s["video"].update(outputWidth=1280, outputHeight=720)
        s["disk_mb"] = 10 * 1024
    r, _ = run(_with_fake(lambda f: core.preflight(cfg_for(f), listen_seconds=0), setup))
    ids = by_id(r)
    assert ids["mic_present"]["status"] == "fail" and "mic_level" not in ids
    assert "Starting Soon" in ids["scenes_present"]["detail"]
    assert ids["output_resolution"]["status"] == "fail"
    assert ids["disk_space"]["status"] == "fail"


def test_preflight_game_too_loud_warns():
    def setup(s):
        s["inputs"]["Desktop Audio"]["db"] = 0.0
    r, _ = run(_with_fake(lambda f: core.preflight(cfg_for(f), listen_seconds=0), setup))
    assert by_id(r)["game_below_mic"]["status"] == "warn" and r["ready"]


def test_preflight_expect_recording():
    r, _ = run(_with_fake(lambda f: core.preflight(cfg_for(f), listen_seconds=0, expect_recording=True)))
    assert by_id(r)["recording_active"]["status"] == "fail"

    def rec(s):
        s["rec_active"] = True
    r, _ = run(_with_fake(lambda f: core.preflight(cfg_for(f), listen_seconds=0, expect_recording=True), rec))
    assert by_id(r)["recording_active"]["status"] == "pass"

    def stuck(s):
        s.update(rec_active=True, rec_advance_ms=0)
    r, _ = run(_with_fake(lambda f: core.preflight(cfg_for(f), listen_seconds=0, expect_recording=True), stuck))
    assert "stuck" in by_id(r)["recording_active"]["detail"]


@pytest.mark.parametrize("peak,status", [(None, "fail"), (-70, "fail"), (-25, "warn"), (-35, "fail"),
                                         (-12, "pass"), (-3, "warn"), (-0.5, "fail")])
def test_mic_level_thresholds(peak, status):
    assert checks.eval_mic_level("Mic/Aux", peak, 5, Config()).status == status


def test_mic_fader_neg_inf():
    assert checks.eval_mic_fader("Mic/Aux", -100.0, Config()).status == "fail"
    assert checks.eval_mic_fader("Mic/Aux", -math.inf, Config()).status == "fail"


# ---- health ----------------------------------------------------------------------------------

def test_health_clean():
    r, _ = run(_with_fake(lambda f: core.health(cfg_for(f), window_seconds=0.5)))
    assert r["status"] == "pass" and r["render_lag_pct"] == 0 and r["alerts"] == []


def test_health_uses_window_rates_not_lifetime():
    def setup(s):
        s["render_skipped"] = 0
        s["render_total"] = 1_000_000      # lifetime rate tiny
        s["render_skip_per_req"] = 6       # but 10% of frames in the window
    r, _ = run(_with_fake(lambda f: core.health(cfg_for(f), window_seconds=0.5), setup))
    lag = next(a for a in r["alerts"] if a["id"] == "render_lag")
    assert r["render_lag_pct"] == 10.0 and lag["status"] == "fail" and r["status"] == "fail"


def test_health_recording_stalled():
    def setup(s):
        s.update(rec_active=True, rec_advance_ms=0)
    r, _ = run(_with_fake(lambda f: core.health(cfg_for(f), window_seconds=0.5), setup))
    assert any(a["id"] == "recording_stalled" for a in r["alerts"])


# ---- config + MCP ----------------------------------------------------------------------------

def test_config_tables_and_unknown_keys(tmp_path):
    p = tmp_path / "p.toml"
    p.write_text('[audio]\nmic_input = "Yeti"\ngame_input = ""\n[scenes]\nrequired_scenes = ["A"]\n')
    c = load(p)
    assert c.mic_input == "Yeti" and c.game_input is None and c.required_scenes == ["A"] and "Yeti" in c.protected
    p.write_text("password = 'x'\n")
    with pytest.raises(ValueError, match="unknown"):
        load(p)


def test_mcp_tools_registered():
    from mcproducer.server import build
    tools = run(build(Config()).list_tools())
    names = {t.name: t for t in tools}
    reads = {"obs_status", "preflight", "health", "scene_list"}
    writes = {"scene_switch", "record_start", "record_stop", "stream_start", "stream_stop", "clip_marker"}
    assert set(names) == reads | writes
    assert all(names[n].annotations.read_only_hint for n in reads)
    assert not any(names[n].annotations.read_only_hint for n in writes)
    assert names["stream_stop"].annotations.destructive_hint


# ---- write tools -------------------------------------------------------------------------------

WRITE_TYPES = set(WRITE_REQUESTS)


def sent_writes(fake):
    return [rt for rt, _ in fake.requests if not rt.startswith("Get")]


def test_guard_write_allowlist():
    for rt in ("SetVideoSettings", "SetInputSettings", "CreateInput", "SetProfileParameter", "CallVendorRequest"):
        with pytest.raises(GuardError, match="not one of"):
            guard(rt, {}, read_only=False, protected={"Mic/Aux"})
    for rt in WRITE_REQUESTS:
        guard(rt, {}, read_only=False, protected={"Mic/Aux"})
    with pytest.raises(GuardError, match="protected"):  # even an allowed write can't name the mic
        guard("SetCurrentProgramScene", {"sceneName": "Mic/Aux"}, read_only=False, protected={"Mic/Aux"})


def test_scene_list_and_switch():
    async def go(fake):
        cfg = cfg_for(fake)
        return await actions.scene_list(cfg), await actions.scene_switch(cfg, "BRB"), fake.state["scene"]
    (sl, sw, now), fake = run(_with_fake(go))
    assert sl["current"] == "Live" and sl["scenes"] == ["Starting Soon", "Live", "BRB", "Ending"]
    assert sw == {"ok": True, "action": "scene_switch", "from": "Live", "scene": "BRB"} and now == "BRB"
    assert sent_writes(fake) == ["SetCurrentProgramScene"]


def test_scene_switch_refuses_unknown_and_not_allowed():
    async def go(fake):
        a = await actions.scene_switch(cfg_for(fake), "Nope")
        b = await actions.scene_switch(cfg_for(fake, allowed_scenes=["Live", "BRB"]), "Ending")
        return a, b
    (a, b), fake = run(_with_fake(go))
    assert not a["ok"] and "no scene" in a["refused"]
    assert not b["ok"] and "allowed_scenes" in b["refused"]
    assert sent_writes(fake) == [] and fake.state["scene"] == "Live"


def test_record_start_green_and_timecode_moving():
    async def go(fake):
        return await actions.record_start(cfg_for(fake, record_verify_s=1.0))
    r, fake = run(_with_fake(go))
    assert r["ok"] and r["moving"], r
    assert sent_writes(fake) == ["StartRecord"]


def test_record_start_stalled_timecode_is_not_ok():
    r, fake = run(_with_fake(lambda f: actions.record_start(cfg_for(f, record_verify_s=0.8)),
                             setup=lambda s: s.update(rec_advance_ms=0)))
    assert not r["ok"] and r["started"] and "not moving" in r["problem"]


def test_record_start_refuses_on_red_preflight_until_exact_ack():
    async def go(fake):
        cfg = cfg_for(fake, record_verify_s=0.8)
        refused = await actions.record_start(cfg)
        wrong = await actions.record_start(cfg, acknowledge=["fps"])
        writes_before = list(sent_writes(fake))
        ok = await actions.record_start(cfg, acknowledge=["mic_unmuted"])
        return refused, wrong, writes_before, ok
    (refused, wrong, before, ok), fake = run(_with_fake(go, setup=lambda s: s["inputs"]["Mic/Aux"].update(muted=True)))
    assert not refused["ok"] and refused["fails"] == ["mic_unmuted"]
    assert not wrong["ok"] and before == []
    assert ok["ok"] and sent_writes(fake) == ["StartRecord"]
    assert all(rt not in ("SetInputMute", "ToggleInputMute") for rt, _ in fake.requests)  # never "fixes" the mic


def test_stream_start_gate_and_stop_confirm():
    async def go(fake):
        cfg = cfg_for(fake, record_verify_s=0.5)
        refused = await actions.stream_start(cfg, listen_seconds=0.3)
        fake.state["video"]["outputHeight"] = 1080
        live = await actions.stream_start(cfg, listen_seconds=0.3)
        no_confirm = await actions.stream_stop(cfg)
        still_live = fake.state["stream_active"]
        stopped = await actions.stream_stop(cfg, confirm=True)
        return refused, live, no_confirm, still_live, stopped
    (refused, live, no_confirm, still_live, stopped), fake = run(
        _with_fake(go, setup=lambda s: s["video"].update(outputHeight=720)))
    assert not refused["ok"] and refused["fails"] == ["output_resolution"]
    assert live["ok"] and live["live"]
    assert not no_confirm["ok"] and still_live
    assert stopped["ok"] and not fake.state["stream_active"]
    assert sent_writes(fake) == ["StartStream", "StopStream"]


def test_stream_start_reports_output_not_active():
    r, _ = run(_with_fake(lambda f: actions.stream_start(cfg_for(f, record_verify_s=0.5), listen_seconds=0.3),
                          setup=lambda s: s.update(stream_starts=False)))
    assert not r["ok"] and r["started"] and "not active" in r["problem"]


def test_record_stop():
    async def go(fake):
        return await actions.record_stop(cfg_for(fake))
    r, fake = run(_with_fake(go, setup=lambda s: s.update(rec_active=True)))
    assert r["ok"] and r["output_path"].endswith("rec.mkv") and not fake.state["rec_active"]
    r2, _ = run(_with_fake(go))
    assert r2 == {"ok": True, "action": "record_stop", "was_recording": False}


def test_clip_marker_chapter_and_sidecar(tmp_path):
    async def go(fake):
        fake.state["record_dir"] = str(tmp_path)
        return await actions.clip_marker(cfg_for(fake), "first wanted level")
    r, fake = run(_with_fake(go, setup=lambda s: s.update(rec_active=True)))
    assert r["ok"] and r["chapter"] is True and fake.state["chapters"] == ["first wanted level"]
    lines = (tmp_path / "markers.jsonl").read_text().splitlines()
    assert len(lines) == 1 and '"first wanted level"' in lines[0] and r["sidecar"] == str(tmp_path / "markers.jsonl")


def test_clip_marker_without_chapter_support_still_writes_sidecar(tmp_path):
    async def go(fake):
        return await actions.clip_marker(cfg_for(fake, markers_dir=str(tmp_path)), "x")
    r, _ = run(_with_fake(go, setup=lambda s: s.update(rec_active=True, chapters_supported=False)))
    assert r["ok"] and "not supported" in r["chapter"] and (tmp_path / "markers.jsonl").exists()


def test_clip_marker_refuses_when_idle(tmp_path):
    r, fake = run(_with_fake(lambda f: actions.clip_marker(cfg_for(f, markers_dir=str(tmp_path)), "x")))
    assert not r["ok"] and sent_writes(fake) == [] and not (tmp_path / "markers.jsonl").exists()


def test_write_tools_obs_down():
    cfg = Config(port=1, keychain_service="model-citizen-producer-test-none")
    for coro in (actions.scene_switch(cfg, "Live"), actions.record_stop(cfg), actions.stream_stop(cfg, True),
                 actions.clip_marker(cfg, "x"), actions.record_start(cfg)):
        r = run(coro)
        assert r["ok"] is False
