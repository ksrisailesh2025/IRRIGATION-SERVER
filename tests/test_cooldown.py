"""
Tests for Issue 1: Expert mode cooldown semantics.

Verifies that:
- Natural completion (watchdog fires at end) → full 30-min cooldown
- Manual early stop (< 80% elapsed)         → short 2-min cooldown
- Manual late stop  (≥ 80% elapsed)         → full 30-min cooldown
- No active cycle on stop                   → cooldown unchanged
- force_start_watering bypasses cooldown guard but respects same stop semantics
"""
import time
import threading
import unittest
from unittest.mock import patch, MagicMock


# ---------------------------------------------------------------------------
# Helpers to reset module state between tests
# ---------------------------------------------------------------------------

def _reset_esp_client():
    import app.esp_client as ec
    ec._lock               = threading.Lock()
    ec._last_watering_ts   = None
    ec._watchdog_timer     = None
    ec._watchdog_seq       = 0
    ec._watering_state     = "idle"
    ec._cycle_started_ts   = None
    ec._cycle_duration     = None


def _fake_resp():
    r = MagicMock()
    r.ok = True
    return r


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestCooldownSemantics(unittest.TestCase):

    def setUp(self):
        _reset_esp_client()

    # ── start_watering sets watering state ───────────────────────────────────

    @patch("app.esp_client._get", return_value=_fake_resp())
    @patch("app.esp_client._save_cooldown")
    @patch("app.settings.get_settings", return_value={"watchdog_enabled": False})
    def test_start_sets_watering_state(self, _gs, _sc, _get):
        import app.esp_client as ec
        resp, err = ec.start_watering(60)
        self.assertIsNotNone(resp)
        self.assertIsNone(err)
        self.assertEqual(ec._watering_state, "watering")
        self.assertIsNotNone(ec._cycle_started_ts)
        self.assertEqual(ec._cycle_duration, 60)

    # ── watchdog disabled → full cooldown set immediately on start ───────────

    @patch("app.esp_client._get", return_value=_fake_resp())
    @patch("app.esp_client._save_cooldown")
    @patch("app.settings.get_settings", return_value={"watchdog_enabled": False})
    def test_no_watchdog_sets_full_cooldown_on_start(self, _gs, _sc, _get):
        import app.esp_client as ec
        ec.start_watering(60)
        self.assertIsNotNone(ec._last_watering_ts)
        remaining = ec.cooldown_remaining()
        self.assertGreater(remaining, ec.COOLDOWN_SECONDS - 5)

    # ── early manual stop → short cooldown ───────────────────────────────────

    @patch("app.esp_client._get", return_value=_fake_resp())
    @patch("app.esp_client._save_cooldown")
    @patch("app.settings.get_settings", return_value={"watchdog_enabled": True})
    def test_early_stop_applies_short_cooldown(self, _gs, _sc, _get):
        import app.esp_client as ec

        ec.start_watering(120)
        # Simulate only 20s elapsed out of 120s (17% < 80% threshold)
        ec._cycle_started_ts = time.time() - 20

        ec.stop_watering()

        remaining = ec.cooldown_remaining()
        self.assertLessEqual(remaining, ec.MIN_COOLDOWN_SECONDS + 2)
        self.assertGreater(remaining, 0)
        self.assertEqual(ec._watering_state, "idle")

    # ── late manual stop (≥80%) → full cooldown ──────────────────────────────

    @patch("app.esp_client._get", return_value=_fake_resp())
    @patch("app.esp_client._save_cooldown")
    @patch("app.settings.get_settings", return_value={"watchdog_enabled": True})
    def test_late_stop_applies_full_cooldown(self, _gs, _sc, _get):
        import app.esp_client as ec

        ec.start_watering(120)
        # Simulate 100s elapsed out of 120s (83% ≥ 80% threshold)
        ec._cycle_started_ts = time.time() - 100

        ec.stop_watering()

        remaining = ec.cooldown_remaining()
        self.assertGreater(remaining, ec.MIN_COOLDOWN_SECONDS + 10)
        self.assertEqual(ec._watering_state, "idle")

    # ── stop with no active cycle → cooldown unchanged ───────────────────────

    @patch("app.esp_client._get", return_value=_fake_resp())
    @patch("app.esp_client._save_cooldown")
    def test_stop_no_cycle_leaves_cooldown_unchanged(self, _sc, _get):
        import app.esp_client as ec
        ec._last_watering_ts = None

        ec.stop_watering()

        self.assertIsNone(ec._last_watering_ts)

    # ── cooldown blocks second start ──────────────────────────────────────────

    @patch("app.esp_client._get", return_value=_fake_resp())
    @patch("app.esp_client._save_cooldown")
    @patch("app.settings.get_settings", return_value={"watchdog_enabled": False})
    def test_cooldown_blocks_second_start(self, _gs, _sc, _get):
        import app.esp_client as ec
        ec.start_watering(60)
        resp, err = ec.start_watering(60)
        self.assertIsNone(resp)
        self.assertIn("cooldown", err)

    # ── force_start bypasses cooldown ─────────────────────────────────────────

    @patch("app.esp_client._get", return_value=_fake_resp())
    @patch("app.esp_client._save_cooldown")
    @patch("app.settings.get_settings", return_value={"watchdog_enabled": False})
    def test_force_start_bypasses_cooldown(self, _gs, _sc, _get):
        import app.esp_client as ec
        ec._last_watering_ts = time.time()
        # Normal start blocked
        resp, err = ec.start_watering(60)
        self.assertIsNone(resp)
        # Force start succeeds
        resp2, err2 = ec.force_start_watering(60)
        self.assertIsNotNone(resp2)
        self.assertIsNone(err2)

    # ── force_start early stop → short cooldown ───────────────────────────────

    @patch("app.esp_client._get", return_value=_fake_resp())
    @patch("app.esp_client._save_cooldown")
    @patch("app.settings.get_settings", return_value={"watchdog_enabled": True})
    def test_force_start_early_stop_short_cooldown(self, _gs, _sc, _get):
        import app.esp_client as ec
        ec.force_start_watering(120)
        ec._cycle_started_ts = time.time() - 10  # only 10s of 120s

        ec.stop_watering()

        remaining = ec.cooldown_remaining()
        self.assertLessEqual(remaining, ec.MIN_COOLDOWN_SECONDS + 2)

    # ── cycle state cleared after stop ────────────────────────────────────────

    @patch("app.esp_client._get", return_value=_fake_resp())
    @patch("app.esp_client._save_cooldown")
    @patch("app.settings.get_settings", return_value={"watchdog_enabled": True})
    def test_cycle_state_cleared_after_stop(self, _gs, _sc, _get):
        import app.esp_client as ec
        ec.start_watering(60)
        ec.stop_watering()
        self.assertEqual(ec._watering_state, "idle")
        self.assertIsNone(ec._cycle_started_ts)
        self.assertIsNone(ec._cycle_duration)

    # ── get_status includes watering_state ────────────────────────────────────

    @patch("app.esp_client._get")
    def test_get_status_includes_local_state(self, mock_get):
        import app.esp_client as ec
        r = MagicMock()
        r.ok = True
        r.json.return_value = {"relay": "off"}
        mock_get.return_value = r

        status = ec.get_status()
        self.assertIn("watering_state", status)
        self.assertIn("cooldown", status)
        self.assertIn("cooldown_remaining", status)


class TestWatchdogCooldown(unittest.TestCase):
    """Watchdog fires → full cooldown should be applied."""

    def setUp(self):
        _reset_esp_client()

    @patch("app.settings.get_settings", return_value={"watchdog_enabled": True})
    def test_watchdog_trigger_sets_full_cooldown(self, _gs):
        import app.esp_client as ec

        with ec._lock:
            ec._watering_state   = "watering"
            ec._cycle_started_ts = time.time()
            ec._cycle_duration   = 60

            # Replicate what the watchdog _trigger does (without the HTTP call or sleep)
            ec._set_full_cooldown()
            ec._clear_cycle_state()

        remaining = ec.cooldown_remaining()
        self.assertGreater(remaining, ec.COOLDOWN_SECONDS - 5)
        self.assertEqual(ec._watering_state, "idle")


if __name__ == "__main__":
    unittest.main()
