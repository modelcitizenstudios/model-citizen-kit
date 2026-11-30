"""obs-websocket v5 client with the Producer's guard (OBS 28+ has the server built in).

Protocol: https://github.com/obsproject/obs-websocket/blob/master/docs/generated/protocol.md
Auth: base64(sha256(base64(sha256(password + salt)) + challenge)).

The guard runs inside this process, before a request leaves it:
  * read_only (default): only Get* requests go out.
  * write sessions: only the requests in their allowlist (WRITE_REQUESTS) go out, nothing else.
  * protected inputs (the human's mic): no Set*/Toggle*/Remove*/... request that names one, ever.
  * secrets: requests that return or change the stream key are always refused.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import itertools
import math
from typing import Any, Callable

import aiohttp

OP_HELLO, OP_IDENTIFY, OP_IDENTIFIED, OP_EVENT, OP_REQUEST, OP_RESPONSE = 0, 1, 2, 5, 6, 7
EV_INPUT_VOLUME_METERS = 1 << 16
SECRET_REQUESTS = {"GetStreamServiceSettings", "SetStreamServiceSettings"}
READ_PREFIXES = ("Get",)
# The only changes the Producer ever makes to OBS. Nothing touching audio, sources, filters or settings.
WRITE_REQUESTS = frozenset({"SetCurrentProgramScene", "StartRecord", "StopRecord",
                            "StartStream", "StopStream", "CreateRecordChapter"})


class OBSError(Exception):
    pass


class GuardError(OBSError):
    pass


def auth_string(password: str, salt: str, challenge: str) -> str:
    secret = base64.b64encode(hashlib.sha256((password + salt).encode()).digest()).decode()
    return base64.b64encode(hashlib.sha256((secret + challenge).encode()).digest()).decode()


def _names_in(data: Any) -> set[str]:
    if isinstance(data, dict):
        return set().union(*(_names_in(v) for v in data.values())) if data else set()
    if isinstance(data, list):
        return set().union(*(_names_in(v) for v in data)) if data else set()
    return {data} if isinstance(data, str) else set()


def guard(request_type: str, data: dict, *, read_only: bool, protected: set[str],
          allowed_writes: frozenset[str] | None = WRITE_REQUESTS) -> None:
    if request_type in SECRET_REQUESTS:
        raise GuardError(f"refused: {request_type} touches the stream key; the Producer never reads or sets it")
    is_read = request_type.startswith(READ_PREFIXES)
    if read_only and not is_read:
        raise GuardError(f"refused: {request_type} changes OBS and this session is read-only")
    if not is_read and (hit := _names_in(data) & protected):
        raise GuardError(f"refused: {request_type} on {', '.join(sorted(hit))} "
                         "(protected input; the Producer never changes the human's audio)")
    if not is_read and allowed_writes is not None and request_type not in allowed_writes:
        raise GuardError(f"refused: {request_type} is not one of the Producer's write requests "
                         f"({', '.join(sorted(allowed_writes))})")


def mul_to_db(mul: float) -> float:
    return 20 * math.log10(mul) if mul > 0 else -math.inf


class OBS:
    """One short-lived connection: `async with OBS(cfg, password_fn) as obs: await obs.req(...)`."""

    def __init__(self, url: str, password_fn: Callable[[], str | None], *, read_only: bool = True,
                 protected: set[str] | None = None, meters: bool = False, timeout_s: float = 3.0):
        self.url, self._password_fn = url, password_fn
        self.read_only, self.protected = read_only, set(protected or ())
        self.meters, self.timeout_s = meters, timeout_s
        self.peaks_db: dict[str, float] = {}  # input name -> max peak dBFS since reset_peaks()
        self.version: dict[str, Any] = {}
        self._session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._pending: dict[str, asyncio.Future] = {}
        self._ids = itertools.count(1)
        self._reader: asyncio.Task | None = None

    async def __aenter__(self) -> "OBS":
        await self.connect()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    async def connect(self) -> None:
        self._session = aiohttp.ClientSession()
        try:
            self._ws = await self._session.ws_connect(
                self.url, protocols=["obswebsocket.json"],
                timeout=aiohttp.ClientWSTimeout(ws_close=self.timeout_s), heartbeat=10)
            hello = await asyncio.wait_for(self._ws.receive_json(), self.timeout_s)
            if hello.get("op") != OP_HELLO:
                raise OBSError("unexpected first message from OBS")
            d = hello["d"]
            ident: dict[str, Any] = {"rpcVersion": 1,
                                     "eventSubscriptions": EV_INPUT_VOLUME_METERS if self.meters else 0}
            if d.get("authentication"):
                pw = self._password_fn()
                if not pw:
                    raise OBSError("OBS wants a websocket password and none is set (env, keychain; see README)")
                a = d["authentication"]
                ident["authentication"] = auth_string(pw, a["salt"], a["challenge"])
            await self._ws.send_json({"op": OP_IDENTIFY, "d": ident})
            msg = await asyncio.wait_for(self._ws.receive(), self.timeout_s)
            if msg.type != aiohttp.WSMsgType.TEXT:
                code = self._ws.close_code
                raise OBSError("OBS refused the websocket password" if code == 4009
                               else f"OBS closed the connection ({code})")
            if msg.json().get("op") != OP_IDENTIFIED:
                raise OBSError("OBS did not identify us")
            self._reader = asyncio.create_task(self._read())
            v = await self.req("GetVersion")
            self.version = {"obs": v.get("obsVersion"), "websocket": v.get("obsWebSocketVersion"),
                            "platform": v.get("platformDescription")}
        except (OSError, aiohttp.ClientError, asyncio.TimeoutError) as e:
            await self.close()
            raise OBSError(f"OBS not reachable at {self.url} ({type(e).__name__}); "
                           "is OBS open with Tools → WebSocket Server Settings enabled?") from e
        except OBSError:
            await self.close()
            raise

    async def _read(self) -> None:
        assert self._ws is not None
        try:
            async for msg in self._ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    break
                m = msg.json()
                if m.get("op") == OP_RESPONSE:
                    fut = self._pending.pop(m["d"].get("requestId"), None)
                    if fut and not fut.done():
                        fut.set_result(m["d"])
                elif m.get("op") == OP_EVENT and m["d"].get("eventType") == "InputVolumeMeters":
                    for i in m["d"].get("eventData", {}).get("inputs", []):
                        levels = i.get("inputLevelsMul") or []
                        if not levels:
                            continue
                        db = mul_to_db(max(ch[1] for ch in levels))  # [magnitude, peak, inputPeak]
                        name = i.get("inputName")
                        self.peaks_db[name] = max(self.peaks_db.get(name, -math.inf), db)
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(OBSError("OBS disconnected"))
            self._pending.clear()

    def reset_peaks(self) -> None:
        self.peaks_db.clear()

    async def req(self, request_type: str, data: dict | None = None) -> dict:
        data = data or {}
        guard(request_type, data, read_only=self.read_only, protected=self.protected)
        if self._ws is None or self._ws.closed:
            raise OBSError("OBS not connected")
        rid = str(next(self._ids))
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        await self._ws.send_json({"op": OP_REQUEST, "d": {"requestType": request_type, "requestId": rid,
                                                          "requestData": data}})
        try:
            d = await asyncio.wait_for(fut, self.timeout_s)
        except asyncio.TimeoutError as e:
            self._pending.pop(rid, None)
            raise OBSError(f"{request_type}: OBS did not answer in {self.timeout_s:.0f} s") from e
        st = d.get("requestStatus", {})
        if not st.get("result"):
            raise OBSError(f"{request_type}: {st.get('comment') or st.get('code')}", st.get("code"))
        return d.get("responseData") or {}

    async def close(self) -> None:
        if self._reader:
            self._reader.cancel()
            self._reader = None
        if self._ws is not None:
            await self._ws.close()
            self._ws = None
        if self._session is not None:
            await self._session.close()
            self._session = None
