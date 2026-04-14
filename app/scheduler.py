import logging
import os
from apscheduler.schedulers.background import BackgroundScheduler
from app.weather import get_weather, get_forecast
from app.engine import compute_duration, should_skip
from app.esp_client import set_duration, start_watering, is_in_cooldown
from app.db import log_event
from app.et_model import get_soil_status, record_irrigation, REFILL_THRESHOLD, FIELD_CAPACITY_MM
from app.settings import get_settings
from app.notify import notify

logger = logging.getLogger(__name__)

_SKIP_FLAG = os.path.join(os.path.dirname(__file__), "..", "data", ".skip_next")
_scheduler = None


def run_job():
    logger.info("Scheduler: watering job triggered")

    # 0. Manual skip toggle
    if os.path.exists(_SKIP_FLAG):
        try:
            os.remove(_SKIP_FLAG)
        except OSError:
            pass
        logger.info("Scheduler: skipping — manual skip toggle was set")
        log_event(trigger="scheduler", skipped=True, skip_reason="manual skip toggle")
        return

    # 1. Cooldown guard
    if is_in_cooldown():
        logger.info("Scheduler: skipping — cooldown active")
        log_event(trigger="scheduler", skipped=True, skip_reason="cooldown active")
        return

    # 2. Fetch weather + forecast
    try:
        weather  = get_weather()
        forecast = get_forecast()
    except Exception as e:
        logger.error(f"Scheduler: weather fetch failed — {e}")
        log_event(trigger="scheduler", skipped=True, skip_reason=f"weather error: {e}")
        return

    temp      = weather.get("temperature")
    rain_mm   = sum(h["precip_mm"]   for h in forecast)
    rain_prob = max(h["precip_prob"] for h in forecast) if forecast else 0

    # 3. Rain skip check
    skip, skip_reason = should_skip(forecast)
    if skip:
        logger.info(f"Scheduler: skipping — {skip_reason}")
        log_event(
            trigger="scheduler", temp=temp,
            rain_mm=rain_mm, rain_prob=rain_prob,
            skipped=True, skip_reason=skip_reason,
        )
        return

    # 4. ET-based soil moisture check
    soil = get_soil_status(
        tmean=temp,
        tmax=(temp + 5) if temp is not None else None,
        tmin=(temp - 5) if temp is not None else None,
    )
    if not soil["should_irrigate"]:
        reason = (
            f"soil moisture {soil['moisture_pct']}% "
            f"(threshold {int(REFILL_THRESHOLD * 100)}% of {FIELD_CAPACITY_MM}mm FC)"
        )
        logger.info(f"Scheduler: skipping — {reason}")
        log_event(
            trigger="scheduler", temp=temp,
            rain_mm=rain_mm, rain_prob=rain_prob,
            et0_mm=soil["et0_mm"],
            skipped=True, skip_reason=reason,
        )
        return

    # 5. Compute duration from ET deficit, fall back to temp-based
    duration = compute_duration(temp, soil_recommended_s=soil["recommended_s"])
    logger.info(
        f"Scheduler: temp={temp}\u00b0C soil={soil['moisture_pct']}% "
        f"deficit={soil['deficit_mm']}mm ET\u2080={soil['et0_mm']}mm/day "
        f"duration={duration}s \u2014 starting"
    )

    set_duration(duration)
    resp, err = start_watering(duration)

    esp_ok = resp is not None and err is None
    if esp_ok:
        record_irrigation(duration)

    log_event(
        trigger="scheduler", temp=temp,
        rain_mm=rain_mm, rain_prob=rain_prob,
        et0_mm=soil["et0_mm"],
        duration=duration, skipped=False,
        esp_ok=esp_ok,
    )

    if not esp_ok:
        logger.error(f"Scheduler: start failed — {err or 'ESP unreachable'}")
        notify(
            "Scheduled watering failed",
            f"ESP did not respond — cycle skipped.\nTemp: {temp}°C  Duration: {duration}s",
            priority="high",
            tags=["x"],
        )
    else:
        logger.info("Scheduler: cycle started successfully")
        notify(
            "Watering started",
            f"Scheduled cycle: {duration}s\nTemp: {temp}°C  Soil: {soil['moisture_pct']}%  ET₀: {soil['et0_mm']} mm/day",
            priority="default",
            tags=["droplet"],
        )


def start_scheduler():
    """
    Start (or reconfigure) the background scheduler.

    Reads watering_hour and watering_minute from persisted settings so the
    schedule can be changed at runtime via the /api/settings endpoint without
    restarting the server.  Safe to call multiple times — reschedules the
    existing job rather than creating a new one.
    """
    global _scheduler
    settings = get_settings()
    hour   = settings.get("watering_hour", 6)
    minute = settings.get("watering_minute", 0)

    if _scheduler is None:
        _scheduler = BackgroundScheduler()
        _scheduler.start()

    existing = _scheduler.get_job("watering_job")
    if existing:
        existing.reschedule(trigger="cron", hour=hour, minute=minute)
        logger.info(f"Scheduler rescheduled — daily job now at {hour:02d}:{minute:02d}")
    else:
        _scheduler.add_job(run_job, "cron", id="watering_job", hour=hour, minute=minute)
        logger.info(f"Scheduler started — daily job at {hour:02d}:{minute:02d}")


def reschedule():
    """
    Re-read settings and apply the new time to the running scheduler.
    Called by /api/settings POST after a settings update.
    """
    start_scheduler()
