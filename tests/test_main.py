"""Unit tests for Deck Alarm's pure backend logic.

The Decky runtime (``decky`` / ``settings`` modules) does not exist on
a dev machine, so stub them before importing ``main``. Only pure
scheduling, sanitizing, and WAV synthesis are exercised here; PipeWire
playback and Steam toasts still need a real Steam Deck.
"""

import io
import os
import sys
import types
import unittest
import wave
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_decky = types.ModuleType("decky")
_decky.DECKY_PLUGIN_SETTINGS_DIR = "/tmp/deck-alarm-settings"
_decky.DECKY_PLUGIN_RUNTIME_DIR = "/tmp/deck-alarm-runtime"
_decky.DECKY_USER = "deck"
_decky.DECKY_USER_HOME = "/home/deck"


class _Logger:
    def info(self, *args, **kwargs):
        pass

    def error(self, *args, **kwargs):
        pass


_decky.logger = _Logger()


async def _emit(event, *args):
    return None


_decky.emit = _emit
sys.modules["decky"] = _decky

_settings = types.ModuleType("settings")


class _SettingsManager:
    def __init__(self, *args, **kwargs):
        self._store = {}

    def getSetting(self, key):
        return self._store.get(key)

    def setSetting(self, key, value):
        self._store[key] = value


_settings.SettingsManager = _SettingsManager
sys.modules["settings"] = _settings

import main  # noqa: E402


def _epoch(year, month, day, hour, minute, second=0):
    return datetime(year, month, day, hour, minute, second).timestamp()


class SanitizeTest(unittest.TestCase):
    def test_defaults_when_empty(self):
        config = main.sanitize_config({})
        self.assertTrue(config["sound_enabled"])
        self.assertEqual(config["volume"], 80)
        self.assertEqual(config["chime_mode"], "off")
        self.assertEqual(config["alarms"], [])

    def test_bounds_and_bad_mode(self):
        config = main.sanitize_config(
            {"volume": 250, "alarm_repeats": 99, "chime_mode": "45", "alarms": "nope"}
        )
        self.assertEqual(config["volume"], 100)
        self.assertEqual(config["alarm_repeats"], 5)
        self.assertEqual(config["chime_mode"], "off")
        self.assertEqual(config["alarms"], [])

    def test_alarm_clamping_and_dedup(self):
        config = main.sanitize_config(
            {
                "alarms": [
                    {"id": "a", "hour": 99, "minute": -3, "label": "  Hi  ", "repeat": "bogus"},
                    {"id": "a", "hour": 9, "minute": 30},
                    {"hour": 7, "minute": 15, "enabled": False},
                ]
            }
        )
        self.assertEqual(len(config["alarms"]), 2)
        self.assertEqual(config["alarms"][0]["hour"], 23)
        self.assertEqual(config["alarms"][0]["minute"], 0)
        self.assertEqual(config["alarms"][0]["label"], "Hi")
        self.assertEqual(config["alarms"][0]["repeat"], "daily")
        self.assertFalse(config["alarms"][1]["enabled"])

    def test_max_alarms(self):
        config = main.sanitize_config(
            {"alarms": [{"id": str(i), "hour": 8, "minute": 0} for i in range(20)]}
        )
        self.assertEqual(len(config["alarms"]), main.MAX_ALARMS)


class SchedulingTest(unittest.TestCase):
    def test_next_alarm_today_and_tomorrow(self):
        now = _epoch(2026, 11, 30, 7, 0)
        self.assertEqual(
            main.next_alarm_occurrence(8, 30, now), _epoch(2026, 11, 30, 8, 30)
        )
        self.assertEqual(
            main.next_alarm_occurrence(6, 0, now), _epoch(2026, 12, 1, 6, 0)
        )

    def test_next_alarm_strictly_after_now(self):
        now = _epoch(2026, 11, 30, 8, 30)
        self.assertEqual(
            main.next_alarm_occurrence(8, 30, now), _epoch(2026, 12, 1, 8, 30)
        )

    def test_next_chime_alignment(self):
        # 11:07 -> next :15 is 11:15 for 15-min, 11:30 for 30-min, 12:00 for 60.
        now = _epoch(2026, 11, 30, 11, 7)
        self.assertEqual(
            datetime.fromtimestamp(main.next_chime_time("15", now)).strftime("%H:%M"),
            "11:15",
        )
        self.assertEqual(
            datetime.fromtimestamp(main.next_chime_time("30", now)).strftime("%H:%M"),
            "11:30",
        )
        self.assertEqual(
            datetime.fromtimestamp(main.next_chime_time("60", now)).strftime("%H:%M"),
            "12:00",
        )
        self.assertEqual(main.next_chime_time("off", now), 0.0)

    def test_reconcile_keeps_existing_due(self):
        now = _epoch(2026, 11, 30, 7, 0)
        alarms = [{"id": "a", "hour": 8, "minute": 30, "label": "", "enabled": True, "repeat": "daily"}]
        old = {"a": {"due": now + 3600, "hour": 8, "minute": 30}}
        schedule = main.reconcile_schedule(old, alarms, now)
        self.assertEqual(schedule["a"]["due"], now + 3600)

    def test_reconcile_recomputes_changed_time(self):
        now = _epoch(2026, 11, 30, 7, 0)
        alarms = [{"id": "a", "hour": 9, "minute": 0, "label": "", "enabled": True, "repeat": "daily"}]
        old = {"a": {"due": now + 3600, "hour": 8, "minute": 30}}
        schedule = main.reconcile_schedule(old, alarms, now)
        self.assertEqual(schedule["a"]["due"], _epoch(2026, 11, 30, 9, 0))


class DueEventsTest(unittest.TestCase):
    def _alarm_state(self, now, **overrides):
        alarm = {
            "id": "a",
            "hour": 8,
            "minute": 30,
            "label": "Stretch",
            "enabled": True,
            "repeat": "daily",
        }
        alarm.update(overrides)
        state = main.DeckAlarm()
        state._config = main.sanitize_config(
            {"alarms": [alarm], "chime_mode": "off"}
        )
        state._schedule = main.reconcile_schedule({}, state._config["alarms"], now)
        return state

    def test_alarm_fires_and_advances(self):
        now = _epoch(2026, 11, 30, 7, 0)
        state = self._alarm_state(now)
        due = _epoch(2026, 11, 30, 8, 30)
        events, changed = state._due_events(due + 10)
        self.assertEqual([e["kind"] for e in events], ["alarm"])
        self.assertEqual(events[0]["label"], "Stretch")
        self.assertEqual(events[0]["time"], "8:30 AM")
        self.assertFalse(changed)
        self.assertEqual(
            state._schedule["a"]["due"], _epoch(2026, 12, 1, 8, 30)
        )
        # Second tick at the same time must not re-fire.
        events, _ = state._due_events(due + 12)
        self.assertEqual(events, [])

    def test_missed_alarm_skips_silently(self):
        now = _epoch(2026, 11, 30, 7, 0)
        state = self._alarm_state(now)
        due = _epoch(2026, 11, 30, 8, 30)
        # Wake up 10 minutes late: past the 2-minute grace window.
        events, _ = state._due_events(due + 600)
        self.assertEqual(events, [])
        self.assertEqual(
            state._schedule["a"]["due"], _epoch(2026, 12, 1, 8, 30)
        )

    def test_once_alarm_disables_itself(self):
        now = _epoch(2026, 11, 30, 7, 0)
        state = self._alarm_state(now, repeat="once")
        due = _epoch(2026, 11, 30, 8, 30)
        events, changed = state._due_events(due + 5)
        self.assertEqual(len(events), 1)
        self.assertTrue(changed)
        self.assertFalse(state._config["alarms"][0]["enabled"])
        self.assertNotIn("a", state._schedule)

    def test_timer_fires_once(self):
        state = main.DeckAlarm()
        state._config = main.sanitize_config(
            {
                "timer": {
                    "duration_minutes": 5,
                    "ends_at": _epoch(2026, 11, 30, 8, 5),
                    "label": "Pasta",
                    "active": True,
                }
            }
        )
        events, changed = state._due_events(_epoch(2026, 11, 30, 8, 5) + 3)
        self.assertEqual([e["kind"] for e in events], ["timer"])
        self.assertEqual(events[0]["label"], "Pasta")
        self.assertTrue(changed)
        self.assertFalse(state._config["timer"]["active"])
        events, _ = state._due_events(_epoch(2026, 11, 30, 8, 5) + 6)
        self.assertEqual(events, [])

    def test_chime_fires_at_boundary_and_advances(self):
        state = main.DeckAlarm()
        state._config = main.sanitize_config({"chime_mode": "30"})
        state._next_chime = _epoch(2026, 11, 30, 11, 30)
        events, _ = state._due_events(_epoch(2026, 11, 30, 11, 30) + 2)
        self.assertEqual([e["kind"] for e in events], ["chime"])
        self.assertEqual(events[0]["label"], "It's 11:30 AM")
        self.assertEqual(events[0]["time"], "11:30 AM")
        self.assertEqual(
            datetime.fromtimestamp(state._next_chime).strftime("%H:%M"), "12:00"
        )

    def test_sound_only_chime_is_flagged(self):
        state = main.DeckAlarm()
        state._config = main.sanitize_config({"chime_mode": "60", "chime_toast": False})
        state._next_chime = _epoch(2026, 11, 30, 12, 0)
        events, _ = state._due_events(_epoch(2026, 11, 30, 12, 0) + 2)
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0].get("silent_toast"))

    def test_snooze_fires_and_clears(self):
        state = main.DeckAlarm()
        state._config = main.sanitize_config(
            {"snooze_due": _epoch(2026, 11, 30, 9, 5), "snooze_label": "Stretch"}
        )
        events, changed = state._due_events(_epoch(2026, 11, 30, 9, 5) + 1)
        self.assertEqual([e["kind"] for e in events], ["snooze"])
        self.assertTrue(changed)
        self.assertEqual(state._config["snooze_due"], 0.0)


class FormatTest(unittest.TestCase):
    def test_12_hour_edges(self):
        self.assertEqual(main.format_time_12h(0, 0), "12:00 AM")
        self.assertEqual(main.format_time_12h(0, 5), "12:05 AM")
        self.assertEqual(main.format_time_12h(8, 30), "8:30 AM")
        self.assertEqual(main.format_time_12h(12, 0), "12:00 PM")
        self.assertEqual(main.format_time_12h(12, 30), "12:30 PM")
        self.assertEqual(main.format_time_12h(13, 5), "1:05 PM")
        self.assertEqual(main.format_time_12h(20, 0), "8:00 PM")
        self.assertEqual(main.format_time_12h(23, 59), "11:59 PM")

    def test_unlabeled_alarm_uses_12_hour(self):
        self.assertEqual(
            main.alarm_label({"hour": 20, "minute": 0, "label": ""}),
            "Alarm 8:00 PM",
        )


class SoundTest(unittest.TestCase):
    def test_wav_is_valid_and_volume_scales(self):
        loud = main.generate_chime_wav(100)
        quiet = main.generate_chime_wav(20)
        silent = main.generate_chime_wav(0)
        for data in (loud, quiet, silent):
            with wave.open(io.BytesIO(data), "rb") as wav:
                self.assertEqual(wav.getnchannels(), 1)
                self.assertEqual(wav.getsampwidth(), 2)
                self.assertEqual(wav.getframerate(), 44100)
                self.assertGreater(wav.getnframes(), 40000)

        def peak(data):
            with wave.open(io.BytesIO(data), "rb") as wav:
                frames = wav.readframes(wav.getnframes())
            import struct as _struct

            values = _struct.unpack("<{}h".format(len(frames) // 2), frames)
            return max(abs(v) for v in values)

        self.assertGreater(peak(loud), peak(quiet))
        self.assertEqual(peak(silent), 0)

    def test_no_player_returns_failure_without_raising(self):
        with mock.patch.object(main.shutil, "which", return_value=None):
            ok, player, error = main.play_sound_sync("/nonexistent.wav", 1, 80)
        self.assertFalse(ok)
        self.assertEqual(player, "")
        self.assertIn("no audio player", error)

    def test_volume_zero_skips_playback(self):
        with mock.patch.object(main.subprocess, "run") as run:
            ok, player, _ = main.play_sound_sync("/x.wav", 3, 0)
        self.assertTrue(ok)
        run.assert_not_called()

    def test_failing_player_falls_through_to_next(self):
        calls = []

        def fake_which(name):
            return "/usr/bin/" + name

        def fake_run(cmd, **kwargs):
            calls.append(cmd[-1])
            result = mock.Mock()
            result.returncode = 0 if any("paplay" in part for part in cmd) else 1
            return result

        with (
            mock.patch.object(main.shutil, "which", side_effect=fake_which),
            mock.patch.object(main.subprocess, "run", side_effect=fake_run),
            mock.patch.object(main.time, "sleep", return_value=None),
        ):
            ok, player, _ = main.play_sound_sync("/x.wav", 1, 80)
        self.assertTrue(ok)
        self.assertEqual(player, "paplay")


if __name__ == "__main__":
    unittest.main()
