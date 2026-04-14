import os
import time
import logging
import logging.handlers
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.requests import Request

from app.weather import get_weather, get_forecast
from app.engine import compute_duration, should_skip
from app.esp_client import (
    set_duration, start_watering, force_start_watering, stop_watering,
    get_status, startup_stop, is_in_cooldown, cooldown_remaining,
    get_watchdog_enabled, sync_watchdog_setting,
)
from app.config import MAX_DURATION
from app.scheduler import start_scheduler, reschedule
from app.db import init_db, log_event, get_history
from app.et_model import get_soil_status, record_irrigation
from app.settings import init_settings, get_settings, update_settings
from app.security import request_is_authorized, unauthorized_response
from app.monitor import get_system_snapshot, get_service_status, get_log_tail

# ── Logging setup ─────────────────────────────────────────────────────────────
os.makedirs("logs", exist_ok=True)
_log_handler = logging.handlers.RotatingFileHandler(
    "logs/irrigation.log",
    maxBytes=10 * 1024 * 1024,  # 10 MB per file
    backupCount=3,
)
_log_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s — %(message)s"))
logging.basicConfig(level=logging.INFO, handlers=[_log_handler])
logger = logging.getLogger(__name__)

_SERVER_START = time.time()


# ── Lifespan ──────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    init_settings()
    startup_stop()
    start_scheduler()
    logger.info("Server started")
    yield
    stop_watering()
    logger.info("Server shutdown")


app = FastAPI(lifespan=lifespan)
templates = Jinja2Templates(directory="app/templates")


# ── Auth middleware ───────────────────────────────────────────────────────────

@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    if not request_is_authorized(request):
        return unauthorized_response()
    return await call_next(request)


# ── Internal helpers ──────────────────────────────────────────────────────────

def _weather_context():
    """
    Fetch weather + forecast and compute the soil/duration context used by
    multiple endpoints. Returns a dict so callers can destructure what they need.
    """
    w    = get_weather()
    fc   = get_forecast()
    temp = w.get("temperature")
    soil = get_soil_status(
        tmean=temp,
        tmax=(temp + 5) if temp is not None else None,
        tmin=(temp - 5) if temp is not None else None,
    )
    duration = compute_duration(temp, soil_recommended_s=soil["recommended_s"])
    rain_mm  = round(sum(h["precip_mm"]  for h in fc), 2)
    rain_prob = max((h["precip_prob"] for h in fc), default=0)
    return {
        "w": w, "fc": fc, "temp": temp,
        "soil": soil, "duration": duration,
        "rain_mm": rain_mm, "rain_prob": rain_prob,
    }


# ── Pages ─────────────────────────────────────────────────────────────────────

@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(request: Request):
    return templates.TemplateResponse(request=request, name="dashboard.html")

@app.get("/system", response_class=HTMLResponse)
def system_page(request: Request):
    return templates.TemplateResponse(request=request, name="system.html")

@app.get("/")
def root():
    return RedirectResponse(url="/dashboard")


# ── Health check ──────────────────────────────────────────────────────────────

@app.get("/health")
def health():
    """
    Lightweight liveness + readiness probe.
    Suitable for UptimeRobot / Better Stack / curl cron checks.
    Returns HTTP 200 when the server is up; callers can inspect the JSON
    for deeper status without triggering alerts on every field.
    """
    db_ok = True
    try:
        get_history(limit=1)
    except Exception:
        db_ok = False

    esp_status = get_status()
    esp_ok = esp_status.get("relay") not in ("unreachable", "error")

    return {
        "ok":          True,
        "uptime_s":    int(time.time() - _SERVER_START),
        "esp_reachable": esp_ok,
        "db_ok":       db_ok,
        "cooldown":    is_in_cooldown(),
        "watchdog":    get_watchdog_enabled(),
    }


# ── Weather & decision ────────────────────────────────────────────────────────

@app.get("/api/weather")
def weather():
    return get_weather()

@app.get("/api/forecast")
def forecast():
    return get_forecast()

@app.get("/api/decision")
def decision():
    ctx        = _weather_context()
    skip, skip_reason = should_skip(ctx["fc"])
    weather_ok = ctx["temp"] is not None

    if not weather_ok and not skip:
        skip        = True
        skip_reason = f"weather unavailable ({ctx['w'].get('error', 'unknown')})"

    return {
        "temp":               ctx["temp"],
        "duration":           ctx["duration"],
        "skip":               skip,
        "skip_reason":        skip_reason,
        "rain_mm":            ctx["rain_mm"],
        "rain_prob":          ctx["rain_prob"],
        "cooldown":           is_in_cooldown(),
        "cooldown_remaining": cooldown_remaining(),
        "weather_ok":         weather_ok,
        "weather_stale":      ctx["w"].get("stale", False),
        "watchdog_enabled":   get_watchdog_enabled(),
        "soil":               ctx["soil"],
    }


# ── Settings ──────────────────────────────────────────────────────────────────

@app.get("/api/settings")
def settings_get():
    return get_settings()

@app.post("/api/settings")
async def settings_post(request: Request):
    payload = await request.json()
    updated = update_settings(payload)
    reschedule()
    sync_watchdog_setting()
    return updated


# ── Control ───────────────────────────────────────────────────────────────────

@app.get("/api/water")
def water():
    """
    Manual smart-start. Respects cooldown — if a cycle recently completed the
    relay needs time to rest. Use /api/water/force (Simple mode) to override.
    """
    ctx = _weather_context()

    if is_in_cooldown():
        return {
            "status":    "blocked",
            "reason":    "cooldown",
            "remaining": cooldown_remaining(),
        }

    set_duration(ctx["duration"])
    resp, err = start_watering(ctx["duration"])
    esp_ok = resp is not None and err is None

    if esp_ok:
        record_irrigation(ctx["duration"])

    log_event(
        trigger="manual",
        temp=ctx["temp"],
        rain_mm=ctx["rain_mm"],
        rain_prob=ctx["rain_prob"],
        et0_mm=ctx["soil"]["et0_mm"],
        duration=ctx["duration"],
        skipped=False,
        esp_ok=esp_ok,
    )

    if not esp_ok:
        return {"status": "error", "reason": err or "ESP unreachable"}

    return {
        "status":        "watering started",
        "duration":      ctx["duration"],
        "weather_ok":    ctx["temp"] is not None,
        "weather_stale": ctx["w"].get("stale", False),
    }


@app.get("/api/stop")
def stop():
    stop_watering()
    return {"status": "watering stopped"}


@app.get("/api/water/force")
def water_force(duration: int = 60):
    """
    Privileged direct-start used by Simple mode.
    Bypasses cooldown, rain, soil, and weather checks.
    Duration is clamped to [10, MAX_DURATION].
    Watchdog still arms (hardware safety is never bypassed).
    """
    safe_dur = max(10, min(int(duration), MAX_DURATION))
    ctx = _weather_context()

    set_duration(safe_dur)
    resp, err = force_start_watering(safe_dur)
    esp_ok = resp is not None and err is None

    if esp_ok:
        record_irrigation(safe_dur)

    log_event(
        trigger="manual_force",
        temp=ctx["temp"],
        rain_mm=ctx["rain_mm"],
        rain_prob=ctx["rain_prob"],
        duration=safe_dur,
        skipped=False,
        esp_ok=esp_ok,
    )

    if not esp_ok:
        return {"status": "error", "reason": err or "ESP unreachable"}

    return {
        "status":   "watering started",
        "duration": safe_dur,
        "force":    True,
    }


# ── Soil status ───────────────────────────────────────────────────────────────

@app.get("/api/soil")
def soil_status():
    w    = get_weather()
    temp = w.get("temperature")
    return get_soil_status(
        tmean=temp,
        tmax=(temp + 5) if temp is not None else None,
        tmin=(temp - 5) if temp is not None else None,
    )


# ── Skip toggle ───────────────────────────────────────────────────────────────

_SKIP_FLAG = os.path.join("data", ".skip_next")

@app.get("/api/skip")
def get_skip():
    return {"skip_next": os.path.exists(_SKIP_FLAG)}

@app.post("/api/skip")
def toggle_skip():
    if os.path.exists(_SKIP_FLAG):
        os.remove(_SKIP_FLAG)
        return {"skip_next": False, "message": "Skip cleared — next cycle will run normally"}
    os.makedirs("data", exist_ok=True)
    open(_SKIP_FLAG, "w").close()
    return {"skip_next": True, "message": "Next scheduled cycle will be skipped"}


# ── Status & history ──────────────────────────────────────────────────────────

@app.get("/api/status")
def status():
    return get_status()

@app.get("/api/history")
def history(limit: int = 50):
    return get_history(limit=limit)


# ── System diagnostics ────────────────────────────────────────────────────────

@app.get("/api/system")
def system_snapshot():
    return {
        "system":  get_system_snapshot(),
        "service": get_service_status(),
    }

@app.get("/api/logs")
def log_tail(lines: int = 80):
    return get_log_tail(lines=lines)
