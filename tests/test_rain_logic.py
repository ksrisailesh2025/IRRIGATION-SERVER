"""
Tests for Issue 2: Improved rain-skip logic in engine.should_skip().

Covers all six signal tiers plus edge cases.
"""
import unittest
from app.engine import should_skip


def _hour(precip_mm=0.0, showers_mm=0.0, precip_prob=0, weathercode=0):
    return {
        "precip_mm":   precip_mm,
        "showers_mm":  showers_mm,
        "precip_prob": precip_prob,
        "weathercode": weathercode,
    }


def _fc(n=12, **kwargs):
    """Return n identical forecast hours."""
    return [_hour(**kwargs) for _ in range(n)]


class TestNoRain(unittest.TestCase):

    def test_empty_forecast(self):
        skip, _ = should_skip([])
        self.assertFalse(skip)

    def test_zero_everything(self):
        skip, _ = should_skip(_fc(precip_mm=0, precip_prob=0))
        self.assertFalse(skip)

    def test_low_prob_low_amount(self):
        # 12 × 0.04 = 0.48mm total, 30% prob — no signal should fire
        skip, _ = should_skip(_fc(precip_mm=0.04, precip_prob=30))
        self.assertFalse(skip)

    def test_moderate_amount_low_prob(self):
        # 3mm but only 30% prob — below PROB_MODERATE (50%)
        skip, _ = should_skip(_fc(precip_mm=0.25, precip_prob=30))
        self.assertFalse(skip)

    def test_moderate_prob_low_amount(self):
        # 55% prob but only 0.1mm — below RAIN_MODERATE_MM (2mm)
        skip, _ = should_skip(_fc(precip_mm=0.0084, precip_prob=55))
        self.assertFalse(skip)


class TestThunderstorm(unittest.TestCase):
    """Signal 1: Thunderstorm codes 95–99 → always skip."""

    def test_code_95_skips(self):
        fc = _fc(precip_mm=0, precip_prob=10, weathercode=95)
        skip, reason = should_skip(fc)
        self.assertTrue(skip)
        self.assertIn("thunderstorm", reason)

    def test_code_99_skips(self):
        skip, reason = should_skip(_fc(weathercode=99, precip_prob=5))
        self.assertTrue(skip)

    def test_code_94_does_not_skip(self):
        # 94 = freezing drizzle, not thunderstorm
        skip, _ = should_skip(_fc(weathercode=94, precip_prob=40))
        self.assertFalse(skip)

    def test_thunderstorm_one_hour_skips(self):
        fc = _fc(12)
        fc[5]["weathercode"] = 96
        fc[5]["precip_prob"] = 5
        skip, reason = should_skip(fc)
        self.assertTrue(skip)
        self.assertIn("thunderstorm", reason)


class TestHeavyRain(unittest.TestCase):
    """Signal 2: Total precip ≥ 5mm → always skip."""

    def test_exactly_5mm_skips(self):
        # 12 hours × 0.42mm ≈ 5.04mm
        fc = _fc(12, precip_mm=0.42, precip_prob=20)
        skip, reason = should_skip(fc)
        self.assertTrue(skip)
        self.assertIn("heavy", reason)

    def test_under_5mm_no_skip_from_heavy(self):
        # 12 × 0.4 = 4.8mm — below heavy threshold
        skip, _ = should_skip(_fc(12, precip_mm=0.4, precip_prob=20))
        # May still be False if prob is too low for other signals
        # Just check it's not triggered by the "heavy" rule specifically
        # (other rules could still fire; here prob=20 so nothing else fires either)
        self.assertFalse(skip)


class TestImminentRain(unittest.TestCase):
    """Signal 3: Near-term (first 3h) ≥ 1mm AND ≥ 60% prob → skip."""

    def test_imminent_high_prob_and_amount(self):
        fc = _fc(12)
        # First 3 hours have rain
        for i in range(3):
            fc[i]["precip_mm"]   = 0.5   # total = 1.5mm
            fc[i]["precip_prob"] = 65
        skip, reason = should_skip(fc)
        self.assertTrue(skip)
        self.assertIn("imminent", reason)

    def test_imminent_high_prob_low_amount(self):
        fc = _fc(12)
        for i in range(3):
            fc[i]["precip_mm"]   = 0.1   # total = 0.3mm < 1mm threshold
            fc[i]["precip_prob"] = 80
        skip, _ = should_skip(fc)
        # Prob=80 will trip the high-probability rule (signal 5) if max is 80
        # Let's confirm it still skips (via prob signal) — which is correct
        # Just verifying near-term AMOUNT threshold behaviour:
        self.assertTrue(skip)  # prob=80 triggers signal 5

    def test_imminent_high_amount_low_prob(self):
        fc = _fc(12)
        for i in range(3):
            fc[i]["precip_mm"]   = 0.5   # 1.5mm total
            fc[i]["precip_prob"] = 40    # below 60% gate
        skip, _ = should_skip(fc)
        self.assertFalse(skip)


class TestModerateRainPlusProbability(unittest.TestCase):
    """Signal 4: Total ≥ 2mm AND max prob ≥ 50% → skip."""

    def test_moderate_amount_and_prob(self):
        # 12 × 0.2 = 2.4mm, 55% peak prob
        skip, reason = should_skip(_fc(12, precip_mm=0.2, precip_prob=55))
        self.assertTrue(skip)
        self.assertIn("likely", reason)

    def test_moderate_amount_prob_below_50(self):
        skip, _ = should_skip(_fc(12, precip_mm=0.2, precip_prob=45))
        self.assertFalse(skip)

    def test_amount_below_2mm_even_with_prob_50(self):
        # 12 × 0.1 = 1.2mm < 2mm
        skip, _ = should_skip(_fc(12, precip_mm=0.1, precip_prob=55))
        self.assertFalse(skip)


class TestHighProbabilityAlone(unittest.TestCase):
    """Signal 5: Any hour with precip_prob ≥ 70% → skip (localized risk)."""

    def test_high_prob_no_amount(self):
        fc = _fc(12, precip_mm=0, precip_prob=0)
        fc[8]["precip_prob"] = 72
        skip, reason = should_skip(fc)
        self.assertTrue(skip)
        self.assertIn("probability", reason)

    def test_exactly_70_skips(self):
        fc = _fc(12)
        fc[0]["precip_prob"] = 70
        skip, _ = should_skip(fc)
        self.assertTrue(skip)

    def test_69_does_not_skip_alone(self):
        fc = _fc(12)
        fc[0]["precip_prob"] = 69
        skip, _ = should_skip(fc)
        self.assertFalse(skip)


class TestShowerSignal(unittest.TestCase):
    """Signal 6: Heavy convective showers or shower weathercode."""

    def test_heavy_shower_mm_with_prob(self):
        fc = _fc(12)
        fc[4]["showers_mm"]  = 1.2   # ≥ 1.0mm/h
        fc[4]["precip_prob"] = 55    # ≥ 50% gate
        skip, reason = should_skip(fc)
        self.assertTrue(skip)
        self.assertIn("shower", reason)

    def test_heavy_shower_mm_low_prob(self):
        fc = _fc(12)
        fc[4]["showers_mm"]  = 1.5
        fc[4]["precip_prob"] = 40   # below 50% gate
        skip, _ = should_skip(fc)
        self.assertFalse(skip)

    def test_shower_weathercode_high_prob(self):
        # Signal 5 (prob ≥70%) fires before signal 6 (shower code) — both are valid skip
        # triggers. Just assert that a single hour with shower code + 72% prob causes a skip.
        fc = _fc(12, precip_prob=0)
        fc[2]["weathercode"]  = 81   # moderate rain shower
        fc[2]["precip_prob"]  = 72   # ≥ 70% — triggers high-prob rule (signal 5)
        skip, reason = should_skip(fc)
        self.assertTrue(skip)
        self.assertTrue(len(reason) > 0)

    def test_shower_weathercode_low_prob(self):
        fc = _fc(12)
        fc[2]["weathercode"]  = 80
        fc[2]["precip_prob"]  = 60   # below 70% for code-only rule
        skip, _ = should_skip(fc)
        self.assertFalse(skip)


class TestReasonStrings(unittest.TestCase):
    """Reason strings should be informative and non-empty on skip."""

    def test_all_skips_have_non_empty_reason(self):
        scenarios = [
            _fc(12, weathercode=95),
            _fc(12, precip_mm=0.5, precip_prob=5),   # heavy (6mm)
            [*_fc(3, precip_mm=0.5, precip_prob=65), *_fc(9)],
            _fc(12, precip_mm=0.2, precip_prob=55),
            [_hour(precip_prob=70), *_fc(11)],
        ]
        for fc in scenarios:
            skip, reason = should_skip(fc)
            if skip:
                self.assertTrue(len(reason) > 0, f"Empty reason for fc={fc[:1]}")


if __name__ == "__main__":
    unittest.main()
