"""Deck Alarm: clock alarms, a countdown timer, and a wall-clock chime.

The Python backend owns all scheduling so alarms fire while a game is
running and the Quick Access panel is closed. The frontend only shows
settings and turns backend events into Steam toasts.

Scheduling is clock-based, not duration-based: every tick compares the
wall clock against each item's next due time. If the Deck was suspended,
timers freeze and the first tick after waking sees the real time, so no
suspend/resume hook is needed. An item due more than GRACE_SECONDS ago
(e.g. the Deck slept through it) is skipped silently and rescheduled,
never blasted late.

Sound is played by the backend through the Deck user's PipeWire session
(pw-play, then paplay, then aplay). The backend deliberately has NO
"root" flag in plugin.json, so it runs as the deck user and can reach
that session directly. The chime WAV is synthesized with the standard
library (no bundled audio file), scaled by the volume setting. If every
player fails, the backend emits a sound_failed event and the frontend
plays a WebAudio fallback beep, so a silent backend never means a
silent alarm.
"""

import asyncio
import logging
import math
import os
import shutil
import struct
import subprocess
import time
import uuid
import wave
from datetime import datetime, timedelta

import decky
from settings import SettingsManager

SETTINGS_KEY = "config"
EVENT_FIRED = "deck_alarm/fired"
EVENT_SOUND_FAILED = "deck_alarm/sound_failed"

# How late an item may still fire. Anything later is treated as missed
# during suspend and rescheduled without firing.
GRACE_SECONDS = 120.0
TICK_SECONDS = 5.0

CHIME_MODES = ("off", "15", "30", "60")
MAX_ALARMS = 8

DEFAULT_CONFIG = {
    "sound_enabled": True,
    "volume": 80,
    "alarm_repeats": 3,
    "chime_repeats": 1,
    "chime_mode": "off",
    "chime_toast": True,
    "alarms": [],
    "timer": {"duration_minutes": 30, "ends_at": 0.0, "label": "", "active": False},
    "snooze_due": 0.0,
    "snooze_label": "",
    "last_fired": None,
    "sound_last": None,
}


def _as_bool(value, default):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _as_int(value, default, lo, hi):
    try:
        result = int(value)
    except (TypeError, ValueError):
        return default
    return min(hi, max(lo, result))


def sanitize_alarm(raw):
    """Return a clean alarm dict, or None if the raw value is unusable."""
    if not isinstance(raw, dict):
        return None
    alarm_id = str(raw.get("id") or uuid.uuid4().hex[:8])
    label = str(raw.get("label") or "").strip()[:60]
    repeat = str(raw.get("repeat") or "daily")
    if repeat not in ("daily", "once"):
        repeat = "daily"
    return {
        "id": alarm_id,
        "hour": _as_int(raw.get("hour"), 8, 0, 23),
        "minute": _as_int(raw.get("minute"), 0, 0, 59),
        "label": label,
        "enabled": _as_bool(raw.get("enabled"), True),
        "repeat": repeat,
    }


def sanitize_config(raw):
    """Merge user config over the defaults, with bounds checking."""
    config = {
        "sound_enabled": DEFAULT_CONFIG["sound_enabled"],
        "volume": DEFAULT_CONFIG["volume"],
        "alarm_repeats": DEFAULT_CONFIG["alarm_repeats"],
        "chime_repeats": DEFAULT_CONFIG["chime_repeats"],
        "chime_mode": DEFAULT_CONFIG["chime_mode"],
        "chime_toast": DEFAULT_CONFIG["chime_toast"],
        "alarms": [],
        "timer": dict(DEFAULT_CONFIG["timer"]),
        "snooze_due": 0.0,
        "snooze_label": "",
        "last_fired": None,
        "sound_last": None,
    }
    if not isinstance(raw, dict):
        return config
    config["sound_enabled"] = _as_bool(raw.get("sound_enabled"), True)
    config["volume"] = _as_int(raw.get("volume"), 80, 0, 100)
    config["alarm_repeats"] = _as_int(raw.get("alarm_repeats"), 3, 1, 5)
    config["chime_repeats"] = _as_int(raw.get("chime_repeats"), 1, 1, 5)
    mode = str(raw.get("chime_mode") or "off")
    config["chime_mode"] = mode if mode in CHIME_MODES else "off"
    config["chime_toast"] = _as_bool(raw.get("chime_toast"), True)
    alarms = raw.get("alarms")
    if isinstance(alarms, list):
        seen = set()
        for item in alarms[:MAX_ALARMS]:
            alarm = sanitize_alarm(item)
            if alarm is not None and alarm["id"] not in seen:
                seen.add(alarm["id"])
                config["alarms"].append(alarm)
    timer = raw.get("timer")
    if isinstance(timer, dict):
        try:
            ends_at = float(timer.get("ends_at") or 0.0)
        except (TypeError, ValueError):
            ends_at = 0.0
        config["timer"] = {
            "duration_minutes": _as_int(timer.get("duration_minutes"), 30, 1, 480),
            "ends_at": max(0.0, ends_at),
            "label": str(timer.get("label") or "").strip()[:60],
            "active": _as_bool(timer.get("active"), False),
        }
    try:
        config["snooze_due"] = max(0.0, float(raw.get("snooze_due") or 0.0))
    except (TypeError, ValueError):
        config["snooze_due"] = 0.0
    config["snooze_label"] = str(raw.get("snooze_label") or "").strip()[:60]
    last = raw.get("last_fired")
    if isinstance(last, dict) and "label" in last and "at" in last:
        config["last_fired"] = last
    sound_last = raw.get("sound_last")
    if isinstance(sound_last, dict):
        config["sound_last"] = sound_last
    return config


def next_alarm_occurrence(hour, minute, now):
    """Next epoch time for a daily HH:MM alarm, strictly after ``now``."""
    local = datetime.fromtimestamp(now)
    candidate = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    while candidate.timestamp() <= now:
        candidate += timedelta(days=1)
    return candidate.timestamp()


def next_chime_time(mode, now):
    """Next epoch boundary for a chime every ``mode`` minutes, aligned
    to the wall clock (:00/:30 for 30, :00/:15/:30/:45 for 15, :00 for 60).
    Epoch boundaries align to those clock times in every timezone whose
    UTC offset is a multiple of 15 minutes."""
    if mode == "off":
        return 0.0
    interval = int(mode) * 60
    return (int(now) // interval + 1) * interval


def format_time_12h(hour, minute):
    """Display time in 12-hour form, e.g. 20:00 -> "8:00 PM".

    Scheduling stays 24-hour internally; only what the user sees
    (panel, toasts, last-fired) goes through this.
    """
    hour = int(hour)
    minute = int(minute)
    suffix = "AM" if hour < 12 else "PM"
    hour12 = hour % 12 or 12
    return "{}:{:02d} {}".format(hour12, minute, suffix)


def format_datetime_12h(moment):
    """12-hour display form for a datetime, e.g. 12:00 -> "12:00 PM"."""
    return format_time_12h(moment.hour, moment.minute)


def alarm_label(alarm):
    if alarm.get("label"):
        return alarm["label"]
    return "Alarm {}".format(format_time_12h(alarm["hour"], alarm["minute"]))


def reconcile_schedule(old_schedule, alarms, now):
    """Keep a next-due time per alarm id, recomputing only for alarms
    whose time changed or that are new. Disabled alarms drop out."""
    schedule = {}
    for alarm in alarms:
        if not alarm["enabled"]:
            continue
        key = alarm["id"]
        old = old_schedule.get(key) if isinstance(old_schedule, dict) else None
        old_time = old.get("due") if isinstance(old, dict) else None
        old_hour = old.get("hour") if isinstance(old, dict) else None
        old_minute = old.get("minute") if isinstance(old, dict) else None
        if (
            old_time is not None
            and old_hour == alarm["hour"]
            and old_minute == alarm["minute"]
            and old_time > now - GRACE_SECONDS
        ):
            schedule[key] = {
                "due": old_time,
                "hour": alarm["hour"],
                "minute": alarm["minute"],
            }
        else:
            schedule[key] = {
                "due": next_alarm_occurrence(alarm["hour"], alarm["minute"], now),
                "hour": alarm["hour"],
                "minute": alarm["minute"],
            }
    return schedule


def generate_chime_wav(volume, sample_rate=44100):
    """Synthesize a three-note chime (E5 -> C#6 -> E6) as WAV bytes.

    ``volume`` is 0-100 and scales the amplitude, so one function serves
    every player uniformly instead of relying on player volume flags.
    """
    notes = [(880.00, 0.00, 0.35), (1108.73, 0.18, 0.35), (1318.51, 0.36, 0.50)]
    duration = 0.95
    total = int(sample_rate * duration)
    amplitude = 0.65 * (max(0, min(100, int(volume))) / 100.0)
    frames = bytearray()
    for i in range(total):
        t = i / sample_rate
        sample = 0.0
        for freq, start, length in notes:
            if start <= t < start + length:
                age = t - start
                # 10 ms attack, exponential decay so it rings, not clicks.
                envelope = min(1.0, age / 0.01) * math.exp(-3.0 * age)
                sample += math.sin(2.0 * math.pi * freq * t) * envelope
        value = int(max(-1.0, min(1.0, sample * amplitude)) * 32767)
        frames += struct.pack("<h", value)
    import io

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(bytes(frames))
    return buffer.getvalue()


def session_env():
    """Environment for talking to the Deck user's PipeWire session.

    Decky runs this backend as the deck user (no "root" flag), so the
    session socket is normally reachable already. Set the runtime dir
    and Pulse socket defensively, from decky's own constants when they
    are available, so a stripped environment does not silence alarms.
    """
    env = dict(os.environ)
    user = getattr(decky, "DECKY_USER", "") or os.environ.get("USER") or "deck"
    home = getattr(decky, "DECKY_USER_HOME", "") or os.path.expanduser("~" + user)
    try:
        import pwd

        uid = pwd.getpwnam(user).pw_uid
    except Exception:  # noqa: BLE001 - fall back to the current uid
        uid = os.getuid()
    runtime_dir = "/run/user/{}".format(uid)
    if os.path.isdir(runtime_dir):
        env.setdefault("XDG_RUNTIME_DIR", runtime_dir)
        pulse_socket = os.path.join(runtime_dir, "pulse", "native")
        if os.path.exists(pulse_socket):
            env.setdefault("PULSE_SERVER", "unix:" + pulse_socket)
    if home:
        env.setdefault("HOME", home)
    return env


def _player_prefix(env):
    """If (unexpectedly) running as root, drop to the Deck user for
    audio: PipeWire refuses a root client in another user's session."""
    if os.geteuid() != 0:
        return []
    user = getattr(decky, "DECKY_USER", "") or "deck"
    if not user or user == "root":
        return []
    if shutil.which("runuser"):
        return ["runuser", "-u", user, "--"]
    if shutil.which("sudo"):
        return ["sudo", "-u", user, "env", "XDG_RUNTIME_DIR=" + env.get("XDG_RUNTIME_DIR", "")]
    return []


def play_sound_sync(wav_path, repeats, volume, timeout=12.0):
    """Play the chime WAV ``repeats`` times. Returns (ok, player, error).

    Tries pw-play, then paplay, then aplay. A player that exits
    non-zero is abandoned for the next one; a missing player is
    skipped. No exception escapes: callers always get a result dict.
    """
    if volume <= 0:
        return True, "", "muted (volume 0)"
    env = session_env()
    prefix = _player_prefix(env)
    for player in ("pw-play", "paplay", "aplay"):
        exe = shutil.which(player)
        if not exe:
            continue
        try:
            for _ in range(max(1, repeats)):
                result = subprocess.run(
                    prefix + [exe, wav_path],
                    timeout=timeout,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                if result.returncode != 0:
                    raise RuntimeError("player exited with {}".format(result.returncode))
                time.sleep(0.35)
            return True, player, ""
        except Exception as exc:  # noqa: BLE001 - try the next player
            last_error = "{}: {}".format(player, exc)
            continue
    return False, "", last_error if "last_error" in locals() else "no audio player found (pw-play/paplay/aplay)"


class DeckAlarm:
    def __init__(self):
        self._config = dict(DEFAULT_CONFIG)
        self._schedule = {}
        self._next_chime = 0.0
        self._task = None
        self._wav_path = ""
        self._wav_volume = -1

    def _wav_file(self, volume):
        """Path to a chime WAV synthesized at ``volume``. Regenerated
        when the volume changes; kept under the runtime dir."""
        runtime_dir = getattr(decky, "DECKY_PLUGIN_RUNTIME_DIR", "") or "/tmp"
        try:
            os.makedirs(runtime_dir, exist_ok=True)
        except OSError:
            runtime_dir = "/tmp"
        path = os.path.join(runtime_dir, "deck-alarm-chime.wav")
        if self._wav_path != path or self._wav_volume != volume:
            try:
                with open(path, "wb") as handle:
                    handle.write(generate_chime_wav(volume))
                self._wav_path = path
                self._wav_volume = volume
            except OSError as exc:
                logging.error("could not write chime wav: %s", exc)
                return ""
        return path

    def _save(self):
        self.settings.setSetting(SETTINGS_KEY, self._config)

    def _reschedule(self, now):
        self._schedule = reconcile_schedule(self._schedule, self._config["alarms"], now)
        mode = self._config["chime_mode"]
        if mode == "off":
            self._next_chime = 0.0
        elif self._next_chime <= now:
            self._next_chime = next_chime_time(mode, now)

    def _due_events(self, now):
        """Collect what is due at ``now`` and advance the schedule.

        Returns (events, config_changed). Events are dicts with kind,
        label and display time. Missed-by-more-than-grace items advance
        silently. One-off alarms disable themselves after firing.
        """
        events = []
        changed = False
        alarms_by_id = {a["id"]: a for a in self._config["alarms"]}

        for alarm_id, entry in list(self._schedule.items()):
            due = entry["due"]
            if due > now:
                continue
            alarm = alarms_by_id.get(alarm_id)
            if alarm is None:
                del self._schedule[alarm_id]
                continue
            if now - due <= GRACE_SECONDS:
                events.append(
                    {
                        "kind": "alarm",
                        "label": alarm_label(alarm),
                        "time": format_time_12h(alarm["hour"], alarm["minute"]),
                    }
                )
                if alarm["repeat"] == "once":
                    alarm["enabled"] = False
                    changed = True
            # Advance regardless of whether it fired, so a missed alarm
            # does not fire again on the next tick.
            self._schedule[alarm_id] = {
                "due": next_alarm_occurrence(alarm["hour"], alarm["minute"], now),
                "hour": alarm["hour"],
                "minute": alarm["minute"],
            }
            if alarm["repeat"] == "once" and not alarm["enabled"]:
                del self._schedule[alarm_id]

        timer = self._config["timer"]
        if timer["active"] and timer["ends_at"] > 0 and timer["ends_at"] <= now:
            if now - timer["ends_at"] <= GRACE_SECONDS:
                events.append(
                    {
                        "kind": "timer",
                        "label": timer["label"] or "Timer done",
                        "time": format_datetime_12h(datetime.fromtimestamp(now)),
                    }
                )
            timer["active"] = False
            timer["ends_at"] = 0.0
            changed = True

        if self._config["snooze_due"] > 0 and self._config["snooze_due"] <= now:
            if now - self._config["snooze_due"] <= GRACE_SECONDS:
                events.append(
                    {
                        "kind": "snooze",
                        "label": self._config["snooze_label"] or "Snoozed alarm",
                        "time": format_datetime_12h(datetime.fromtimestamp(now)),
                    }
                )
            self._config["snooze_due"] = 0.0
            self._config["snooze_label"] = ""
            changed = True

        if self._next_chime > 0 and self._next_chime <= now:
            if now - self._next_chime <= GRACE_SECONDS and self._config["chime_toast"]:
                events.append(
                    {
                        "kind": "chime",
                        "label": "It's {}".format(
                            format_datetime_12h(datetime.fromtimestamp(self._next_chime))
                        ),
                        "time": format_datetime_12h(datetime.fromtimestamp(self._next_chime)),
                    }
                )
            elif now - self._next_chime <= GRACE_SECONDS and not self._config["chime_toast"]:
                # Sound-only chime: still an event, the frontend toasts
                # nothing for it (it checks chime_toast via the payload).
                events.append(
                    {
                        "kind": "chime",
                        "label": "It's {}".format(
                            format_datetime_12h(datetime.fromtimestamp(self._next_chime))
                        ),
                        "time": format_datetime_12h(datetime.fromtimestamp(self._next_chime)),
                        "silent_toast": True,
                    }
                )
            self._next_chime = next_chime_time(self._config["chime_mode"], now)

        return events, changed

    async def _play_and_report(self, event, repeats):
        """Play sound in a thread; if it fails, tell the frontend so it
        can fall back to a WebAudio beep."""
        if not self._config["sound_enabled"]:
            self._config["sound_last"] = {"ok": True, "player": "", "error": "sound off", "at": time.time()}
            return
        wav_path = self._wav_file(self._config["volume"])
        if not wav_path:
            await decky.emit(EVENT_SOUND_FAILED, dict(event))
            return
        ok, player, error = await asyncio.to_thread(
            play_sound_sync, wav_path, repeats, self._config["volume"]
        )
        self._config["sound_last"] = {"ok": ok, "player": player, "error": error, "at": time.time()}
        if not ok:
            logging.error("Deck Alarm sound failed: %s", error)
            await decky.emit(EVENT_SOUND_FAILED, dict(event))

    async def _fire(self, event, now):
        self._config["last_fired"] = {
            "kind": event["kind"],
            "label": event["label"],
            "time": event.get("time", ""),
            "at": now,
        }
        repeats = (
            self._config["chime_repeats"]
            if event["kind"] == "chime"
            else self._config["alarm_repeats"]
        )
        # Toast first (instant), sound in the background. The frontend
        # only falls back to its own beep if the backend reports failure.
        await decky.emit(EVENT_FIRED, dict(event))
        asyncio.create_task(self._play_and_report(event, repeats))

    async def _tick(self):
        now = time.time()
        events, changed = self._due_events(now)
        if changed:
            self._save()
        for event in events:
            await self._fire(event, now)

    async def _scheduler_loop(self):
        while True:
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - scheduler must not die
                logging.error("Deck Alarm scheduler error: %s", exc)
            await asyncio.sleep(TICK_SECONDS)

    def register(self):
        self._reschedule(time.time())
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._scheduler_loop())

    def unregister(self):
        if self._task is not None:
            self._task.cancel()
            self._task = None


class Plugin:
    async def _main(self):
        self.settings = SettingsManager(
            name="config", settings_directory=decky.DECKY_PLUGIN_SETTINGS_DIR
        )
        saved = self.settings.getSetting(SETTINGS_KEY)
        self._alarm = DeckAlarm()
        self._alarm.settings = self.settings
        if isinstance(saved, dict):
            self._alarm._config = sanitize_config(saved)
        self._alarm.register()
        decky.logger.info("Deck Alarm started")

    async def _unload(self):
        self._alarm.unregister()
        decky.logger.info("Deck Alarm stopped")

    async def get_config(self):
        return self._alarm._config

    async def set_config(self, config):
        self._alarm._config = sanitize_config(config)
        self._alarm._save()
        self._alarm._reschedule(time.time())
        return True

    async def get_status(self):
        now = time.time()
        config = self._alarm._config
        next_alarm = None
        for alarm_id, entry in self._alarm._schedule.items():
            alarm = next(
                (a for a in config["alarms"] if a["id"] == alarm_id), None
            )
            if alarm is None:
                continue
            if next_alarm is None or entry["due"] < next_alarm["due"]:
                next_alarm = {
                    "label": alarm_label(alarm),
                    "time": format_time_12h(alarm["hour"], alarm["minute"]),
                    "due": entry["due"],
                    "in_seconds": max(0, int(entry["due"] - now)),
                }
        timer = config["timer"]
        return {
            "now": now,
            "next_alarm": next_alarm,
            "timer_active": bool(timer["active"]),
            "timer_remaining_seconds": max(0, int(timer["ends_at"] - now))
            if timer["active"]
            else 0,
            "timer_label": timer["label"],
            "chime_mode": config["chime_mode"],
            "next_chime": self._alarm._next_chime,
            "next_chime_in_seconds": max(0, int(self._alarm._next_chime - now))
            if self._alarm._next_chime
            else 0,
            "last_fired": config["last_fired"],
            "sound_last": config["sound_last"],
        }

    async def start_timer(self, duration_minutes, label=""):
        duration = _as_int(duration_minutes, 30, 1, 480)
        self._alarm._config["timer"] = {
            "duration_minutes": duration,
            "ends_at": time.time() + duration * 60,
            "label": str(label or "").strip()[:60],
            "active": True,
        }
        self._alarm._save()
        return True

    async def cancel_timer(self):
        self._alarm._config["timer"]["active"] = False
        self._alarm._config["timer"]["ends_at"] = 0.0
        self._alarm._save()
        return True

    async def snooze_last(self, minutes=5):
        last = self._alarm._config["last_fired"]
        if not isinstance(last, dict):
            return False
        if time.time() - float(last.get("at") or 0) > 15 * 60:
            return False
        delay = _as_int(minutes, 5, 1, 60)
        self._alarm._config["snooze_due"] = time.time() + delay * 60
        self._alarm._config["snooze_label"] = str(last.get("label") or "Snoozed alarm")
        self._alarm._save()
        return True

    async def test_sound(self):
        if not self._alarm._config["sound_enabled"]:
            return {"ok": False, "player": "", "error": "sound is off"}
        wav_path = self._alarm._wav_file(self._alarm._config["volume"])
        if not wav_path:
            return {"ok": False, "player": "", "error": "could not create chime sound"}
        ok, player, error = await asyncio.to_thread(
            play_sound_sync,
            wav_path,
            self._alarm._config["alarm_repeats"],
            self._alarm._config["volume"],
        )
        self._alarm._config["sound_last"] = {
            "ok": ok,
            "player": player,
            "error": error,
            "at": time.time(),
        }
        self._alarm._save()
        return {"ok": ok, "player": player, "error": error}
