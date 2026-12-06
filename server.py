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
<meta name="theme-color" content="#0a0a0c">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Lexend:wght@300;400;500;600&display=swap" rel="stylesheet">
<style>
  :root {
    --bg: #0a0a0c;
    --card: #16171b;
    --card-border: #222329;
    --tile: #1d1e23;
    --track: #202127;
    --accent: #2f6bff;
    --text: #f4f5f7;
    --dim: #a0a4ad;
    --faint: #8e929b;
    --muted-color: #ff4d3d;
  }
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; user-select: none; }
  html, body {
    height: 100%;
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: Lexend, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    overscroll-behavior: none;
  }
  body {
    display: flex;
    justify-content: center;
    padding: env(safe-area-inset-top, 0px) 0 env(safe-area-inset-bottom, 0px);
    background: radial-gradient(120% 60% at 50% 0%, #17181d 0%, var(--bg) 60%) fixed;
  }
  .card {
    width: 100%;
    max-width: 420px;
    height: 100%;
    padding: 18px 20px 24px;
    display: flex;
    flex-direction: column;
    gap: 14px;
  }

  header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    height: 44px;
  }
  .header-side { width: 44px; display: flex; justify-content: center; }
  .brand { display: flex; align-items: center; gap: 8px; }
  .brand img { width: 26px; height: 26px; border-radius: 8px; }
  .brand-name { font-size: 14px; font-weight: 600; letter-spacing: 0.14em; }
  .status-dot {
    width: 10px;
    height: 10px;
    border-radius: 50%;
    background: #3ddc84;
    box-shadow: 0 0 0 4px rgba(61, 220, 132, 0.15);
  }
  .status-dot.offline { background: var(--muted-color); box-shadow: 0 0 0 4px rgba(255, 77, 61, 0.15); }

  .panel {
    background: var(--card);
    border: 1px solid var(--card-border);
    border-radius: 22px;
  }
  .status-card { padding: 16px 16px 16px 18px; display: flex; align-items: center; gap: 14px; }
  .status-card .text { flex: 1; min-width: 0; }
  h1 { margin: 0; font-size: 19px; font-weight: 500; }
  .status-card p { margin: 4px 0 0; font-size: 13px; line-height: 1.4; color: var(--dim); }

  button {
    border: none;
    color: var(--text);
    font: inherit;
    display: flex;
    align-items: center;
    justify-content: center;
    transition: background 0.15s ease, transform 0.08s ease;
  }
  button:active { transform: scale(0.95); }
  button:disabled { transform: none; }
  .mute-btn {
    flex: none;
    height: 40px;
    min-width: 84px;
    padding: 0 16px;
    border-radius: 20px;
    background: var(--accent);
    color: #fff;
    font-size: 13px;
    font-weight: 500;
  }
  .mute-btn.active { background: var(--muted-color); }

  .dial-wrap { flex: 1; min-height: 0; display: flex; align-items: center; justify-content: center; }
  /* The dial: drag anywhere on it, or use arrow keys when focused. */
  .dial {
    position: relative;
    width: min(300px, 78vw, 40vh);
    aspect-ratio: 1;
    touch-action: none;
    cursor: grab;
    border-radius: 50%;
    outline: none;
  }
  .dial:focus-visible { box-shadow: 0 0 0 3px rgba(47, 107, 255, 0.5); }
  .dial.dragging { cursor: grabbing; }
  .dial svg { width: 100%; height: 100%; display: block; }
  .dial .value-arc { stroke: url(#volGrad); transition: stroke-dasharray 0.15s ease; }
  .dial.dragging .value-arc { transition: none; }
  .dial-center {
    position: absolute;
    inset: 0;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 2px;
    pointer-events: none;
  }
  .volume-display {
    font-size: min(84px, 20vw, 10vh);
    font-weight: 300;
    line-height: 1;
    letter-spacing: -0.03em;
    font-variant-numeric: tabular-nums;
  }
  .dial-caption { font-size: 15px; font-weight: 500; margin-top: 6px; }
  .dial-hint { font-size: 12px; color: var(--faint); }
  .muted .volume-display { color: #ff6b5e; font-size: min(44px, 12vw, 6vh); font-weight: 400; }
  .muted .value-arc { stroke: #3a3b44; }

  .step-row { padding: 8px; display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
  .tile {
    height: 76px;
    border-radius: 16px;
    background: var(--tile);
    flex-direction: column;
    gap: 6px;
  }
  .tile:active { background: #26272e; }
  .tile svg { width: 22px; height: 22px; }
  .tile span { font-size: 12px; color: var(--dim); }

  .media-bar { display: flex; align-items: center; gap: 10px; }
  .seek-btn {
    width: 64px;
    height: 60px;
    flex: none;
    border-radius: 30px;
    background: var(--card);
    box-shadow: inset 0 0 0 1px var(--card-border);
    color: #c9ccd3;
    font-size: 13px;
    font-weight: 500;
    gap: 2px;
  }
  .seek-btn:active { background: #202127; }
  .seek-btn svg { width: 20px; height: 20px; }
  .seek-btn:disabled { color: #4b4e58; }
  .play-btn {
    flex: 1;
    height: 60px;
    border-radius: 30px;
    background: var(--accent);
    color: #fff;
    gap: 10px;
    font-size: 16px;
    font-weight: 500;
    box-shadow: 0 10px 30px rgba(47, 107, 255, 0.35);
  }
  .play-btn:active { background: #2559d6; }
  .play-btn svg { width: 22px; height: 22px; fill: currentColor; }
  .play-btn:disabled { background: var(--card); color: #4b4e58; box-shadow: inset 0 0 0 1px var(--card-border); }
  .play-btn .icon-pause { display: none; }
  .play-btn.playing .icon-pause { display: block; }
  .play-btn.playing .icon-play { display: none; }
</style>
</head>
<body>
  <div class="card" id="card">
    <header>
      <div class="header-side"></div>
      <div class="brand">
        <img src="/assets/logo.svg" alt="">
        <span class="brand-name">VOLUME REMOTE</span>
      </div>
      <div class="header-side"><span class="status-dot" id="statusDot"></span></div>
    </header>

    <section class="panel status-card">
      <div class="text">
        <h1 id="statusText">Connecting…</h1>
        <p id="statusSub">Controlling the laptop's default output.</p>
      </div>
      <button class="mute-btn" id="muteBtn" aria-pressed="false">Mute</button>
    </section>

    <div class="dial-wrap">
      <div class="dial" id="dial" role="slider" tabindex="0" aria-label="Volume"
           aria-valuemin="0" aria-valuemax="100" aria-valuenow="0">
        <svg viewBox="0 0 300 300" aria-hidden="true">
          <defs>
            <linearGradient id="volGrad" gradientUnits="userSpaceOnUse" x1="30" y1="0" x2="270" y2="0">
              <stop offset="0" stop-color="#2f6bff"/>
              <stop offset="0.45" stop-color="#22c1e8"/>
              <stop offset="0.7" stop-color="#f5c542"/>
              <stop offset="1" stop-color="#ff4d3d"/>
            </linearGradient>
          </defs>
          <path d="M65.1 234.9A120 120 0 1 1 234.9 234.9" fill="none" stroke="#202127" stroke-width="16" stroke-linecap="round"/>
          <path d="M65.1 234.9A120 120 0 1 1 234.9 234.9" pathLength="100" fill="none" stroke="#2a2b32" stroke-width="2"
                stroke-dasharray="0.4 4.6" stroke-linecap="round" transform="translate(150 150) scale(0.8) translate(-150 -150)"/>
          <path class="value-arc" id="valueArc" d="M65.1 234.9A120 120 0 1 1 234.9 234.9" pathLength="100"
                fill="none" stroke-width="16" stroke-linecap="round" stroke-dasharray="0 100"/>
          <circle id="thumb" cx="65.1" cy="234.9" r="13" fill="#f4f5f7" stroke="#0a0a0c" stroke-width="4"/>
        </svg>
        <div class="dial-center">
          <div class="volume-display" id="volDisplay">--</div>
          <div class="dial-caption" id="dialCaption">Volume</div>
          <div class="dial-hint" id="dialHint">drag around the ring</div>
        </div>
      </div>
    </div>

    <section class="panel step-row">
      <button class="tile" id="downBtn" aria-label="Volume down">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M5 12h14"/></svg>
        <span>Down 5</span>
      </button>
      <button class="tile" id="upBtn" aria-label="Volume up">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M5 12h14M12 5v14"/></svg>
        <span>Up 5</span>
      </button>
    </section>

    <section class="media-bar">
      <button class="seek-btn" id="backBtn" aria-label="Back 10 seconds" disabled>
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/></svg>10
      </button>
      <button class="play-btn" id="playBtn" aria-label="Play/pause" disabled>
        <svg class="icon-play" viewBox="0 0 24 24"><path d="M8 5v14l11-7z"/></svg>
        <svg class="icon-pause" viewBox="0 0 24 24"><path d="M6 5h4v14H6zM14 5h4v14h-4z"/></svg>
        <span id="playText">Play</span>
      </button>
      <button class="seek-btn" id="fwdBtn" aria-label="Forward 10 seconds" disabled>10
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-3-6.7L21 8"/><path d="M21 3v5h-5"/></svg>
      </button>
    </section>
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
const statusSub = document.getElementById('statusSub');
const dialCaption = document.getElementById('dialCaption');
const playText = document.getElementById('playText');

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
  dialCaption.textContent = status.muted ? 'Sound off' : 'Volume';
  dialHint.textContent = status.muted ? 'tap Unmute to restore' : 'drag around the ring';
  card.classList.toggle('muted', status.muted);
  muteBtn.classList.toggle('active', status.muted);
  muteBtn.setAttribute('aria-pressed', status.muted ? 'true' : 'false');
  muteBtn.textContent = status.muted ? 'Unmute' : 'Mute';
  // playing: true / false, or null when no media player is running.
  playBtn.disabled = status.playing === null;
  playBtn.classList.toggle('playing', status.playing === true);
  playBtn.setAttribute('aria-label', status.playing ? 'Pause' : 'Play');
  playText.textContent = status.playing === null ? 'No player' : (status.playing ? 'Pause' : 'Play');
  backBtn.disabled = fwdBtn.disabled = !status.can_seek;
}

function setOnline(ok) {
  statusDot.classList.toggle('offline', !ok);
  statusText.textContent = ok ? 'Connected' : 'Connection lost';
  statusSub.textContent = ok
    ? "Controlling the laptop's default output."
    : 'Is the laptop awake and on the same WiFi?';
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
