"""Owns the plugs: one Runner (connection + poll loop) each, plus adding, changing and removing them."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from pathlib import Path
from typing import Any

from . import energy
from .config import Config, DeviceConfig
from .device import DeviceError, SmartPlug
from .store import Store
from .transport import (TpapAuthError, TpapConnectionError, TpapError, TpapLockedError, TpapTransport,
                        normalize_mac)  # fmt: skip

log = logging.getLogger("kasadeluxe")

SYNC_INTERVAL = 600  # seconds between copies of the plug's energy counters and settings


class Conflict(Exception):
    """The requested change clashes with a plug that is already set up."""


class Runner:
    """One plug: its connection, poll loop and latest state."""

    def __init__(self, row: dict, mgr: "Manager"):
        self.row = row
        self.mgr = mgr
        self.store = mgr.store
        self.interval = mgr.cfg.poll_interval
        acct = mgr.cfg.account(row["account"])
        self.config_error = None if acct else (
            f"Account {row['account']!r} is not in config.toml. Add it there and restart, or pick another account.")
        self.transport = TpapTransport(row["host"], port=row["port"], expected_mac=row["mac"],
                                       username=acct.username if acct else "",
                                       password=acct.password if acct else "")  # fmt: skip
        self.plug = SmartPlug(self.transport)
        # Start from the last known state so an offline plug still has a name and figures.
        info, sample = self.store.cache_get(self.id, "info"), self.store.cache_get(self.id, "sample")
        self.info: dict[str, Any] = info[1] if info else {}
        self.sample: dict[str, Any] | None = sample[1] if sample else None
        self.last_ok: float | None = sample[0] if sample else None
        self.status = "starting"
        self.error: str | None = None
        self._first_poll = True
        self._full_sync = True
        self._next_sync = 0.0
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None

    @property
    def id(self) -> str:
        return self.row["id"]

    @property
    def name(self) -> str:
        return self.row["name_override"] or self.info.get("nickname") or self.info.get("model") or self.row["host"]

    def summary(self) -> dict:
        tp = self.transport.params
        return {
            "id": self.id,
            "name": self.name,
            "name_override": self.row["name_override"],
            "tplink_name": self.info.get("nickname"),
            "account": self.row["account"],
            "confirm_off": bool(self.row["confirm_off"]),
            "host": self.row["host"],
            "port": self.row["port"],
            "status": self.status,
            "error": self.error,
            "last_ok": self.last_ok,
            "model": self.info.get("model"),
            "fw_ver": self.info.get("fw_ver"),
            "info": self.info,
            "sample": self.sample,
            "tpap": None if tp is None else {"pake": tp.pake, "tls": tp.tls, "dac": tp.dac, "mac": tp.mac},
            "session_started": self.transport.session_started,
        }

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name=f"poll-{self.id}")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self.transport.close()

    def poke(self) -> None:
        """Poll right away (after a command) and resume a stopped loop."""
        self._wake.set()

    def publish(self, kind: str, data: Any) -> None:
        self.mgr.publish(self.id, kind, data)

    def publish_summary(self) -> None:
        self.publish("summary", self.summary())

    def set_status(self, status: str, error: str | None = None) -> None:
        if status != self.status or error != self.error:
            if status in ("offline", "auth_failed", "locked") and self.status != status:
                self.store.add_event(self.id, status, error or "")
            elif status == "online" and self.status in ("offline", "auth_failed", "locked"):
                self.store.add_event(self.id, "reconnected", "")
            if status == "online":
                self._full_sync, self._next_sync = True, 0.0  # fill in whatever was missed
            self.status, self.error = status, error
            self.publish("status", {"status": status, "error": error})

    async def poll_once(self) -> None:
        snap = await self.plug.snapshot()
        info = snap.get("get_device_info")
        s = SmartPlug.sample_from_snapshot(snap)
        if isinstance(info, dict):
            if self.info and info.get("device_on") != self.info.get("device_on"):
                self.store.add_event(self.id, "on" if info.get("device_on") else "off",
                                     "changed while not connected" if self._first_poll else "observed")  # fmt: skip
            renamed = info.get("nickname") != self.info.get("nickname")
            self.info = info
            if not self.row["mac"] and (mac := normalize_mac(info.get("mac"))):
                self.row["mac"] = self.transport.expected_mac = mac
                if self.store.device(self.id):
                    self.store.save_device(self.row)
            if renamed or self._first_poll:
                self.store.cache_put(self.id, "info", info)
                self.publish_summary()
        self._first_poll = False
        self.sample = s
        self.last_ok = s["ts"]
        await asyncio.to_thread(self.store.add_sample, self.id, s)
        self.set_status("online")
        self.publish("sample", s)

    async def sync(self) -> None:
        """Copy the plug's own records into the database."""
        full = self._full_sync
        self.store.cache_put(self.id, "info", self.info)
        self.store.cache_put(self.id, "sample", self.sample, self.last_ok)
        usage = await self.plug.usage()
        self.store.cache_put(self.id, "usage", usage)
        energy.save_plug_price(self.store, self.id, usage.get("get_electricity_price_config"))
        self.store.cache_put(self.id, "settings", await self.plug.settings())
        await energy.sync(self, full)
        self._full_sync = False
        self._next_sync = time.monotonic() + SYNC_INTERVAL
        self.publish("synced", {})

    async def _loop(self) -> None:
        backoff = self.interval
        while True:
            try:
                blocked = self.config_error or self.transport.auth_failure
                if blocked:
                    self.set_status("auth_failed", blocked)
                    await self._wake.wait()  # resumes only after /reconnect
                else:
                    await self.poll_once()
                    backoff = self.interval
                    if time.monotonic() >= self._next_sync:
                        await self.sync()
            except TpapAuthError as e:
                locked = isinstance(e, TpapLockedError)
                self.set_status("locked" if locked else "auth_failed", str(e))
                backoff = 300 if locked else backoff
            except (TpapConnectionError, TpapError, DeviceError, OSError) as e:
                self.set_status("offline", str(e))
                backoff = min(60.0, backoff * 2)
            except Exception as e:  # keep the loop alive no matter what
                log.exception("poll failed for %s", self.id)
                self.set_status("offline", f"{type(e).__name__}: {e}")
                backoff = min(60.0, backoff * 2)
            self._wake.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=backoff)


def _new_row(id: str, host: str, port: int, account: str, mac: str = "", name: str | None = None) -> dict:
    return {"id": id, "mac": mac, "host": host, "port": port, "account": account, "name_override": name,
            "added_ts": time.time(), "removed_ts": None, "confirm_off": 0}  # fmt: skip


def clean_host(host: str) -> str:
    host = host.strip()
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.\-]*[A-Za-z0-9])?", host):
        raise ValueError("enter an IP address or host name")
    return host


class Manager:
    def __init__(self, cfg: Config, store: Store):
        self.cfg = cfg
        self.store = store
        self.subscribers: set[asyncio.Queue] = set()
        self._changing = asyncio.Lock()
        self._import_config()
        self.runners: dict[str, Runner] = {row["id"]: Runner(row, self) for row in store.devices()}

    def _import_config(self) -> None:
        """Take over [[device]] entries once; afterwards the database decides (so removals stick)."""
        for d in self.cfg.devices:
            if self.store.device(d.id) is None:
                own = bool(d.username or d.password)
                account = f"device:{d.id}" if own else d.account or self.cfg.default_account()
                self.store.save_device(_new_row(d.id, d.host, d.port, account))

    def start(self) -> None:
        for r in self.runners.values():
            r.start()

    async def stop(self) -> None:
        await asyncio.gather(*(r.stop() for r in self.runners.values()))

    def publish(self, device: str, kind: str, data: Any) -> None:
        msg = json.dumps({"device": device, "kind": kind, "data": data})
        for q in list(self.subscribers):
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(msg)

    def _check_account(self, name: str) -> str:
        if self.cfg.account(name) is None:
            raise ValueError(f"account {name!r} is not in config.toml")
        return name

    async def _identify(self, host: str, port: int) -> str:
        """The MAC of whatever answers at host:port, without logging in."""
        t = TpapTransport(host, port=port)
        try:
            return normalize_mac((await t.discover()).mac)
        finally:
            await t.close()

    def _active(self, mac: str, host: str, port: int) -> Runner | None:
        for r in self.runners.values():
            same_address = (r.row["host"], r.row["port"]) == (host, port)
            if (mac and r.row["mac"] == mac) or (same_address and not (mac and r.row["mac"])):
                return r
        return None

    async def add(self, host: str, port: int = 80, account: str | None = None, name: str | None = None) -> Runner:
        """Add a plug after one successful login. Restores it, with its history, if it was here before."""
        host = clean_host(host)
        account = self._check_account(account or self.cfg.default_account())
        async with self._changing:
            mac = await self._identify(host, port)
            if known := self._active(mac, host, port):
                if (known.row["host"], known.row["port"]) == (host, port):
                    raise Conflict(f"This plug is already added as {known.name!r}")
                return await self._replace(known, {"host": host, "port": port})
            old = self.store.device_by_mac(mac)
            if old:
                row = {**old, "host": host, "port": port, "account": account, "removed_ts": None, "added_ts": time.time()}
                row["name_override"] = name or old["name_override"]
            else:
                base = new_id = mac.lower() or re.sub(r"[^a-z0-9]+", "-", f"{host}-{port}".lower())
                n = 2
                while self.store.device(new_id):
                    new_id, n = f"{base}-{n}", n + 1
                row = _new_row(new_id, host, port, account, mac, name)
            r = Runner(row, self)
            try:
                r.info = await r.plug.info()  # exactly one login; raises without saving anything if refused
            except BaseException:
                await r.stop()
                raise
            self.store.save_device(row)
            self.store.add_event(r.id, "added", "restored with its history" if old else "")
            self.runners[r.id] = r
            r.start()
            self.publish(r.id, "added", r.summary())
            return r

    async def _replace(self, r: Runner, changes: dict) -> Runner:
        """Reconnect a plug with a new address or account."""
        await r.stop()
        row = {**r.row, **changes}
        self.store.save_device(row)
        new = self.runners[r.id] = Runner(row, self)
        new.start()
        new.publish_summary()
        return new

    async def update(self, device_id: str, changes: dict) -> Runner:
        """Change name_override (None = follow the TP-Link name), confirm_off, host, port or account."""
        async with self._changing:
            r = self.runners[device_id]
            if "name_override" in changes:
                r.row["name_override"] = (changes["name_override"] or "").strip() or None
                self.store.save_device(r.row)
                r.publish_summary()
            if changes.get("confirm_off") is not None:
                r.row["confirm_off"] = int(changes["confirm_off"])
                self.store.save_device(r.row)
                r.publish_summary()
            conn = {k: changes[k] for k in ("host", "port", "account") if changes.get(k) is not None}
            if "host" in conn:
                conn["host"] = clean_host(conn["host"])
            conn = {k: v for k, v in conn.items() if v != r.row[k]}
            if "account" in conn:
                self._check_account(conn["account"])
            if "host" in conn or "port" in conn:
                host, port = conn.get("host", r.row["host"]), conn.get("port", r.row["port"])
                mac = await self._identify(host, port)
                if mac and r.row["mac"] and mac != r.row["mac"]:
                    raise Conflict(f"A different plug ({mac}) answers at {host}. Add it as a new plug instead.")
            return await self._replace(r, conn) if conn else r

    async def remove(self, device_id: str) -> None:
        """Forget a plug but keep its history, so adding it again brings everything back."""
        async with self._changing:
            r = self.runners.pop(device_id)
            await r.stop()
            self.store.add_event(device_id, "removed", "")
            self.store.save_device({**r.row, "removed_ts": time.time()})
            self.publish(device_id, "removed", {})


def known_devices(cfg: Config) -> list[DeviceConfig]:
    """Plugs for the command line: those set up in the app, plus config entries not imported yet."""
    rows: list[dict] = []
    if Path(cfg.db).exists():
        store = Store(cfg.db)
        try:
            rows = store.devices(include_removed=True)
        finally:
            store.close()
    out = []
    for row in rows:
        if row["removed_ts"] is None:
            acct = cfg.account(row["account"])
            out.append(DeviceConfig(row["id"], row["host"], row["port"], acct.username if acct else "",
                                    acct.password if acct else "", row["account"], bool(row["confirm_off"])))  # fmt: skip
    for d in cfg.devices:
        if all(row["id"] != d.id for row in rows):
            acct = cfg.account(f"device:{d.id}") or cfg.account(d.account or cfg.default_account())
            out.append(DeviceConfig(d.id, d.host, d.port, acct.username if acct else "",
                                    acct.password if acct else "", d.account))  # fmt: skip
    return out
