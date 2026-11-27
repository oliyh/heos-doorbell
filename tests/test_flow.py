import asyncio
import json
import time
from urllib.parse import parse_qs, urlparse

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

from app.chime import Chimer, EventLog
from app.config import Config
from app.heos import HeosClient
from app.main import create_app
from app.spotify import Spotify
from app.store import Store

from .fakes import FakeHeos, FakeSpotify, make_wav


def run(coro):
    return asyncio.run(coro)


def playlist_playback(device, progress=60_000):
    return {"is_playing": True, "progress_ms": progress, "device": {"name": device},
            "item": {"uri": "spotify:track:T2", "name": "Song"},
            "context": {"uri": "spotify:playlist:P1", "type": "playlist"}}


class Rig:
    """Everything wired to fakes."""

    def __init__(self, tmp_path, players, spotify_accounts=None, groups=None):
        self.tmp = tmp_path
        self.heos_fake = FakeHeos(players, groups)
        self.spot_fake = FakeSpotify(spotify_accounts or {})

    async def __aenter__(self):
        await self.heos_fake.start()
        await self.spot_fake.start()
        self.cfg = Config(heos_host="127.0.0.1", heos_port=self.heos_fake.port, data_dir=str(self.tmp),
                          public_base_url="http://nas:8099", chime_tail=0.05, resume_delay=0.05,
                          spotify_client_id="cid", spotify_api_base=self.spot_fake.base + "/v1",
                          spotify_accounts_base=self.spot_fake.base)
        make_wav(self.tmp / "in.wav")
        self.store = Store(self.cfg.data_dir)
        self.store.set_selected([self.store.add_sound("ding dong.wav", (self.tmp / "in.wav").read_bytes())])
        self.session = aiohttp.ClientSession()
        accts = {label: {"refresh_token": "r", "access_token": label, "expires_at": time.time() + 999, "user": label}
                 for label in self.spot_fake.accounts}
        (self.tmp / "spotify.json").write_text(json.dumps(accts))
        self.spotify = Spotify(self.session, "cid", self.cfg.spotify_redirect_uri, self.cfg.data_dir,
                               self.cfg.spotify_api_base, self.cfg.spotify_accounts_base)
        self.heos = HeosClient("127.0.0.1", self.heos_fake.port)
        self.log = EventLog()
        self.chimer = Chimer(self.cfg, self.heos, self.spotify, self.store, self.log)
        return self

    async def __aexit__(self, *a):
        await self.session.close()
        self.heos._close()
        await self.heos_fake.stop()
        await self.spot_fake.stop()


def P(name, state="stop", volume=50, mute=False, np=None):
    return {"name": name, "state": state, "volume": volume, "mute": mute, "np": np or {}}


def test_spotify_resumes_with_retry_and_volume_restored(tmp_path):
    async def go():
        players = {1: P("Kitchen", "play", 55, np={"sid": 4, "mid": "x", "qid": 1}), 2: P("Bedroom")}
        accts = {"alex": {"player": playlist_playback("Kitchen"), "devices_after": 2},
                 "partner": {"player": None}}
        async with Rig(tmp_path, players, accts) as r:
            assert await r.chimer.ring("test")
            h = r.heos_fake
            # chime went to both speakers with the stored sound URL
            streams = h.calls("browse/play_stream")
            assert len(streams) == 2 and all("url=http://nas:8099/sounds/ding_dong.wav" in c for c in streams)
            # chime volume (35) set before streaming, original (55) restored after
            vols = [c for c in h.commands if "set_volume?pid=1" in c]
            assert vols == ["heos://player/set_volume?pid=1&level=35", "heos://player/set_volume?pid=1&level=55"]
            assert h.commands.index(vols[0]) < h.commands.index(streams[0]) < h.commands.index(vols[1])
            # Spotify: retried until the device showed up, then resumed in the right playlist/track/position
            assert r.spot_fake.device_lookups == 3
            [play] = r.spot_fake.plays
            assert play["token"] == "Bearer alex" and play["device_id"] == "dev-Kitchen"
            assert play["body"]["context_uri"] == "spotify:playlist:P1"
            assert play["body"]["offset"] == {"uri": "spotify:track:T2"}
            assert 60_000 <= play["body"]["position_ms"] < 62_000
            # Spotify-handled speaker must not also be resumed via HEOS queue
            assert not h.calls("player/play_queue")
    run(go())


def test_two_accounts_on_different_speakers(tmp_path):
    async def go():
        players = {1: P("Kitchen", "play"), 2: P("Bedroom", "play")}
        accts = {"alex": {"player": playlist_playback("Kitchen", 10_000)},
                 "partner": {"player": playlist_playback("Bedroom", 90_000)}}
        async with Rig(tmp_path, players, accts) as r:
            await r.chimer.ring("test")
            by_dev = {p["device_id"]: p for p in r.spot_fake.plays}
            assert by_dev["dev-Kitchen"]["token"] == "Bearer alex"
            assert by_dev["dev-Bedroom"]["token"] == "Bearer partner"
            assert by_dev["dev-Bedroom"]["body"]["position_ms"] >= 90_000
    run(go())


def test_disabled_speaker_untouched_and_spotify_there_not_resumed(tmp_path):
    async def go():
        players = {1: P("Kitchen", "play"), 2: P("Bedroom")}
        accts = {"alex": {"player": playlist_playback("Kitchen")}}
        async with Rig(tmp_path, players, accts) as r:
            r.store.speaker(1, "Kitchen")
            r.store.update_speaker(1, enabled=False)
            await r.chimer.ring("test")
            assert all("pid=1" not in c for c in r.heos_fake.calls("browse/play_stream"))
            assert not any("pid=1" in c and "set_volume" in c for c in r.heos_fake.commands)
            assert r.spot_fake.plays == []
    run(go())


def test_input_and_queue_fallback_and_mute(tmp_path):
    async def go():
        players = {1: P("Cinema", "play", mute=True, np={"mid": "inputs/hdmi_arc_1", "sid": 1027}),
                   2: P("Den", "play", np={"qid": 3, "mid": "abc", "sid": 13})}
        async with Rig(tmp_path, players) as r:
            await r.chimer.ring("test")
            h = r.heos_fake
            assert h.calls("browse/play_input") == ["heos://browse/play_input?pid=1&input=inputs/hdmi_arc_1"]
            assert h.calls("player/play_queue") == ["heos://player/play_queue?pid=2&qid=3"]
            # pid 1 started muted: muted again (no-op) for the chime, unmuted for it, then re-muted on restore
            mutes1 = [c for c in h.commands if "set_mute?pid=1" in c]
            assert mutes1 == ["heos://player/set_mute?pid=1&state=on", "heos://player/set_mute?pid=1&state=off",
                              "heos://player/set_mute?pid=1&state=on"]
            # pid 2 started unmuted: muted then unmuted around the chime, nothing to restore
            mutes2 = [c for c in h.commands if "set_mute?pid=2" in c]
            assert mutes2 == ["heos://player/set_mute?pid=2&state=on", "heos://player/set_mute?pid=2&state=off"]
    run(go())


def test_group_restored_if_broken(tmp_path):
    async def go():
        players = {1: P("A"), 2: P("B")}
        groups = [{"name": "A + B", "gid": 1, "players": [{"name": "A", "pid": 1, "role": "leader"},
                                                           {"name": "B", "pid": 2, "role": "member"}]}]
        async with Rig(tmp_path, players, groups=groups) as r:
            calls = {"n": 0}
            orig = r.heos_fake.groups
            # first read (snapshot) intact, second read (after chime) broken
            class G(list):
                def __iter__(s):
                    calls["n"] += 1
                    return iter(orig if calls["n"] <= 1 else [])
            r.heos_fake.groups = G()
            await r.chimer.ring("test")
            assert r.heos_fake.calls("group/set_group") == ["heos://group/set_group?pid=1,2"]
    run(go())


def test_no_sound_selected_is_reported_not_crash(tmp_path):
    async def go():
        async with Rig(tmp_path, {1: P("A")}) as r:
            r.store.set_selected([])
            await r.chimer.ring("test")
            assert r.heos_fake.calls("browse/play_stream") == []
            assert "no chime sound" in r.log.items[0]["msg"]
    run(go())


def test_pkce_login_flow(tmp_path):
    async def go():
        async with Rig(tmp_path, {1: P("A")}, {}) as r:
            url = r.spotify.auth_url("alex")
            q = parse_qs(urlparse(url).query)
            assert q["code_challenge_method"] == ["S256"] and q["client_id"] == ["cid"]
            await r.spotify.complete("alex", f"http://127.0.0.1:8099/callback?code=abc&state={q['state'][0]}")
            assert r.spotify.accounts["alex"]["user"] == "Alex Test"
            assert r.spot_fake.token_requests[0]["code"] == "abc" and "code_verifier" in r.spot_fake.token_requests[0]
            # bad state rejected
            r.spotify.auth_url("x")
            try:
                await r.spotify.complete("x", "http://127.0.0.1/cb?code=abc&state=nope")
                assert False
            except Exception as e:
                assert "doesn't match" in str(e)
    run(go())


def test_web_api(tmp_path):
    async def go():
        async with Rig(tmp_path, {1: P("Kitchen", "play", np={"song": "Hi", "artist": "Them"})}) as r:
            r.cfg.webhook_token = "s3cret"
            r.cfg.cooldown = 60
            client = TestClient(TestServer(create_app(r.cfg)))
            await client.start_server()
            try:
                # upload (second sound), select both
                fd = aiohttp.FormData(); fd.add_field("file", (tmp_path / "in.wav").read_bytes(), filename="bell.wav")
                assert (await client.post("/api/sounds", data=fd)).status == 200
                bad = aiohttp.FormData(); bad.add_field("file", b"nope", filename="x.mp3")
                assert (await client.post("/api/sounds", data=bad)).status == 400
                st = await (await client.get("/api/state?fresh=1")).json()
                assert [s["name"] for s in st["sounds"]] == ["bell.wav", "ding_dong.wav"]
                assert st["heos"]["connected"] and st["heos"]["players"][0]["now_playing"]["song"] == "Hi"
                assert (await client.put("/api/sounds/selected", json={"names": ["bell.wav", "ding_dong.wav"]})).status == 200
                # speaker settings
                resp = await client.put("/api/speakers/1", json={"volume": 70})
                assert (await resp.json())["volume"] == 70
                # sound file is served (speakers fetch this)
                assert (await client.get("/sounds/bell.wav")).status == 200
                assert (await client.get("/sounds/..%2Fsettings.json")).status == 404
                # webhook: token required, then cooldown
                assert (await client.post("/webhook/ring")).status == 401
                j = await (await client.post("/webhook/ring?token=s3cret")).json()
                assert j["status"] == "ringing"
                await asyncio.sleep(0.5)
                assert len(r.heos_fake.calls("browse/play_stream")) == 1
                j = await (await client.post("/webhook/ring?token=s3cret")).json()
                assert j["status"] == "cooldown"
                # manual button ignores cooldown
                assert (await client.post("/api/ring")).status == 202
                await asyncio.sleep(0.5)
                assert len(r.heos_fake.calls("browse/play_stream")) == 2
                assert (await client.get("/")).status == 200
            finally:
                await client.close()
    run(go())
