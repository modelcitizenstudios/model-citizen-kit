import asyncio
import math

import pytest

from mcproducer import checks, core
from mcproducer.config import Config, load
from mcproducer.obs import OBS, GuardError, guard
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
    assert {t.name for t in tools} == {"obs_status", "preflight", "health"}
    assert all(t.annotations.read_only_hint for t in tools)
