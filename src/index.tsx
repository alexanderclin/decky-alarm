import {
  ButtonItem,
  PanelSection,
  PanelSectionRow,
  SliderField,
  TextField,
  ToggleField,
} from "@decky/ui";
import { addEventListener, callable, definePlugin, removeEventListener, toaster } from "@decky/api";
import { useEffect, useState } from "react";
import { FaBell } from "react-icons/fa";

export interface Alarm {
  id: string;
  hour: number;
  minute: number;
  label: string;
  enabled: boolean;
  repeat: "daily" | "once";
}

export interface AlarmConfig {
  sound_enabled: boolean;
  volume: number;
  alarm_repeats: number;
  chime_repeats: number;
  chime_mode: string;
  chime_toast: boolean;
  alarms: Alarm[];
  timer: { duration_minutes: number; ends_at: number; label: string; active: boolean };
  snooze_due: number;
  snooze_label: string;
  last_fired: { kind: string; label: string; time: string; at: number } | null;
  sound_last: { ok: boolean; player: string; error: string; at: number } | null;
}

export interface FiredEvent {
  kind: string;
  label: string;
  time?: string;
  silent_toast?: boolean;
}

export interface AlarmStatus {
  now: number;
  next_alarm: { label: string; time: string; due: number; in_seconds: number } | null;
  timer_active: boolean;
  timer_remaining_seconds: number;
  timer_label: string;
  chime_mode: string;
  next_chime: number;
  next_chime_in_seconds: number;
  last_fired: AlarmConfig["last_fired"];
  sound_last: AlarmConfig["sound_last"];
}

const DEFAULT_CONFIG: AlarmConfig = {
  sound_enabled: true,
  volume: 80,
  alarm_repeats: 3,
  chime_repeats: 1,
  chime_mode: "off",
  chime_toast: true,
  alarms: [],
  timer: { duration_minutes: 30, ends_at: 0, label: "", active: false },
  snooze_due: 0,
  snooze_label: "",
  last_fired: null,
  sound_last: null,
};

const CHIME_OPTIONS = [
  { data: "off", label: "Off" },
  { data: "15", label: "Every 15 minutes" },
  { data: "30", label: "Every 30 minutes" },
  { data: "60", label: "Every hour, on the hour" },
];

const getConfig = callable<[], AlarmConfig>("get_config");
const setConfig = callable<[config: AlarmConfig], boolean>("set_config");
const getStatus = callable<[], AlarmStatus>("get_status");
const startTimer = callable<[minutes: number, label: string], boolean>("start_timer");
const cancelTimer = callable<[], boolean>("cancel_timer");
const snoozeLast = callable<[minutes: number], boolean>("snooze_last");
const testSound = callable<[], { ok: boolean; player: string; error: string }>("test_sound");

function formatCountdown(totalSeconds: number): string {
  const s = Math.max(0, Math.floor(totalSeconds));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = s % 60;
  const mm = h > 0 ? `${h}:${String(m).padStart(2, "0")}` : `${m}`;
  return `${mm}:${String(sec).padStart(2, "0")}`;
}

function formatAlarmTime(hour: number, minute: number): string {
  // 12-hour display: 20:00 -> "8:00 PM", 0:00 -> "12:00 AM".
  // Scheduling stays 24-hour internally; only display uses this.
  const suffix = hour < 12 ? "AM" : "PM";
  const hour12 = hour % 12 || 12;
  return `${hour12}:${String(minute).padStart(2, "0")} ${suffix}`;
}

function formatClock(epochSeconds: number): string {
  if (!epochSeconds) return "—";
  const d = new Date(epochSeconds * 1000);
  return formatAlarmTime(d.getHours(), d.getMinutes());
}

// --- Fallback sound -------------------------------------------------------
// Only used when the backend reports its own sound playback failed.
// The backend (PipeWire player) is the primary sound path; this is the
// safety net, and it may stay silent if Steam's webview has audio
// autoplay blocked, which is exactly why the backend path exists.
let fallbackCtx: AudioContext | null = null;

function playFallbackBeeps() {
  try {
    const Ctor =
      (window as unknown as { AudioContext?: typeof AudioContext }).AudioContext ||
      (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
    if (!Ctor) return;
    if (!fallbackCtx) fallbackCtx = new Ctor();
    const ctx = fallbackCtx;
    if (ctx.state === "suspended") void ctx.resume();
    const notes = [880, 1108.73, 1318.51];
    notes.forEach((freq, i) => {
      const start = ctx.currentTime + i * 0.32;
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.value = freq;
      gain.gain.setValueAtTime(0.0001, start);
      gain.gain.exponentialRampToValueAtTime(0.5, start + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, start + 0.3);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(start);
      osc.stop(start + 0.32);
    });
  } catch {
    // Never let a fallback beep break the toast.
  }
}

function toastTitle(kind: string): string {
  if (kind === "timer") return "Timer done";
  if (kind === "chime") return "Chime";
  if (kind === "snooze") return "Snoozed alarm";
  return "Alarm";
}

function Content() {
  const [config, setLocalConfig] = useState<AlarmConfig>(DEFAULT_CONFIG);
  const [loaded, setLoaded] = useState(false);
  const [status, setStatus] = useState<AlarmStatus | null>(null);
  const [newHour, setNewHour] = useState(8);
  const [newMinute, setNewMinute] = useState(0);
  const [newLabel, setNewLabel] = useState("");
  const [newRepeat, setNewRepeat] = useState<"daily" | "once">("daily");
  const [timerMinutes, setTimerMinutes] = useState(30);
  const [timerLabel, setTimerLabel] = useState("");
  const [soundTest, setSoundTest] = useState("");

  useEffect(() => {
    getConfig()
      .then((saved) => {
        if (saved) {
          setLocalConfig({ ...DEFAULT_CONFIG, ...saved });
          setTimerMinutes(
            Math.min(180, Math.max(5, Math.round((saved.timer?.duration_minutes ?? 30) / 5) * 5)),
          );
        }
        setLoaded(true);
      })
      .catch(() => setLoaded(true));
  }, []);

  useEffect(() => {
    const refresh = () => {
      getStatus()
        .then(setStatus)
        .catch(() => undefined);
    };
    refresh();
    const id = setInterval(refresh, 5000);
    return () => clearInterval(id);
  }, []);

  const update = (patch: Partial<AlarmConfig>) => {
    const next = { ...config, ...patch };
    setLocalConfig(next);
    if (loaded) void setConfig(next);
  };

  const updateAlarms = (alarms: Alarm[]) => update({ alarms });

  const addAlarm = () => {
    if (config.alarms.length >= 8) return;
    const alarm: Alarm = {
      id: `a${Date.now().toString(36)}${Math.floor(Math.random() * 10000)}`,
      hour: newHour,
      minute: newMinute,
      label: newLabel.trim(),
      enabled: true,
      repeat: newRepeat,
    };
    updateAlarms([...config.alarms, alarm].sort((a, b) => a.hour * 60 + a.minute - (b.hour * 60 + b.minute)));
    setNewLabel("");
  };

  const lastFiredRecent =
    config.last_fired && Date.now() / 1000 - config.last_fired.at < 15 * 60;

  // Chime picker is a tap-to-cycle button, not a dropdown: no submenu
  // menu for B to escape from, and the current choice is always the
  // button text itself.
  const chimeOptionIndex = Math.max(
    0,
    CHIME_OPTIONS.findIndex((o) => o.data === config.chime_mode),
  );
  const chimeLabel = CHIME_OPTIONS[chimeOptionIndex].label;
  const cycleChime = () => {
    const next = CHIME_OPTIONS[(chimeOptionIndex + 1) % CHIME_OPTIONS.length];
    update({ chime_mode: next.data });
  };

  return (
    <div>
      <PanelSection title="Status">
        <PanelSectionRow>
          <div>
            Next alarm: {status?.next_alarm ? `${status.next_alarm.time} — ${status.next_alarm.label}` : "none"}
            <br />
            Timer:{" "}
            {status?.timer_active
              ? `${formatCountdown(status.timer_remaining_seconds)} left${status.timer_label ? ` — ${status.timer_label}` : ""}`
              : "not running"}
            <br />
            Next chime:{" "}
            {config.chime_mode === "off"
              ? "off"
              : `${formatClock(status?.next_chime ?? 0)} (every ${config.chime_mode} min)`}
            <br />
            Last fired:{" "}
            {config.last_fired
              ? config.last_fired.kind === "chime"
                ? config.last_fired.label
                : `${config.last_fired.label} at ${config.last_fired.time}`
              : "—"}
            <br />
            Last sound:{" "}
            {config.sound_last
              ? config.sound_last.ok
                ? config.sound_last.player
                  ? `played (${config.sound_last.player})`
                  : "played"
                : `FAILED: ${config.sound_last.error}`
              : "not played yet — use Test sound"}
          </div>
        </PanelSectionRow>
        {lastFiredRecent ? (
          <PanelSectionRow>
            <ButtonItem
              layout="below"
              onClick={() => {
                void snoozeLast(5).then((ok) => {
                  if (ok) void getConfig().then((c) => c && setLocalConfig({ ...DEFAULT_CONFIG, ...c }));
                });
              }}
            >
              Snooze last alarm 5 min
            </ButtonItem>
          </PanelSectionRow>
        ) : null}
      </PanelSection>

      <PanelSection title="New alarm">
        <PanelSectionRow>
          <SliderField
            label="Hour"
            value={newHour}
            min={0}
            max={23}
            step={1}
            showValue
            onChange={(v) => setNewHour(v)}
          />
        </PanelSectionRow>
        <PanelSectionRow>
          <SliderField
            label="Minute"
            value={newMinute}
            min={0}
            max={59}
            step={1}
            showValue
            onChange={(v) => setNewMinute(v)}
          />
        </PanelSectionRow>
        <PanelSectionRow>
          <TextField
            label="Label (optional)"
            value={newLabel}
            placeholder="e.g. Stretch, dinner"
            onChange={(e) => setNewLabel(e.target.value)}
          />
        </PanelSectionRow>
        <PanelSectionRow>
          <ToggleField
            label="Repeat every day"
            description="Off means it fires once, then turns itself off."
            checked={newRepeat === "daily"}
            onChange={(checked) => setNewRepeat(checked ? "daily" : "once")}
          />
        </PanelSectionRow>
        <PanelSectionRow>
          <div>New alarm: {formatAlarmTime(newHour, newMinute)}</div>
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem layout="below" disabled={config.alarms.length >= 8} onClick={addAlarm}>
            Add alarm {formatAlarmTime(newHour, newMinute)}
            {config.alarms.length >= 8 ? " (max 8)" : ""}
          </ButtonItem>
        </PanelSectionRow>
      </PanelSection>

      {config.alarms.map((alarm) => (
        <PanelSection
          key={alarm.id}
          title={`${formatAlarmTime(alarm.hour, alarm.minute)}${alarm.label ? ` — ${alarm.label}` : ""}`}
        >
          <PanelSectionRow>
            <ToggleField
              label="Enabled"
              checked={alarm.enabled}
              onChange={(checked) =>
                updateAlarms(config.alarms.map((a) => (a.id === alarm.id ? { ...a, enabled: checked } : a)))
              }
            />
          </PanelSectionRow>
          <PanelSectionRow>
            <ToggleField
              label="Repeat every day"
              description="Off means it fires once, then turns itself off."
              checked={alarm.repeat === "daily"}
              onChange={(checked) =>
                updateAlarms(
                  config.alarms.map((a) =>
                    a.id === alarm.id ? { ...a, repeat: checked ? "daily" : "once" } : a,
                  ),
                )
              }
            />
          </PanelSectionRow>
          <PanelSectionRow>
            <ButtonItem
              layout="below"
              onClick={() => updateAlarms(config.alarms.filter((a) => a.id !== alarm.id))}
            >
              Delete alarm
            </ButtonItem>
          </PanelSectionRow>
        </PanelSection>
      ))}

      <PanelSection title="Countdown timer">
        <PanelSectionRow>
          <SliderField
            label="Minutes"
            value={timerMinutes}
            min={5}
            max={180}
            step={5}
            showValue
            onChange={(v) => setTimerMinutes(v)}
          />
        </PanelSectionRow>
        <PanelSectionRow>
          <TextField
            label="Label (optional)"
            value={timerLabel}
            placeholder="e.g. Pasta, laundry"
            onChange={(e) => setTimerLabel(e.target.value)}
          />
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem
            layout="below"
            onClick={() => {
              void startTimer(timerMinutes, timerLabel.trim()).then(() =>
                getStatus().then(setStatus).catch(() => undefined),
              );
            }}
          >
            Start {timerMinutes} min timer
          </ButtonItem>
        </PanelSectionRow>
        {status?.timer_active ? (
          <PanelSectionRow>
            <ButtonItem
              layout="below"
              onClick={() => {
                void cancelTimer().then(() => getStatus().then(setStatus).catch(() => undefined));
              }}
            >
              Cancel timer ({formatCountdown(status.timer_remaining_seconds)} left)
            </ButtonItem>
          </PanelSectionRow>
        ) : null}
      </PanelSection>

      <PanelSection title="Hourly chime">
        <PanelSectionRow>
          <ButtonItem layout="below" onClick={cycleChime}>
            Chime: {chimeLabel} — tap to change
          </ButtonItem>
        </PanelSectionRow>
        <PanelSectionRow>
          <ToggleField
            label="Show toast for chime"
            description="Off means sound only, no popup."
            checked={config.chime_toast}
            onChange={(checked) => update({ chime_toast: checked })}
          />
        </PanelSectionRow>
      </PanelSection>

      <PanelSection title="Sound">
        <PanelSectionRow>
          <ToggleField
            label="Sound on"
            description="Chime sound played by the Deck itself, plus the toast."
            checked={config.sound_enabled}
            onChange={(checked) => update({ sound_enabled: checked })}
          />
        </PanelSectionRow>
        <PanelSectionRow>
          <SliderField
            label="Volume"
            value={config.volume}
            min={0}
            max={100}
            step={5}
            showValue
            onChange={(v) => update({ volume: v })}
          />
        </PanelSectionRow>
        <PanelSectionRow>
          <SliderField
            label="Alarm repeats"
            description="How many times the chime plays for an alarm or timer."
            value={config.alarm_repeats}
            min={1}
            max={5}
            step={1}
            showValue
            onChange={(v) => update({ alarm_repeats: v })}
          />
        </PanelSectionRow>
        <PanelSectionRow>
          <SliderField
            label="Chime repeats"
            description="How many times the chime plays for an hourly chime."
            value={config.chime_repeats}
            min={1}
            max={5}
            step={1}
            showValue
            onChange={(v) => update({ chime_repeats: v })}
          />
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem
            layout="below"
            onClick={() => {
              setSoundTest("Playing…");
              testSound()
                .then((r) => {
                  setSoundTest(
                    r.ok
                      ? `Heard it? Played via ${r.player || "audio player"}. If you heard nothing, check the Deck volume — the toast sound alone is not this test.`
                      : `Sound failed: ${r.error}. The toast will still show, and the panel fallback beep is the backup.`,
                  );
                })
                .catch((e) => setSoundTest(`Sound test error: ${String(e)}`));
            }}
          >
            Test sound
          </ButtonItem>
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem
            layout="below"
            onClick={() => {
              toaster.toast({ title: "Deck Alarm", body: "Test toast — this is what an alarm looks like.", duration: 8000 });
            }}
          >
            Test toast
          </ButtonItem>
        </PanelSectionRow>
        {soundTest ? (
          <PanelSectionRow>
            <div>{soundTest}</div>
          </PanelSectionRow>
        ) : null}
      </PanelSection>
    </div>
  );
}

export default definePlugin(() => {
  // Registered at plugin load, NOT inside the panel component, so
  // alarms still toast while a game is running and this panel is closed.
  const onFired = (event: FiredEvent) => {
    try {
      if (event.silent_toast) return;
      toaster.toast({
        title: toastTitle(event.kind),
        // Chime labels already carry the time ("It's 8:00 PM"), so
        // don't repeat it after the dash like alarm labels do.
        body: event.kind === "chime" ? event.label : event.time ? `${event.label} — ${event.time}` : event.label,
        duration: 10000,
        playSound: false,
        onClick:
          event.kind === "chime"
            ? undefined
            : () => {
                void snoozeLast(5);
              },
      });
    } catch (err) {
      console.error("Deck Alarm: failed to toast", err);
    }
  };

  const onSoundFailed = (event: FiredEvent) => {
    try {
      playFallbackBeeps();
      if (event.silent_toast) {
        toaster.toast({
          title: toastTitle(event.kind),
          body: `${event.label} (sound playback failed, fallback beep)`,
          duration: 10000,
        });
      }
    } catch (err) {
      console.error("Deck Alarm: failed fallback sound", err);
    }
  };

  const firedListener = addEventListener<[FiredEvent]>("deck_alarm/fired", onFired);
  const failedListener = addEventListener<[FiredEvent]>("deck_alarm/sound_failed", onSoundFailed);

  return {
    name: "Deck Alarm",
    titleView: <>Deck Alarm</>,
    content: <Content />,
    icon: <FaBell />,
    onDismount() {
      try {
        removeEventListener("deck_alarm/fired", firedListener);
        removeEventListener("deck_alarm/sound_failed", failedListener);
      } catch {
        // Listener cleanup is best-effort on unload.
      }
    },
  };
});
