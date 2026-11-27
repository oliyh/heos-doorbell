import os
from dataclasses import dataclass, field
from pathlib import Path


def _f(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


def _version() -> str:
    # baked in by the Dockerfile from a hash of the app source; "dev" outside Docker
    try:
        return Path("/srv/VERSION").read_text().strip()
    except OSError:
        return "dev"


@dataclass
class Config:
    heos_host: str = ""                 # IP of any HEOS speaker
    public_base_url: str = ""           # how the speakers reach this app, e.g. http://192.168.1.10:8099
    data_dir: str = "/data"
    port: int = 8099
    webhook_token: str = ""             # optional shared secret for /webhook/ring
    cooldown: float = 10.0              # seconds to ignore repeat doorbell presses
    spotify_client_id: str = ""
    spotify_redirect_uri: str = "http://127.0.0.1:8099/callback"
    spotify_api_base: str = "https://api.spotify.com/v1"
    spotify_accounts_base: str = "https://accounts.spotify.com"
    heos_port: int = 1255
    chime_tail: float = 1.0             # extra seconds after the sound ends before restoring
    resume_attempts: int = 8
    resume_delay: float = 1.5
    default_volume: int = 35
    version: str = "dev"

    @classmethod
    def from_env(cls) -> "Config":
        e = os.environ
        c = cls(
            heos_host=e.get("HEOS_HOST", ""),
            public_base_url=e.get("PUBLIC_BASE_URL", "").rstrip("/"),
            data_dir=e.get("DATA_DIR", "/data"),
            port=int(e.get("PORT", 8099)),
            webhook_token=e.get("WEBHOOK_TOKEN", ""),
            cooldown=_f("COOLDOWN_SECONDS", 10),
            spotify_client_id=e.get("SPOTIFY_CLIENT_ID", ""),
            spotify_redirect_uri=e.get("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8099/callback"),
            version=_version(),
        )
        return c
