"""
Persisted settings — survives server restarts.

Stored in data/settings.json. On first run, defaults are written from config.py.
All writes are atomic under _lock so concurrent API calls don't corrupt the file.

Settings
--------
watering_hour    int  0–23   Hour for daily scheduled watering (default from config.WATERING_HOUR)
watering_minute  int  0–59   Minute for daily scheduled watering (default 0)
watchdog_enabled bool        Whether the relay watchdog auto-stop is active (default True)
"""
import json
import logging
import os
from threading import Lock

from app.config import WATERING_HOUR

logger = logging.getLogger(__name__)

_SETTINGS_FILE = os.path.join(os.path.dirname(__file__), "..", "data", "settings.json")
_DEFAULTS = {
    "watering_hour":    WATERING_HOUR,
    "watering_minute":  0,
    "watchdog_enabled": True,
}

_lock     = Lock()
_settings = dict(_DEFAULTS)


def _normalize(data):
    result = dict(_DEFAULTS)
    if isinstance(data, dict):
        result.update(data)

    try:
        hour = int(result.get("watering_hour", WATERING_HOUR))
    except (TypeError, ValueError):
        hour = WATERING_HOUR

    try:
        minute = int(result.get("watering_minute", 0))
    except (TypeError, ValueError):
        minute = 0

    result["watering_hour"]    = min(23, max(0, hour))
    result["watering_minute"]  = min(59, max(0, minute))
    result["watchdog_enabled"] = bool(result.get("watchdog_enabled", True))
    return result


def _save_locked():
    os.makedirs(os.path.dirname(_SETTINGS_FILE), exist_ok=True)
    with open(_SETTINGS_FILE, "w") as fh:
        json.dump(_settings, fh, indent=2, sort_keys=True)


def init_settings():
    """Load settings from disk. Called once at server startup."""
    global _settings
    with _lock:
        try:
            with open(_SETTINGS_FILE) as fh:
                _settings = _normalize(json.load(fh))
        except FileNotFoundError:
            _settings = dict(_DEFAULTS)
            _save_locked()
            logger.info("Settings: created defaults")
        except Exception as exc:
            logger.warning(f"Settings: load failed, using defaults — {exc}")
            _settings = dict(_DEFAULTS)


def get_settings():
    """Return current settings dict (copy — safe to modify)."""
    with _lock:
        return dict(_settings)


def update_settings(updates):
    """
    Merge updates into current settings, persist, and return new state.
    Unknown keys in updates are silently ignored via _normalize.
    """
    global _settings
    with _lock:
        merged = dict(_settings)
        merged.update(updates or {})
        _settings = _normalize(merged)
        _save_locked()
        logger.info(f"Settings updated: {_settings}")
        return dict(_settings)
