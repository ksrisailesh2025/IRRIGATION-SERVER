# irrigation-server — Handoff Context

Current-state reference for developers and future agents.
All work lives in `irrigation-server/`. `irrigation-server-codex` is a separate experimental branch; do not merge from it without review.

---

## Repository Layout

```
irrigation-server/
├── app/
│   ├── main.py              FastAPI app — routes, auth middleware, lifespan
│   ├── config.py            Static constants (ESP URL, lat/lon, limits)
│   ├── settings.py          Persisted JSON settings (schedule, watchdog flag)
│   ├── security.py          Optional HTTP Basic Auth via env vars
│   ├── weather.py           Open-Meteo API — current weather + 12h forecast
│   ├── engine.py            Watering duration calc + multi-signal rain-skip logic
│   ├── et_model.py          FAO Penman-Monteith soil moisture water-balance model
│   ├── esp_client.py        ESP8266 relay control — retry, watchdog, cooldown
│   ├── scheduler.py         APScheduler daily job — 5-stage irrigation pipeline
│   ├── db.py                SQLite event log (WAL mode, auto-migration)
│   ├── monitor.py           Linux system diagnostics (CPU, RAM, disk, thermal)
│   ├── notify.py            ntfy.sh push notifications (fire-and-forget)
│   └── templates/
│       ├── dashboard.html   React 18 dashboard — Simple/Expert modes
│       └── system.html      System diagnostics page (vanilla JS)
├── tests/
│   ├── test_cooldown.py     36 unit tests — cooldown semantics (all passing)
│   └── test_rain_logic.py   Rain-skip signal logic tests (all passing)
├── scripts/
│   ├── deploy.sh            rsync-based one-command Mac→Jetson deploy
│   └── start-quick-tunnel.sh  Quick Cloudflare tunnel (no account needed)
├── irrigation.service       systemd unit — uvicorn on port 8001
├── cloudflared-tunnel.service  systemd unit — named Cloudflare Tunnel
├── .env.public.example      Template for auth credentials + tunnel token
├── DEPLOY.md                Full deploy instructions (local LAN + tunnel)
├── DEPLOY_WORKFLOW.md       rsync vs git-push deploy comparison
├── NEXT_STEPS.md            Prioritized feature/improvement backlog
├── requirements.txt         fastapi uvicorn requests jinja2 apscheduler
└── data/                    Runtime state (gitignored)
    ├── irrigation.db        SQLite event log
    ├── settings.json        Persisted settings
    ├── soil_state.json      ET soil moisture state (auto-created)
    ├── .last_water          Cooldown timestamp (float, Unix epoch)
    └── .skip_next           Presence = next scheduled cycle is skipped
```

---

## Module Reference

### `app/config.py`
Static constants — edit before first deploy:
- `ESP_BASE_URL` — hardcoded IP of ESP8266 relay (e.g. `http://192.168.31.x`)
- `LAT`, `LON` — geographic coordinates for Open-Meteo
- `WATERING_HOUR` — default scheduled hour (overridden by settings.json)
- `MAX_DURATION` — hard cap on any watering cycle (300s)

---

### `app/settings.py`
Persisted settings in `data/settings.json`. Thread-safe, atomic writes.

Keys:
| Key | Default | Description |
|-----|---------|-------------|
| `watering_hour` | from config | Hour of daily scheduled cycle (0–23) |
| `watering_minute` | `0` | Minute of daily scheduled cycle (0–59) |
| `watchdog_enabled` | `true` | Arm/disarm the hardware safety watchdog |

Public API:
- `init_settings()` — load from disk at startup (called before scheduler starts)
- `get_settings()` → dict
- `update_settings(payload: dict)` → merged dict, written to disk

---

### `app/security.py`
Optional HTTP Basic Auth. No-op when env vars are absent.

Env vars: `DASHBOARD_USER`, `DASHBOARD_PASSWORD`

When both are set, every request goes through `auth_middleware` in `main.py`. Uses `hmac.compare_digest` — timing-safe. Returns HTTP 401 + `WWW-Authenticate` header on failure.

---

### `app/weather.py`
Open-Meteo REST API with in-memory cache (TTL: 600s).

`get_weather()` → `{temperature, windspeed, [stale, stale_age_s, error]}`

`get_forecast()` → list of 12 hourly dicts:
```python
{
  "time":        str,   # ISO hour
  "precip_mm":   float, # total precipitation
  "showers_mm":  float, # convective/shower component (localized rain signal)
  "precip_prob": int,   # precipitation probability %
  "weathercode": int,   # WMO code (80–82: showers, 95–99: thunderstorm)
}
```

On network failure: stale cache is returned. If no cache exists: `[]` for forecast, `{temperature: None}` for weather.

---

### `app/engine.py`
Two functions:

**`compute_duration(temp, soil_recommended_s=None)`**
Priority: ET-model recommendation → temperature lookup → 60s default. Capped at `MAX_DURATION`.

**`should_skip(forecast)`** → `(bool, reason_str)`
Multi-signal rain-risk assessment. Signals checked in order of severity:
1. Thunderstorm code in any hour (WMO 95–99) → skip
2. Total precip ≥ 5mm → skip
3. Next 3h: ≥ 1mm AND ≥ 60% prob → skip (imminent rain)
4. Total ≥ 2mm AND max prob ≥ 50% → skip
5. Any hour prob ≥ 70% → skip (localized risk)
6. Convective shower ≥ 1mm/h AND ≥ 50% prob → skip
   OR shower weathercode AND ≥ 70% prob → skip

Thresholds are named constants at the top of `engine.py` — tunable without touching logic.

---

### `app/et_model.py`
FAO Penman-Monteith daily soil moisture water-balance model.

**Update rule (once per calendar day):**
```
moisture = clamp(moisture − ET₀ + rain, WILTING_POINT, FIELD_CAPACITY)
```

**ET₀ source priority:**
1. Open-Meteo daily `et0_fao_evapotranspiration` + `precipitation_sum`
2. Hargreaves-Samani (temp-based) fallback
3. Fixed 3.0 mm/day default

**Key constants (tune per site):**
| Constant | Default | Notes |
|----------|---------|-------|
| `FIELD_CAPACITY_MM` | 60.0 | Root-zone storage — loamy default |
| `WILTING_POINT_MM` | 8.0 | Absolute lower bound |
| `REFILL_THRESHOLD` | 0.50 | Irrigate when moisture < 50% of FC |
| `FLOW_RATE_MM_PER_S` | 0.033 | Calibrate to your hardware |

To calibrate `FLOW_RATE_MM_PER_S`: run relay 60s → measure L delivered → `L / (area_m2 × 1000) / 60`.

**Public API:**
- `get_soil_status(tmean, tmax, tmin)` → dict with `moisture_mm`, `moisture_pct`, `deficit_mm`, `should_irrigate`, `recommended_s`, `et0_mm`, `et_source`, `rain_today_mm`
- `record_irrigation(duration_s)` — updates moisture bucket; call after confirmed ESP start

State persisted to `data/soil_state.json`. Thread-safe.

**Caveat:** `record_irrigation()` uses commanded duration, not actual relay-on time. If the server crashes mid-cycle, startup_stop() clears the relay but the irrigation is not recorded — soil will be slightly overestimated until the next day's ET₀ corrects it.

---

### `app/esp_client.py`
ESP8266 relay control. All public functions are thread-safe.

**Cooldown semantics (critical — read carefully):**
- Cooldown is NOT set when watering starts
- Cooldown is set when watering ENDS:
  - Natural completion (watchdog fires after `duration + 30s`) → full 30-min cooldown
  - Manual stop, ≥ 80% elapsed → full 30-min cooldown (treated as done)
  - Manual stop, < 80% elapsed → 2-min cooldown (allow re-trigger soon)
  - No active cycle on stop → cooldown unchanged

**Watchdog (generation-safe):**
`_watchdog_seq` counter prevents stale timer callbacks. On fire: sends ESP stop, sets full cooldown, clears cycle state.

**Key constants:**
| Constant | Value | Meaning |
|----------|-------|---------|
| `COOLDOWN_SECONDS` | 1800 | Full 30-min cooldown after natural completion |
| `MIN_COOLDOWN_SECONDS` | 120 | 2-min cooldown after manual early stop |
| `COMPLETION_THRESHOLD` | 0.80 | Fraction of duration to count as "complete" |

**Public API:**
| Function | Description |
|----------|-------------|
| `start_watering(duration)` | Start with cooldown guard; returns `(resp, None)` or `(None, reason)` |
| `force_start_watering(duration)` | Bypass cooldown guard (Simple mode); same stop semantics |
| `stop_watering()` | Stop relay; applies proportional cooldown based on elapsed fraction |
| `set_duration(duration)` | Pre-set ESP timer before start |
| `get_status()` | ESP relay status + local `watering_state`, `cooldown`, `elapsed_s` |
| `startup_stop()` | Call on server start: restore cooldown from disk, send safety stop |
| `is_in_cooldown()` | Bool |
| `cooldown_remaining()` | Seconds remaining |
| `get_watchdog_enabled()` | Bool from settings |
| `sync_watchdog_setting()` | Cancel running watchdog if setting just disabled |

**Notifications (via `app/notify`):** fires on watchdog trigger (urgent) and persistent ESP failure after all retries (high).

---

### `app/scheduler.py`
APScheduler background job — daily cron at configured time.

**Pipeline (5 stages — all skips are logged):**
1. Manual skip flag (`data/.skip_next`) — consumed on read
2. Cooldown guard
3. Weather + forecast fetch (exception → skip with reason)
4. Rain skip check (`engine.should_skip`)
5. ET soil moisture check (`et_model.should_irrigate`)
6. Compute duration → `set_duration` → `start_watering` → `record_irrigation`

**Notifications:** fires on successful cycle start (default) and on ESP failure (high).

`reschedule()` — called after settings update; reschedules APScheduler job in-place, no restart needed.

---

### `app/db.py`
SQLite event log (`data/irrigation.db`, WAL mode). Auto-migrates new columns.

**`events` table schema:**
| Column | Type | Notes |
|--------|------|-------|
| `id` | INTEGER PK | |
| `ts` | TEXT | ISO timestamp |
| `trigger` | TEXT | `scheduler`, `manual`, `manual_force` |
| `temp` | REAL | °C at time of decision |
| `rain_mm` | REAL | Forecast 12h precip sum |
| `rain_prob` | REAL | Max forecast probability |
| `et0_mm` | REAL | ET₀ used for soil decision |
| `duration` | INTEGER | Commanded seconds (NULL if skipped) |
| `skipped` | INTEGER | 0/1 |
| `skip_reason` | TEXT | Human-readable reason |
| `esp_ok` | INTEGER | 0/1 — relay responded |

Public API: `init_db()`, `log_event(**kwargs)`, `get_history(limit=50)`

All DB errors are caught and logged — never raised to callers.

---

### `app/monitor.py`
Best-effort Linux system reader. Missing `/proc` files or non-Linux host → partial data, no exceptions.

**Public API:**
- `get_system_snapshot()` → CPU load averages, RAM, swap, disk (root + app dir), thermal zones, uptime, process RSS + threads
- `get_service_status(service="irrigation")` → systemd state via `systemctl show`
- `get_log_tail(lines=80)` → last N lines of `logs/irrigation.log` (cap: 200)

---

### `app/notify.py`
Fire-and-forget push notifications via [ntfy.sh](https://ntfy.sh).

Activated by setting `NTFY_TOPIC` in `.env.public`. Silent no-op when unset.

```python
from app.notify import notify
notify("Title", "Body text", priority="default", tags=["droplet"])
```

Runs in a daemon thread — never blocks ESP commands or scheduler. Priority levels: `min | low | default | high | urgent`. Tags map to emoji in the ntfy app.

**To activate:** set `NTFY_TOPIC=irrigation-<yourname>` in `.env.public`, install the ntfy app, subscribe to the same topic.

**Notification events:**
| Event | Priority | Trigger location |
|-------|----------|-----------------|
| Watering started (scheduled) | default | `scheduler.py` |
| Scheduled watering failed (ESP) | high | `scheduler.py` |
| Watchdog fired (emergency stop) | urgent | `esp_client.py` |
| ESP unreachable after all retries | high | `esp_client.py` |

---

### `app/main.py`
FastAPI application. All routes are auth-gated when `DASHBOARD_USER`/`DASHBOARD_PASSWORD` are set.

**Lifespan order:** `init_db` → `init_settings` → `startup_stop` → `start_scheduler`

**Internal helper:** `_weather_context()` — single call that fetches weather + forecast + soil + duration; used by `/api/decision`, `/api/water`, `/api/water/force` to avoid duplication.

**Logging:** `RotatingFileHandler` — 10 MB per file, 3 backups (30 MB cap). Prevents disk fill on Jetson.

---

## API Reference

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/` | Redirect → `/dashboard` |
| `GET` | `/dashboard` | React dashboard (Simple/Expert mode) |
| `GET` | `/system` | System diagnostics page |
| `GET` | `/health` | Liveness probe: `{ok, uptime_s, esp_reachable, db_ok, cooldown, watchdog}` |
| `GET` | `/api/weather` | Current weather (cached, stale-safe) |
| `GET` | `/api/forecast` | 12h hourly forecast (precip, showers, prob, weathercode) |
| `GET` | `/api/decision` | Full watering decision: temp, duration, skip, rain, cooldown, soil, watchdog |
| `GET` | `/api/soil` | Soil moisture status (ET₀, deficit, should_irrigate) |
| `GET` | `/api/water` | Manual smart start (respects cooldown + rain checks) |
| `GET` | `/api/water/force?duration=N` | Privileged force-start (bypasses all checks, duration clamped to [10, MAX_DURATION]) |
| `GET` | `/api/stop` | Stop watering (proportional cooldown applied) |
| `GET` | `/api/status` | ESP relay status + local watering_state, elapsed_s |
| `GET` | `/api/history?limit=50` | Watering event log |
| `GET` | `/api/skip` | Get skip flag state |
| `POST` | `/api/skip` | Toggle skip flag |
| `GET` | `/api/settings` | Get persisted settings |
| `POST` | `/api/settings` | Update settings → reschedule + sync watchdog |
| `GET` | `/api/system` | System snapshot + service status |
| `GET` | `/api/logs?lines=N` | Log tail (N ≤ 200) |

---

## Deployment

**Server:** Jetson at `192.168.31.x`, user `sama`, service `irrigation`, port `8001`.

**One-command deploy from Mac:**
```bash
./scripts/deploy.sh          # rsync + restart + log tail
```
See `DEPLOY_WORKFLOW.md` for the git-push-deploy alternative.

**Remote access (Cloudflare Tunnel):**
- Quick tunnel (no account): `./scripts/start-quick-tunnel.sh`
- Named tunnel (permanent URL): `cloudflared-tunnel.service` + `CLOUDFLARED_TUNNEL_TOKEN` in `.env.public`

**Auth:** set `DASHBOARD_USER` + `DASHBOARD_PASSWORD` in `.env.public`, add `EnvironmentFile` to `irrigation.service` (see `DEPLOY.md` section 9).

**Push notifications:** add `NTFY_TOPIC=irrigation-xyz` to `.env.public`.

---

## Known Caveats

- **Skip flag timing:** `data/.skip_next` is deleted by the scheduler on the next run whether or not it fired. Set it just before the scheduled time to reliably skip exactly one cycle.
- **`record_irrigation()` timing:** called after relay start succeeds, not after cycle completes. Crash mid-cycle → soil moisture slightly overestimated until next day's ET₀ corrects it.
- **Cooldown on restart:** if server restarts mid-cycle, `startup_stop()` clears the relay but the in-progress watchdog is lost. The cooldown file is restored from disk, so the 30-min window is honoured.
- **ET model cold start:** initialises at 65% of field capacity on first run. Consider running `record_irrigation(0)` or seeding `data/soil_state.json` manually if soil is already dry.
- **`get_settings()` inside esp_client:** imported inside function bodies (not at module top) to avoid a circular import at load time (`esp_client` ← `settings` ← potentially `esp_client`). This is intentional.

---

## Tests

Run: `python3 -m pytest tests/ -v`

| File | Cases | Coverage |
|------|-------|---------|
| `tests/test_cooldown.py` | 11 | Cooldown state machine: natural vs early stop, force-start, watchdog, `get_status` fields |
| `tests/test_rain_logic.py` | 25 | All 6 rain-skip signals, edge cases, reason strings |
