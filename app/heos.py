"""Minimal client for the HEOS CLI (TCP port 1255, line-delimited JSON).

Protocol: send `heos://group/command?key=value&...\\r\\n`, read JSON lines. We turn
change events off and poll instead, so every line we read is a reply. A reply with
message "command under process" is followed by the real one.
"""
import asyncio
import json
from dataclasses import dataclass
from urllib.parse import unquote


class HeosError(Exception):
    pass


@dataclass
class Player:
    pid: int
    name: str
    model: str = ""
    ip: str = ""


def _esc(v) -> str:
    return str(v).replace("%", "%25").replace("&", "%26").replace("=", "%3D")


def _parse_msg(msg: str) -> dict:
    out = {}
    for part in msg.split("&"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k] = unquote(v)
    return out


class HeosClient:
    def __init__(self, host: str, port: int = 1255, timeout: float = 8.0):
        self.hosts = [host] if host else []
        self.port = port
        self.timeout = timeout
        self.connected_host: str | None = None
        self.last_error: str | None = None
        self._r: asyncio.StreamReader | None = None
        self._w: asyncio.StreamWriter | None = None
        self._lock = asyncio.Lock()

    # ---- transport --------------------------------------------------
    def _close(self) -> None:
        if self._w:
            self._w.close()
        self._r = self._w = None
        self.connected_host = None

    async def _connect(self) -> None:
        if not self.hosts:
            raise HeosError("HEOS_HOST is not set")
        errors = []
        for h in self.hosts:
            try:
                self._r, self._w = await asyncio.wait_for(asyncio.open_connection(h, self.port), self.timeout)
            except (OSError, asyncio.TimeoutError) as e:
                errors.append(f"{h}: {e or 'timed out'}")
                continue
            self.connected_host = h
            try:
                await self._exchange("system/register_for_change_events", {"enable": "off"})
            except HeosError:
                pass
            return
        raise HeosError("cannot connect to HEOS (" + "; ".join(errors) + ")")

    async def _exchange(self, command: str, params: dict | None = None) -> dict:
        line = f"heos://{command}"
        if params:
            line += "?" + "&".join(f"{k}={_esc(v)}" for k, v in params.items())
        self._w.write((line + "\r\n").encode())
        await self._w.drain()
        while True:
            raw = await asyncio.wait_for(self._r.readline(), self.timeout)
            if not raw:
                raise ConnectionError("connection closed")
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            h = msg.get("heos", {})
            if h.get("command") != command:
                continue
            text = h.get("message", "")
            if h.get("result") == "fail":
                info = _parse_msg(text)
                raise HeosError(f"{command}: {info.get('text', text)}")
            if "command under process" in text:
                continue
            return {"payload": msg.get("payload"), "message": _parse_msg(text)}

    async def command(self, command: str, **params) -> dict:
        async with self._lock:
            for attempt in (1, 2):
                try:
                    if self._w is None:
                        await self._connect()
                    res = await self._exchange(command, params)
                    self.last_error = None
                    return res
                except HeosError as e:
                    if self._w is None:  # connect failure
                        self.last_error = str(e)
                        raise
                    self.last_error = None  # command-level failure; link is fine
                    raise
                except (OSError, ConnectionError, asyncio.TimeoutError) as e:
                    self._close()
                    if attempt == 2:
                        self.last_error = f"{command}: {e or 'timed out'}"
                        raise HeosError(self.last_error) from e

    # ---- helpers ----------------------------------------------------
    async def players(self) -> list[Player]:
        res = await self.command("player/get_players")
        players = [Player(int(p["pid"]), p["name"], p.get("model", ""), p.get("ip", ""))
                   for p in res["payload"] or []]
        # remember every speaker's IP so we can fall back if the configured one is off
        for p in players:
            if p.ip and p.ip not in self.hosts:
                self.hosts.append(p.ip)
        return players

    async def play_state(self, pid: int) -> str:
        return (await self.command("player/get_play_state", pid=pid))["message"].get("state", "")

    async def volume(self, pid: int) -> int:
        return int((await self.command("player/get_volume", pid=pid))["message"]["level"])

    async def mute(self, pid: int) -> bool:
        return (await self.command("player/get_mute", pid=pid))["message"].get("state") == "on"

    async def now_playing(self, pid: int) -> dict:
        return (await self.command("player/get_now_playing_media", pid=pid))["payload"] or {}

    async def groups(self) -> list[dict]:
        return (await self.command("group/get_groups"))["payload"] or []

    async def set_volume(self, pid: int, level: int) -> None:
        await self.command("player/set_volume", pid=pid, level=max(0, min(100, int(level))))

    async def set_mute(self, pid: int, on: bool) -> None:
        await self.command("player/set_mute", pid=pid, state="on" if on else "off")

    async def play_stream(self, pid: int, url: str) -> None:
        await self.command("browse/play_stream", pid=pid, url=url)

    async def clear_queue(self, pid: int) -> None:
        await self.command("browse/clear_queue", pid=pid)

    async def play_input(self, pid: int, inp: str) -> None:
        await self.command("browse/play_input", pid=pid, input=inp)

    async def play_queue(self, pid: int, qid: int) -> None:
        await self.command("player/play_queue", pid=pid, qid=qid)

    async def set_play_state(self, pid: int, state: str) -> None:
        await self.command("player/set_play_state", pid=pid, state=state)

    async def set_group(self, pids: list[int]) -> None:
        await self.command("group/set_group", pid=",".join(str(p) for p in pids))
