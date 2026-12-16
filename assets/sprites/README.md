# Jarvis sprite playback

These are the user's approved, cleaned PNG frames, copied without modification.
The original artwork, editable Aseprite sources, and preview exports remain in
the separate `jarvis-states-clean-v1` deliverable.

`config/moods.yaml` defines the default state, display labels, and ordered frame
files with individual `duration_ms` values. Paths resolve relative to that config.
Add another state by adding a config entry and its PNG files; no code change.
Frames within each state must have identical dimensions. Invalid states use a
single blue placeholder and log a warning. Missing states use the same fallback.

Run `venv311\Scripts\python.exe face_preview.py` from the project directory.
Select each state and resize the window to review continuous, nearest-neighbor
playback. This standalone preview makes no API calls and loads no speech models.
The widget resets to frame zero when switching states; setting the current state
again preserves playback. Hidden widgets stop their timers.

Per-frame timing is authoritative; `get_fps()` reports only an average for callers
that need it. The first frame of any state can serve as a static tray icon.
Live events, the app shell, and the tray are not connected in this stage.
