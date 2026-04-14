# Next Steps — Irrigation Server

Prioritized backlog of features and production improvements.

---

## Functionality

### 1. Push notifications (Telegram / ntfy.sh)
Alert when watering starts/stops, watchdog fires, or ESP goes unreachable.
`ntfy.sh` requires zero infra — single HTTP POST, works cross-platform over Cloudflare tunnel.
**Status**: `app/notify.py` implemented. Set `NTFY_TOPIC` in `.env.public` to activate.

### 2. `/health` endpoint
`GET /health` → `{"ok": true, "esp_reachable": bool, "db_ok": bool, "uptime_s": int}`
Enables external uptime monitors (UptimeRobot, Better Stack free tier) to alert on service death.
**Status**: Implemented in `main.py`.

### 3. Log rotation
`logs/irrigation.log` grows unbounded. Switch from `basicConfig` to `RotatingFileHandler`
(10 MB × 3 backups). Prevents disk fill on Jetson.
**Status**: Implemented in `main.py` lifespan setup.

### 4. History charts on dashboard
Chart.js via CDN (no build step). Use existing `/api/history` data.
Show: duration over time, ET₀ trend, rain vs watered sessions.
**Effort**: ~50 lines JS in dashboard.html.

### 5. Mobile PWA
Add `manifest.json` + service worker to `dashboard.html`.
Users can "Add to Home Screen" — no App Store needed.
Pairs with Web Push API for browser notifications.

### 6. Soil moisture sensor integration
Capacitive sensor on ESP → new `/api/sensor` endpoint.
Factor real reading into `compute_duration()` instead of purely ET model estimates.

### 7. Multi-zone support
Abstract ESP client to support multiple relay channels (`/api/water?zone=2`).
Scheduler and ET model would need per-zone state.
ESP side: multiple GPIO pins.

---

## Production / Reliability

### 8. Database backups
Cron on Jetson: `rsync data/irrigation.db mac:/backups/`
Or: `/api/backup` endpoint that streams the SQLite file, scheduled from Mac via deploy script.

### 9. Rate limiting
`slowapi` (one import, wraps FastAPI) on `/api/water` and `/api/water/force`.
Prevents accidental request loops or external abuse through the tunnel.

### 10. Pydantic models on POST endpoints
`/api/settings` accepts raw JSON with no validation.
A `SettingsUpdate` Pydantic model gives type coercion, bounds checking, and free OpenAPI docs.

### 11. Open-Meteo rate-limit backoff
On HTTP 429, back off exponentially before retrying.
Currently 3 retries with fixed delays — burns time on rate-limit responses.

---

## Security (if tunnel stays public-facing)

### 12. TOTP / time-limited tokens
Basic Auth over Cloudflare is fine for low-traffic personal use.
For proper sessions: `itsdangerous` signed cookies — login page sets cookie, no password per-request.

### 13. Audit log
Record source IP on every force-water, settings change, skip toggle.
`log_event` just needs a `source_ip` column in the DB.

---

## ESP / Hardware

### 14. OTA firmware updates
ESP-IDF `esp_https_ota`. Host `.bin` on Jetson, trigger via `/api/firmware` endpoint.
Eliminates USB reflashing.

### 15. Flow meter
YF-S201 pulse counter on ESP → actual liters dispensed per session.
`record_irrigation()` already exists — just needs a `volume_l` field.

### 16. Flow rate per-zone calibration
`FLOW_RATE_MM_PER_S` in `et_model.py` is a global constant.
Expose it as a persisted setting so it can be tuned without code changes.

---

## Quick Wins Reference (< 1 hour each)

| Item | Effort | Value |
|------|--------|-------|
| `/health` endpoint | 10 lines | High — enables uptime monitors |
| Log rotation | 5 lines | High — prevents disk fill |
| ntfy notifications | 30 lines | High — real-time awareness |
| Rate limiting (`slowapi`) | 5 lines | Medium — security hardening |
| Pydantic settings model | 20 lines | Medium — validation + docs |
| History chart (Chart.js) | 50 lines JS | High — UX |