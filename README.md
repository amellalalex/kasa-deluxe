# python-kasa-deluxe

Local control, energy logging and a web dashboard for the Kasa **KP125M** smart plug
(and other TP-Link plugs that only speak the newer **TPAP** login), without the cloud
and without the Kasa app.

Stock `python-kasa` can't log in to a KP125M on firmware 1.4.x. That firmware dropped
the KLAP/AES handshakes and only accepts TPAP (a SPAKE2+ password exchange). This
project has its own TPAP client and puts a server around it:

- **Several plugs:** an overview of every plug with combined power, cost and activity, and a
  page for each one. Add plugs by scanning your network or by IP address, rename and
  remove them in the app, and use more than one TP-Link account.
- **Energy and cost:** what each plug and all of them together used and cost, for this month
  or any date range. Uses the price from the Kasa app, or one you set.
- **Control:** on, off, toggle, a countdown timer, schedules, nickname, LED mode,
  auto-off, overload cutoff, power-on behaviour and reboot.
- **Live readings:** power (W), voltage, current, today's and this month's energy,
  runtime and Wi-Fi RSSI, polled every few seconds and pushed to the browser over
  server-sent events.
- **History:** every reading goes into SQLite. You get charts from 15 minutes to
  30 days and a CSV export. The plug's own hourly, daily and monthly energy counters are
  copied into the database and kept for good, as the plug forgets hourly data in about a week.
- **API:** a REST API with OpenAPI docs at `/docs`, an SSE stream at `/api/stream`
  and Prometheus metrics at `/metrics`. A `/raw` endpoint lets you call any SMART
  method the plug supports.
- **Safety:** if the plug rejects the password, polling stops instead of retrying.
  A few bad attempts lock the plug, so this matters. Login is also refused before
  any password is sent if the plug reports a different owner account.
- **Simulator:** a fake KP125M that speaks TPAP, so you can develop and test without
  the hardware.

## Setup

```bash
python -m venv .venv
.venv/Scripts/pip install -e .[dev]        # Windows; use .venv/bin/pip elsewhere
cp config.example.toml config.toml        # then edit it
```

In `config.toml`, put in **your TP-Link (Kasa app) account email and password**, and a
`password` for the web page. Start the server and add your plugs in the app. The KP125M checks them locally against the account it was set up with.
Credentials can also come from `KASA_USERNAME` and `KASA_PASSWORD`.

The machine running the server must be able to reach the plug on TCP port 80. That
usually means the same LAN or VLAN. Give the plug a DHCP reservation so its IP doesn't
change.

```bash
kasadeluxe serve                        # http://127.0.0.1:8125

kasadeluxe --host 192.168.1.50 discover # no password needed; shows TPAP params + owner hash
kasadeluxe info                         # first plug; choose another with --device <id>
kasadeluxe power
kasadeluxe off
kasadeluxe raw get_wireless_scan_info
```

The server refuses to listen on your network (`bind = "0.0.0.0"`) until `password` is set.
The login lasts 30 days per browser, and changing the password signs everyone out. It
travels over plain HTTP: fine on a home network, but put an HTTPS reverse proxy in front
for anything beyond that. Scripts can use `token` instead.

### Names, prices and removing plugs

- A plug shows its TP-Link name unless you give it a different one for this app.
- **Ask before turning off** (in a plug's settings) is for things like a server. Turning it
  off, rebooting the plug, and adding an off timer, off schedule or auto-off then need a
  second yes. The API answers 409 until you add `?confirm=true`, and the command line asks or
  takes `--yes`. It can't stop the plug's own button, the Kasa app, other Matter apps, `/raw`,
  or timers and schedules already set.
- The price per kWh is the plug's own if you set one, else the price for all plugs, else the
  one in the Kasa app. You choose the date a new price applies from. Time-of-use pricing
  isn't supported.
- Removing a plug keeps its history, which returns if you add it again.
- `[[device]]` entries from older configs are imported once. After that, the app decides.
- Days follow the server's time zone, so set `TZ` if you run it in a container.

### Running it permanently

To run it permanently, use any process supervisor that runs `kasadeluxe serve` from
the project directory: a systemd unit, NSSM or Task Scheduler on Windows, or a
container. It uses very little memory and CPU. At the default 5-second poll, the
database grows by about 1.5 MB per day, and `keep_days` caps it.

## API

The full schema is at `http://host:8125/docs`. Get each `{id}` from `/api/devices`.

| Method | Path | |
|---|---|---|
| GET | `/api/devices`, `/api/devices/{id}` | status, last reading, device info |
| POST | `/api/devices` `{"host","port","account","name"}` · `/api/scan` `{"subnet"}` | add a plug · find plugs |
| PATCH/DELETE | `/api/devices/{id}` `{"name","host","account"}` | change or remove; `"name": null` follows TP-Link |
| GET | `/api/overview`, `/api/events` | all plugs together |
| GET | `/api/energy?from=2026-01-01&to=2026-01-31&device={id}` · `/api/energy.csv` | energy and cost; all plugs if no `device` |
| GET/PUT | `/api/prices` `{"rate","start","currency"}` · PUT/DELETE `/api/devices/{id}/price` | `start`: `today`, `all` or a date |
| POST | `/api/devices/{id}/power` `{"on": true}` · `/toggle` | relay |
| GET | `/api/devices/{id}/history?hours=24&points=300` | bucketed avg/peak W, V, A + Wh used |
| GET | `/api/devices/{id}/history.csv?hours=24` | raw samples |
| GET | `/api/devices/{id}/energy-history?period=day\|month\|year` | saved copy of the plug's counters |
| GET | `/api/devices/{id}/usage` | 7/30-day energy and runtime, price config |
| GET | `/api/devices/{id}/settings` | LED, auto-off, protection, timers, schedules, firmware, Matter code |
| PUT | `/led` `{"rule":"always\|night_mode\|never"}` · `/auto-off` `{"enable","delay_min"}` · `/protection` `{"enabled","threshold_w"}` · `/name` · `/default-state` | settings |
| POST/DELETE | `/countdown` `{"seconds","on"}` | one-shot timer |
| GET/POST | `/schedules` `{"minute_of_day","on","week_days"}` | `week_days` bitmask, bit0 = Sunday |
| PATCH/DELETE | `/schedules/{rule_id}` `{"enabled"}` | |
| POST | `/reboot`, `/reconnect` (optionally `{"username","password"}`), `/raw` `{"method","params"}` | |
| GET | `/api/stream` | SSE: `{"device","kind","data"}`; kinds `sample`, `status`, `summary`, `synced`, `prices`, `added`, `removed` |
| GET | `/metrics` | `kasa_power_watts`, `kasa_voltage_volts`, `kasa_relay_on`, `kasa_up`, ... |

## Matter

The KP125M is also a Matter device. Its pairing code is shown on the dashboard (from
`get_matter_setup_info`). With it you can add the plug to Home Assistant, Apple Home or
Google Home **in parallel** with this server, since Matter allows multiple controllers.
Over Matter the plug exposes on/off and basic electrical measurement. The local TPAP
API has more: on-board energy history, schedules, protection and LED settings. That's
why this project uses TPAP and doesn't act as a Matter controller itself.

## Development

```bash
.venv/Scripts/python -m pytest -q
.venv/Scripts/python -m kasadeluxe.simulator --port 9999 --username me@example.com --password secret
```

To use the simulator, add a plug at `127.0.0.1`, port `9999`, with the same credentials in
`config.toml`. Run several with different `--port`, `--mac` and `--nickname`. The simulator runs the device side of the
protocol with the same crypto module. That makes it good for testing the client logic
end to end, but it doesn't prove interoperability with real firmware.

### How TPAP works

1. `POST /` `{"method":"login","params":{"sub_method":"discover"}}` returns the
   supported PAKE types, the MAC and an MD5 of the owner's email.
2. `pake_register` sends the client random and the md5("admin") username. The plug
   returns its random, PBKDF2 salt and iterations, its SPAKE2+ share and the cipher
   suite, plus an optional `extra_crypt` telling the client how to hash the password
   first.
3. `pake_share` sends the client share and confirmation. The plug returns its own
   confirmation, a `stok` and a starting sequence number.
4. Requests then go to `POST /stok=<stok>/ds` as `seq (4 bytes BE) || AEAD(json)`,
   using AES-CCM or ChaCha20-Poly1305 with a key and nonce derived by HKDF from the
   SPAKE2+ shared secret.

## Credits and license

The TPAP handshake is based on work by ZeliardM in python-kasa
[PR #1592](https://github.com/python-kasa/python-kasa/pull/1592), with background from
[python-kasa#1590](https://github.com/python-kasa/python-kasa/issues/1590) and
[kasa-rs#20](https://github.com/cmackenzie1/kasa-rs/pull/20). python-kasa is
GPL-3.0, so this project is released under **GPL-3.0-or-later**.

This project isn't affiliated with TP-Link.
