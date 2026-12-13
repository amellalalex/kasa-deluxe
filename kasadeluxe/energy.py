"""Energy totals and running costs: copy the plug's own counters into the database, and report on them.

All days and months are calendar dates in the server's local time zone.
"""

from __future__ import annotations

import logging
from bisect import bisect_right
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from .device import DeviceError
from .store import ALL, BEGINNING, Store

if TYPE_CHECKING:
    from .manager import Runner

log = logging.getLogger(__name__)

HOUR, DAY, MONTH = 60, 1440, 43200  # the plug's "interval" values, in minutes
HOURLY_WINDOW = 7  # days per request; the plug rejects long hourly ranges


def epoch(d: date) -> int:
    """Local midnight at the start of `d`."""
    return int(datetime(d.year, d.month, d.day).timestamp())


def add_months(d: date, n: int) -> date:
    m = d.year * 12 + d.month - 1 + n
    return date(m // 12, m % 12 + 1, 1)


def month_end(d: date) -> date:
    return add_months(d, 1) - timedelta(days=1)


# ---------------------------------------------------------------------------- sync


async def _fetch(r: "Runner", interval: int, first: date, last: date) -> list[float]:
    """Plug counters from `first`; the plug pads the end with zeros for future periods."""
    end = min(epoch(last + timedelta(days=1)) - 60, int(datetime.now().timestamp()))
    try:
        res = await r.plug.energy_history(interval, epoch(first), end)
    except DeviceError as e:
        log.info("%s: no energy data for %s..%s: %s", r.id, first, last, e)
        return []
    return [float(v or 0) for v in res.get("data") or []]


async def sync(r: "Runner", full: bool) -> None:
    """Save the plug's counters. `full` walks back through everything it may still hold."""
    today = date.today()
    daily: dict[str, float] = {}
    quarter = date(today.year, (today.month - 1) // 3 * 3 + 1, 1)
    for i in range(5 if full else 1):
        first = add_months(quarter, -3 * i)
        for n, wh in enumerate(await _fetch(r, DAY, first, min(today, month_end(add_months(first, 2))))):
            if (d := first + timedelta(days=n)) <= today:
                daily[d.isoformat()] = wh

    monthly: dict[str, float] = {}
    for year in range(today.year, today.year - (2 if full else 1), -1):
        for n, wh in enumerate((await _fetch(r, MONTH, date(year, 1, 1), min(today, date(year, 12, 31))))[:12]):
            if (year, n + 1) <= (today.year, today.month):
                monthly[f"{year}-{n + 1:02d}"] = wh

    hourly: dict[int, float] = {}
    windows = [(today - timedelta(days=1), today)]
    if full:
        windows = [(today - timedelta(days=HOURLY_WINDOW * (i + 1) - 1), today - timedelta(days=HOURLY_WINDOW * i))
                   for i in range(2)]  # fmt: skip
    now = datetime.now().timestamp()
    for first, last in windows:
        start, stop = epoch(first), min(now, epoch(last + timedelta(days=1)))
        for n, wh in enumerate(await _fetch(r, HOUR, first, last)):
            if (ts := start + n * 3600) < stop:
                hourly[ts] = wh
    r.store.save_energy(r.id, hourly=hourly, daily=daily, monthly=monthly)


def save_plug_price(store: Store, device: str, conf: Any) -> None:
    """Record the rate set in the Kasa app whenever it changes."""
    if not isinstance(conf, dict) or "type" not in conf:
        return
    raw = conf.get("constant_price") if conf["type"] == "constant" else None
    rate = raw / 1000 if raw else None  # thousandths of a currency unit; 0 = never set
    known = store.prices(device, "plug")
    if not known or known[-1][1] != rate:
        had_price = any(r is not None for _, r in known)  # the first price ever seen also covers the past
        store.set_price(device, rate, date.today().isoformat() if had_price else BEGINNING, "plug")


# ---------------------------------------------------------------------------- prices


class Rates:
    """Price per kWh for one plug by day: its own price, else the shared one, else the Kasa app's."""

    def __init__(self, store: Store, device: str) -> None:
        self._layers = [(name, rows, [s for s, _ in rows]) for name, rows in (
            ("plug", store.prices(device)), ("all", store.prices(ALL)), ("kasa", store.prices(device, "plug")))]  # fmt: skip

    def on(self, day: str) -> tuple[float | None, str | None]:
        for name, rows, starts in self._layers:
            i = bisect_right(starts, day)
            if i and rows[i - 1][1] is not None:
                return rows[i - 1][1], name
        return None, None


# ---------------------------------------------------------------------------- report


class _Sum:
    """Energy plus the cost of whatever part of it has a known price."""

    def __init__(self) -> None:
        self.wh = self.cost = 0.0
        self.priced = False
        self.complete = True

    def add(self, wh: float, rate: float | None) -> None:
        self.wh += wh
        if rate is None:
            self.complete = self.complete and wh <= 0
        else:
            self.priced = True
            self.cost += wh / 1000 * rate

    def merge(self, o: "_Sum") -> None:
        self.wh += o.wh
        self.cost += o.cost
        self.priced |= o.priced
        self.complete &= o.complete

    def out(self) -> dict:
        return {"wh": round(self.wh, 1), "cost": round(self.cost, 4) if self.priced else None,
                "cost_complete": self.complete}  # fmt: skip


def report(store: Store, devices: list[str], first: date, last: date) -> dict:
    """Energy and cost from `first` to `last` inclusive, for the given plugs together and separately."""
    today = date.today()
    last = min(last, today)
    if first > last:
        first = last
    span = (last - first).days + 1
    unit = "hour" if span == 1 else "day" if span <= 92 else "month"
    total, buckets, per_device = _Sum(), {}, []
    untracked, first_used = 0.0, None

    if unit == "hour":
        keys: list = list(range(epoch(first), epoch(first + timedelta(days=1)), 3600))
    elif unit == "day":
        keys = [(first + timedelta(days=i)).isoformat() for i in range(span)]
    else:
        keys, m = [], first.replace(day=1)
        while m <= last:
            keys.append(m.isoformat()[:7])
            m = add_months(m, 1)
    buckets = {k: _Sum() for k in keys}

    for dev in devices:
        rates, mine, by_month = Rates(store, dev), _Sum(), {}
        runtime = 0
        for row in store.daily(dev, first.isoformat(), last.isoformat()):
            day, wh = row["day"], row["wh"]
            rate = rates.on(day)[0]
            mine.add(wh, rate)
            runtime += row["runtime_min"] or 0
            by_month[day[:7]] = by_month.get(day[:7], 0.0) + wh
            if wh > 0 and (first_used is None or day < first_used):
                first_used = day
            if unit != "hour":
                buckets[day if unit == "day" else day[:7]].add(wh, rate)
        # Whole months whose daily detail the plug had already dropped: use its monthly total for the rest.
        for month, wh in store.monthly(dev, first.isoformat()[:7], last.isoformat()[:7]).items():
            start = date.fromisoformat(month + "-01")
            rest = wh - by_month.get(month, 0.0)
            if start < first or min(month_end(start), today) > last or rest <= max(100.0, wh * 0.01):
                continue
            rate = rates.on(start.isoformat())[0]
            mine.add(rest, rate)
            untracked += rest
            first_used = min(first_used or start.isoformat(), start.isoformat())
            if unit == "month":
                buckets[month].add(rest, rate)
        if unit == "hour":
            rate = rates.on(first.isoformat())[0]
            for ts, wh in store.hourly(dev, keys[0], keys[-1] + 3600).items():
                if ts in buckets:
                    buckets[ts].add(wh, rate)
        rate, source = rates.on(last.isoformat())
        per_device.append({"id": dev, **mine.out(), "runtime_min": runtime, "rate": rate, "rate_source": source})
        total.merge(mine)

    # Average over the days there was anything to measure, so a new plug isn't diluted.
    days = (last - max(first, date.fromisoformat(first_used))).days + 1 if first_used else span
    return {
        "from": first.isoformat(), "to": last.isoformat(), "unit": unit, "days": days, **total.out(),
        "avg_day_wh": round(total.wh / days, 1),
        "avg_day_cost": round(total.cost / days, 4) if total.priced else None,
        "no_daily_detail_wh": round(untracked, 1) if unit == "day" else 0,
        "series": [{"t": k, **v.out()} for k, v in buckets.items()],
        "devices": per_device,
    }  # fmt: skip
