"""Spotify Web API access for one or more accounts (PKCE flow, no client secret).

Spotify only allows http redirect URIs on loopback (127.0.0.1), so the login is
manual: the user approves in their browser, lands on a dead 127.0.0.1 page, and
pastes that page's address back into our UI.
"""
import base64
import hashlib
import json
import secrets
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import aiohttp

SCOPES = "user-read-playback-state user-modify-playback-state"


class SpotifyError(Exception):
    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status = status


class Spotify:
    def __init__(self, session: aiohttp.ClientSession, client_id: str, redirect_uri: str, data_dir: str,
                 api_base: str = "https://api.spotify.com/v1",
                 accounts_base: str = "https://accounts.spotify.com"):
        self.session = session
        self.client_id = client_id
        self.redirect_uri = redirect_uri
        self.api_base = api_base.rstrip("/")
        self.accounts_base = accounts_base.rstrip("/")
        self.path = Path(data_dir) / "spotify.json"
        self.accounts: dict[str, dict] = {}
        self._pending: dict[str, tuple[str, str]] = {}  # label -> (verifier, state)
        if self.path.exists():
            try:
                self.accounts = json.loads(self.path.read_text())
            except (OSError, ValueError):
                pass

    @property
    def configured(self) -> bool:
        return bool(self.client_id)

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.accounts, indent=2))
        tmp.chmod(0o600)
        tmp.replace(self.path)

    # ---- login ------------------------------------------------------
    def auth_url(self, label: str) -> str:
        verifier = secrets.token_urlsafe(64)
        state = secrets.token_urlsafe(16)
        self._pending[label] = (verifier, state)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        q = urlencode({"client_id": self.client_id, "response_type": "code", "redirect_uri": self.redirect_uri,
                       "scope": SCOPES, "state": state, "code_challenge_method": "S256",
                       "code_challenge": challenge})
        return f"{self.accounts_base}/authorize?{q}"

    async def complete(self, label: str, redirected_url: str) -> None:
        if label not in self._pending:
            raise SpotifyError("start the login again (nothing pending for that account)")
        verifier, state = self._pending[label]
        q = parse_qs(urlparse(redirected_url.strip()).query)
        if "error" in q:
            raise SpotifyError(f"Spotify said: {q['error'][0]}")
        if q.get("state", [""])[0] != state:
            raise SpotifyError("that address doesn't match the login that was started")
        code = q.get("code", [""])[0]
        if not code:
            raise SpotifyError("no code found in that address")
        tok = await self._token_request({"grant_type": "authorization_code", "code": code,
                                         "redirect_uri": self.redirect_uri, "client_id": self.client_id,
                                         "code_verifier": verifier})
        self.accounts[label] = {"refresh_token": tok["refresh_token"], "access_token": tok["access_token"],
                                "expires_at": time.time() + tok["expires_in"] - 30, "user": label}
        del self._pending[label]
        try:
            me = await self._api(label, "GET", "/me")
            self.accounts[label]["user"] = me.get("display_name") or me.get("id") or label
        except SpotifyError:
            pass
        self._save()

    def remove(self, label: str) -> None:
        self.accounts.pop(label, None)
        self._save()

    # ---- http -------------------------------------------------------
    async def _token_request(self, form: dict) -> dict:
        async with self.session.post(f"{self.accounts_base}/api/token", data=form) as r:
            body = await r.json(content_type=None)
            if r.status != 200:
                raise SpotifyError(f"token request failed: {body.get('error_description') or body.get('error')}",
                                   r.status)
            return body

    async def _access_token(self, label: str, force: bool = False) -> str:
        acct = self.accounts.get(label)
        if not acct:
            raise SpotifyError("account not connected")
        if force or time.time() >= acct["expires_at"]:
            tok = await self._token_request({"grant_type": "refresh_token", "client_id": self.client_id,
                                             "refresh_token": acct["refresh_token"]})
            acct["access_token"] = tok["access_token"]
            acct["expires_at"] = time.time() + tok["expires_in"] - 30
            if tok.get("refresh_token"):
                acct["refresh_token"] = tok["refresh_token"]
            self._save()
        return acct["access_token"]

    async def _api(self, label: str, method: str, path: str, params=None, body=None):
        for attempt in (1, 2):
            token = await self._access_token(label, force=attempt == 2)
            async with self.session.request(method, self.api_base + path, params=params, json=body,
                                            headers={"Authorization": f"Bearer {token}"}) as r:
                if r.status == 401 and attempt == 1:
                    continue
                if r.status == 204:
                    return None
                data = await r.json(content_type=None) if r.content_length != 0 else None
                if r.status >= 400:
                    msg = (data or {}).get("error", {})
                    msg = msg.get("message") if isinstance(msg, dict) else msg
                    if r.status == 429:
                        msg = f"rate limited (retry in {r.headers.get('Retry-After', '?')}s)"
                    raise SpotifyError(f"{method} {path}: {msg or r.status}", r.status)
                return data

    # ---- player -----------------------------------------------------
    async def player(self, label: str) -> dict | None:
        """Current playback for this account, or None if nothing is active."""
        return await self._api(label, "GET", "/me/player", params={"additional_types": "track,episode"})

    async def devices(self, label: str) -> list[dict]:
        return (await self._api(label, "GET", "/me/player/devices") or {}).get("devices", [])

    async def play(self, label: str, device_id: str, context_uri: str | None, context_type: str | None,
                   track_uri: str, position_ms: int) -> None:
        if context_uri and context_type in ("album", "playlist"):
            body = {"context_uri": context_uri, "offset": {"uri": track_uri}, "position_ms": position_ms}
        else:  # artist contexts and context-less plays can't take an offset
            body = {"uris": [track_uri], "position_ms": position_ms}
        await self._api(label, "PUT", "/me/player/play", params={"device_id": device_id}, body=body)
