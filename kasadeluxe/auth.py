"""Web login: a signed session cookie for browsers, a bearer token for scripts."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time

from fastapi import HTTPException, Request, Response

from .config import Config
from .store import Store

COOKIE = "kasa_session"
SESSION_DAYS = 30
FREE_TRIES = 5
MAX_WAIT = 300


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


class Auth:
    def __init__(self, cfg: Config, store: Store) -> None:
        self.token = cfg.token
        self.password = cfg.password or cfg.token  # token-only setups log in with the token
        secret = store.get_meta("session_secret")
        if not secret:
            secret = secrets.token_hex(32)
            store.set_meta("session_secret", secret)
        # Mixing in the password means changing it signs everyone out.
        self._key = hmac.new(bytes.fromhex(secret), self.password.encode(), hashlib.sha256).digest()
        self._failures: dict[str, tuple[int, float]] = {}  # client -> (count, blocked until)

    @property
    def enabled(self) -> bool:
        return bool(self.password)

    def _sign(self, expires: str) -> str:
        return hmac.new(self._key, expires.encode(), hashlib.sha256).hexdigest()

    def _valid_cookie(self, value: str) -> bool:
        expires, _, sig = value.partition(".")
        return _same(sig, self._sign(expires)) and expires.isdigit() and int(expires) > time.time()

    def allowed(self, request: Request) -> bool:
        if not self.enabled or self._valid_cookie(request.cookies.get(COOKIE, "")):
            return True
        hdr = request.headers.get("authorization", "")
        tok = hdr[7:] if hdr.lower().startswith("bearer ") else request.query_params.get("token", "")
        return bool(self.token) and _same(tok, self.token)

    def require(self, request: Request) -> None:
        if not self.allowed(request):
            raise HTTPException(401, "login required")

    def login(self, request: Request, response: Response, password: str) -> None:
        client = request.client.host if request.client else "?"
        now = time.time()
        count, until = self._failures.get(client, (0, 0.0))
        if until > now:
            wait = int(until - now) + 1
            raise HTTPException(429, f"Too many attempts. Try again in {wait} s.", headers={"Retry-After": str(wait)})
        if not _same(password, self.password):
            count += 1
            wait = min(MAX_WAIT, 5 * 2 ** (count - FREE_TRIES)) if count >= FREE_TRIES else 0
            if len(self._failures) > 1000:
                self._failures = {k: v for k, v in self._failures.items() if v[1] > now}
            self._failures[client] = (count, now + wait)
            raise HTTPException(401, "Wrong password")
        self._failures.pop(client, None)
        expires = str(int(now + SESSION_DAYS * 86400))
        response.set_cookie(COOKIE, f"{expires}.{self._sign(expires)}", max_age=SESSION_DAYS * 86400,
                            httponly=True, samesite="strict", secure=request.url.scheme == "https")  # fmt: skip


def check_exposure(cfg: Config) -> str | None:
    """Refuse to listen beyond this machine without a password. Returns a warning, if any."""
    if cfg.password or cfg.token:
        return None
    if cfg.bind not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit(f"Refusing to listen on {cfg.bind} without a password: set `password` under [server] in config.toml")
    return "No password set: anyone using this computer can control the plugs. Set `password` under [server] in config.toml."
