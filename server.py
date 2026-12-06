#!/usr/bin/env python3
"""
Volume Remote — control your Ubuntu laptop's volume from your phone's browser.

Run this on your LAPTOP:
    pip install flask
    python3 server.py          # or: python3 server.py --tray

Then on your PHONE (same WiFi network), open the URL it prints,
e.g. http://192.168.1.42:5000
"""

import argparse
import os
import re
import signal
import socket
import subprocess
import threading
import time

from flask import Flask, jsonify, request, send_from_directory

app = Flask(__name__)

ASSETS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")

SINK = "@DEFAULT_SINK@"
PORT = 5000


def run(cmd):
    # pactl's output is localized (e.g. "Mute: sì"), so force English for parsing.
    env = {**os.environ, "LC_ALL": "C"}
    return subprocess.run(cmd, capture_output=True, text=True, timeout=5, env=env)


def get_status():
    """Return current volume (0-100) and mute state using pactl."""
    vol = 0
    muted = False
    try:
        out = run(["pactl", "get-sink-volume", SINK]).stdout
        m = re.search(r"(\d+)%", out)
        if m:
            vol = int(m.group(1))
    except Exception:
        pass
    try:
        out = run(["pactl", "get-sink-mute", SINK]).stdout
        muted = "yes" in out.lower()
    except Exception:
        pass
    return {"volume": vol, "muted": muted, **media_state()}


# --- Media playback (MPRIS over D-Bus, via gdbus) ---------------------------
# Browsers (YouTube, Netflix…), Spotify, VLC, etc. expose an MPRIS interface on
# the session bus. We talk to it with `gdbus`, which ships with every Ubuntu desktop.

MPRIS_PATH = "/org/mpris/MediaPlayer2"
MPRIS_PLAYER = "org.mpris.MediaPlayer2.Player"
last_player = None  # the player we last toggled, so "play" resumes the same one


def gdbus_call(dest, path, method, *args):
    cmd = ["gdbus", "call", "--session", "--dest", dest, "--object-path", path,
           "--method", method, *args]
    return run(cmd)


def list_players():
    try:
        out = gdbus_call("org.freedesktop.DBus", "/org/freedesktop/DBus",
                         "org.freedesktop.DBus.ListNames").stdout
    except Exception:
        return []
    return re.findall(r"'(org\.mpris\.MediaPlayer2\.[^']+)'", out)


def player_prop(player, prop):
    """Raw gdbus output for an MPRIS Player property, or '' on failure."""
    try:
        return gdbus_call(player, MPRIS_PATH, "org.freedesktop.DBus.Properties.Get",
                          MPRIS_PLAYER, prop).stdout
    except Exception:
        return ""


def playback_status(player):
    """'Playing', 'Paused', 'Stopped' or None."""
    m = re.search(r"'(\w+)'", player_prop(player, "PlaybackStatus"))
    return m.group(1) if m else None


def pick_player():
    """Return (player, status) for the player play/pause should act on, or (None, None)."""
    statuses = {p: playback_status(p) for p in list_players()}
    statuses = {p: s for p, s in statuses.items() if s}
    if not statuses:
        return None, None
    for p, s in statuses.items():
        if s == "Playing":
            return p, s
    if last_player in statuses:
        return last_player, statuses[last_player]
    for p, s in statuses.items():
        if s == "Paused":
            return p, s
    p = next(iter(statuses))
    return p, statuses[p]


def media_state():
    """{'playing': True/False/None, 'can_seek': bool}; playing is None with no player."""
    player, status = pick_player()
    if player is None:
        return {"playing": None, "can_seek": False}
    return {
        "playing": status == "Playing",
        "can_seek": "true" in player_prop(player, "CanSeek"),
    }


def media_seek(seconds):
    """Jump the current player forward (positive) or back (negative) by `seconds`."""
    player, _ = pick_player()
    if player is None:
        return
    offset = int(seconds * 1_000_000)  # MPRIS uses microseconds
    # Prefer jumping to an absolute position: browsers turn relative Seek into the
    # site's own "skip" action, which e.g. YouTube does in fixed 5 s steps.
    pos = re.search(r"int64 (-?\d+)", player_prop(player, "Position"))
    meta = player_prop(player, "Metadata")
    track = re.search(r"'mpris:trackid': <(?:objectpath )?'([^']+)'>", meta)
    length = re.search(r"'mpris:length': <(?:u?int64 )?(\d+)>", meta)
    if pos and track:
        target = max(0, int(pos.group(1)) + offset)
        if length:
            target = min(target, int(length.group(1)))
        gdbus_call(player, MPRIS_PATH, f"{MPRIS_PLAYER}.SetPosition",
                   f"objectpath '{track.group(1)}'", f"int64 {target}")
    else:
        gdbus_call(player, MPRIS_PATH, f"{MPRIS_PLAYER}.Seek", f"int64 {offset}")


def media_play_pause():
    global last_player
    player, _ = pick_player()
    if player is None:
        return
    gdbus_call(player, MPRIS_PATH, f"{MPRIS_PLAYER}.PlayPause")
    last_player = player
    time.sleep(0.2)  # give the player a moment to update PlaybackStatus


@app.route("/")
def index():
    return INDEX_HTML


@app.route("/assets/<path:filename>")
def assets(filename):
    return send_from_directory(ASSETS_DIR, filename)


@app.route("/manifest.json")
def manifest():
    return jsonify(
        {
            "name": "Volume Remote",
            "short_name": "Volume",
            "start_url": "/",
            "display": "standalone",
            "background_color": "#0f1115",
            "theme_color": "#0f1115",
            "icons": [
                {"src": "/assets/icon-192.png", "sizes": "192x192", "type": "image/png"},
                {"src": "/assets/icon-512.png", "sizes": "512x512", "type": "image/png"},
            ],
        }
    )


@app.route("/api/status")
def api_status():
    return jsonify(get_status())


@app.route("/api/set", methods=["POST"])
def api_set():
    level = int(request.json.get("level", 50))
    level = max(0, min(100, level))
    run(["pactl", "set-sink-volume", SINK, f"{level}%"])
    return jsonify(get_status())


@app.route("/api/step", methods=["POST"])
def api_step():
    delta = int(request.json.get("delta", 5))
    sign = "+" if delta >= 0 else "-"
    run(["pactl", "set-sink-volume", SINK, f"{sign}{abs(delta)}%"])
    return jsonify(get_status())


@app.route("/api/mute", methods=["POST"])
def api_mute():
    run(["pactl", "set-sink-mute", SINK, "toggle"])
    return jsonify(get_status())


@app.route("/api/playpause", methods=["POST"])
def api_playpause():
    media_play_pause()
    return jsonify(get_status())


@app.route("/api/seek", methods=["POST"])
def api_seek():
    seconds = int(request.json.get("seconds", 10))
    media_seek(max(-600, min(600, seconds)))
    return jsonify(get_status())


INDEX_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover, user-scalable=no">
<title>Volume Remote</title>
<link rel="icon" type="image/svg+xml" href="/assets/logo.svg">
<link rel="apple-touch-icon" href="/assets/icon-192.png">
<link rel="manifest" href="/manifest.json">
<meta name="theme-color" content="#0f1115">
<style>
  :root {
    --bg: #0f1115;
    --card: #1a1d24;
    --track: #2b3140;
    --accent: #4f8cff;
    --text: #f2f3f5;
    --dim: #9aa1ac;
    --muted-color: #ff5b6a;
  }
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; user-select: none; }
  html, body {
    height: 100%;
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    overscroll-behavior: none;
  }
  body {
    display: flex;
    justify-content: center;
    padding: env(safe-area-inset-top, 0px) 0 env(safe-area-inset-bottom, 0px);
  }
  .card {
    width: 100%;
    max-width: 420px;
    height: 100%;
    padding: 24px 24px 28px;
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 20px;
  }
  .spacer { flex: 1; }

  header {
    align-self: stretch;
    display: flex;
    align-items: center;
    justify-content: space-between;
  }
  .brand { display: flex; align-items: center; gap: 10px; }
  .brand img { width: 28px; height: 28px; border-radius: 7px; }
  h1 {
    font-size: 13px;
    font-weight: 600;
    color: var(--dim);
    margin: 0;
    letter-spacing: 0.08em;
  }
  .status-line {
    font-size: 12px;
    color: #8a909c;
    display: flex;
    align-items: center;
    gap: 6px;
  }
  .status-dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: #3ddc84;
  }
  .status-dot.offline { background: var(--muted-color); }

  /* The dial: drag anywhere on it, or use arrow keys when focused. */
  .dial {
    position: relative;
    width: min(300px, 78vw, 44vh);
    aspect-ratio: 1;
    touch-action: none;
    cursor: grab;
    border-radius: 50%;
    outline: none;
  }
  .dial:focus-visible { box-shadow: 0 0 0 3px rgba(79, 140, 255, 0.5); }
  .dial.dragging { cursor: grabbing; }
  .dial svg { width: 100%; height: 100%; display: block; }
  .dial .value-arc { stroke: var(--accent); transition: stroke-dasharray 0.15s ease, stroke 0.2s ease; }
  .dial.dragging .value-arc { transition: stroke 0.2s ease; }
  .dial-center {
    position: absolute;
    inset: 0;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 4px;
    pointer-events: none;
  }
  .volume-display {
    font-size: min(72px, 18vw, 10vh);
    font-weight: 700;
    line-height: 1;
    letter-spacing: -0.02em;
    font-variant-numeric: tabular-nums;
  }
  .dial-hint { font-size: 13px; color: var(--dim); }
  .muted .volume-display { color: var(--muted-color); font-size: min(44px, 12vw, 7vh); }
  .muted .value-arc { stroke: var(--muted-color); }

  .step-row { display: flex; align-items: center; gap: 28px; }
  button {
    border: none;
    color: var(--text);
    font: inherit;
    display: flex;
    align-items: center;
    justify-content: center;
    transition: background 0.15s ease, transform 0.08s ease;
  }
  button:active { transform: scale(0.94); }
  .round {
    width: 64px;
    height: 64px;
    border-radius: 50%;
    background: var(--card);
    font-size: 28px;
    font-weight: 600;
  }
  .round:active { background: #262a33; }
  .mute-btn {
    width: 52px;
    height: 52px;
    border-radius: 50%;
    background: transparent;
    color: var(--dim);
    box-shadow: inset 0 0 0 2px var(--track);
  }
  .mute-btn svg { width: 24px; height: 24px; }
  .mute-btn.active { background: var(--muted-color); color: #fff; box-shadow: none; }

  .media-bar {
    align-self: stretch;
    display: flex;
    gap: 12px;
    background: var(--card);
    border-radius: 22px;
    padding: 8px;
  }
  .media-bar button { flex: 1 1 0; min-width: 0; }
  .seek-btn {
    background: none;
    color: #c6cad2;
    font-size: 14px;
    font-weight: 600;
    padding: 16px 0;
    gap: 4px;
    border-radius: 16px;
  }
  .seek-btn:active { background: #262a33; }
  .seek-btn svg { width: 24px; height: 24px; fill: currentColor; }
  .seek-btn.fwd svg { transform: scaleX(-1); }
  .seek-btn:disabled { color: #4b5160; }
  .play-btn {
    background: var(--accent);
    color: #fff;
    border-radius: 16px;
    padding: 14px 0;
  }
  .play-btn:active { background: #3f76e0; }
  .play-btn svg { width: 30px; height: 30px; fill: currentColor; }
  .play-btn:disabled { background: #262a33; color: #4b5160; }
  .play-btn .icon-pause { display: none; }
  .play-btn.playing .icon-pause { display: block; }
  .play-btn.playing .icon-play { display: none; }
  button:disabled { transform: none; }
</style>
</head>
<body>
  <div class="card" id="card">
    <header>
      <div class="brand">
        <img src="/assets/logo.svg" alt="">
        <h1>VOLUME REMOTE</h1>
      </div>
      <div class="status-line"><span class="status-dot" id="statusDot"></span><span id="statusText">connecting…</span></div>
    </header>

    <div class="spacer"></div>

    <div class="dial" id="dial" role="slider" tabindex="0" aria-label="Volume"
         aria-valuemin="0" aria-valuemax="100" aria-valuenow="0">
      <svg viewBox="0 0 300 300" aria-hidden="true">
        <circle cx="150" cy="150" r="96" fill="#1a1d24"/>
        <path d="M65.1 234.9A120 120 0 1 1 234.9 234.9" fill="none" stroke="#2b3140" stroke-width="18" stroke-linecap="round"/>
        <path class="value-arc" id="valueArc" d="M65.1 234.9A120 120 0 1 1 234.9 234.9" pathLength="100"
              fill="none" stroke-width="18" stroke-linecap="round" stroke-dasharray="0 100"/>
        <circle id="thumb" cx="65.1" cy="234.9" r="17" fill="#fff"/>
      </svg>
      <div class="dial-center">
        <div class="volume-display" id="volDisplay">--</div>
        <div class="dial-hint" id="dialHint">drag around the ring</div>
      </div>
    </div>

    <div class="step-row">
      <button class="round" id="downBtn" aria-label="Volume down">&#8722;</button>
      <button class="mute-btn" id="muteBtn" aria-label="Mute" aria-pressed="false">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 9h4l5-4v14l-5-4H4z"/><path d="M17 9l4 6M21 9l-4 6"/></svg>
      </button>
      <button class="round" id="upBtn" aria-label="Volume up">&#43;</button>
    </div>

    <div class="spacer"></div>

    <div class="media-bar">
      <button class="seek-btn" id="backBtn" aria-label="Back 10 seconds" disabled>
        <svg viewBox="0 0 24 24"><path d="M12 5V1L7 6l5 5V7c3.31 0 6 2.69 6 6s-2.69 6-6 6-6-2.69-6-6H4c0 4.42 3.58 8 8 8s8-3.58 8-8-3.58-8-8-8z"/></svg>
        <span>10</span>
      </button>
      <button class="play-btn" id="playBtn" aria-label="Play/pause" disabled>
        <svg class="icon-play" viewBox="0 0 24 24"><path d="M8 5v14l11-7z"/></svg>
        <svg class="icon-pause" viewBox="0 0 24 24"><path d="M6 5h4v14H6zM14 5h4v14h-4z"/></svg>
      </button>
      <button class="seek-btn fwd" id="fwdBtn" aria-label="Forward 10 seconds" disabled>
        <span>10</span>
        <svg viewBox="0 0 24 24"><path d="M12 5V1L7 6l5 5V7c3.31 0 6 2.69 6 6s-2.69 6-6 6-6-2.69-6-6H4c0 4.42 3.58 8 8 8s8-3.58 8-8-3.58-8-8-8z"/></svg>
      </button>
    </div>
  </div>

<script>
const dial = document.getElementById('dial');
const valueArc = document.getElementById('valueArc');
const thumb = document.getElementById('thumb');
const volDisplay = document.getElementById('volDisplay');
const dialHint = document.getElementById('dialHint');
const upBtn = document.getElementById('upBtn');
const downBtn = document.getElementById('downBtn');
const muteBtn = document.getElementById('muteBtn');
const playBtn = document.getElementById('playBtn');
const backBtn = document.getElementById('backBtn');
const fwdBtn = document.getElementById('fwdBtn');
const card = document.getElementById('card');
const statusDot = document.getElementById('statusDot');
const statusText = document.getElementById('statusText');

// The ring is a 270 degree arc starting bottom-left (135 deg, SVG angles
// run clockwise from 3 o'clock) and ending bottom-right.
const ARC_START = 135;
const ARC_SPAN = 270;

let syncing = false;
let level = 0;

function drawDial(value, muted) {
  // pactl can go above 100%; the ring stops at full, the number shows the truth.
  const shown = Math.max(0, Math.min(100, value));
  // Muted keeps the arc at its level (in red) so you can see where unmuting returns to.
  valueArc.setAttribute('stroke-dasharray', shown + ' 100');
  // An empty dash still draws a round cap, so hide the arc at 0.
  valueArc.style.opacity = shown === 0 ? '0' : '1';
  const a = (ARC_START + ARC_SPAN * shown / 100) * Math.PI / 180;
  thumb.setAttribute('cx', (150 + 120 * Math.cos(a)).toFixed(1));
  thumb.setAttribute('cy', (150 + 120 * Math.sin(a)).toFixed(1));
  dial.setAttribute('aria-valuenow', value);
  dial.setAttribute('aria-valuetext', muted ? 'Muted' : value + '%');
}

function render(status) {
  level = status.volume;
  drawDial(status.volume, status.muted);
  volDisplay.textContent = status.muted ? 'MUTED' : status.volume;
  dialHint.textContent = status.muted ? 'tap the speaker to unmute' : 'drag around the ring';
  card.classList.toggle('muted', status.muted);
  muteBtn.classList.toggle('active', status.muted);
  muteBtn.setAttribute('aria-pressed', status.muted ? 'true' : 'false');
  muteBtn.setAttribute('aria-label', status.muted ? 'Unmute' : 'Mute');
  // playing: true / false, or null when no media player is running.
  playBtn.disabled = status.playing === null;
  playBtn.classList.toggle('playing', status.playing === true);
  playBtn.setAttribute('aria-label', status.playing ? 'Pause' : 'Play');
  backBtn.disabled = fwdBtn.disabled = !status.can_seek;
}

function setOnline(ok) {
  statusDot.classList.toggle('offline', !ok);
  statusText.textContent = ok ? 'connected' : 'connection lost';
}

async function refresh() {
  try {
    const r = await fetch('/api/status');
    const data = await r.json();
    if (!syncing) render(data);
    setOnline(true);
  } catch (e) {
    setOnline(false);
  }
}

async function post(url, body) {
  try {
    const r = await fetch(url, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body || {})
    });
    const data = await r.json();
    if (!syncing) render(data);
    setOnline(true);
  } catch (e) {
    setOnline(false);
  }
}

// Show a new level right away and send it after a short pause, like the old slider.
let debounceTimer = null;
function setLevel(value) {
  value = Math.max(0, Math.min(100, Math.round(value)));
  level = value;
  card.classList.remove('muted');
  drawDial(value, false);
  volDisplay.textContent = value;
  clearTimeout(debounceTimer);
  debounceTimer = setTimeout(() => {
    post('/api/set', {level: value});
    if (!dragging) syncing = false;
  }, 120);
}

let dragging = false;

function levelFromPointer(e) {
  const box = dial.getBoundingClientRect();
  const dx = e.clientX - (box.left + box.width / 2);
  const dy = e.clientY - (box.top + box.height / 2);
  const deg = Math.atan2(dy, dx) * 180 / Math.PI;
  let rel = (deg - ARC_START + 360) % 360;
  if (rel > ARC_SPAN) {
    // In the gap at the bottom: snap to the nearer end of the ring.
    rel = rel > ARC_SPAN + (360 - ARC_SPAN) / 2 ? 0 : ARC_SPAN;
  }
  let next = rel / ARC_SPAN * 100;
  // Don't let a drag jump across the gap from 0 to 100 (or back).
  if (dragging && Math.abs(next - Math.min(level, 100)) > 50) {
    next = level > 50 ? 100 : 0;
  }
  return next;
}

dial.addEventListener('pointerdown', (e) => {
  dragging = true;
  syncing = true;
  dial.classList.add('dragging');
  dial.setPointerCapture(e.pointerId);
  setLevel(levelFromPointer(e));
});
dial.addEventListener('pointermove', (e) => {
  if (dragging) setLevel(levelFromPointer(e));
});
function endDrag() {
  if (!dragging) return;
  dragging = false;
  dial.classList.remove('dragging');
  // Let the last debounced send go out before polling may redraw the dial.
  setTimeout(() => { if (!dragging) syncing = false; }, 150);
}
dial.addEventListener('pointerup', endDrag);
dial.addEventListener('pointercancel', endDrag);

dial.addEventListener('keydown', (e) => {
  const steps = {ArrowUp: 5, ArrowRight: 5, ArrowDown: -5, ArrowLeft: -5, PageUp: 10, PageDown: -10};
  if (e.key in steps) {
    syncing = true;
    setLevel(Math.min(level, 100) + steps[e.key]);
  } else if (e.key === 'Home' || e.key === 'End') {
    syncing = true;
    setLevel(e.key === 'Home' ? 0 : 100);
  } else {
    return;
  }
  e.preventDefault();
});

upBtn.addEventListener('click', () => post('/api/step', {delta: 5}));
downBtn.addEventListener('click', () => post('/api/step', {delta: -5}));
muteBtn.addEventListener('click', () => post('/api/mute'));
playBtn.addEventListener('click', () => post('/api/playpause'));
backBtn.addEventListener('click', () => post('/api/seek', {seconds: -10}));
fwdBtn.addEventListener('click', () => post('/api/seek', {seconds: 10}));

refresh();
setInterval(refresh, 2000);
</script>
</body>
</html>
"""


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def serve():
    app.run(host="0.0.0.0", port=PORT)


def load_tray_libs():
    """Return (Gdk, GLib, Gtk, AppIndicator), or None if there's no usable tray."""
    try:
        import gi

        gi.require_version("Gdk", "3.0")
        gi.require_version("Gtk", "3.0")
        from gi.repository import Gdk, GLib, Gtk

        try:
            # Newer Ubuntu releases only ship the Ayatana fork.
            gi.require_version("AyatanaAppIndicator3", "0.1")
            from gi.repository import AyatanaAppIndicator3 as AppIndicator
        except ValueError:
            gi.require_version("AppIndicator3", "0.1")
            from gi.repository import AppIndicator3 as AppIndicator
    except (ImportError, ValueError) as e:
        print(f"  Tray disabled: {e}")
        return None
    if not Gtk.init_check()[0]:
        print("  Tray disabled: no graphical session.")
        return None
    return Gdk, GLib, Gtk, AppIndicator


def run_tray(url, libs):
    """Show the tray icon on the main thread and serve Flask in the background."""
    Gdk, GLib, Gtk, AppIndicator = libs

    indicator = AppIndicator.Indicator.new(
        "volume-remote",
        os.path.join(ASSETS_DIR, "icon-192.png"),
        AppIndicator.IndicatorCategory.APPLICATION_STATUS,
    )
    indicator.set_title("Volume Remote")
    indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)

    menu = Gtk.Menu()
    url_item = Gtk.MenuItem(label=f"Copy phone URL: {url}")
    volume_item = Gtk.MenuItem(label="Volume: --")
    volume_item.set_sensitive(False)
    mute_item = Gtk.MenuItem(label="Mute")
    quit_item = Gtk.MenuItem(label="Quit")
    for item in (url_item, Gtk.SeparatorMenuItem(), volume_item, mute_item,
                 Gtk.SeparatorMenuItem(), quit_item):
        menu.append(item)
    menu.show_all()
    indicator.set_menu(menu)

    def show_status(status):
        volume_item.set_label(f"Volume: {'muted' if status['muted'] else status['volume']}")
        mute_item.set_label("Unmute" if status["muted"] else "Mute")

    def publish_status():
        GLib.idle_add(show_status, get_status())

    def poll_status():
        while True:
            publish_status()
            time.sleep(2)

    def toggle_mute():
        run(["pactl", "set-sink-mute", SINK, "toggle"])
        publish_status()

    def copy_url(_item):
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        clipboard.set_text(url, -1)
        clipboard.store()

    def serve_then_quit():
        # If Flask dies (e.g. port in use), don't leave a dead icon in the tray.
        try:
            serve()
        finally:
            GLib.idle_add(Gtk.main_quit)

    url_item.connect("activate", copy_url)
    # pactl can block for seconds, so keep it off the GTK thread.
    mute_item.connect(
        "activate", lambda _item: threading.Thread(target=toggle_mute, daemon=True).start()
    )
    quit_item.connect("activate", lambda _item: Gtk.main_quit())

    for sig in (signal.SIGINT, signal.SIGTERM):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, Gtk.main_quit)

    threading.Thread(target=serve_then_quit, daemon=True).start()
    threading.Thread(target=poll_status, daemon=True).start()
    Gtk.main()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Control this laptop's volume from your phone.")
    parser.add_argument("--tray", action="store_true", help="show a system tray icon")
    args = parser.parse_args()

    phone_url = f"http://{local_ip()}:{PORT}"
    print("\n  Volume Remote is running.")
    print(f"  On your phone (same WiFi), open:  {phone_url}\n")

    tray_libs = load_tray_libs() if args.tray else None
    if tray_libs:
        run_tray(phone_url, tray_libs)
    else:
        serve()
