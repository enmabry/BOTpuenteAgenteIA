"""Unit and integration tests for power_guard and keep-awake configuration."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bot
import power_guard


class TestPowerGuardHelpers(unittest.TestCase):
    def test_normalize_inhibit_what(self) -> None:
        self.assertEqual(power_guard.normalize_inhibit_what("idle:sleep"), "idle:sleep")
        self.assertEqual(
            power_guard.normalize_inhibit_what(" SLEEP : idle : handle-lid-switch : sleep "),
            "sleep:idle:handle-lid-switch",
        )
        with self.assertRaises(ValueError):
            power_guard.normalize_inhibit_what("idle:invalid-token")
        with self.assertRaises(ValueError):
            power_guard.normalize_inhibit_what("  :  ")

    def test_read_power_status_discharging_laptop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bat = root / "BAT0"
            bat.mkdir()
            (bat / "type").write_text("Battery\n", encoding="utf-8")
            (bat / "capacity").write_text("62\n", encoding="utf-8")
            (bat / "status").write_text("Discharging\n", encoding="utf-8")

            ac = root / "AC"
            ac.mkdir()
            (ac / "type").write_text("Mains\n", encoding="utf-8")
            (ac / "online").write_text("0\n", encoding="utf-8")

            status = power_guard.read_power_status(root)
            self.assertEqual(status.battery_percent, 62)
            self.assertEqual(status.battery_status, "Discharging")
            self.assertFalse(status.ac_online)
            self.assertEqual(status.format_short(), "🔋 62% (en batería)")

    def test_read_power_status_charging_laptop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bat = root / "BAT0"
            bat.mkdir()
            (bat / "type").write_text("Battery\n", encoding="utf-8")
            (bat / "capacity").write_text("88\n", encoding="utf-8")
            (bat / "status").write_text("Charging\n", encoding="utf-8")

            ac = root / "AC"
            ac.mkdir()
            (ac / "type").write_text("Mains\n", encoding="utf-8")
            (ac / "online").write_text("1\n", encoding="utf-8")

            status = power_guard.read_power_status(root)
            self.assertEqual(status.format_short(), "🔌 88% (cargando)")

    def test_bot_load_config_keep_awake_options(self) -> None:
        base_env = {
            "BOT_TOKEN": "999999:valid-token-value",
            "ALLOWED_USER_ID": "12345",
            "DEFAULT_WORKDIR": str(Path.cwd()),
        }
        with mock.patch("bot.load_dotenv"), mock.patch.dict(os.environ, base_env, clear=True):
            cfg_default = bot.load_config()
        self.assertTrue(cfg_default.keep_awake)
        self.assertEqual(cfg_default.keep_awake_what, "idle:sleep")

        custom_env = {
            **base_env,
            "KEEP_AWAKE": "false",
            "KEEP_AWAKE_WHAT": "idle:sleep:handle-lid-switch",
        }
        with mock.patch("bot.load_dotenv"), mock.patch.dict(os.environ, custom_env, clear=True):
            cfg_custom = bot.load_config()
        self.assertFalse(cfg_custom.keep_awake)
        self.assertEqual(cfg_custom.keep_awake_what, "idle:sleep:handle-lid-switch")


@unittest.skipUnless(power_guard.PowerGuard.is_available(), "systemd-inhibit not available")
class TestPowerGuardLive(unittest.TestCase):
    def test_enable_switch_and_disable_inhibit_lock(self) -> None:
        who = "BOTpuenteAgenteIA-UnitTest"
        guard = power_guard.PowerGuard(who=who)
        try:
            ok, _ = guard.enable("idle:sleep", why="unit test")
            self.assertTrue(ok)
            self.assertTrue(guard.is_active)
            self.assertEqual(guard.current_what, "idle:sleep")

            listed = subprocess.check_output(["systemd-inhibit", "--list"], text=True)
            self.assertIn(who, listed)

            ok2, _ = guard.enable("idle:sleep:handle-lid-switch", why="unit test lid")
            self.assertTrue(ok2)
            self.assertEqual(guard.current_what, "idle:sleep:handle-lid-switch")

            ok_bad, _ = guard.enable("invalid-mode")
            self.assertFalse(ok_bad)
            # Failed enable must not disturb the existing lock.
            self.assertTrue(guard.is_active)

            self.assertTrue(guard.disable())
            self.assertFalse(guard.is_active)
            self.assertIsNone(guard.current_what)

            listed_after = subprocess.check_output(["systemd-inhibit", "--list"], text=True)
            self.assertNotIn(who, listed_after)
        finally:
            guard.disable()


if __name__ == "__main__":
    unittest.main()
