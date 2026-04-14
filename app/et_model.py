"""
Soil moisture model using a daily water-balance bucket.

Algorithm
---------
Each calendar day the model applies:
    moisture_new = clamp(moisture - ET₀ + rain, WILTING_POINT, FIELD_CAPACITY)

When moisture falls below REFILL_THRESHOLD × FIELD_CAPACITY, the next
irrigation cycle is recommended and its duration is computed from the deficit:
    duration_s = deficit_mm / FLOW_RATE_MM_PER_S

ET₀ source priority:
  1. Open-Meteo daily API (FAO Penman-Monteith) — no API key required
  2. Hargreaves-Samani            — from daily temp range (network fallback)
  3. Fixed 3.0 mm/day default    — when all inputs are missing

Persistence
-----------
State (moisture_mm, last_date, et0_mm, rain_mm) is written to
data/soil_state.json and loaded at every call — survives server restarts.

Calibration
-----------
Tune these constants for your site:
  FIELD_CAPACITY_MM  — effective root-zone water-holding capacity (mm)
                       typical loamy garden bed: 50–80 mm
  REFILL_THRESHOLD   — irrigate below this fraction of field capacity
  FLOW_RATE_MM_PER_S — water depth (mm) applied per second of relay ON
                       formula: litres_per_min / (bed_area_m2 * 1000) / 60
                       e.g. 2 L/min over 1 m² → 2 / 1000 / 60 = 0.033 mm/s
"""
import json
import logging
import math
import os
from datetime import date
from threading import Lock

import requests

from app.config import LAT, LON

logger = logging.getLogger(__name__)

# ── Tunable constants ─────────────────────────────────────────────────────────

FIELD_CAPACITY_MM   = 60.0   # mm — effective root-zone water storage
WILTING_POINT_MM    = 8.0    # mm — hard lower bound
REFILL_THRESHOLD    = 0.50   # irrigate when moisture drops below 50 % of FC
FLOW_RATE_MM_PER_S  = 0.033  # mm of water depth applied per relay-on second

# ── Internals ─────────────────────────────────────────────────────────────────

_STATE_FILE = os.path.join(os.path.dirname(__file__), "..", "data", "soil_state.json")
_lock = Lock()

OPEN_METEO      = "https://api.open-meteo.com/v1/forecast"
REQUEST_TIMEOUT = 10


# ── ET₀ fetch (Open-Meteo daily) ─────────────────────────────────────────────

def _fetch_daily():
    """
    Fetch today's FAO Penman-Monteith ET₀ and precipitation from Open-Meteo.
    Returns (et0_mm: float, rain_mm: float) or (None, 0.0) on failure.
    """
    url = (
        f"{OPEN_METEO}"
        f"?latitude={LAT}&longitude={LON}"
        f"&daily=et0_fao_evapotranspiration,precipitation_sum"
        f"&forecast_days=1&timezone=auto"
    )
    try:
        resp = requests.get(url, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        daily     = resp.json().get("daily", {})
        et_list   = daily.get("et0_fao_evapotranspiration", [])
        rain_list = daily.get("precipitation_sum", [])
        et0  = float(et_list[0])   if et_list   else None
        rain = float(rain_list[0]) if rain_list else 0.0
        return et0, rain
    except Exception as exc:
        logger.warning(f"ET\u2080 daily fetch failed: {exc}")
        return None, 0.0


# ── Hargreaves-Samani fallback ────────────────────────────────────────────────

def _hargreaves_et0(tmean, tmax, tmin, lat_deg, doy):
    """
    Reference ET₀ (mm/day) from temperature range only.
    Hargreaves-Samani (1985): ET0 = 0.0023 × (Tmean+17.8) × ΔT^0.5 × Ra
    Returns None when temperature inputs are missing.
    """
    if None in (tmean, tmax, tmin):
        return None
    dt  = max(0.0, float(tmax) - float(tmin))
    lat = math.radians(lat_deg)
    doy = int(doy)
    dr  = 1 + 0.033 * math.cos(2 * math.pi / 365 * doy)
    d   = 0.409 * math.sin(2 * math.pi / 365 * doy - 1.39)
    ws  = math.acos(max(-1.0, min(1.0, -math.tan(lat) * math.tan(d))))
    Ra  = (24 * 60 / math.pi) * 0.0820 * dr * (
        ws * math.sin(lat) * math.sin(d)
        + math.cos(lat) * math.cos(d) * math.sin(ws)
    )
    return max(0.0, round(0.0023 * (float(tmean) + 17.8) * math.sqrt(dt) * Ra, 2))


# ── State helpers ─────────────────────────────────────────────────────────────

def _load_state():
    try:
        with open(_STATE_FILE) as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {"moisture_mm": round(FIELD_CAPACITY_MM * 0.65, 2), "last_date": None}
    except Exception as exc:
        logger.warning(f"Could not load soil state: {exc}")
        return {"moisture_mm": round(FIELD_CAPACITY_MM * 0.65, 2), "last_date": None}


def _save_state(state):
    try:
        os.makedirs(os.path.dirname(_STATE_FILE), exist_ok=True)
        with open(_STATE_FILE, "w") as fh:
            json.dump(state, fh, indent=2)
    except Exception as exc:
        logger.warning(f"Could not save soil state: {exc}")


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


# ── Public API ────────────────────────────────────────────────────────────────

def get_soil_status(tmean=None, tmax=None, tmin=None):
    """
    Return current soil moisture estimate and irrigation recommendation.

    Advances the water-balance model at most once per calendar day.
    tmax/tmin are used only as Hargreaves fallback when Open-Meteo is down.

    Returns
    -------
    dict:
      moisture_mm        current soil water content (mm)
      moisture_pct       as % of field capacity (0–100)
      field_capacity_mm  field capacity constant (mm)
      et0_mm             today's ET₀ used (mm/day)
      rain_today_mm      today's rainfall applied (mm)
      et_source          'open-meteo' | 'hargreaves' | 'default'
      deficit_mm         water needed to reach field capacity
      should_irrigate    True when moisture < REFILL_THRESHOLD × FC
      recommended_s      relay-on seconds needed to fill deficit (0 = skip)
      last_updated       ISO date (YYYY-MM-DD)
    """
    with _lock:
        state = _load_state()
        today = date.today().isoformat()

        # Advance model once per day
        if state.get("last_date") != today:
            et0, rain_mm = _fetch_daily()

            if et0 is not None:
                et_source = "open-meteo"
            else:
                doy = date.today().timetuple().tm_yday
                et0 = _hargreaves_et0(tmean, tmax, tmin, LAT, doy)
                if et0 is not None:
                    et_source = "hargreaves"
                    rain_mm   = 0.0
                else:
                    et0       = 3.0     # safe climatological default
                    et_source = "default"
                    rain_mm   = 0.0

            new_moisture = _clamp(
                state["moisture_mm"] - et0 + rain_mm,
                WILTING_POINT_MM,
                FIELD_CAPACITY_MM,
            )
            state.update(
                moisture_mm = round(new_moisture, 2),
                et0_mm      = round(et0, 2),
                rain_mm     = round(rain_mm, 2),
                et_source   = et_source,
                last_date   = today,
            )
            _save_state(state)
            logger.info(
                f"Soil model updated: ET\u2080={et0:.1f}mm rain={rain_mm:.1f}mm "
                f"moisture={new_moisture:.1f}mm ({et_source})"
            )

        moisture  = state["moisture_mm"]
        et0       = state.get("et0_mm", 3.0)
        et_source = state.get("et_source", "default")
        deficit   = max(0.0, FIELD_CAPACITY_MM - moisture)
        irrigate  = moisture < (REFILL_THRESHOLD * FIELD_CAPACITY_MM)
        rec_s     = int(deficit / FLOW_RATE_MM_PER_S) if irrigate else 0

        return {
            "moisture_mm":       moisture,
            "moisture_pct":      round((moisture / FIELD_CAPACITY_MM) * 100, 1),
            "field_capacity_mm": FIELD_CAPACITY_MM,
            "et0_mm":            et0,
            "rain_today_mm":     state.get("rain_mm", 0.0),
            "et_source":         et_source,
            "deficit_mm":        round(deficit, 2),
            "should_irrigate":   irrigate,
            "recommended_s":     rec_s,
            "last_updated":      today,
        }


def record_irrigation(duration_s):
    """
    Update soil moisture bucket after a watering cycle.

    Call this immediately after every successful relay-ON event so the model
    knows water was applied and does not recommend unnecessary re-irrigation.
    """
    applied_mm = round(duration_s * FLOW_RATE_MM_PER_S, 3)
    with _lock:
        state  = _load_state()
        before = state["moisture_mm"]
        state["moisture_mm"] = round(
            _clamp(before + applied_mm, WILTING_POINT_MM, FIELD_CAPACITY_MM), 2
        )
        _save_state(state)
    logger.info(
        f"record_irrigation: {duration_s}s → +{applied_mm:.2f}mm "
        f"({before:.1f} \u2192 {state['moisture_mm']:.1f} mm)"
    )
