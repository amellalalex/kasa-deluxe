"""HTTP API + background poller + web UI.

    python -m kasadeluxe.server            # reads config.toml
"""

from __future__ import annotations

import asyncio
import contextlib
import csv
import io
import json
import logging
import time
from datetime import date
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import config as config_mod
from . import energy
from . import scan as scan_mod
from .auth import COOKIE, Auth, check_exposure
from .device import DeviceError
from .manager import Conflict, Manager, Runner
from .store import ALL, BEGINNING, SAMPLE_COLS, Store
from .transport import TpapAuthError, TpapError

log = logging.getLogger("kasadeluxe")
STATIC = Path(__file__).parent / "static"


# ----------------------------------------------------------------------------- app


class PowerBody(BaseModel):
    on: bool


class LedBody(BaseModel):
    rule: str = Field(pattern="^(always|never|night_mode)$")


class AutoOffBody(BaseModel):
    enable: bool
    delay_min: int | None = Field(default=None, ge=1, le=1440)


class ProtectionBody(BaseModel):
    enabled: bool
    threshold_w: int | None = Field(default=None, ge=1)


class NameBody(BaseModel):
    name: str = Field(min_length=1, max_length=64)


class DefaultStateBody(BaseModel):
    type: str = Field(pattern="^(last_states|custom)$")
    on: bool | None = None


class CountdownBody(BaseModel):
    seconds: int = Field(ge=1, le=86400)
    on: bool


class ScheduleBody(BaseModel):
    minute_of_day: int = Field(ge=0, le=1439)
    on: bool
    week_days: int = Field(default=127, ge=1, le=127)


class ScheduleEnableBody(BaseModel):
    enabled: bool


class RawBody(BaseModel):
    method: str
    params: dict | None = None


class CredentialsBody(BaseModel):
    username: str | None = None
    password: str | None = None


class LoginBody(BaseModel):
    password: str = Field(max_length=1024)


class ScanBody(BaseModel):
    subnet: str | None = None
    port: int = Field(default=80, ge=1, le=65535)


class AddDeviceBody(BaseModel):
    host: str = Field(min_length=1, max_length=253)
    port: int = Field(default=80, ge=1, le=65535)
    account: str | None = None
    name: str | None = Field(default=None, max_length=64)


class UpdateDeviceBody(BaseModel):
    """Only the fields sent are changed. `name: null` goes back to the TP-Link name."""

    name: str | None = Field(default=None, max_length=64)
    host: str | None = Field(default=None, min_length=1, max_length=253)
    port: int | None = Field(default=None, ge=1, le=65535)
    account: str | None = None
    confirm_off: bool | None = Field(default=None, description="ask before anything that cuts this plug's power")


class PriceBody(BaseModel):
    rate: float | None = Field(default=None, ge=0, le=10000, description="price per kWh; null = none set here")
    start: str = Field(default="today", description="'today', 'all' or YYYY-MM-DD")


class SharedPriceBody(PriceBody):
    currency: str | None = Field(default=None, min_length=1, max_length=5)


def _start_day(start: str) -> str:
    if start == "all":
        return BEGINNING
    if start == "today":
        return date.today().isoformat()
    try:
        return date.fromisoformat(start).isoformat()
    except ValueError:
        raise HTTPException(400, "start must be 'today', 'all' or a date like 2026-01-31") from None


def create_app(cfg: config_mod.Config | None = None) -> FastAPI:
    cfg = cfg or config_mod.load()
    store = Store(cfg.db)
    manager = Manager(cfg, store)
    runners = manager.runners
    auth = Auth(cfg, store)

    async def prune_loop():
        while True:
            await asyncio.to_thread(store.prune, cfg.keep_days)
            await asyncio.sleep(3600)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        manager.start()
        pruner = asyncio.create_task(prune_loop())
        yield
        pruner.cancel()
        await manager.stop()

    app = FastAPI(title="python-kasa-deluxe", version="0.2.0", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)  # fmt: skip
    app.state.manager = manager
    app.state.store = store

    def runner(device_id: str) -> Runner:
        r = runners.get(device_id)
        if r is None:
            raise HTTPException(404, f"unknown device {device_id}")
        return r

    async def act(r: Runner | None, coro):
        """Run a device command, mapping protocol errors to HTTP errors."""
        try:
            result = await coro
        except TpapAuthError as e:
            raise HTTPException(401, f"plug login failed: {e}") from e
        except Conflict as e:
            raise HTTPException(409, str(e)) from e
        except DeviceError as e:
            raise HTTPException(502, str(e)) from e
        except (TpapError, OSError) as e:
            raise HTTPException(504, f"plug unreachable: {e}") from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        if r:
            r.poke()
        return result

    async def live_or_saved(r: Runner, key: str, fetch):
        """Ask the plug, or fall back to the last saved copy when it can't be reached."""
        if r.status == "online":
            try:
                value = await fetch()
                store.cache_put(r.id, key, value)
                return value
            except (TpapError, DeviceError, OSError) as e:
                log.info("%s: serving saved %s: %s", r.id, key, e)
        saved = store.cache_get(r.id, key)
        if saved is None:
            raise HTTPException(504, "plug unreachable and nothing saved yet")
        return {**saved[1], "saved_at": saved[0]}

    def guard_off(r: Runner, confirm: bool, what: str) -> None:
        """Plugs marked "ask before turning off" need ?confirm=true for anything that cuts their power."""
        if r.row["confirm_off"] and not confirm:
            raise HTTPException(409, {"code": "confirm_off", "message": what.format(name=r.name)})

    def chosen(device: list[str] | None) -> list[str]:
        for d in device or []:
            runner(d)
        return list(dict.fromkeys(device)) if device else list(runners)

    api = Depends(auth.require)

    # ---------------------------------------------------------------- routes
    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/static/{name}", include_in_schema=False)
    async def static(name: str):
        if name not in ("app.js", "style.css"):
            raise HTTPException(404)
        return FileResponse(STATIC / name, headers={"Cache-Control": "no-cache"})

    @app.get("/openapi.json", include_in_schema=False, dependencies=[api])
    async def openapi():
        return app.openapi()

    @app.get("/docs", include_in_schema=False, dependencies=[api])
    async def docs():
        return get_swagger_ui_html(openapi_url="/openapi.json", title=app.title)

    @app.get("/api/health")
    async def health():
        return {"ok": True}

    # ---------------------------------------------------------------- login
    @app.get("/api/session")
    async def session(request: Request):
        return {"login_required": auth.enabled, "logged_in": auth.allowed(request)}

    @app.post("/api/login")
    async def login(body: LoginBody, request: Request, response: Response):
        if auth.enabled:
            auth.login(request, response, body.password)
        return {"ok": True}

    @app.post("/api/logout")
    async def logout(response: Response):
        response.delete_cookie(COOKIE, httponly=True, samesite="strict")
        return {"ok": True}

    # ---------------------------------------------------------------- plugs
    @app.get("/api/accounts", dependencies=[api])
    async def accounts():
        """Account names from config.toml; the first is the default."""
        return [a.name for a in cfg.accounts]

    @app.post("/api/scan", dependencies=[api])
    async def scan(body: ScanBody | None = None):
        """Look for plugs on a private network. No passwords are sent."""
        body = body or ScanBody()
        subnet = body.subnet or scan_mod.default_subnet()
        try:
            found = await scan_mod.scan(subnet, body.port)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        for f in found:
            row = store.device_by_mac(f["mac"])
            active = runners.get(row["id"]) if row else None
            f["id"] = active.id if active else None
            f["name"] = active.name if active else None
            f["moved"] = bool(active) and (active.row["host"], active.row["port"]) != (f["host"], f["port"])
            f["seen_before"] = bool(row) and not active
        return {"subnet": subnet, "found": found}

    @app.post("/api/devices", dependencies=[api], status_code=201)
    async def add_device(body: AddDeviceBody):
        """Log in to a plug once and, if that works, add it."""
        name = (body.name or "").strip() or None
        return (await act(None, manager.add(body.host, body.port, body.account, name))).summary()

    @app.patch("/api/devices/{device_id}", dependencies=[api])
    async def update_device(device_id: str, body: UpdateDeviceBody):
        runner(device_id)
        changes = body.model_dump(exclude_unset=True)
        if "name" in changes:
            changes["name_override"] = changes.pop("name")
        return (await act(None, manager.update(device_id, changes))).summary()

    @app.delete("/api/devices/{device_id}", dependencies=[api])
    async def remove_device(device_id: str):
        """Remove a plug from the app. Its history is kept and returns if it is added again."""
        runner(device_id)
        await manager.remove(device_id)
        return {"ok": True}

    # ---------------------------------------------------------------- everything together
    @app.get("/api/overview", dependencies=[api])
    async def overview(hours: float = Query(1.0, gt=0, le=24 * 366), points: int = Query(200, ge=10, le=2000)):
        """Totals for all plugs, plus power history for each and for all combined."""
        # Plugs are polled at different moments, so a bucket must span several polls or the sum would dip.
        bucket = max(cfg.poll_interval * 3, hours * 3600 / points, 1.0)
        until = time.time() // bucket * bucket  # leave out the bucket still being filled
        since = until - max(1, round(hours * 3600 / bucket)) * bucket
        ids = list(runners)

        def build():
            today = date.today()
            day = energy.report(store, ids, today, today)
            month = energy.report(store, ids, today.replace(day=1), today)
            by_id = {k: {d["id"]: d for d in rep["devices"]} for k, rep in (("today", day), ("month", month))}
            total: dict[float, float] = {}
            devs = {}
            for i in ids:
                rows = store.history(i, since, until - 0.001, bucket)
                devs[i] = {"points": [{"t": x["t"], "power_w": x["power_w"]} for x in rows],
                           "today": by_id["today"][i], "month": by_id["month"][i]}  # fmt: skip
                for x in rows:
                    if x["power_w"] is not None:
                        total[x["t"]] = total.get(x["t"], 0.0) + x["power_w"]
            keep = ("wh", "cost", "cost_complete", "avg_day_wh", "avg_day_cost")
            return {"today": {k: day[k] for k in keep}, "month": {k: month[k] for k in keep}, "devices": devs,
                    "points": [{"t": t, "power_w": w} for t, w in sorted(total.items())]}  # fmt: skip

        out = await asyncio.to_thread(build)
        online = [r for r in runners.values() if r.status == "online"]
        return {"since": since, "until": until, "bucket_s": bucket, "count": len(ids), "online": len(online),
                "on": sum(bool((r.sample or {}).get("on")) for r in online),
                "power_w": sum((r.sample or {}).get("power_w") or 0 for r in online),
                "behind": [r.id for r in runners.values() if r.status != "online"], **out}  # fmt: skip

    @app.get("/api/events", dependencies=[api])
    async def all_events(limit: int = 100):
        rows = await asyncio.to_thread(store.events, list(runners), limit)
        return [{**e, "name": runners[e["device"]].name} for e in rows if e["device"] in runners]

    # ---------------------------------------------------------------- energy and cost
    def date_range(first: date | None, last: date | None) -> tuple[date, date]:
        last = last or date.today()
        first = first or last.replace(day=1)
        if first > last:
            raise HTTPException(400, "'from' must not be after 'to'")
        if first.year < 2000:
            raise HTTPException(400, "'from' is too early")
        return first, last

    @app.get("/api/energy", dependencies=[api])
    async def energy_report(first: date | None = Query(None, alias="from"), last: date | None = Query(None, alias="to"),
                            device: list[str] | None = Query(None)):  # fmt: skip
        """Energy and cost between two dates (default: this month so far), for all plugs or the given ones."""
        return await asyncio.to_thread(energy.report, store, chosen(device), *date_range(first, last))

    @app.get("/api/energy.csv", dependencies=[api])
    async def energy_csv(first: date | None = Query(None, alias="from"), last: date | None = Query(None, alias="to"),
                         device: list[str] | None = Query(None)):  # fmt: skip
        """One row per plug per day."""
        first, last = date_range(first, last)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(("day", "plug", "name", "kwh", "price_per_kwh", "cost", "runtime_min"))
        for i in chosen(device):
            rates = energy.Rates(store, i)
            name = runners[i].name
            if name[:1] in "=+-@\t\r":
                name = "'" + name  # keep spreadsheets from running it as a formula
            for row in store.daily(i, first.isoformat(), last.isoformat()):
                rate = rates.on(row["day"])[0]
                w.writerow((row["day"], i, name, round(row["wh"] / 1000, 4), rate,
                            None if rate is None else round(row["wh"] / 1000 * rate, 4), row["runtime_min"]))  # fmt: skip
        return PlainTextResponse(buf.getvalue(), media_type="text/csv",
                                 headers={"Content-Disposition": f'attachment; filename="energy-{first}-{last}.csv"'})  # fmt: skip

    def price_info() -> dict:
        today = date.today().isoformat()
        devs = {}
        for i in runners:
            rate, source = energy.Rates(store, i).on(today)
            usage = store.cache_get(i, "usage")
            kind = ((usage[1] if usage else {}).get("get_electricity_price_config") or {}).get("type")
            devs[i] = {"rate": rate, "source": source, "time_of_use": kind not in (None, "constant"),
                       "app": store.prices(i), "kasa": store.prices(i, "plug")}  # fmt: skip
        return {"currency": store.get_meta("currency", "$"), "all": store.prices(ALL), "devices": devs}

    @app.get("/api/prices", dependencies=[api])
    async def prices():
        """Price per kWh: each plug's own, the shared one, and the one set in the Kasa app."""
        return price_info()

    @app.put("/api/prices", dependencies=[api])
    async def set_shared_price(body: SharedPriceBody):
        """Set the price for every plug without its own, and/or the currency symbol."""
        if "rate" in body.model_fields_set:
            store.set_price(ALL, body.rate, _start_day(body.start))
        if body.currency and body.currency.strip():
            store.set_meta("currency", body.currency.strip())
        manager.publish("", "prices", {})
        return price_info()

    @app.put("/api/devices/{device_id}/price", dependencies=[api])
    async def set_device_price(device_id: str, body: PriceBody):
        runner(device_id)
        store.set_price(device_id, body.rate, _start_day(body.start))
        manager.publish(device_id, "prices", {})
        return price_info()

    @app.delete("/api/devices/{device_id}/price", dependencies=[api])
    async def clear_device_price(device_id: str, start: str = "today"):
        """Go back to the shared (or Kasa app) price from `start`."""
        runner(device_id)
        store.set_price(device_id, None, _start_day(start))
        manager.publish(device_id, "prices", {})
        return price_info()

    @app.get("/api/devices", dependencies=[api])
    async def list_devices():
        return [r.summary() for r in runners.values()]

    @app.get("/api/devices/{device_id}", dependencies=[api])
    async def get_device(device_id: str):
        return runner(device_id).summary()

    @app.post("/api/devices/{device_id}/power", dependencies=[api])
    async def set_power(device_id: str, body: PowerBody, confirm: bool = False):
        r = runner(device_id)
        if not body.on:
            guard_off(r, confirm, "This cuts the power to {name} right away.")
        await act(r, r.plug.set_on(body.on))
        r.info["device_on"] = body.on  # so the poller does not log it again
        store.add_event(device_id, "on" if body.on else "off", "api")
        return {"on": body.on}

    @app.post("/api/devices/{device_id}/toggle", dependencies=[api])
    async def toggle(device_id: str, confirm: bool = False):
        r = runner(device_id)
        if r.row["confirm_off"] and not confirm and (await act(None, r.plug.info())).get("device_on"):
            guard_off(r, confirm, "This cuts the power to {name} right away.")
        on = await act(r, r.plug.toggle())
        r.info["device_on"] = on
        store.add_event(device_id, "on" if on else "off", "api")
        return {"on": on}

    @app.get("/api/devices/{device_id}/usage", dependencies=[api])
    async def usage(device_id: str):
        r = runner(device_id)
        return await live_or_saved(r, "usage", r.plug.usage)

    @app.get("/api/devices/{device_id}/energy-history", dependencies=[api])
    async def energy_history(device_id: str, period: str = "day"):
        """Saved copy of the plug's own counters. period: day (hourly) | month (daily) | year (monthly)."""
        runner(device_id)
        today = date.today()
        if period == "day":
            start, interval = today, energy.HOUR
            got = store.hourly(device_id, energy.epoch(today), int(time.time()) + 1)
            data = [got.get(energy.epoch(today) + h * 3600, 0) for h in range(24)]
        elif period == "month":
            start, interval = today.replace(day=1), energy.DAY
            days = {r["day"]: r["wh"] for r in store.daily(device_id, start.isoformat(), today.isoformat())}
            data = [days.get(start.replace(day=n).isoformat(), 0) for n in range(1, today.day + 1)]
        elif period == "year":
            start, interval = date(today.year, 1, 1), energy.MONTH
            months = store.monthly(device_id, f"{today.year}-01", f"{today.year}-12")
            data = [months.get(f"{today.year}-{n:02d}", 0) for n in range(1, 13)]
        else:
            raise HTTPException(400, "period must be day, month or year")
        return {"data": data, "interval": interval, "start_timestamp": energy.epoch(start),
                "end_timestamp": int(time.time())}  # fmt: skip

    @app.get("/api/devices/{device_id}/history", dependencies=[api])
    async def history(device_id: str, hours: float = 1.0, until: float | None = None, points: int = 300):
        """Locally recorded samples, bucketed into ~`points` points."""
        runner(device_id)
        until = until or time.time()
        since = until - hours * 3600
        bucket = max(1.0, hours * 3600 / max(10, min(points, 5000)))
        rows = await asyncio.to_thread(store.history, device_id, since, until, bucket)
        wh = await asyncio.to_thread(store.energy_between, device_id, since, until)
        return {"since": since, "until": until, "bucket_s": bucket, "energy_wh": wh, "points": rows}

    @app.get("/api/devices/{device_id}/history.csv", dependencies=[api])
    async def history_csv(device_id: str, hours: float = 24.0):
        runner(device_id)
        now = time.time()
        rows = await asyncio.to_thread(store.raw, device_id, now - hours * 3600, now)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(("ts", "iso_time", *SAMPLE_COLS))
        for row in rows:
            w.writerow((row[0], time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(row[0])), *row[1:]))
        return PlainTextResponse(buf.getvalue(), media_type="text/csv",
                                 headers={"Content-Disposition": f'attachment; filename="{device_id}.csv"'})  # fmt: skip

    @app.get("/api/devices/{device_id}/events", dependencies=[api])
    async def events(device_id: str, limit: int = 100):
        runner(device_id)
        return await asyncio.to_thread(store.events, device_id, limit)

    @app.get("/api/devices/{device_id}/settings", dependencies=[api])
    async def settings(device_id: str):
        r = runner(device_id)
        return await live_or_saved(r, "settings", r.plug.settings)

    @app.put("/api/devices/{device_id}/led", dependencies=[api])
    async def set_led(device_id: str, body: LedBody):
        r = runner(device_id)
        await act(r, r.plug.set_led(body.rule))
        return {"ok": True}

    @app.put("/api/devices/{device_id}/auto-off", dependencies=[api])
    async def set_auto_off(device_id: str, body: AutoOffBody, confirm: bool = False):
        r = runner(device_id)
        if body.enable:
            guard_off(r, confirm, "Auto-off will cut the power to {name} every time it has been on for the set time.")
        await act(r, r.plug.set_auto_off(body.enable, body.delay_min))
        return {"ok": True}

    @app.put("/api/devices/{device_id}/protection", dependencies=[api])
    async def set_protection(device_id: str, body: ProtectionBody):
        r = runner(device_id)
        await act(r, r.plug.set_power_protection(body.enabled, body.threshold_w))
        return {"ok": True}

    @app.put("/api/devices/{device_id}/name", dependencies=[api])
    async def set_name(device_id: str, body: NameBody):
        r = runner(device_id)
        await act(r, r.plug.set_nickname(body.name))
        return {"ok": True}

    @app.put("/api/devices/{device_id}/default-state", dependencies=[api])
    async def set_default_state(device_id: str, body: DefaultStateBody):
        r = runner(device_id)
        await act(r, r.plug.set_default_state(body.type, body.on))
        return {"ok": True}

    @app.post("/api/devices/{device_id}/countdown", dependencies=[api])
    async def set_countdown(device_id: str, body: CountdownBody, confirm: bool = False):
        r = runner(device_id)
        if not body.on:
            guard_off(r, confirm, "This timer will cut the power to {name} when it runs out.")
        await act(r, r.plug.set_countdown(body.seconds, body.on))
        return {"ok": True}

    @app.delete("/api/devices/{device_id}/countdown", dependencies=[api])
    async def cancel_countdown(device_id: str):
        r = runner(device_id)
        await act(r, r.plug.cancel_countdown())
        return {"ok": True}

    @app.get("/api/devices/{device_id}/schedules", dependencies=[api])
    async def schedules(device_id: str):
        r = runner(device_id)
        return await act(r, r.plug.schedules())

    @app.post("/api/devices/{device_id}/schedules", dependencies=[api])
    async def add_schedule(device_id: str, body: ScheduleBody, confirm: bool = False):
        r = runner(device_id)
        if not body.on:
            guard_off(r, confirm, "This schedule will cut the power to {name} each time it runs.")
        await act(r, r.plug.add_schedule(body.minute_of_day, body.on, body.week_days))
        return {"ok": True}

    @app.patch("/api/devices/{device_id}/schedules/{rule_id}", dependencies=[api])
    async def enable_schedule(device_id: str, rule_id: str, body: ScheduleEnableBody):
        r = runner(device_id)
        try:
            await act(r, r.plug.set_schedule_enabled(rule_id, body.enabled))
        except KeyError as e:
            raise HTTPException(404, f"no schedule {rule_id}") from e
        return {"ok": True}

    @app.delete("/api/devices/{device_id}/schedules/{rule_id}", dependencies=[api])
    async def delete_schedule(device_id: str, rule_id: str):
        r = runner(device_id)
        await act(r, r.plug.remove_schedules([rule_id]))
        return {"ok": True}

    @app.post("/api/devices/{device_id}/reboot", dependencies=[api])
    async def reboot(device_id: str, confirm: bool = False):
        r = runner(device_id)
        guard_off(r, confirm, "Rebooting the plug briefly cuts the power to {name}.")
        await act(r, r.plug.reboot())
        store.add_event(device_id, "reboot", "api")
        return {"ok": True}

    @app.post("/api/devices/{device_id}/raw", dependencies=[api])
    async def raw(device_id: str, body: RawBody):
        """Send any SMART method, e.g. {"method":"get_wireless_scan_info"}. Sent as is, without off confirmation."""
        r = runner(device_id)
        return await act(r, r.plug.call(body.method, body.params))

    @app.post("/api/devices/{device_id}/reconnect", dependencies=[api])
    async def reconnect(device_id: str, body: CredentialsBody | None = None):
        """Clear a credential failure (optionally with new credentials, until restart) and retry login once."""
        r = runner(device_id)
        if body and (body.username is not None or body.password is not None):
            r.transport.set_credentials(
                body.username if body.username is not None else r.transport.username,
                body.password if body.password is not None else r.transport.password,
            )
            r.config_error = None
        else:
            r.transport.clear_auth_failure()
        r.set_status("starting")
        r.poke()
        return {"ok": True}

    @app.get("/api/stream", dependencies=[api])
    async def stream(request: Request):
        """Server-sent events: {"device","kind","data"}.

        Kinds: summary, sample, status, synced (saved energy updated), prices, added, removed.
        """
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        manager.subscribers.add(q)

        async def gen():
            try:
                for r in list(runners.values()):
                    yield f"data: {json.dumps({'device': r.id, 'kind': 'summary', 'data': r.summary()})}\n\n"
                while not await request.is_disconnected():
                    try:
                        msg = await asyncio.wait_for(q.get(), timeout=15)
                        yield f"data: {msg}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                manager.subscribers.discard(q)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})  # fmt: skip

    @app.get("/metrics", dependencies=[api], response_class=PlainTextResponse)
    async def metrics():
        """Prometheus exposition format."""
        out = []
        gauges = {
            "kasa_power_watts": "power_w",
            "kasa_voltage_volts": "voltage_v",
            "kasa_current_amps": "current_a",
            "kasa_energy_today_wh": "today_wh",
            "kasa_energy_month_wh": "month_wh",
            "kasa_wifi_rssi_dbm": "rssi",
        }
        for metric, key in gauges.items():
            out.append(f"# TYPE {metric} gauge")
            for r in runners.values():
                v = (r.sample or {}).get(key)
                if v is not None and r.status == "online":
                    out.append(f'{metric}{{device="{r.id}"}} {v}')
        out.append("# TYPE kasa_relay_on gauge")
        for r in runners.values():
            if r.status == "online" and r.sample and r.sample.get("on") is not None:
                out.append(f'kasa_relay_on{{device="{r.id}"}} {int(r.sample["on"])}')
        out.append("# TYPE kasa_up gauge")
        for r in runners.values():
            out.append(f'kasa_up{{device="{r.id}"}} {int(r.status == "online")}')
        return "\n".join(out) + "\n"

    return app


def main() -> None:
    import argparse

    import uvicorn

    ap = argparse.ArgumentParser(description="python-kasa-deluxe server")
    ap.add_argument("-c", "--config", default=None, help="path to config.toml")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")  # fmt: skip
    cfg = config_mod.load(a.config)
    if warning := check_exposure(cfg):
        log.warning(warning)
    uvicorn.run(create_app(cfg), host=cfg.bind, port=cfg.port, log_level="info",
                timeout_graceful_shutdown=3)  # open browser tabs hold a live stream; do not wait for them


if __name__ == "__main__":
    main()
