"""
ESP8266 client with:
  - Exponential backoff retry (1s / 2s / 4s)
  - HTTP status check (non-2xx treated as failure, retried)
  - Thread-safe cooldown (Lock prevents race on concurrent /api/water)
  - Cooldown persisted to disk (survives server restarts / systemd restarts)
  - Generation-safe watchdog (sequence counter prevents stale timers)
  - Watchdog fires emergency stop if server crashes mid-cycle
  - Watchdog can be disabled via persisted settings
  - Partial/manual stop tracked separately — full cooldown only on natural completion
"""
import os
import time
import threading
import logging
import requests
from app.config import ESP_BASE_URL, MAX_DURATION
from app.notify import notify

logger = logging.getLogger(__name__)

# ── Cooldown persistence file ────────────────────────────────────────────────
_COOLDOWN_FILE = os.path.join(os.path.dirname(__file__), "..", "data", ".last_water")
COOLDOWN_SECONDS     = 30 * 60   # 30 minutes after natural completion
MIN_COOLDOWN_SECONDS = 2  * 60   # 2 minutes after manual early stop
# A cycle is "complete" when ≥ this fraction of the expected duration elapsed
COMPLETION_THRESHOLD = 0.80

# ── Module-level state protected by _lock ────────────────────────────────────
_lock               = threading.Lock()
_last_watering_ts   = None   # persisted cooldown anchor
_watchdog_timer     = None
_watchdog_seq       = 0      # generation counter — stale callbacks self-discard

# Partial-stop tracking (not persisted — reset on server restart is safe)
_watering_state     = "idle"   # "idle" | "watering"
_cycle_started_ts   = None     # monotonic start of current cycle
_cycle_duration     = None     # expected duration of current cycle (seconds)


# ── Retry helper ─────────────────────────────────────────────────────────────

def _get(url, retries=3):
    """
    GET with exponential backoff.
    Returns Response on HTTP 2xx, None on all failures (network, timeout,
    non-2xx status).  Never raises.
    """
    delay = 1
    for attempt in range(retries):
        try:
            resp = requests.get(url, timeout=5)
            if not resp.ok:
                logger.warning(
                    f"ESP returned HTTP {resp.status_code} "
                    f"(attempt {attempt+1}/{retries}): {url}"
                )
            else:
                return resp
        except requests.exceptions.Timeout:
            logger.warning(f"ESP request timed out (attempt {attempt+1}/{retries}): {url}")
        except requests.exceptions.ConnectionError:
            logger.warning(f"ESP connection refused/unreachable (attempt {attempt+1}/{retries}): {url}")
        except requests.exceptions.RequestException as e:
            logger.warning(f"ESP request failed (attempt {attempt+1}/{retries}): {e}")

        if attempt < retries - 1:
            time.sleep(delay)
            delay *= 2

    logger.error(f"ESP unreachable after {retries} attempts: {url}")
    notify(
        "ESP unreachable",
        f"No response after {retries} attempts.\n{url}",
        priority="high",
        tags=["warning"],
    )
    return None


# ── Cooldown persistence ──────────────────────────────────────────────────────

_COOLDOWN_VERSION = "v2"   # v2 = timestamp written at cycle END (not start)
# Files without this tag were written by old code at cycle START and are discarded
# on load — prevents false cooldown blocks when deploying new code over old state.


def _save_cooldown(ts):
    try:
        os.makedirs(os.path.dirname(_COOLDOWN_FILE), exist_ok=True)
        with open(_COOLDOWN_FILE, "w") as f:
            f.write(f"{ts}:{_COOLDOWN_VERSION}")
    except Exception as e:
        logger.warning(f"Could not save cooldown state: {e}")


def _load_cooldown():
    global _last_watering_ts
    try:
        with open(_COOLDOWN_FILE) as f:
            content = f.read().strip()

        # Version check — old format is a bare float (no colon tag).
        # Old code set cooldown at cycle START; those timestamps are stale
        # after a deploy and must not restore a false cooldown block.
        if ":" not in content:
            logger.info("Cooldown file is old format (pre-v2) — discarding to prevent false block")
            return

        ts_str, version = content.rsplit(":", 1)
        if version != _COOLDOWN_VERSION:
            logger.info(f"Cooldown file version '{version}' unrecognised — discarding")
            return

        ts = float(ts_str)
        elapsed = time.time() - ts
        if elapsed < COOLDOWN_SECONDS:
            _last_watering_ts = ts
            remaining = int(COOLDOWN_SECONDS - elapsed)
            logger.info(f"Restored cooldown — {remaining}s remaining from last session")
        else:
            logger.info("Cooldown file found but window already expired — starting fresh")
    except FileNotFoundError:
        pass
    except (ValueError, OSError) as e:
        logger.warning(f"Could not load cooldown state: {e}")


# ── Cooldown helpers ──────────────────────────────────────────────────────────

def _set_full_cooldown():
    """Record a full 30-minute cooldown from now. Call with _lock held."""
    global _last_watering_ts
    _last_watering_ts = time.time()
    _save_cooldown(_last_watering_ts)


def _set_short_cooldown():
    """Record a 2-minute cooldown (manual early stop). Call with _lock held."""
    global _last_watering_ts
    # Shift anchor back so that only MIN_COOLDOWN_SECONDS remain
    _last_watering_ts = time.time() - (COOLDOWN_SECONDS - MIN_COOLDOWN_SECONDS)
    _save_cooldown(_last_watering_ts)


def _clear_cycle_state():
    """Reset per-cycle tracking variables. Call with _lock held."""
    global _watering_state, _cycle_started_ts, _cycle_duration
    _watering_state   = "idle"
    _cycle_started_ts = None
    _cycle_duration   = None


# ── Cooldown public API ───────────────────────────────────────────────────────

def is_in_cooldown():
    with _lock:
        if _last_watering_ts is None:
            return False
        return (time.time() - _last_watering_ts) < COOLDOWN_SECONDS

def cooldown_remaining():
    with _lock:
        if _last_watering_ts is None:
            return 0
        return max(0, int(COOLDOWN_SECONDS - (time.time() - _last_watering_ts)))


# ── Watchdog ──────────────────────────────────────────────────────────────────

def _cancel_watchdog():
    """Cancel any running watchdog and advance sequence. Must be called with _lock held."""
    global _watchdog_timer, _watchdog_seq
    _watchdog_seq += 1
    if _watchdog_timer and _watchdog_timer.is_alive():
        _watchdog_timer.cancel()
        logger.info("Watchdog cancelled")
    _watchdog_timer = None


def _arm_watchdog(duration):
    """
    Arm a generation-safe watchdog timer.
    On expiry: sends emergency stop AND applies full cooldown (natural completion).
    Must be called with _lock held.
    """
    global _watchdog_timer, _watchdog_seq
    _cancel_watchdog()
    _watchdog_seq += 1
    my_seq = _watchdog_seq
    budget = duration + 30
    logger.info(f"Watchdog armed for {budget}s (seq={my_seq})")

    def _trigger():
        with _lock:
            if _watchdog_seq != my_seq:
                logger.info(f"Watchdog seq mismatch ({my_seq} vs {_watchdog_seq}) — ignoring stale trigger")
                return
            # Natural cycle completion — apply full cooldown
            _set_full_cooldown()
            _clear_cycle_state()

        logger.warning("Watchdog fired — sending emergency stop to ESP")
        notify(
            "Watchdog fired",
            f"Emergency stop sent after {budget}s — server may have crashed mid-cycle.",
            priority="urgent",
            tags=["rotating_light"],
        )
        _get(f"{ESP_BASE_URL}/api/set?state=0")

    _watchdog_timer = threading.Timer(budget, _trigger)
    _watchdog_timer.daemon = True
    _watchdog_timer.start()


# ── Public API ────────────────────────────────────────────────────────────────

def set_duration(duration):
    safe = min(int(duration), MAX_DURATION)
    resp = _get(f"{ESP_BASE_URL}/api/setDuration?val={safe}")
    if resp:
        logger.info(f"Duration set to {safe}s on ESP")
    else:
        logger.warning("set_duration failed — ESP may use stale duration. Proceeding with start anyway.")
    return resp


def start_watering(duration):
    """
    Start watering and arm watchdog.
    Cooldown is NOT set here; it is set by the watchdog on natural completion,
    or by stop_watering() proportionally if stopped early.
    Returns (Response, None) on success or (None, reason_str) on failure.
    """
    global _watering_state, _cycle_started_ts, _cycle_duration

    with _lock:
        if _last_watering_ts is not None:
            elapsed = time.time() - _last_watering_ts
            if elapsed < COOLDOWN_SECONDS:
                remaining = int(COOLDOWN_SECONDS - elapsed)
                logger.warning(f"Cooldown active — {remaining}s remaining, ignoring start")
                return None, f"cooldown:{remaining}"

        resp = _get(f"{ESP_BASE_URL}/api/set?state=1")
        if resp:
            _watering_state   = "watering"
            _cycle_started_ts = time.time()
            _cycle_duration   = duration

            try:
                from app.settings import get_settings
                watchdog_on = get_settings().get("watchdog_enabled", True)
            except Exception:
                watchdog_on = True

            if watchdog_on:
                _arm_watchdog(duration)
                logger.info(f"Watering started — watchdog armed for {duration + 30}s")
            else:
                _cancel_watchdog()
                # Without watchdog, set full cooldown immediately (safety)
                _set_full_cooldown()
                logger.info("Watering started — watchdog disabled, full cooldown set immediately")
            return resp, None
        else:
            return None, "ESP unreachable"


def force_start_watering(duration):
    """
    Privileged start — bypasses cooldown guard (Simple mode).
    Same cooldown semantics as start_watering: cooldown is set on natural
    completion (watchdog) or proportionally on early stop.
    Returns (Response, None) on success or (None, reason_str) on failure.
    """
    global _watering_state, _cycle_started_ts, _cycle_duration

    with _lock:
        resp = _get(f"{ESP_BASE_URL}/api/set?state=1")
        if resp:
            _watering_state   = "watering"
            _cycle_started_ts = time.time()
            _cycle_duration   = duration

            try:
                from app.settings import get_settings
                watchdog_on = get_settings().get("watchdog_enabled", True)
            except Exception:
                watchdog_on = True

            if watchdog_on:
                _arm_watchdog(duration)
                logger.info(f"Force-start: watering started — watchdog armed for {duration + 30}s")
            else:
                _cancel_watchdog()
                _set_full_cooldown()
                logger.info("Force-start: watering started — watchdog disabled, full cooldown set immediately")
            return resp, None
        else:
            return None, "ESP unreachable"


def stop_watering():
    """
    Stop watering and disarm watchdog.

    Cooldown behaviour:
    - Cycle ≥ 80% complete  → full 30-minute cooldown (treat as done)
    - Cycle < 80% complete  → 2-minute minimum cooldown (allow re-trigger soon)
    - No active cycle       → no change to existing cooldown state
    """
    with _lock:
        _cancel_watchdog()

        if _watering_state == "watering" and _cycle_started_ts is not None:
            elapsed  = time.time() - _cycle_started_ts
            expected = _cycle_duration or 0
            fraction = elapsed / expected if expected > 0 else 1.0

            if fraction >= COMPLETION_THRESHOLD:
                _set_full_cooldown()
                logger.info(
                    f"stop_watering: {elapsed:.0f}s elapsed of {expected}s — "
                    f"cycle complete ({fraction:.0%}), full cooldown applied"
                )
            else:
                _set_short_cooldown()
                logger.info(
                    f"stop_watering: {elapsed:.0f}s elapsed of {expected}s — "
                    f"early stop ({fraction:.0%}), short cooldown ({MIN_COOLDOWN_SECONDS}s) applied"
                )
        else:
            logger.info("stop_watering: no active cycle — cooldown unchanged")

        _clear_cycle_state()

    resp = _get(f"{ESP_BASE_URL}/api/set?state=0")
    if resp:
        logger.info("Watering stopped")
    else:
        logger.warning("stop_watering: ESP did not respond — relay state unknown")
    return resp


def get_status():
    """Return ESP status JSON augmented with local state, or an error dict if unreachable."""
    with _lock:
        local_state = {
            "watering_state":   _watering_state,
            "cooldown":         _last_watering_ts is not None and (time.time() - _last_watering_ts) < COOLDOWN_SECONDS,
            "cooldown_remaining": max(0, int(COOLDOWN_SECONDS - (time.time() - _last_watering_ts))) if _last_watering_ts else 0,
        }
        if _watering_state == "watering" and _cycle_started_ts is not None:
            local_state["elapsed_s"]  = int(time.time() - _cycle_started_ts)
            local_state["expected_s"] = _cycle_duration

    resp = _get(f"{ESP_BASE_URL}/api/status")
    if resp:
        try:
            data = resp.json()
            data.update(local_state)
            return data
        except Exception:
            return {"relay": "error", "error": "invalid JSON from ESP", **local_state}
    return {"relay": "unreachable", "error": "ESP not responding", **local_state}


def startup_stop():
    """
    Called on every server startup.
    1. Restores cooldown state from disk.
    2. Sends stop to ESP to clear any stuck relay from a previous crash.
    """
    _load_cooldown()
    logger.info("Startup: sending safety stop to ESP")
    with _lock:
        _cancel_watchdog()
        _clear_cycle_state()
    _get(f"{ESP_BASE_URL}/api/set?state=0")


def get_watchdog_enabled():
    try:
        from app.settings import get_settings
        return bool(get_settings().get("watchdog_enabled", True))
    except Exception:
        return True


def sync_watchdog_setting():
    """
    Called after a settings update. If watchdog was just disabled, cancel any
    running timer and apply full cooldown immediately (safety).
    """
    with _lock:
        if not get_watchdog_enabled():
            if _watering_state == "watering":
                _set_full_cooldown()
            _cancel_watchdog()
            logger.info("Watchdog disabled via settings — cancelled any running timer")