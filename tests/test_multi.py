"""Several plugs, accounts, login, and saved energy with prices."""

import contextlib
import threading
import time
from datetime import date, timedelta

import pytest
import uvicorn
from fastapi.testclient import TestClient

from kasadeluxe import config as config_mod
from kasadeluxe import energy, scan
from kasadeluxe.auth import check_exposure
from kasadeluxe.config import Account, Config, DeviceConfig
from kasadeluxe.server import create_app
from kasadeluxe.simulator import FakePlug, build_app
from kasadeluxe.store import ALL, BEGINNING, Store

from .test_tpap import PW, USER, _free_port

TODAY = date.today()
MAC1, MAC2 = "B8-FB-B3-00-00-01", "B8-FB-B3-00-00-02"


@contextlib.contextmanager
def serve(plug, port=None):
    port = port or _free_port()
    server = uvicorn.Server(uvicorn.Config(build_app(plug), host="127.0.0.1", port=port, log_level="error"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    while not server.started:
        time.sleep(0.02)
    try:
        yield port
    finally:
        server.should_exit = True
        th.join(5)


@pytest.fixture
def heater():
    plug = FakePlug(USER, PW, mac=MAC1, nickname="Heater")
    with serve(plug) as port:
        yield plug, port


@pytest.fixture
def fan():
    plug = FakePlug(USER, PW, mac=MAC2, nickname="Fan")
    with serve(plug) as port:
        yield plug, port


def make_cfg(tmp_path, **kw):
    return Config(**{"poll_interval": 0.2, "db": str(tmp_path / "t.db"), "accounts": [Account("default", USER, PW)], **kw})


def until(fn, timeout=15.0):
    end = time.time() + timeout
    while time.time() < end:
        if got := fn():
            return got
        time.sleep(0.1)
    raise AssertionError("timed out")


def add(c, port, **kw):
    return c.post("/api/devices", json={"host": "127.0.0.1", "port": port, **kw})


# ------------------------------------------------------------------ config


def test_config_account_forms(tmp_path, monkeypatch):
    for k in ("KASA_USERNAME", "KASA_PASSWORD", "KASA_HOST", "KASA_WEB_PASSWORD"):
        monkeypatch.delenv(k, raising=False)
    f = tmp_path / "c.toml"
    f.write_text('[server]\npassword="x"\n[account]\nusername="a"\npassword="b"\n[[device]]\nid="p"\nhost="h"\nname="ignored"\n')
    c = config_mod.load(f)
    assert c.password == "x" and c.accounts == [Account("default", "a", "b")] and c.devices[0].account == "default"
    f.write_text('[[account]]\nusername="a"\npassword="b"\n[[account]]\nname="two"\nusername="c"\npassword="d"\n'
                 '[[device]]\nid="p"\nhost="h"\npassword="own"\n')
    c = config_mod.load(f)
    assert [a.name for a in c.accounts] == ["default", "two"] and c.account("two").password == "d"
    assert c.account("device:p") == Account("device:p", "a", "own")
    f.write_text('[[account]]\nname="x"\n[[account]]\nname="x"\n')
    with pytest.raises(ValueError, match="duplicate"):
        config_mod.load(f)
    assert "hunter" not in repr(Account("a", "b", "hunter"))


# ------------------------------------------------------------------ managing plugs


def test_add_rename_remove_restore(heater, fan, tmp_path):
    (hp, hport), (_, fport) = heater, fan
    cfg = make_cfg(tmp_path, devices=[DeviceConfig("plug", "127.0.0.1", hport, account="default")])
    with TestClient(create_app(cfg)) as c:
        until(lambda: c.get("/api/devices/plug").json()["status"] == "online")
        assert c.get("/api/devices/plug").json()["name"] == "Heater"
        assert add(c, hport).status_code == 409  # already there
        r = add(c, fport)
        assert r.status_code == 201, r.text
        fan_id = r.json()["id"]
        assert r.json()["name"] == "Fan" and len(c.get("/api/devices").json()) == 2

        # a local name wins, and leaves the plug alone; null follows the TP-Link name again
        assert c.patch(f"/api/devices/{fan_id}", json={"name": "Bedroom fan"}).json()["name"] == "Bedroom fan"
        assert c.patch(f"/api/devices/{fan_id}", json={"name": None}).json()["name"] == "Fan"
        hp.state["nickname"] = "Space heater"  # renamed in the Kasa app
        until(lambda: c.get("/api/devices/plug").json()["name"] == "Space heater")
        # pointing one plug at another's address is refused
        assert c.patch("/api/devices/plug", json={"port": fport}).status_code == 409

        until(lambda: c.get("/api/energy?device=plug").json()["wh"] > 0)
        assert c.delete("/api/devices/plug").status_code == 200
        assert c.get("/api/devices/plug").status_code == 404
        assert [d["id"] for d in c.get("/api/energy").json()["devices"]] == [fan_id]

    with TestClient(create_app(cfg)) as c:  # still listed in the config, but stays removed
        assert [d["id"] for d in c.get("/api/devices").json()] == [fan_id]
        assert add(c, hport).json()["id"] == "plug"  # same plug, same history
        assert "removed" in [e["kind"] for e in c.get("/api/devices/plug/events").json()]
        assert {e["name"] for e in c.get("/api/events").json()} == {"Space heater", "Fan"}


def test_known_plug_at_new_address_is_updated(heater, tmp_path):
    plug, port = heater
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        first = add(c, port).json()
        with serve(plug) as port2:
            moved = add(c, port2).json()
            assert (moved["id"], moved["port"]) == (first["id"], port2)
            assert len(c.get("/api/devices").json()) == 1


def test_different_plug_at_known_address_is_not_used(heater, tmp_path):
    _, port = heater
    store = Store(tmp_path / "t.db")
    store.save_device({"id": "x", "mac": "B8FBB30000FF", "host": "127.0.0.1", "port": port, "account": "default",
                       "name_override": None, "added_ts": 1, "removed_ts": None})
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        d = until(lambda: (d := c.get("/api/devices/x").json())["status"] == "offline" and d)
        assert "different plug" in d["error"].lower()
        assert c.post("/api/devices/x/power", json={"on": False}).status_code == 504
    assert heater[0].on is True


def test_rejected_add_tries_once_and_saves_nothing(heater, tmp_path):
    plug, port = heater
    cfg = make_cfg(tmp_path, accounts=[Account("default", USER, "wrong"), Account("other", USER, PW)])
    with TestClient(create_app(cfg)) as c:
        r = add(c, port)
        assert r.status_code == 401 and "attempts left" in r.json()["detail"]
        time.sleep(1)
        assert plug.failed == 1 and c.get("/api/devices").json() == []
        assert add(c, port, account="nope").status_code == 400
        assert c.get("/api/accounts").json() == ["default", "other"]
        assert add(c, port, account="other").status_code == 201
        assert add(c, 80, account="other").status_code in (409, 504)
        assert c.post("/api/devices", json={"host": "evil/x?"}).status_code == 400


def test_missing_account_makes_no_login(heater, tmp_path):
    plug, port = heater
    cfg = make_cfg(tmp_path, devices=[DeviceConfig("plug", "127.0.0.1", port, account="gone")])
    with TestClient(create_app(cfg)) as c:
        d = until(lambda: (d := c.get("/api/devices/plug").json())["status"] == "auth_failed" and d)
        assert "gone" in d["error"] and plug.failed == 0 and not plug.sessions


def test_scan(heater, tmp_path):
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        r = c.post("/api/scan", json={"subnet": "127.0.0.1/32", "port": heater[1]}).json()
        assert [(f["host"], f["mac"], f["id"]) for f in r["found"]] == [("127.0.0.1", "B8FBB3000001", None)]
        for bad in ("8.8.8.0/24", "10.0.0.0/8", "junk"):
            assert c.post("/api/scan", json={"subnet": bad}).status_code == 400
    assert heater[0].failed == 0
    assert scan.parse_subnet("10.0.0.0/22").num_addresses == 1024


# ------------------------------------------------------------------ overview, saved data


def test_overview_energy_and_offline(heater, fan, tmp_path):
    (hp, hport), (fp, _) = heater, fan
    hp.price = {"type": "constant", "constant_price": 160}
    first = TODAY.replace(day=1)
    days = [first + timedelta(days=i) for i in range(TODAY.day)]
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        hid = add(c, hport).json()["id"]
        with serve(fp) as tmp_port:
            fid = add(c, tmp_port).json()["id"]
            until(lambda: all(d["wh"] > 0 and d["rate"] for d in c.get("/api/energy").json()["devices"]))
            until(lambda: c.get("/api/overview?hours=0.1").json()["online"] == 2)
            assert c.get(f"/api/devices/{fid}/settings").json()["get_led_info"]
            hp.on = False
            until(lambda: c.get("/api/overview").json()["on"] == 1)
        until(lambda: c.get("/api/overview").json()["behind"] == [fid], 30)

        o = c.get("/api/overview?hours=0.1").json()
        heater_wh, fan_wh = (sum(p.day_wh(d) for d in days) for p in (hp, fp))
        assert o["online"] == 1 and o["on"] == 0 and o["power_w"] == 0
        assert o["month"]["wh"] == pytest.approx(heater_wh + fan_wh, abs=150)  # offline plug still counted
        assert o["month"]["cost"] == pytest.approx(heater_wh * .00016 + fan_wh * .00015, abs=.03)
        assert set(o["devices"]) == {hid, fid}
        until(lambda: c.get("/api/overview?hours=0.1").json()["points"])
        # offline: settings and energy come from the saved copy
        s = c.get(f"/api/devices/{fid}/settings").json()
        assert s["saved_at"] and s["get_led_info"]
        assert c.get(f"/api/energy?device={fid}").json()["wh"] == pytest.approx(fan_wh, abs=150)
        assert c.get(f"/api/devices/{fid}/energy-history?period=month").json()["data"][0] == fp.day_wh(first)
        assert f'kasa_up{{device="{fid}"}} 0' in c.get("/metrics").text

        rows = c.get("/api/energy.csv").text.splitlines()
        assert rows[0].startswith("day,plug,name,kwh") and len(rows) >= 2 * len(days) - 1
        assert c.get("/api/energy?from=2026-02-02&to=2026-01-01").status_code == 400
        assert c.get("/api/energy?device=nope").status_code == 404


def test_price_endpoints(heater, tmp_path):
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        i = add(c, heater[1]).json()["id"]
        until(lambda: c.get("/api/prices").json()["devices"][i]["source"] == "kasa")
        p = c.put("/api/prices", json={"rate": 0.2, "start": "all", "currency": "€"}).json()
        assert p["currency"] == "€" and (p["devices"][i]["rate"], p["devices"][i]["source"]) == (0.2, "all")
        assert c.put(f"/api/devices/{i}/price", json={"rate": 0.3}).json()["devices"][i]["source"] == "plug"
        # currency alone must not touch the price
        assert c.put("/api/prices", json={"currency": "$"}).json()["devices"][i]["rate"] == 0.3
        assert c.delete(f"/api/devices/{i}/price").json()["devices"][i]["rate"] == 0.2
        assert c.put("/api/prices", json={"rate": None, "start": "all"}).json()["devices"][i]["source"] == "kasa"
        assert c.put("/api/prices", json={"rate": -1}).status_code == 422
        assert c.put("/api/prices", json={"rate": 1, "start": "soon"}).status_code == 400


@pytest.fixture
def db(tmp_path):
    return Store(tmp_path / "e.db")


def test_saved_energy_is_never_lowered(db):
    db.save_energy("p", daily={"2026-03-01": 500}, hourly={3600: 40}, monthly={"2026-03": 900})
    db.save_energy("p", daily={"2026-03-01": 0, "2026-03-02": 7}, hourly={3600: 0}, monthly={"2026-03": 10})
    assert [r["wh"] for r in db.daily("p", "2026-03-01", "2026-03-31")] == [500, 7]
    assert db.hourly("p", 0, 7200) == {3600: 40} and db.monthly("p", "2026-01", "2026-12") == {"2026-03": 900}


def test_price_changes_and_order(db):
    db.save_energy("a", daily={f"2026-03-{n:02d}": 1000 for n in range(1, 11)})
    db.save_energy("b", daily={"2026-03-01": 1000})
    span = date(2026, 3, 1), date(2026, 3, 31)
    r = energy.report(db, ["a", "b"], *span)
    assert r["cost"] is None and not r["cost_complete"]
    energy.save_plug_price(db, "a", {"type": "constant", "constant_price": 100})
    r = energy.report(db, ["a", "b"], *span)
    assert r["cost"] == pytest.approx(1.0) and not r["cost_complete"]  # b has no price
    db.set_price(ALL, 0.2, "2026-03-06")  # a: 5 days at .1, 5 at .2
    assert energy.report(db, ["a"], *span)["cost"] == pytest.approx(1.5)
    db.set_price("a", 1.0, "2026-03-10")
    assert energy.report(db, ["a"], *span)["cost"] == pytest.approx(0.5 + 0.8 + 1.0)
    db.set_price("a", None, "2026-03-10")
    assert energy.report(db, ["a"], *span)["cost"] == pytest.approx(1.5)
    db.set_price("a", 0.5, BEGINNING)
    assert energy.report(db, ["a"], *span)["cost"] == pytest.approx(5.0)


def test_kasa_price_history(db):
    energy.save_plug_price(db, "a", {"type": "constant", "constant_price": 0})
    energy.save_plug_price(db, "a", {"type": "constant", "constant_price": 160})
    assert db.prices("a", "plug") == [(BEGINNING, 0.16)]
    energy.save_plug_price(db, "a", {"type": "constant", "constant_price": 170})
    energy.save_plug_price(db, "a", {"error": -1})
    assert db.prices("a", "plug") == [(BEGINNING, 0.16), (TODAY.isoformat(), 0.17)]


def test_monthly_totals_fill_gaps_without_double_counting(db):
    db.set_price(ALL, 1, BEGINNING)
    db.save_energy("a", monthly={"2025-01": 9000, "2025-02": 5010, "2025-03": 4000},
                   daily={"2025-02-01": 5000, "2025-03-31": 1000})
    r = energy.report(db, ["a"], date(2025, 1, 1), date(2025, 12, 31))
    assert r["unit"] == "month" and r["wh"] == 9000 + 5000 + 4000 and r["cost"] == pytest.approx(18)
    assert [s["wh"] for s in r["series"][:4]] == [9000, 5000, 4000, 0]
    # a partial month can only use daily detail
    assert energy.report(db, ["a"], date(2025, 3, 15), date(2025, 3, 31))["wh"] == 1000


def test_report_never_shows_the_future(db):
    db.set_price(ALL, 1, BEGINNING)
    db.save_energy("a", daily={TODAY.isoformat(): 2000})
    r = energy.report(db, ["a"], TODAY - timedelta(days=9), TODAY + timedelta(days=30))
    assert r["to"] == TODAY.isoformat() and len(r["series"]) == 10
    assert r["days"] == 1 and r["avg_day_cost"] == pytest.approx(2)  # averaged from first use
    assert energy.report(db, ["a"], TODAY, TODAY)["unit"] == "hour"


def test_energy_between_matches_plain_integration(db):
    now = time.time()
    pts = [(0, 100), (5, 120), (10, None), (15, 80), (20, 60), (900, 60), (905, 70)]
    for dt, w in pts:
        db.add_sample("p", {"ts": now + dt, "power_w": w})
    want = sum((p0 + p1) / 2 * (t1 - t0) / 3600 for (t0, p0), (t1, p1) in zip(pts, pts[1:])
               if None not in (p0, p1) and t1 - t0 <= 300)
    assert db.energy_between("p", now - 1, now + 1000) == pytest.approx(want, rel=1e-4)
    assert db.energy_between("none", 0, now) == 0


def test_prune_keeps_activity(db):
    old = time.time() - 400 * 86400
    db.add_sample("p", {"ts": old, "power_w": 1})
    db._write("INSERT INTO events VALUES ('p', ?, 'on', '')", (old,))
    assert db.prune(90) == 1 and len(db.events("p")) == 1


# ------------------------------------------------------------------ login


def test_login(tmp_path):
    cfg = make_cfg(tmp_path, password="open sesame", token="tok")
    with TestClient(create_app(cfg)) as c:
        assert c.get("/api/session").json() == {"login_required": True, "logged_in": False}
        for path in ("/api/devices", "/api/overview", "/api/energy", "/api/events", "/api/prices", "/api/accounts",
                     "/api/stream", "/metrics", "/docs", "/openapi.json"):  # fmt: skip
            assert c.get(path).status_code == 401, path
        assert c.get("/").status_code == 200 and c.get("/static/app.js").status_code == 200
        assert c.get("/static/..%2fserver.py").status_code == 404
        assert c.get("/api/health").json() == {"ok": True}
        assert c.get("/metrics", headers={"Authorization": "Bearer tok"}).status_code == 200
        assert c.get("/api/devices", headers={"Authorization": "Bearer open sesame"}).status_code == 401
        assert c.post("/api/login", json={"password": "nope"}).status_code == 401
        r = c.post("/api/login", json={"password": "open sesame"})
        assert r.status_code == 200 and "HttpOnly" in r.headers["set-cookie"] and "strict" in r.headers["set-cookie"].lower()
        assert c.get("/api/devices").status_code == 200 and c.get("/docs").status_code == 200
        cookie = c.cookies["kasa_session"]
        c.post("/api/logout")
        assert c.get("/api/devices").status_code == 401
        exp, sig = cookie.split(".")
        assert c.get("/api/devices", headers={"Cookie": f"kasa_session={int(exp) + 1}.{sig}"}).status_code == 401
    with TestClient(create_app(cfg)) as c:  # survives a restart
        assert c.get("/api/devices", headers={"Cookie": f"kasa_session={cookie}"}).status_code == 200
    cfg.password = "changed"  # but not a password change
    with TestClient(create_app(cfg)) as c:
        assert c.get("/api/devices", headers={"Cookie": f"kasa_session={cookie}"}).status_code == 401


def test_login_throttle(tmp_path):
    with TestClient(create_app(make_cfg(tmp_path, password="pw"))) as c:
        assert [c.post("/api/login", json={"password": "x"}).status_code for _ in range(6)] == [401] * 5 + [429]
        assert c.post("/api/login", json={"password": "pw"}).status_code == 429


def test_refuses_to_listen_openly_without_password():
    with pytest.raises(SystemExit, match="Refusing"):
        check_exposure(Config(bind="0.0.0.0"))
    assert check_exposure(Config(bind="127.0.0.1"))
    assert check_exposure(Config(bind="0.0.0.0", password="x")) is None
    assert check_exposure(Config(bind="0.0.0.0", token="x")) is None


# ------------------------------------------------------------------ ask before turning off


def test_confirm_off(heater, tmp_path, monkeypatch):
    plug, port = heater
    cfg = make_cfg(tmp_path)
    with TestClient(create_app(cfg)) as c:
        base = f"/api/devices/{add(c, port).json()['id']}"
        assert c.get(base).json()["confirm_off"] is False
        assert c.post(base + "/power", json={"on": False}).status_code == 200  # ordinary plugs never ask
        assert c.patch(base, json={"confirm_off": True}).json()["confirm_off"] is True
        assert c.post(base + "/power", json={"on": True}).status_code == 200  # turning on never asks
        off = {
            "/power": {"on": False}, "/toggle": None, "/reboot": None,
            "/countdown": {"seconds": 60, "on": False}, "/schedules": {"minute_of_day": 1, "on": False},
        }  # fmt: skip
        for path, body in off.items():
            r = c.post(base + path, json=body)
            assert r.status_code == 409 and r.json()["detail"]["code"] == "confirm_off", path
        assert c.put(base + "/auto-off", json={"enable": True}).status_code == 409
        assert plug.on and not plug.state["countdown"] and not plug.state["schedules"] and not plug.state["auto_off"]["enable"]
        assert c.put(base + "/auto-off", json={"enable": False}).status_code == 200
        assert c.post(base + "/countdown", json={"seconds": 60, "on": True}).status_code == 200
        assert c.post(base + "/power?confirm=true", json={"on": False}).status_code == 200 and not plug.on
        assert c.post(base + "/toggle").json() == {"on": True}  # off -> on needs no yes
        assert c.patch(base, json={"name": "Server"}).json()["confirm_off"] is True
    with TestClient(create_app(cfg)) as c:  # remembered
        assert c.get(base).json()["confirm_off"] is True

    from kasadeluxe import cli
    monkeypatch.setattr(cli.config_mod, "load", lambda _=None: cfg)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    with pytest.raises(SystemExit, match="--yes"):
        cli.main(["off"])
    assert plug.on
    cli.main(["--yes", "off"])
    assert not plug.on


def test_older_database_is_upgraded(tmp_path):
    import sqlite3
    db = sqlite3.connect(tmp_path / "old.db")
    db.execute("CREATE TABLE devices (id TEXT PRIMARY KEY, mac TEXT NOT NULL DEFAULT '', host TEXT NOT NULL, "
               "port INTEGER NOT NULL DEFAULT 80, account TEXT NOT NULL, name_override TEXT, added_ts REAL NOT NULL, removed_ts REAL)")
    db.execute("INSERT INTO devices VALUES ('plug','','h',80,'default',NULL,1,NULL)")
    db.commit()
    db.close()
    assert Store(tmp_path / "old.db").device("plug")["confirm_off"] == 0
