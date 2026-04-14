# Irrigation System — Implementation Plan

## Current State (as of 2026-04-09)

### What is done
- ESP8266 exposes REST API (relay control, status)
- FastAPI on Jetson wraps ESP via `esp_client.py`
- Weather fetch from Open-Meteo (temp only)
- Temp → duration decision engine
- APScheduler daily cron at 06:00
- React dashboard (full UI, matrix rain, gauges, live log)
- Basic try/except on ESP calls (returns None on failure)
- File-based logging (basic)

### What is broken or missing
| Gap | Risk |
|---|---|
| No watchdog — relay stays ON if Jetson crashes mid-cycle | 🔴 Critical |
| No rain forecast check — waters during storms | 🔴 Critical |
| No retry backoff — silent failure on ESP timeouts | 🟠 High |
| No cooldown guard — back-to-back cycles possible | 🟠 High |
| No persistent log/SQLite — history lost on restart | 🟠 High |
| No systemd service file — server dies on reboot | 🟠 High |
| Dashboard has no backend history feed | 🟡 Medium |
| No fail-safe stop on server startup | 🟡 Medium |
| No manual skip toggle | 🟡 Medium |

---

## Architecture (locked)

```
ESP8266        → deterministic hardware controller
Jetson FastAPI → all intelligence, scheduling, decisions
React UI       → read + trigger only, zero business logic
```

---

## Phases

---

### Phase A — Reliability Layer
**Goal:** System can run unattended for days without flooding plants.

**Files changed:**
- `app/esp_client.py` — retry with exponential backoff, watchdog timer
- `app/scheduler.py` — cooldown guard, fail-safe stop on startup

**Deliverables:**
- Retry ESP calls up to 3x with 1s/2s/4s backoff
- Watchdog: auto-send stop after `MAX_DURATION + 30s` even if ESP ack lost
- Cooldown: reject new cycle if last one was <30 min ago
- On server startup: always send stop command to ESP (clears any stuck relay)

---

### Phase B — Rain Forecast + Smart Skip
**Goal:** Never water when rain is coming.

**Files changed:**
- `app/weather.py` — add `get_forecast()` using Open-Meteo hourly precipitation
- `app/engine.py` — add `should_skip(forecast)` logic
- `app/scheduler.py` — check forecast before triggering
- `app/main.py` — update `/api/decision` to include skip reason

**Deliverables:**
- Fetch next 12h hourly precipitation from Open-Meteo (same API, no key)
- Skip if total expected rain > 2mm
- `/api/decision` returns `{ temp, duration, skip, skip_reason }`
- Scheduler logs skip with reason

---

### Phase C — Persistent Logging (SQLite)
**Goal:** Every watering event survives restarts and is queryable.

**Files changed:**
- `app/db.py` (new) — SQLite schema + insert/query helpers
- `app/scheduler.py` — write event on every cycle
- `app/esp_client.py` — write event on manual trigger
- `app/main.py` — new `GET /api/history` endpoint

**Schema:**
```sql
events(
  id        INTEGER PRIMARY KEY,
  ts        TEXT,       -- ISO timestamp
  trigger   TEXT,       -- 'scheduler' | 'manual'
  temp      REAL,
  rain_mm   REAL,
  duration  INTEGER,
  skipped   INTEGER,    -- 0/1
  skip_reason TEXT,
  esp_ok    INTEGER     -- 0/1
)
```

**Deliverables:**
- Every cycle (run or skip) logged to SQLite
- `GET /api/history?limit=50` returns JSON array of events
- Dashboard history card reads this endpoint

---

### Phase D — Dashboard Upgrades
**Goal:** Dashboard reflects the new backend capabilities.

**Files changed:**
- `app/templates/dashboard.html` — 3 new sections

**Deliverables:**
- **History table card** — last 20 events from `/api/history` (ts, trigger, temp, duration, status)
- **Rain forecast card** — next 12h precipitation bar + skip status from `/api/decision`
- **Skip toggle** — POST `/api/skip` to force-skip next scheduled cycle
- `/api/decision` response includes rain data → dashboard shows it

---

### Phase E — Production Hardening
**Goal:** Server survives reboots, network blips, and operator mistakes.

**Files changed:**
- `irrigation.service` (new, repo root) — systemd unit file
- `app/esp_client.py` — hard cap MAX_DURATION at send time
- `app/main.py` — startup event sends stop to ESP

**Deliverables:**
- `irrigation.service` ready to `sudo cp + systemctl enable`
- `MAX_DURATION` enforced in `esp_client.set_duration()` — cannot be bypassed by API
- FastAPI `@app.on_event("startup")` sends stop to ESP silently
- README-style deploy instructions in `DEPLOY.md`

---

## Implementation Order

```
Phase A → Phase B → Phase C → Phase D → Phase E
  (reliability)  (smart skip)  (SQLite)  (UI)  (hardening)
```

Each phase leaves the system in a working, deployable state.

---

## File map after all phases

```
irrigation-server/
├── app/
│   ├── main.py          ← startup stop, /api/history, /api/skip, updated /api/decision
│   ├── config.py        ← unchanged
│   ├── weather.py       ← + get_forecast()
│   ├── engine.py        ← + should_skip()
│   ├── scheduler.py     ← + cooldown, rain skip, SQLite logging
│   ├── esp_client.py    ← + retry backoff, watchdog, hard cap
│   ├── db.py            ← NEW: SQLite helpers
│   └── templates/
│       └── dashboard.html ← + history table, rain card, skip toggle
├── irrigation.service   ← NEW: systemd unit
├── DEPLOY.md            ← NEW: deploy instructions
├── logs/
│   └── irrigation.log
├── data/
│   └── irrigation.db    ← NEW: SQLite (auto-created)
└── requirements.txt     ← unchanged
```
