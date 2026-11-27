"""Persistent settings and the sound library."""
import json
import random
import re
from pathlib import Path

import mutagen

ALLOWED_EXT = {".mp3", ".wav", ".m4a", ".aac", ".flac"}
MAX_BYTES = 10 * 1024 * 1024
MAX_SECONDS = 30
SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")


class StoreError(ValueError):
    pass


class Store:
    def __init__(self, data_dir: str, default_volume: int = 35):
        self.dir = Path(data_dir)
        self.sounds_dir = self.dir / "sounds"
        self.sounds_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "settings.json"
        self.default_volume = default_volume
        self.data = {"selected": [], "speakers": {}}
        self._durations: dict[tuple, float] = {}
        if self.path.exists():
            try:
                self.data.update(json.loads(self.path.read_text()))
            except (OSError, ValueError):
                pass

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2))
        tmp.replace(self.path)

    # ---- sounds -----------------------------------------------------
    def sound_path(self, name: str) -> Path | None:
        if not SAFE_NAME.match(name):
            return None
        p = self.sounds_dir / name
        return p if p.is_file() else None

    def duration(self, name: str) -> float | None:
        p = self.sound_path(name)
        if not p:
            return None
        key = (name, p.stat().st_mtime_ns)
        if key not in self._durations:
            try:
                f = mutagen.File(p)
                self._durations[key] = float(f.info.length)
            except Exception:
                return None
        return self._durations[key]

    def list_sounds(self) -> list[dict]:
        selected = set(self.data["selected"])
        out = []
        for p in sorted(self.sounds_dir.iterdir()):
            if p.is_file() and SAFE_NAME.match(p.name):
                out.append({"name": p.name, "size": p.stat().st_size,
                            "duration": self.duration(p.name), "selected": p.name in selected})
        return out

    def add_sound(self, filename: str, data: bytes) -> str:
        ext = Path(filename).suffix.lower()
        if ext not in ALLOWED_EXT:
            raise StoreError(f"unsupported file type {ext or '(none)'}; use {', '.join(sorted(ALLOWED_EXT))}")
        if len(data) > MAX_BYTES:
            raise StoreError("file too large (max 10 MB)")
        stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(filename).stem).strip("._") or "sound"
        name, n = stem + ext, 2
        while (self.sounds_dir / name).exists():
            name, n = f"{stem}-{n}{ext}", n + 1
        path = self.sounds_dir / name
        path.write_bytes(data)
        dur = self.duration(name)
        if dur is None:
            path.unlink()
            raise StoreError("couldn't read that as an audio file")
        if dur > MAX_SECONDS:
            path.unlink()
            raise StoreError(f"sound is {dur:.0f}s long (max {MAX_SECONDS}s)")
        return name

    def delete_sound(self, name: str) -> None:
        p = self.sound_path(name)
        if not p:
            raise StoreError("no such sound")
        p.unlink()
        self.data["selected"] = [s for s in self.data["selected"] if s != name]
        self.save()

    def set_selected(self, names: list[str]) -> None:
        self.data["selected"] = [n for n in names if self.sound_path(n)]
        self.save()

    def pick_sound(self) -> tuple[str, float] | None:
        choices = [n for n in self.data["selected"] if self.sound_path(n)]
        if not choices:
            return None
        name = random.choice(choices)
        return name, self.duration(name) or 5.0

    # ---- speakers ---------------------------------------------------
    def speaker(self, pid: int | str, name: str) -> dict:
        s = self.data["speakers"].setdefault(str(pid), {"enabled": True, "volume": self.default_volume})
        s["name"] = name
        return s

    def update_speaker(self, pid: int | str, enabled: bool | None = None, volume: int | None = None) -> dict:
        s = self.data["speakers"].get(str(pid))
        if s is None:
            raise StoreError("unknown speaker")
        if enabled is not None:
            s["enabled"] = bool(enabled)
        if volume is not None:
            s["volume"] = max(0, min(100, int(volume)))
        self.save()
        return s
