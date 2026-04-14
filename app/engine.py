from app.config import MAX_DURATION

# ── Thresholds ────────────────────────────────────────────────────────────────

# Total precipitation over next 12 h
RAIN_HEAVY_MM          = 5.0   # skip unconditionally — heavy rain guaranteed
RAIN_MODERATE_MM       = 2.0   # skip when combined with probability signal

# Peak probability over next 12 h
PROB_HIGH              = 70    # skip unconditionally — very likely rain
PROB_MODERATE          = 50    # used with amount signal

# Near-term window (first N hours)
NEAR_TERM_HOURS        = 3
NEAR_TERM_MIN_MM       = 1.0   # rain imminent if this much expected soon
NEAR_TERM_MIN_PROB     = 60    # … and probability is this high

# Shower / convective signal (localized rain — often missed by mm totals)
SHOWER_HEAVY_MM_PER_H  = 1.0   # any hour with ≥ this much shower precip
SHOWER_PROB_GATE       = 50    # shower signal only active above this probability

# WMO codes — thunderstorm family (95–99)
_THUNDERSTORM_CODES    = frozenset(range(95, 100))
# WMO codes — rain shower family (80–82)
_SHOWER_CODES          = frozenset(range(80, 83))


def _is_thunderstorm(code: int) -> bool:
    return int(code) in _THUNDERSTORM_CODES


def _is_shower_code(code: int) -> bool:
    return int(code) in _SHOWER_CODES


# ── Public API ────────────────────────────────────────────────────────────────

def compute_duration(temp, soil_recommended_s=None):
    """
    Return watering duration in seconds.

    Priority:
    1. ET-based recommendation (soil_recommended_s) when provided and > 0
    2. Temperature fallback when ET model is unavailable.

    Always capped at MAX_DURATION.
    """
    if soil_recommended_s is not None and soil_recommended_s > 0:
        return min(int(soil_recommended_s), MAX_DURATION)

    if temp is None:
        return 60
    base = 60
    if temp > 35:
        base += 60
    elif temp > 30:
        base += 30
    return min(base, MAX_DURATION)


def should_skip(forecast):
    """
    Return (skip: bool, reason: str).

    Multi-signal rain-risk assessment — more conservative than a single
    mm-threshold check.  Signals checked in order of severity:

    1. Thunderstorm forecast          → always skip
    2. Heavy rain (≥5mm)              → always skip
    3. Near-term imminent rain        → skip if ≥1mm AND ≥60% prob in next 3h
    4. Moderate rain + probability    → skip if ≥2mm AND ≥50% prob
    5. High probability alone         → skip if any hour ≥70%
    6. Convective showers             → skip if heavy shower (≥1mm/h) AND ≥50% prob
                                        OR shower weathercode AND ≥70% prob
    """
    if not forecast:
        return False, ""

    total_mm      = sum(h.get("precip_mm",  0) for h in forecast)
    total_showers = sum(h.get("showers_mm", 0) for h in forecast)
    max_prob      = max((h.get("precip_prob",  0) for h in forecast), default=0)

    near = forecast[:NEAR_TERM_HOURS]
    near_mm   = sum(h.get("precip_mm",   0) for h in near)
    near_prob = max((h.get("precip_prob", 0) for h in near), default=0)

    has_thunderstorm   = any(_is_thunderstorm(h.get("weathercode", 0)) for h in forecast)
    has_shower_code    = any(_is_shower_code(h.get("weathercode", 0))  for h in forecast)
    has_heavy_shower_h = any(h.get("showers_mm", 0) >= SHOWER_HEAVY_MM_PER_H for h in forecast)

    # 1. Thunderstorm
    if has_thunderstorm:
        return True, "thunderstorm forecast in next 12h"

    # 2. Heavy total precipitation — rain is certain
    if total_mm >= RAIN_HEAVY_MM:
        return True, f"heavy rain forecast: {total_mm:.1f}mm in next 12h"

    # 3. Imminent near-term rain
    if near_mm >= NEAR_TERM_MIN_MM and near_prob >= NEAR_TERM_MIN_PROB:
        return True, (
            f"rain imminent: {near_mm:.1f}mm expected in next {NEAR_TERM_HOURS}h "
            f"({near_prob}% prob)"
        )

    # 4. Moderate rain + probability combined signal
    if total_mm >= RAIN_MODERATE_MM and max_prob >= PROB_MODERATE:
        return True, f"rain likely: {total_mm:.1f}mm forecast ({max_prob}% prob)"

    # 5. High probability alone (regardless of amount — could be localized)
    if max_prob >= PROB_HIGH:
        return True, f"high rain probability: {max_prob}% in next 12h"

    # 6. Convective shower signal — localized rain often underrepresented in mm totals
    if has_heavy_shower_h and max_prob >= SHOWER_PROB_GATE:
        return True, (
            f"heavy showers forecast: {total_showers:.1f}mm total, "
            f"{max_prob}% peak probability"
        )
    if has_shower_code and max_prob >= PROB_HIGH:
        return True, f"shower conditions forecast ({max_prob}% prob)"

    return False, ""
