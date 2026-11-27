"""Fake HEOS speaker (TCP, port chosen at random) and fake Spotify API."""
import asyncio
import json
import wave
from urllib.parse import parse_qsl, unquote

from aiohttp import web
from aiohttp.test_utils import TestServer


def make_wav(path, seconds=0.2):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\x00\x00" * int(8000 * seconds))


class FakeHeos:
    def __init__(self, players: dict, groups=None):
        # players: pid -> {name, state, volume, mute, np}
        self.players = players
        self.groups = groups or []
        self.commands: list[str] = []
        self.server = None
        self.writers = []

    async def start(self):
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self):
        self.server.close()
        for w in self.writers:
            w.close()
        await self.server.wait_closed()

    def calls(self, name):
        return [c for c in self.commands if c.startswith(f"heos://{name}")]

    async def _handle(self, r, w):
        self.writers.append(w)
        def send(cmd, msg="", payload=None, result="success"):
            d = {"heos": {"command": cmd, "result": result, "message": msg}}
            if payload is not None:
                d["payload"] = payload
            w.write((json.dumps(d) + "\r\n").encode())

        while line := await r.readline():
            raw = line.decode().strip()
            self.commands.append(raw)
            path, _, q = raw[len("heos://"):].partition("?")
            p = {k: unquote(v) for k, v in parse_qsl(q, keep_blank_values=True)}
            pid = int(p["pid"]) if p.get("pid", "").isdigit() else None
            pl = self.players.get(pid)
            if path == "player/get_players":
                send(path, payload=[{"name": v["name"], "pid": k, "model": "Denon Home 150", "ip": "127.0.0.1"}
                                    for k, v in self.players.items()])
            elif path == "group/get_groups":
                send(path, payload=self.groups)
            elif path == "player/get_play_state":
                send(path, f"pid={pid}&state={pl['state']}")
            elif path == "player/get_volume":
                send(path, f"pid={pid}&level={pl['volume']}")
            elif path == "player/get_mute":
                send(path, f"pid={pid}&state={'on' if pl['mute'] else 'off'}")
            elif path == "player/get_now_playing_media":
                send(path, f"pid={pid}", payload=pl.get("np", {}))
            elif path == "player/set_volume":
                pl["volume"] = int(p["level"]); send(path, f"pid={pid}&level={p['level']}")
            elif path == "player/set_mute":
                pl["mute"] = p["state"] == "on"; send(path, f"pid={pid}&state={p['state']}")
            elif path == "browse/play_stream":
                w.write((json.dumps({"heos": {"command": path, "result": "success",
                                              "message": "command under process"}}) + "\r\n").encode())
                pl["state"] = "play"
                send(path, f"pid={pid}")
            elif path == "player/set_play_state":
                pl["state"] = p["state"]; send(path, "ok")
            elif path in ("system/register_for_change_events", "browse/play_input", "player/play_queue",
                          "group/set_group", "browse/clear_queue"):
                send(path, "ok")
            else:
                send(path, "eid=1&text=Unrecognized Command", result="fail")
            await w.drain()


class FakeSpotify:
    """accounts[label] = {'player': {...}|None, 'devices_after': n}; devices appear after n lookups."""

    def __init__(self, accounts: dict):
        self.accounts = accounts          # token -> state
        self.plays: list[dict] = []
        self.device_lookups = 0
        self.token_requests: list[dict] = []
        app = web.Application()
        app.add_routes([
            web.post("/api/token", self.token),
            web.get("/v1/me", self.me),
            web.get("/v1/me/player", self.player),
            web.get("/v1/me/player/devices", self.devices),
            web.put("/v1/me/player/play", self.play),
        ])
        self.server = TestServer(app)

    async def start(self):
        await self.server.start_server()
        self.base = f"http://127.0.0.1:{self.server.port}"

    async def stop(self):
        await self.server.close()

    def _acct(self, request):
        return self.accounts[request.headers["Authorization"].removeprefix("Bearer ")]

    async def token(self, request):
        self.token_requests.append(dict(await request.post()))
        return web.json_response({"access_token": "tok-new", "refresh_token": "ref-new", "expires_in": 3600})

    async def me(self, request):
        return web.json_response({"display_name": "Alex Test"})

    async def player(self, request):
        a = self._acct(request)
        return web.json_response(a["player"]) if a["player"] else web.Response(status=204)

    async def devices(self, request):
        a = self._acct(request)
        self.device_lookups += 1
        if self.device_lookups <= a.get("devices_after", 0):
            return web.json_response({"devices": []})
        return web.json_response({"devices": [{"id": "dev-" + a["player"]["device"]["name"],
                                               "name": a["player"]["device"]["name"]}]})

    async def play(self, request):
        self.plays.append({"token": request.headers["Authorization"], "device_id": request.query["device_id"],
                           "body": await request.json()})
        return web.Response(status=204)
