# Deck Alarm

A Decky Loader plugin for the Steam Deck: clock alarms, a countdown
timer, and a wall-clock chime. When something fires you get a Steam
toast **plus a sound**, while you play, with the Quick Access panel
closed.

## What it does

- **Clock alarms** — up to 8, shown in 12-hour time (e.g. 8:00 PM), every day or once. A once alarm
  disables itself after it fires.
- **Countdown timer** — 1–180 minutes, one at a time, with a label.
- **Hourly chime** — off, every 15 minutes, every 30 minutes, or every
  hour on the hour, aligned to the wall clock (`:00` / `:30`, not
  "30 minutes after you turned it on"). Toast on or sound-only.
- **Snooze** — tap a fired alarm's toast, or use the Snooze button in
  the panel within 15 minutes of it firing, to re-fire in 5 minutes.
- **Sound** — a three-note chime synthesized by the backend and played
  through the Deck's PipeWire session (`pw-play`, then `paplay`, then
  `aplay`). Volume and repeat count are configurable. If every player
  fails, the frontend plays a WebAudio fallback beep so a silent
  backend never means a silent alarm.

## How it works, honestly

Scheduling lives in the Python backend (`main.py`), which runs as long
as Decky Loader runs. The frontend registers its toast listener when
the plugin loads, not when the panel opens, so toasts fire in-game.

It is clock-based: every 5 seconds the backend compares the wall clock
against each item's next due time. If the Deck was suspended, the loop
freezes and the first tick after waking sees the real time. Anything
due more than 2 minutes ago is skipped silently and rescheduled —
you will not get a blast of missed alarms after waking the Deck.

Limits, stated plainly:

- **Game Mode only.** Toasts use Steam's toast UI, so nothing shows in
  Desktop Mode. The backend still plays the sound there.
- **Not Deck-tested yet.** The frontend builds and the backend logic
  has unit tests, but this has not run on a real Steam Deck. Use
  **Test sound** and **Test toast** in the panel first, and do not
  rely on it for anything you cannot miss until you have heard it
  fire once on your Deck.
- **No wake from sleep.** Like every Decky toast plugin, it cannot
  wake a suspended Deck. It fires on wake if it is within the
  2-minute grace window, otherwise it skips that occurrence.
- **Sound needs a working audio player.** `pw-play` / `paplay` /
  `aplay` are expected on SteamOS. If none works, the panel's Status
  line says so after the first fire or Test sound, and the fallback
  beep is the backup.

## Install

1. Build or download `DeckAlarm.zip`.
2. On the Deck, in Game Mode: Decky → Settings → Developer →
   **Install Plugin from ZIP**, pick the zip.
3. Open the Deck Alarm panel (Quick Access menu), press **Test sound**
   and **Test toast**, then set an alarm a few minutes out and confirm
   you hear it in a game.

## Build

```sh
npm install
npm run build        # frontend -> dist/index.js
bash build.sh        # DeckAlarm.zip + DeckAlarm.tar.gz
python3 -m unittest discover -s tests -v
```

## Layout

- `src/index.tsx` — panel UI + toast listeners registered at load.
- `main.py` — scheduler, settings, synthesized chime, PipeWire playback.
- `tests/` — backend unit tests (pure scheduling / sanitizing / WAV
  synthesis) against stubbed `decky` / `settings` modules.
