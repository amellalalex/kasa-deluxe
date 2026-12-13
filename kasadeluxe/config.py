"""Configuration: config.toml (see config.example.toml) plus environment overrides.

The config holds server settings and TP-Link accounts. Plugs live in the
database and are managed in the app; ``[[device]]`` entries are still accepted
and are imported into the database once.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_ACCOUNT = "default"


@dataclass
class Account:
    name: str
    username: str = ""
    password: str = field(default="", repr=False)


@dataclass
class DeviceConfig:
    id: str
    host: str
    port: int = 80
    username: str = ""  # per-device credentials; empty = use `account`
    password: str = field(default="", repr=False)
    account: str = ""
    confirm_off: bool = False


@dataclass
class Config:
    bind: str = "127.0.0.1"
    port: int = 8125
    token: str = field(default="", repr=False)
    password: str = field(default="", repr=False)
    poll_interval: float = 5.0
    db: str = "data/kasa.db"
    keep_days: float = 90.0
    accounts: list[Account] = field(default_factory=list)
    devices: list[DeviceConfig] = field(default_factory=list)

    def default_account(self) -> str:
        return self.accounts[0].name if self.accounts else DEFAULT_ACCOUNT

    def account(self, name: str) -> Account | None:
        """Look up an account; ``device:<id>`` means that [[device]]'s own credentials."""
        if name.startswith("device:"):
            for d in self.devices:
                if f"device:{d.id}" == name and (d.username or d.password):
                    return Account(name, d.username, d.password)
            return None
        return next((a for a in self.accounts if a.name == name), None)


def _accounts(raw) -> list[Account]:
    """Accept one ``[account]`` table or several ``[[account]]`` tables."""
    entries = [raw] if isinstance(raw, dict) else list(raw or [])
    out: list[Account] = []
    for i, a in enumerate(entries):
        name = str(a.get("name") or (DEFAULT_ACCOUNT if i == 0 else a.get("username") or f"account{i + 1}"))
        if name.startswith("device:"):
            raise ValueError("account names may not start with 'device:'")
        if any(x.name == name for x in out):
            raise ValueError(f"duplicate account name {name!r} in config")
        out.append(Account(name, str(a.get("username", "")), str(a.get("password", ""))))
    return out


def load(path: str | os.PathLike | None = None) -> Config:
    env = os.environ
    path = Path(path or env.get("KASA_CONFIG", "config.toml"))
    raw: dict = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    srv = raw.get("server", {})
    cfg = Config(
        bind=env.get("KASA_BIND", srv.get("bind", Config.bind)),
        port=int(env.get("KASA_PORT_HTTP", srv.get("port", Config.port))),
        token=str(env.get("KASA_API_TOKEN", srv.get("token", ""))),
        password=str(env.get("KASA_WEB_PASSWORD", srv.get("password", ""))),
        poll_interval=float(env.get("KASA_POLL", srv.get("poll_interval", Config.poll_interval))),
        db=env.get("KASA_DB", srv.get("db", Config.db)),
        keep_days=float(srv.get("keep_days", Config.keep_days)),
        accounts=_accounts(raw.get("account")),
    )
    # KASA_USERNAME / KASA_PASSWORD override the default (first) account.
    if "KASA_USERNAME" in env or "KASA_PASSWORD" in env:
        if not cfg.accounts:
            cfg.accounts.append(Account(DEFAULT_ACCOUNT))
        first = cfg.accounts[0]
        first.username = env.get("KASA_USERNAME", first.username)
        first.password = env.get("KASA_PASSWORD", first.password)
    for d in raw.get("device", []):
        dc = DeviceConfig(id=str(d["id"]), host=str(d["host"]), port=int(d.get("port", 80)),
                          account=str(d.get("account") or cfg.default_account()))  # fmt: skip
        if "username" in d or "password" in d:
            base = cfg.account(dc.account) or Account("")
            dc.username = str(d.get("username", base.username))
            dc.password = str(d.get("password", base.password))
        cfg.devices.append(dc)
    if not cfg.devices and env.get("KASA_HOST"):
        cfg.devices.append(DeviceConfig(id="plug", host=env["KASA_HOST"], port=int(env.get("KASA_DEVICE_PORT", 80)),
                                        account=cfg.default_account()))  # fmt: skip
    return cfg
