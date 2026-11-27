import asyncio
import os
import time
from pathlib import Path

import aiohttp
from aiohttp import web

from .chime import Chimer, EventLog
from .config import Config
from .heos import HeosClient, HeosError
from .spotify import Spotify, SpotifyError
from .store import Store, StoreError

STATIC = Path(__file__).parent / "static"


def create_app(cfg: Config) -> web.Application:
    app = web.Application(client_max_size=12 * 1024 * 1024)
    log = EventLog()
    store = Store(cfg.data_dir, cfg.default_volume)
    heos = HeosClient(cfg.heos_host, cfg.heos_port)
    app["cfg"], app["store"], app["heos"], app["log"] = cfg, store, heos, log
    status_cache = {"at": 0.0, "data": None}

    async def on_start(app):
        app["session"] = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10))
        app["spotify"] = Spotify(app["session"], cfg.spotify_client_id, cfg.spotify_redirect_uri, cfg.data_dir,
                                 cfg.spotify_api_base, cfg.spotify_accounts_base)
        app["chimer"] = Chimer(cfg, heos, app["spotify"], store, log)
        raw = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
        if raw and raw != cfg.public_base_url:
            log("warn", f"PUBLIC_BASE_URL '{raw}' is missing a scheme/port - "
                        f"using '{cfg.public_base_url}' instead. Fix it in .env to be sure.")
        log("info", "started")

    async def on_stop(app):
        await app["session"].close()

    app.on_startup.append(on_start)
    app.on_cleanup.append(on_stop)

    def err(msg, status=400):
        return web.json_response({"error": msg}, status=status)

    # ---- status -----------------------------------------------------
    async def heos_status() -> dict:
        out = {"host": cfg.heos_host, "connected": False, "error": None, "players": []}
        try:
            players = await heos.players()
            groups = await heos.groups()
        except HeosError as e:
            out["error"] = str(e)
            return out
        out["connected"] = True
        out["via"] = heos.connected_host

        async def one(p):
            row = {"pid": p.pid, "name": p.name, "model": p.model, "ip": p.ip}
            sp = store.speaker(p.pid, p.name)
            row["enabled"], row["chime_volume"] = sp["enabled"], sp["volume"]
            for g in groups:
                if any(int(m["pid"]) == p.pid for m in g["players"]):
                    row["group"] = g["name"]
            try:
                row["state"] = await heos.play_state(p.pid)
                row["volume"] = await heos.volume(p.pid)
                np = await heos.now_playing(p.pid)
                row["now_playing"] = {k: np.get(k) for k in ("song", "artist", "station", "mid", "sid", "type")
                                      if np.get(k)}
            except HeosError as e:
                row["error"] = str(e)
            return row

        out["players"] = list(await asyncio.gather(*(one(p) for p in players)))
        store.save()
        return out

    async def spotify_status() -> dict:
        sp: Spotify = app["spotify"]
        out = {"configured": sp.configured, "redirect_uri": cfg.spotify_redirect_uri, "accounts": []}

        async def one(label, acct):
            row = {"label": label, "user": acct.get("user"), "connected": False, "playing": None}
            try:
                pb = await sp.player(label)
                row["connected"] = True
                if pb and pb.get("item"):
                    row["playing"] = {"track": pb["item"].get("name"), "is_playing": pb.get("is_playing"),
                                      "device": (pb.get("device") or {}).get("name")}
            except SpotifyError as e:
                row["error"] = str(e)
            return row

        out["accounts"] = list(await asyncio.gather(*(one(k, v) for k, v in sp.accounts.items())))
        return out

    async def state(request):
        if time.monotonic() - status_cache["at"] > 3 or request.query.get("fresh"):
            h, s = await asyncio.gather(heos_status(), spotify_status())
            status_cache.update(at=time.monotonic(), data={"heos": h, "spotify": s})
        chimer: Chimer = app["chimer"]
        return web.json_response({
            **status_cache["data"], "sounds": store.list_sounds(), "busy": chimer.busy, "log": list(log.items),
            "config": {"public_base_url": cfg.public_base_url, "cooldown": cfg.cooldown,
                       "webhook_token_set": bool(cfg.webhook_token), "version": cfg.version}})

    # ---- sounds -----------------------------------------------------
    async def upload(request):
        form = await request.post()
        added = []
        for f in form.getall("file", []):
            if not hasattr(f, "file"):
                continue
            try:
                added.append(store.add_sound(f.filename or "sound", f.file.read()))
            except StoreError as e:
                return err(f"{f.filename}: {e}")
        for n in added:  # new uploads are selected by default if nothing else is
            if not store.data["selected"]:
                store.set_selected([n])
        log("info", f"uploaded {', '.join(added)}")
        return web.json_response({"added": added})

    async def delete_sound(request):
        try:
            store.delete_sound(request.match_info["name"])
        except StoreError as e:
            return err(str(e), 404)
        return web.json_response({"ok": True})

    async def select_sounds(request):
        body = await request.json()
        store.set_selected(list(body.get("names", [])))
        return web.json_response({"selected": store.data["selected"]})

    async def serve_sound(request):
        name = request.match_info["name"]
        p = store.sound_path(name)
        if not p:
            log("warn", f"sound fetch 404: {name} from {request.remote}")
            raise web.HTTPNotFound()
        log("info", f"serving {name} to {request.remote}")
        return web.FileResponse(p)

    # ---- speakers ---------------------------------------------------
    async def update_speaker(request):
        body = await request.json()
        try:
            s = store.update_speaker(request.match_info["pid"], body.get("enabled"), body.get("volume"))
        except (StoreError, ValueError) as e:
            return err(str(e))
        status_cache["at"] = 0
        return web.json_response(s)

    # ---- ringing ----------------------------------------------------
    async def ring_manual(request):
        chimer: Chimer = app["chimer"]
        if chimer.busy:
            return err("chime already in progress", 409)
        asyncio.create_task(chimer.ring("manual button"))
        return web.json_response({"status": "ringing"}, status=202)

    async def ring_webhook(request):
        if cfg.webhook_token and request.query.get("token") != cfg.webhook_token:
            return err("bad token", 401)
        chimer: Chimer = app["chimer"]
        if chimer.in_cooldown():
            log("info", "doorbell press ignored (cooldown)")
            return web.json_response({"status": "cooldown"})
        asyncio.create_task(chimer.ring("doorbell"))
        return web.json_response({"status": "ringing"})

    # ---- spotify ----------------------------------------------------
    async def spotify_auth_url(request):
        sp: Spotify = app["spotify"]
        label = request.query.get("label", "").strip()
        if not sp.configured:
            return err("SPOTIFY_CLIENT_ID is not set")
        if not label:
            return err("give the account a name")
        return web.json_response({"url": sp.auth_url(label)})

    async def spotify_complete(request):
        body = await request.json()
        try:
            await app["spotify"].complete(str(body.get("label", "")), str(body.get("url", "")))
        except SpotifyError as e:
            return err(str(e))
        status_cache["at"] = 0
        log("info", f"Spotify account '{body.get('label')}' connected")
        return web.json_response({"ok": True})

    async def spotify_remove(request):
        app["spotify"].remove(request.match_info["label"])
        status_cache["at"] = 0
        return web.json_response({"ok": True})

    async def index(request):
        return web.FileResponse(STATIC / "index.html")

    app.add_routes([
        web.get("/", index),
        web.get("/api/state", state),
        web.post("/api/sounds", upload),
        web.delete("/api/sounds/{name}", delete_sound),
        web.put("/api/sounds/selected", select_sounds),
        web.get("/sounds/{name}", serve_sound),
        web.put("/api/speakers/{pid}", update_speaker),
        web.post("/api/ring", ring_manual),
        web.post("/webhook/ring", ring_webhook),
        web.get("/api/spotify/auth-url", spotify_auth_url),
        web.post("/api/spotify/complete", spotify_complete),
        web.delete("/api/spotify/{label}", spotify_remove),
    ])
    return app


def main():
    cfg = Config.from_env()
    web.run_app(create_app(cfg), host="0.0.0.0", port=cfg.port, print=lambda *_: None)


if __name__ == "__main__":
    main()
