"""A fake OBS websocket v5 server: real hello/identify/auth handshake, scripted responses, volume meters."""
from __future__ import annotations

import asyncio
import copy
import secrets

from aiohttp import WSMsgType, web

from mcproducer.obs import EV_INPUT_VOLUME_METERS, auth_string

PASSWORD = "test-pass"


def default_state() -> dict:
    return {
        "inputs": {"Mic/Aux": {"muted": False, "db": 0.0, "peak_mul": 0.25},   # 0.25 ≈ -12 dBFS
                   "Desktop Audio": {"muted": False, "db": -8.0, "peak_mul": 0.1}},
        "scenes": ["Starting Soon", "Live", "BRB", "Ending"],
        "scene": "Live",
        "video": {"baseWidth": 1920, "baseHeight": 1080, "outputWidth": 1920, "outputHeight": 1080,
                  "fpsNumerator": 60, "fpsDenominator": 1},
        "disk_mb": 200 * 1024,
        "rec_active": False, "rec_duration": 0, "rec_advance_ms": 1000,
        "stream_active": False,
        # per-request deltas so health sees rates
        "render_total": 1000, "render_skipped": 0, "render_skip_per_req": 0,
        "out_total": 1000, "out_skipped": 0,
        "cpu": 20.0,
        "record_dir": "/fake/Movies", "chapters_supported": True, "chapters": [],
        "stream_starts": True,
    }


class FakeOBS:
    def __init__(self, password: str | None = PASSWORD):
        self.password = password
        self.state = default_state()
        self.requests: list[tuple[str, dict]] = []
        self.runner: web.AppRunner | None = None
        self.port = 0

    async def __aenter__(self):
        app = web.Application()
        app.router.add_get("/", self._ws)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        await self.runner.cleanup()

    async def _ws(self, request):
        ws = web.WebSocketResponse(protocols=["obswebsocket.json"])
        await ws.prepare(request)
        hello = {"obsWebSocketVersion": "5.5.2", "rpcVersion": 1}
        salt, challenge = secrets.token_hex(8), secrets.token_hex(8)
        if self.password:
            hello["authentication"] = {"salt": salt, "challenge": challenge}
        await ws.send_json({"op": 0, "d": hello})
        ident = (await ws.receive_json())["d"]
        if self.password and ident.get("authentication") != auth_string(self.password, salt, challenge):
            await ws.close(code=4009)
            return ws
        await ws.send_json({"op": 2, "d": {"negotiatedRpcVersion": 1}})
        meter_task = None
        if ident.get("eventSubscriptions", 0) & EV_INPUT_VOLUME_METERS:
            meter_task = asyncio.create_task(self._meters(ws))
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    break
                m = msg.json()
                if m.get("op") == 6:
                    d = m["d"]
                    self.requests.append((d["requestType"], d.get("requestData") or {}))
                    ok, data = self._handle(d["requestType"], d.get("requestData") or {})
                    await ws.send_json({"op": 7, "d": {"requestType": d["requestType"], "requestId": d["requestId"],
                                                       "requestStatus": {"result": ok, "code": 100 if ok else 600,
                                                                         "comment": None if ok else "not found"},
                                                       "responseData": data}})
        finally:
            if meter_task:
                meter_task.cancel()
        return ws

    async def _meters(self, ws):
        while not ws.closed:
            inputs = [{"inputName": n, "inputLevelsMul": [[i["peak_mul"] / 2, 0 if i["muted"] else i["peak_mul"],
                                                            i["peak_mul"]]] * 2}
                      for n, i in self.state["inputs"].items()]
            await ws.send_json({"op": 5, "d": {"eventType": "InputVolumeMeters", "eventIntent": EV_INPUT_VOLUME_METERS,
                                               "eventData": {"inputs": inputs}}})
            await asyncio.sleep(0.05)

    def _handle(self, rt: str, data: dict):
        s = self.state
        if rt == "GetVersion":
            return True, {"obsVersion": "31.1.0", "obsWebSocketVersion": "5.5.2", "platformDescription": "fake"}
        if rt == "GetInputList":
            return True, {"inputs": [{"inputName": n, "inputKind": "x"} for n in s["inputs"]]}
        if rt in ("GetInputMute", "GetInputVolume"):
            i = s["inputs"].get(data.get("inputName"))
            if i is None:
                return False, None
            return True, ({"inputMuted": i["muted"]} if rt == "GetInputMute"
                          else {"inputVolumeDb": i["db"], "inputVolumeMul": 10 ** (i["db"] / 20)})
        if rt == "GetVideoSettings":
            return True, copy.deepcopy(s["video"])
        if rt == "GetSceneList":
            return True, {"currentProgramSceneName": s["scene"],
                          "scenes": [{"sceneName": n, "sceneIndex": k} for k, n in enumerate(reversed(s["scenes"]))]}
        if rt == "GetCurrentProgramScene":
            return True, {"currentProgramSceneName": s["scene"]}
        if rt == "GetRecordDirectory":
            return True, {"recordDirectory": s["record_dir"]}
        if rt == "SetCurrentProgramScene":
            if data.get("sceneName") not in s["scenes"]:
                return False, None
            s["scene"] = data["sceneName"]
            return True, {}
        if rt == "StartRecord":
            s["rec_active"], s["rec_duration"] = True, 0
            return True, {}
        if rt == "StopRecord":
            s["rec_active"] = False
            return True, {"outputPath": f"{s['record_dir']}/rec.mkv"}
        if rt == "StartStream":
            s["stream_active"] = s["stream_starts"]
            return True, {}
        if rt == "StopStream":
            s["stream_active"] = False
            return True, {}
        if rt == "CreateRecordChapter":
            if not s["chapters_supported"]:
                return False, None
            s["chapters"].append(data.get("chapterName"))
            return True, {}
        if rt == "GetStats":
            s["render_total"] += 60
            s["render_skipped"] += s["render_skip_per_req"]
            s["out_total"] += 60
            return True, {"cpuUsage": s["cpu"], "memoryUsage": 500.0, "availableDiskSpace": s["disk_mb"],
                          "activeFps": 60.0, "averageFrameRenderTime": 3.2,
                          "renderSkippedFrames": s["render_skipped"], "renderTotalFrames": s["render_total"],
                          "outputSkippedFrames": s["out_skipped"], "outputTotalFrames": s["out_total"]}
        if rt == "GetRecordStatus":
            if s["rec_active"]:
                s["rec_duration"] += s["rec_advance_ms"]
            return True, {"outputActive": s["rec_active"], "outputPaused": False,
                          "outputDuration": s["rec_duration"], "outputTimecode": f"00:00:{s['rec_duration'] // 1000:02d}.000"}
        if rt == "GetStreamStatus":
            return True, {"outputActive": s["stream_active"], "outputReconnecting": False, "outputTimecode": "00:00:00.000",
                          "outputSkippedFrames": 0, "outputTotalFrames": 0, "outputBytes": 0}
        return True, {}
