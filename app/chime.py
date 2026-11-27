"""The doorbell routine: snapshot -> chime -> restore."""
import asyncio
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import quote

from .config import Config
from .heos import HeosClient, HeosError, Player
from .spotify import Spotify, SpotifyError
from .store import Store


class EventLog:
    def __init__(self, size: int = 100):
        self.items: deque = deque(maxlen=size)

    def __call__(self, level: str, msg: str) -> None:
        self.items.appendleft({"ts": datetime.now().strftime("%H:%M:%S.%f")[:-3], "level": level, "msg": msg})
        print(f"[{level}] {msg}", flush=True)


@dataclass
class SpeakerSnap:
    player: Player
    state: str = ""
    volume: int | None = None
    muted: bool = False
    now_playing: dict | None = None
    leader_name: str = ""


@dataclass
class SpotifySnap:
    label: str
    device_name: str
    track_uri: str
    context_uri: str | None
    context_type: str | None
    position_ms: int
    taken: float


def _norm(s: str) -> str:
    return (s or "").casefold().strip()


def _dev_match(a: str, b: str) -> bool:
    """Spotify Connect can report a stereo-paired HEOS player's name pluralized
    (e.g. HEOS "Kitchen speaker" shows up as Spotify device "Kitchen speakers") -
    treat those as the same device."""
    a, b = _norm(a), _norm(b)
    return bool(a) and bool(b) and (a == b or a.rstrip("s") == b.rstrip("s"))


class Chimer:
    def __init__(self, cfg: Config, heos: HeosClient, spotify: Spotify, store: Store, log: EventLog):
        self.cfg, self.heos, self.spotify, self.store, self.log = cfg, heos, spotify, store, log
        self.busy = False
        self.last_start = 0.0

    def in_cooldown(self) -> bool:
        return self.busy or (time.monotonic() - self.last_start) < self.cfg.cooldown

    async def ring(self, source: str) -> bool:
        """Run the full routine. Returns False if one was already running."""
        if self.busy:
            self.log("info", f"ring from {source} ignored: chime already in progress")
            return False
        self.busy = True
        self.last_start = time.monotonic()
        try:
            await self._ring(source)
        except Exception as e:  # never let a bad ring kill the server
            self.log("error", f"chime failed: {e}")
        finally:
            self.busy = False
        return True

    # ---- snapshot ---------------------------------------------------
    async def _snap_speaker(self, p: Player, groups: list[dict]) -> SpeakerSnap:
        s = SpeakerSnap(p)
        for g in groups:
            if any(int(m["pid"]) == p.pid for m in g.get("players", [])):
                leader = next((m for m in g["players"] if m.get("role") == "leader"), None)
                s.leader_name = leader["name"] if leader else ""
        try:
            s.state = await self.heos.play_state(p.pid)
            s.volume = await self.heos.volume(p.pid)
            s.muted = await self.heos.mute(p.pid)
            s.now_playing = await self.heos.now_playing(p.pid)
        except HeosError as e:
            self.log("warn", f"{p.name}: couldn't read state ({e})")
        return s

    async def _snap_spotify(self) -> list[SpotifySnap]:
        async def one(label: str):
            try:
                pb = await self.spotify.player(label)
            except SpotifyError as e:
                self.log("warn", f"Spotify ({label}): couldn't read playback ({e})")
                return None
            if not pb or not pb.get("is_playing") or not pb.get("item") or not pb.get("device"):
                return None
            ctx = pb.get("context") or {}
            return SpotifySnap(label, pb["device"]["name"], pb["item"]["uri"], ctx.get("uri"), ctx.get("type"),
                               int(pb.get("progress_ms") or 0), time.monotonic())
        res = await asyncio.gather(*(one(label) for label in self.spotify.accounts))
        return [r for r in res if r]

    async def _await_stopped(self, pid: int, min_wait: float = 0.5, timeout: float = 1.0,
                             poll: float = 0.1) -> bool:
        """Wait for the old source to actually stop before we raise the volume. get_play_state
        reports "stopped" well before the player's audio buffer has actually drained, so always
        wait at least `min_wait` regardless of what it says; poll a bit longer only if it still
        hasn't confirmed by then."""
        start = time.monotonic()
        confirmed = False
        while time.monotonic() - start < timeout:
            try:
                if await self.heos.play_state(pid) != "play":
                    confirmed = True
                    break
            except HeosError:
                break
            await asyncio.sleep(poll)
        remaining = min_wait - (time.monotonic() - start)
        if remaining > 0:
            await asyncio.sleep(remaining)
        return confirmed

    # ---- the routine ------------------------------------------------
    async def _ring(self, source: str) -> None:
        picked = self.store.pick_sound()
        if not picked:
            self.log("error", "no chime sound selected")
            return
        sound, duration = picked
        if not self.cfg.public_base_url:
            self.log("error", "PUBLIC_BASE_URL is not set, speakers can't fetch the sound")
            return
        url = f"{self.cfg.public_base_url}/sounds/{quote(sound)}"

        players = await self.heos.players()
        targets = [p for p in players if self.store.speaker(p.pid, p.name)["enabled"]]
        self.store.save()
        if not targets:
            self.log("warn", "no speakers enabled")
            return
        self.log("info", f"ring ({source}): {sound} on {', '.join(p.name for p in targets)}")

        groups = await self.heos.groups()
        snaps, spot = await asyncio.gather(
            asyncio.gather(*(self._snap_speaker(p, groups) for p in targets)),
            self._snap_spotify())
        snaps = list(snaps)

        # which Spotify sessions are on speakers we're about to interrupt?
        def targets_spotify(x: SpotifySnap) -> bool:
            return any(_dev_match(x.device_name, s.player.name) or _dev_match(x.device_name, s.leader_name)
                      for s in snaps)
        to_resume = [x for x in spot if targets_spotify(x)]

        def is_spotify_speaker(s: SpeakerSnap) -> bool:
            return any(_dev_match(x.device_name, s.player.name) or _dev_match(x.device_name, s.leader_name)
                      for x in to_resume)

        async def chime(s: SpeakerSnap):
            pid = s.player.pid
            t0 = time.monotonic()
            def since() -> int:
                return int((time.monotonic() - t0) * 1000)
            try:
                # mute first: it's applied instantly, unlike "stop" which can lag behind
                # its own acknowledgement while the old source drains - that lag is what
                # let the old source blast briefly at chime volume
                await self.heos.set_mute(pid, True)
                self.log("debug", f"{s.player.name}: muted (+{since()}ms)")
            except HeosError as e:
                self.log("debug", f"{s.player.name}: mute failed, ignoring ({e}) (+{since()}ms)")
            try:
                await self.heos.set_play_state(pid, "stop")
                self.log("debug", f"{s.player.name}: sent stop (+{since()}ms)")
            except HeosError as e:
                self.log("debug", f"{s.player.name}: stop failed, ignoring ({e}) (+{since()}ms)")
            if await self._await_stopped(pid):
                self.log("debug", f"{s.player.name}: confirmed stopped (+{since()}ms)")
            else:
                self.log("debug", f"{s.player.name}: stop not confirmed, proceeding anyway (+{since()}ms)")
            if is_spotify_speaker(s):
                # clearing the queue can knock a Spotify Connect session off the speaker
                # entirely, so it never reappears for the Spotify API to resume onto
                self.log("debug", f"{s.player.name}: skipping clear queue (Spotify Connect) (+{since()}ms)")
            else:
                try:
                    # clear the queue so repeated rings don't stack up and play back to back
                    await self.heos.clear_queue(pid)
                    self.log("debug", f"{s.player.name}: cleared queue (+{since()}ms)")
                except HeosError as e:
                    self.log("debug", f"{s.player.name}: clear queue failed, ignoring ({e}) (+{since()}ms)")
            try:
                await self.heos.set_volume(pid, self.store.speaker(pid, s.player.name)["volume"])
                self.log("debug", f"{s.player.name}: set chime volume (+{since()}ms)")
                await self.heos.set_mute(pid, False)
                self.log("debug", f"{s.player.name}: unmuted (+{since()}ms)")
                await self.heos.play_stream(pid, url)
                self.log("debug", f"{s.player.name}: play_stream acked for {url} (+{since()}ms)")
            except HeosError as e:
                self.log("error", f"{s.player.name}: chime failed ({e}) (+{since()}ms)")

        started = time.monotonic()
        await asyncio.gather(*(chime(s) for s in snaps))
        self.log("debug", f"all chime commands done after {int((time.monotonic() - started) * 1000)}ms")
        await asyncio.sleep(max(0.0, duration + self.cfg.chime_tail - (time.monotonic() - started)))

        await self._restore(snaps, groups, to_resume, started)

    async def _restore(self, snaps: list[SpeakerSnap], groups: list[dict], to_resume: list[SpotifySnap],
                       started: float) -> None:
        # 0. explicitly stop the chime stream first: play_stream behaves like an internet
        # radio source, so when our one-shot file's connection closes the player can try
        # to reconnect and replay it in the background unless we tell it to stop
        async def stop_chime(s: SpeakerSnap):
            try:
                await self.heos.set_play_state(s.player.pid, "stop")
            except HeosError as e:
                self.log("warn", f"{s.player.name}: couldn't stop chime stream ({e})")
        await asyncio.gather(*(stop_chime(s) for s in snaps))

        # 1. volumes/mute first so resumed audio isn't blasted at chime volume
        async def vol(s: SpeakerSnap):
            try:
                if s.volume is not None:
                    await self.heos.set_volume(s.player.pid, s.volume)
                if s.muted:
                    await self.heos.set_mute(s.player.pid, True)
            except HeosError as e:
                self.log("warn", f"{s.player.name}: couldn't restore volume ({e})")
        await asyncio.gather(*(vol(s) for s in snaps))

        # 2. groups, in case the stream knocked a speaker out of its group
        try:
            def shape(gs): return {frozenset(int(m["pid"]) for m in g["players"]) for g in gs}
            if shape(await self.heos.groups()) != shape(groups):
                for g in groups:
                    leader = [m for m in g["players"] if m.get("role") == "leader"]
                    rest = [m for m in g["players"] if m.get("role") != "leader"]
                    await self.heos.set_group([int(m["pid"]) for m in leader + rest])
                self.log("info", "restored speaker groups")
        except HeosError as e:
            self.log("warn", f"couldn't restore groups ({e})")

        # 3. resume playback: Spotify sessions via the Spotify API, everything else via HEOS
        def is_spotify_speaker(s: SpeakerSnap) -> bool:
            return any(_dev_match(x.device_name, s.player.name) or _dev_match(x.device_name, s.leader_name)
                      for x in to_resume)
        jobs = [self._resume_spotify(x, started) for x in to_resume]
        for s in snaps:
            if s.state != "play":
                continue
            if is_spotify_speaker(s):
                continue  # handled above
            jobs.append(self._resume_heos(s))
        await asyncio.gather(*jobs)

    async def _resume_spotify(self, x: SpotifySnap, started: float) -> None:
        pos = x.position_ms + int((started - x.taken) * 1000)
        last = "device never reappeared"
        for _ in range(self.cfg.resume_attempts):
            try:
                dev = next((d for d in await self.spotify.devices(x.label)
                            if _norm(d["name"]) == _norm(x.device_name)), None)
                if dev:
                    await self.spotify.play(x.label, dev["id"], x.context_uri, x.context_type, x.track_uri, pos)
                    self.log("info", f"resumed Spotify ({x.label}) on {x.device_name} at {pos // 1000}s")
                    return
            except SpotifyError as e:
                last = str(e)
            await asyncio.sleep(self.cfg.resume_delay)
        self.log("error", f"couldn't resume Spotify ({x.label}) on {x.device_name}: {last}")

    async def _resume_heos(self, s: SpeakerSnap) -> None:
        np = s.now_playing or {}
        try:
            mid = str(np.get("mid", ""))
            if mid.startswith("inputs/"):
                await self.heos.play_input(s.player.pid, mid)
                self.log("info", f"{s.player.name}: restored input {mid}")
            elif np.get("qid"):
                await self.heos.play_queue(s.player.pid, int(np["qid"]))
                self.log("info", f"{s.player.name}: resumed queue item {np['qid']}")
            else:
                self.log("warn", f"{s.player.name}: was playing but there's nothing HEOS can resume")
        except HeosError as e:
            self.log("warn", f"{s.player.name}: couldn't resume ({e})")
