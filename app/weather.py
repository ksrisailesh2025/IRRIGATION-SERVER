"""
Weather module with in-memory cache.

On network/API failure the last good response is returned (marked stale=True).
This means the server stays operational during ISP outages — it just waters
based on the last known weather rather than crashing or blocking.
"""
import time
import logging
import requests
from app.config import LAT, LON

OPEN_METEO      = "https://api.open-meteo.com/v1/forecast"
CACHE_TTL       = 600   # seconds — refresh if data is older than this
REQUEST_TIMEOUT = 10

logger = logging.getLogger(__name__)

# ── In-memory cache ──────────────────────────────────────────────────────────

_weather_cache  = {"data": None, "ts": 0.0}
_forecast_cache = {"data": None, "ts": 0.0}


def _is_fresh(cache):
    return cache["data"] is not None and (time.time() - cache["ts"]) < CACHE_TTL


# ── Public API ────────────────────────────────────────────────────────────────

def get_weather():
    """
    Current weather conditions.

    Returns a dict with at minimum: temperature, windspeed.
    Adds stale=True when serving cached data after a failure.
    Adds error=<reason> when both live fetch and cache are unavailable.
    """
    if _is_fresh(_weather_cache):
        return _weather_cache["data"]

    url = (
        f"{OPEN_METEO}"
        f"?latitude={LAT}&longitude={LON}"
        f"&current_weather=true"
    )
    try:
        resp = requests.get(url, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()

        if "current_weather" not in data:
            raise ValueError(f"Missing 'current_weather' in response: {list(data.keys())}")

        result = data["current_weather"]
        _weather_cache["data"] = result
        _weather_cache["ts"]   = time.time()
        return result

    except requests.exceptions.Timeout:
        logger.warning("get_weather: Open-Meteo timed out")
        err = "timeout"
    except requests.exceptions.ConnectionError:
        logger.warning("get_weather: no network connectivity")
        err = "no network"
    except requests.exceptions.HTTPError as e:
        logger.warning(f"get_weather: HTTP error — {e}")
        err = f"HTTP {e.response.status_code}"
    except Exception as e:
        logger.warning(f"get_weather: unexpected error — {e}")
        err = str(e)

    if _weather_cache["data"] is not None:
        age = int(time.time() - _weather_cache["ts"])
        logger.info(f"get_weather: serving stale cache ({age}s old)")
        return {**_weather_cache["data"], "stale": True, "stale_age_s": age}

    logger.error("get_weather: no cache available, returning error fallback")
    return {"temperature": None, "windspeed": None, "error": err}


def get_forecast():
    """
    Next 12 hours of hourly precipitation data.

    Each entry includes:
      time          — ISO hour string
      precip_mm     — total precipitation (mm)
      showers_mm    — convective/shower component (mm); localized rain signal
      precip_prob   — precipitation probability (%)
      weathercode   — WMO weather interpretation code
                      80-82: rain showers, 85-86: snow showers,
                      95-99: thunderstorm (95=moderate, 96/99=with hail)

    Returns [] when both live fetch and cache are unavailable.
    """
    if _is_fresh(_forecast_cache):
        return _forecast_cache["data"]

    url = (
        f"{OPEN_METEO}"
        f"?latitude={LAT}&longitude={LON}"
        f"&hourly=precipitation,showers,precipitation_probability,weathercode"
        f"&forecast_days=1"
    )
    try:
        resp = requests.get(url, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()

        if "hourly" not in data:
            raise ValueError(f"Missing 'hourly' in response: {list(data.keys())}")

        hourly = data["hourly"]
        required = ("time", "precipitation", "showers", "precipitation_probability", "weathercode")
        missing = [k for k in required if k not in hourly]
        if missing:
            raise ValueError(f"Missing hourly keys: {missing}")

        result = [
            {
                "time":        hourly["time"][i],
                "precip_mm":   hourly["precipitation"][i],
                "showers_mm":  hourly["showers"][i],
                "precip_prob": hourly["precipitation_probability"][i],
                "weathercode": hourly["weathercode"][i],
            }
            for i in range(min(12, len(hourly["time"])))
        ]
        _forecast_cache["data"] = result
        _forecast_cache["ts"]   = time.time()
        return result

    except requests.exceptions.Timeout:
        logger.warning("get_forecast: Open-Meteo timed out")
    except requests.exceptions.ConnectionError:
        logger.warning("get_forecast: no network connectivity")
    except requests.exceptions.HTTPError as e:
        logger.warning(f"get_forecast: HTTP error — {e}")
    except Exception as e:
        logger.warning(f"get_forecast: unexpected error — {e}")

    if _forecast_cache["data"] is not None:
        age = int(time.time() - _forecast_cache["ts"])
        logger.info(f"get_forecast: serving stale cache ({age}s old)")
        return _forecast_cache["data"]

    logger.error("get_forecast: no cache available, returning []")
    return []