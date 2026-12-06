# Volume Remote

A small Flask app that runs on an Ubuntu laptop and serves a mobile-friendly web page. An Android phone on the same WiFi opens the page and controls the laptop's system volume.

## Layout

- `server.py` — the whole app: Flask routes, the `pactl` wrappers, the HTML/CSS/JS page (embedded as the `INDEX_HTML` string), and the optional tray icon.
- `README.md` — setup and usage instructions for the user.
- `assets/` — logo (`logo.svg`) and PNG icons (`icon-192.png`, `icon-512.png`), served by `server.py` at `/assets/...` and used in the page, favicon and `/manifest.json`.

## Run

```bash
pip install flask --break-system-packages
python3 server.py          # or: python3 server.py --tray
```

The server listens on `0.0.0.0:5000` and prints the LAN URL to open on the phone.

## How it works

- Volume control shells out to `pactl` (works with PulseAudio and PipeWire) against `@DEFAULT_SINK@`.
- API routes: `GET /api/status`, `POST /api/set` (`{level}`), `POST /api/step` (`{delta}`), `POST /api/mute` (toggle), `POST /api/playpause`, `POST /api/seek` (`{seconds}`).
- Play/pause and seek use MPRIS over D-Bus via `gdbus` (no `playerctl` dependency). It prefers a playing player, then the one last toggled, then any paused one. `/api/status` includes `playing` (`true`/`false`, or `null` with no player) and `can_seek`. Seeking uses `SetPosition` (current position ± offset), not relative `Seek`: browsers map `Seek` to the site's own skip action, which YouTube does in fixed 5 s steps.
- The page polls `/api/status` every 2 seconds. Volume is a 270° dial (`role="slider"`, drag with pointer events or use arrow keys); dial changes are debounced by 120 ms and polling doesn't redraw it while you drag. The ring caps at 100 but the number shows the real level, which `pactl` can push past 100.
- `--tray` runs GTK on the main thread and Flask in a daemon thread. Its libraries are imported only when the flag is set, and the server runs without the icon if they're unavailable. Update GTK widgets only from the main thread (`GLib.idle_add`), and keep `pactl` calls off it.

## Notes for changes

- There is no authentication: anyone on the local network can reach the server. Keep that in mind before adding features, or consider adding a PIN/token.
- The target is the Ubuntu laptop. `pactl` is not available in cloud sandboxes, so test volume changes on the laptop itself.
- Keep the UI mobile-first (large touch targets, no scrolling).

## Ideas

- Split the HTML into `templates/` and `static/` folders
- More media controls (next/previous track, track title) via MPRIS
- Per-application volume and output device switching
- PIN or token protection
- Run as a systemd service so it starts on boot
