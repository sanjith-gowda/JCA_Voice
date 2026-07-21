#!/usr/bin/env python3
"""
JCB control panel served as a local web page (avoids macOS's broken
bundled Tk 8.5, which renders blank gray Tkinter windows).

Run: python3 jcb_web_panel.py
Then open http://localhost:8765 in your browser.
"""
import base64
import json
import os
import struct
import subprocess
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import btsnooz_decode

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ADB = os.path.join(BASE_DIR, "platform-tools", "adb")
CONFIG_PATH = os.path.join(BASE_DIR, "actions_config.json")
RECORDINGS_PATH = os.path.join(BASE_DIR, "recordings.jsonl")
LIVE_CAPTURE_PATH = os.path.join(BASE_DIR, "live_capture.jsonl")
RECEIVER = "com.jcb.advertiser/.AdvertiserReceiver"
PORT = 8765
POLL_INTERVAL = 0.5

_seen_raw_ts = set()
_live_lock = threading.Lock()
_live_started_at = None
_live_count = 0

CHECKSUM_CYCLE_PATH = os.path.join(BASE_DIR, "checksum_cycle.jsonl")
_brute_stop_flag = threading.Event()
_brute_thread = None

DEFAULT_ACTIONS = [
    {"name": "Forward?", "payload": "0c07e925b5653130010525253c0011000000d6"},
    {"name": "Backward?", "payload": ""},
    {"name": "Left?", "payload": ""},
    {"name": "Right?", "payload": ""},
    {"name": "Arm Up?", "payload": ""},
    {"name": "Arm Down?", "payload": ""},
    {"name": "Bucket?", "payload": ""},
    {"name": "Idle/Neutral", "payload": "0c060000006531300000000000000000000087"},
]


def load_actions():
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH) as f:
            return json.load(f)
    return list(DEFAULT_ACTIONS)


def save_actions(actions):
    with open(CONFIG_PATH, "w") as f:
        json.dump(actions, f, indent=2)


def append_recording(action_name, payload, start_ts, end_ts):
    with open(RECORDINGS_PATH, "a") as f:
        f.write(json.dumps({
            "action": action_name, "payload": payload,
            "start": start_ts, "end": end_ts,
        }) + "\n")


def load_recordings():
    if not os.path.exists(RECORDINGS_PATH):
        return []
    out = []
    with open(RECORDINGS_PATH) as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def adb(*args, timeout=15):
    return subprocess.run([ADB] + list(args), capture_output=True, text=True, timeout=timeout)


_last_send = {"ok": False, "ts": 0.0}


def send_payload(payload_hex, pulse_ms=0):
    payload_hex = payload_hex.strip().replace(" ", "")
    if payload_hex == "" or len(payload_hex) % 2 != 0:
        raise ValueError("payload must be non-empty, even-length hex")
    bytes.fromhex(payload_hex)
    args = ["shell", "am", "broadcast", "--include-stopped-packages",
            "-n", RECEIVER, "-a", "com.jcb.advertiser.START",
            "--ei", "company_id", "0", "--es", "data", payload_hex]
    if pulse_ms:
        args += ["--ei", "pulse_ms", str(int(pulse_ms))]
    r = adb(*args)
    out = r.stdout + r.stderr
    _last_send["ok"] = "result=0" in out or "Broadcast completed" in out
    _last_send["ts"] = time.time()
    return out


def restart_apk():
    """Force-stop the advertiser app and re-arm it, then send a neutral idle
    frame so it relaunches and confirms it's alive."""
    adb("shell", "am", "force-stop", "com.jcb.advertiser")
    adb("shell", "dumpsys", "deviceidle", "whitelist", "+com.jcb.advertiser")
    ok = False
    try:
        # neutral idle (dir=0, silent) just to relaunch + verify the pipeline
        out = send_payload("0c07e925b5653130000400003c000100000012")
        ok = "result=0" in out or "Broadcast completed" in out
    except Exception:
        pass
    # immediately stop so it doesn't keep broadcasting the idle frame
    stop_advertising()
    return {"ok": ok}


# ---- Routine recorder: capture the stream of commands, replay by name ----
ROUTINES_PATH = os.path.join(BASE_DIR, "routines.json")
_recording = None          # {"start": ts, "events": [...]} while recording
_play_cancel = threading.Event()

# ---- Code-panel "logics": named drag-and-drop block programs ----
LOGICS_PATH = os.path.join(BASE_DIR, "logics.json")


def load_logics():
    if os.path.exists(LOGICS_PATH):
        try:
            with open(LOGICS_PATH) as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_logics(d):
    with open(LOGICS_PATH, "w") as f:
        json.dump(d, f, indent=2)


def logic_save(name, blocks):
    name = (name or "").strip()
    if not name:
        return {"ok": False, "error": "no name"}
    d = load_logics()
    d[name] = blocks or []
    save_logics(d)
    return {"ok": True, "names": sorted(d.keys())}


def logic_delete(name):
    d = load_logics()
    d.pop((name or "").strip(), None)
    save_logics(d)
    return {"ok": True, "names": sorted(d.keys())}


def load_routines():
    if os.path.exists(ROUTINES_PATH):
        with open(ROUTINES_PATH) as f:
            return json.load(f)
    return {}


def save_routines(r):
    with open(ROUTINES_PATH, "w") as f:
        json.dump(r, f, indent=2)


def routine_record_start():
    global _recording
    _recording = {"start": time.time(), "events": []}
    return {"ok": True}


def routine_capture(kind, payload=None, pulse_ms=0):
    """Called from /send and /stop so ANY command source is captured."""
    if _recording is not None:
        _recording["events"].append({
            "t": round(time.time() - _recording["start"], 3),
            "kind": kind, "payload": payload, "pulse_ms": pulse_ms,
        })


def routine_record_stop(name):
    global _recording
    if _recording is None:
        return {"ok": False, "error": "not recording"}
    events = _recording["events"]
    _recording = None
    if not name:
        return {"ok": False, "error": "no name", "events": len(events)}
    routines = load_routines()
    routines[name.strip().lower()] = events
    save_routines(routines)
    return {"ok": True, "name": name.strip().lower(), "events": len(events)}


def routine_play(name):
    routines = load_routines()
    ev = routines.get((name or "").strip().lower())
    if ev is None:
        return {"ok": False, "error": "routine '%s' not found" % name}
    _play_cancel.clear()

    def worker():
        t0 = time.time()
        for e in ev:
            # wait until this event's relative time, checking for cancel
            while not _play_cancel.is_set() and (time.time() - t0) < e["t"]:
                time.sleep(0.01)
            if _play_cancel.is_set():
                break
            if e["kind"] == "stop":
                stop_advertising()
            elif e.get("payload"):
                try:
                    send_payload(e["payload"], pulse_ms=e.get("pulse_ms", 0))
                except Exception:
                    pass
        # leave the vehicle stopped at the end unless cancelled mid-way
        if not _play_cancel.is_set():
            stop_advertising()

    threading.Thread(target=worker, daemon=True).start()
    return {"ok": True, "events": len(ev)}


def routine_cancel_play():
    _play_cancel.set()
    stop_advertising()
    return {"ok": True}


def health_status():
    """Fast host-side health check: is the tablet connected, and did the APK
    accept our last command recently?"""
    tablet = False
    try:
        r = subprocess.run([ADB, "devices"], capture_output=True, text=True, timeout=5)
        for line in r.stdout.splitlines()[1:]:
            if line.strip().endswith("device"):
                tablet = True
                break
    except Exception:
        pass
    recent = _last_send["ok"] and (time.time() - _last_send["ts"] < 8)
    return {"tablet": tablet, "apk_recent": recent}


def brute_force_loop(base18_hex, dwell):
    base18 = bytes.fromhex(base18_hex)
    assert len(base18) == 18
    with open(CHECKSUM_CYCLE_PATH, "a") as f:
        f.write(json.dumps({"event": "start", "mac_ts": time.time(), "base18": base18_hex}) + "\n")
    for checksum in range(256):
        if _brute_stop_flag.is_set():
            break
        payload_hex = base18_hex + f"{checksum:02x}"
        try:
            send_payload(payload_hex)
        except Exception:
            pass
        with open(CHECKSUM_CYCLE_PATH, "a") as f:
            f.write(json.dumps({"event": "try", "mac_ts": time.time(), "checksum": checksum, "payload": payload_hex}) + "\n")
        time.sleep(dwell)
    stop_advertising()
    with open(CHECKSUM_CYCLE_PATH, "a") as f:
        f.write(json.dumps({"event": "stop", "mac_ts": time.time()}) + "\n")


def start_brute_force(base18_hex, dwell):
    global _brute_thread
    _brute_stop_flag.clear()
    _brute_thread = threading.Thread(target=brute_force_loop, args=(base18_hex, dwell), daemon=True)
    _brute_thread.start()


def stop_brute_force():
    _brute_stop_flag.set()
    stop_advertising()


def checksum_at(mac_ts):
    """Find which checksum value was active (being broadcast) at a given
    wall-clock time, by scanning the checksum_cycle.jsonl log."""
    if not os.path.exists(CHECKSUM_CYCLE_PATH):
        return None
    tries = []
    with open(CHECKSUM_CYCLE_PATH) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            e = json.loads(line)
            if e.get("event") == "try":
                tries.append(e)
    best = None
    for e in tries:
        if e["mac_ts"] <= mac_ts:
            best = e
        else:
            break
    return best


def stop_advertising():
    r = adb("shell", "am", "broadcast", "--include-stopped-packages",
            "-n", RECEIVER, "-a", "com.jcb.advertiser.STOP")
    return r.stdout + r.stderr


# ---- Voice command logging: one timestamped file per listening session ----
VOICE_LOG_DIR = os.path.join(BASE_DIR, "voice_logs")
_voice_log_path = None


def voicelog_start():
    global _voice_log_path
    os.makedirs(VOICE_LOG_DIR, exist_ok=True)
    _voice_log_path = os.path.join(VOICE_LOG_DIR, "session_" + time.strftime("%Y%m%d_%H%M%S") + ".txt")
    with open(_voice_log_path, "a") as f:
        f.write("=== Voice session started " + time.strftime("%Y-%m-%d %H:%M:%S") + " ===\n")
    return _voice_log_path


def voicelog_write(line):
    global _voice_log_path
    if not _voice_log_path:
        voicelog_start()
    with open(_voice_log_path, "a") as f:
        f.write(time.strftime("%H:%M:%S") + "  " + line + "\n")


def voicelog_stop():
    global _voice_log_path
    p = _voice_log_path
    if p:
        with open(p, "a") as f:
            f.write("=== Voice session ended " + time.strftime("%Y-%m-%d %H:%M:%S") + " ===\n")
        _voice_log_path = None
    return p


def extract_adv_changes(btsnoop_bytes):
    assert btsnoop_bytes[:8] == b'btsnoop\x00'
    offset = 16
    results = []
    last = None
    while offset < len(btsnoop_bytes):
        if offset + 24 > len(btsnoop_bytes):
            break
        orig_len, incl_len, flags, drops, ts_hi, ts_lo = struct.unpack_from('>IIIIII', btsnoop_bytes, offset)
        offset += 24
        payload = btsnoop_bytes[offset:offset + incl_len]
        offset += incl_len
        raw_ts = (ts_hi << 32) | ts_lo

        if not payload or payload[0] != 0x01 or len(payload) < 4:
            continue
        opcode = struct.unpack_from('<H', payload, 1)[0]
        if opcode != 0x2037:
            continue
        plen = payload[3]
        params = payload[4:4 + plen]
        if len(params) < 4:
            continue
        adv_len = params[3]
        adv_data = params[4:4 + adv_len]
        if adv_data == last:
            continue
        last = adv_data
        results.append((raw_ts, adv_data))
    return results


def live_poll_loop():
    global _live_count, _live_started_at
    _live_started_at = time.time()
    while True:
        try:
            r = adb("shell", "dumpsys", "bluetooth_manager", timeout=10)
            b64 = btsnooz_decode.extract_b64_from_dumpsys(r.stdout)
            snooz = base64.b64decode(b64)
            btsnoop_bytes = btsnooz_decode.decode_snooz(snooz)
            changes = extract_adv_changes(btsnoop_bytes)
            now = time.time()
            new_entries = [(raw_ts, adv) for raw_ts, adv in changes if raw_ts not in _seen_raw_ts]
            if new_entries:
                with _live_lock:
                    with open(LIVE_CAPTURE_PATH, "a") as f:
                        for raw_ts, adv_data in new_entries:
                            _seen_raw_ts.add(raw_ts)
                            # strip the AD length+type header (2 bytes) and
                            # company_id (2 bytes) -- store only the bare
                            # payload, exactly what the Send/payload field
                            # and AdvertiserService expect. Storing the full
                            # AD structure here caused a bug where copying a
                            # displayed value into Send double-wrapped it.
                            bare_payload = adv_data[4:].hex()
                            f.write(json.dumps({"mac_ts": now, "payload": bare_payload}) + "\n")
                            _live_count += 1
        except Exception:
            pass  # keep looping even if a single poll fails (e.g. transient adb hiccup)
        time.sleep(POLL_INTERVAL)


def load_live_entries():
    if not os.path.exists(LIVE_CAPTURE_PATH):
        return []
    with _live_lock:
        with open(LIVE_CAPTURE_PATH) as f:
            return [json.loads(line) for line in f if line.strip()]


def correlate_one(entries, rec):
    PAD = 0.3
    lines = []
    start_str = time.strftime('%H:%M:%S', time.localtime(rec["start"]))
    end_str = time.strftime('%H:%M:%S', time.localtime(rec["end"]))
    duration = rec["end"] - rec["start"]
    lines.append(f"=== {rec['action']}  [{start_str} - {end_str}]  ({duration:.1f}s) ===")

    before = None
    in_window = []
    for e in entries:
        if e["mac_ts"] < rec["start"] - PAD:
            before = e
        elif e["mac_ts"] <= rec["end"] + PAD:
            in_window.append(e)

    if before:
        lines.append(f"  (state just before) [{time.strftime('%H:%M:%S', time.localtime(before['mac_ts']))}] {before['payload']}")
    if not in_window:
        lines.append("  (no NEW payload changes during the window -- state above likely held throughout)")
    else:
        for e in in_window:
            lines.append(f"  [{time.strftime('%H:%M:%S', time.localtime(e['mac_ts']))}] {e['payload']}")
    return "\n".join(lines)


def correlate_live():
    lines = []
    entries = load_live_entries()
    if not entries:
        lines.append("No live capture data yet -- the background monitor may still be starting up, or nothing has changed on the JCB's channel yet.")
        return "\n".join(lines)

    recordings = [r for r in load_recordings() if "start" in r and "end" in r]
    if not recordings:
        lines.append("No recordings yet -- use Rec Start/Rec End next to an action while driving the JCB first.")
        return "\n".join(lines)

    started_str = time.strftime('%H:%M:%S', time.localtime(_live_started_at)) if _live_started_at else "?"
    lines.append(f"Live monitor running since {started_str}, {len(entries)} distinct payloads logged so far.")
    lines.append(f"Matching {len(recordings)} recording(s):\n")

    for rec in recordings:
        lines.append(correlate_one(entries, rec))
        lines.append("")
    return "\n".join(lines)


def pull_and_correlate():
    lines = []
    t_pull = time.time()
    lines.append(f"Pulling capture at {time.strftime('%H:%M:%S', time.localtime(t_pull))}...")
    r = adb("shell", "dumpsys", "bluetooth_manager", timeout=30)
    b64 = btsnooz_decode.extract_b64_from_dumpsys(r.stdout)
    snooz = base64.b64decode(b64)
    btsnoop_bytes = btsnooz_decode.decode_snooz(snooz)

    changes = extract_adv_changes(btsnoop_bytes)
    if not changes:
        lines.append("No advertising data found in capture.")
        return "\n".join(lines)

    raw_ts_last = changes[-1][0]

    def real_time_of(raw_ts):
        delta_s = (raw_ts_last - raw_ts) / 1_000_000.0
        return t_pull - delta_s

    recordings = [r for r in load_recordings() if "start" in r and "end" in r]
    if not recordings:
        lines.append("No recordings yet -- use Rec Start/Rec End next to an action while driving the JCB first.")
        return "\n".join(lines)

    # small padding to absorb clock/transport jitter around the window edges
    PAD = 0.3

    lines.append(f"{len(changes)} distinct payloads in capture. Matching {len(recordings)} recording(s):\n")
    for rec in recordings:
        start_str = time.strftime('%H:%M:%S', time.localtime(rec["start"]))
        end_str = time.strftime('%H:%M:%S', time.localtime(rec["end"]))
        duration = rec["end"] - rec["start"]
        lines.append(f"=== {rec['action']}  [{start_str} - {end_str}]  ({duration:.1f}s) ===")

        before = None
        in_window = []
        for raw_ts, adv_data in changes:
            rt = real_time_of(raw_ts)
            if rt < rec["start"] - PAD:
                before = (rt, adv_data)
            elif rt <= rec["end"] + PAD:
                in_window.append((rt, adv_data))

        if before:
            lines.append(f"  (state just before) [{time.strftime('%H:%M:%S', time.localtime(before[0]))}] {before[1].hex()}")
        if not in_window:
            lines.append("  (no NEW payload changes during the window -- state above likely held throughout)")
        else:
            for rt, adv_data in in_window:
                lines.append(f"  [{time.strftime('%H:%M:%S', time.localtime(rt))}] {adv_data.hex()}")
        lines.append("")
    return "\n".join(lines)


PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>JCB Control Panel</title>
<style>
body { font-family: -apple-system, sans-serif; margin: 20px; background:#1e1e1e; color:#eee; }
.row { display:flex; gap:8px; margin-bottom:6px; align-items:center; }
input[type=text] { background:#333; color:#eee; border:1px solid #555; padding:4px 6px; border-radius:4px; }
.name { width:140px; }
.payload { width:420px; font-family: monospace; }
button { padding:4px 10px; border-radius:4px; border:1px solid #555; background:#444; color:#eee; cursor:pointer; }
button:hover { background:#555; }
#log { width:100%; height:260px; background:#111; color:#0f0; font-family: monospace; font-size:12px;
       padding:8px; box-sizing:border-box; overflow-y:scroll; white-space:pre-wrap; }
.topbar { margin-bottom:16px; }
.topbar button { margin-right:8px; }
h2 { margin-top: 24px; }
.builder { background:#252525; border:1px solid #444; border-radius:6px; padding:12px; }
.brow { display:flex; gap:8px; align-items:center; margin-bottom:8px; flex-wrap:wrap; }
.brow label { font-size:12px; color:#aaa; }
select { background:#333; color:#eee; border:1px solid #555; padding:4px; border-radius:4px; }
.flabel { font-size:11px; color:#888; margin-left:4px; }
.seg-prefix { font-family: monospace; color:#666; font-size:13px; }
.seg { font-family: monospace; font-size:14px; text-align:center; padding:4px 2px; }
</style></head>
<body>
<p><a href="/" style="color:#4ea1ff; text-decoration:none; font-size:14px;">← back to controller</a>
   &nbsp;·&nbsp; <a href="/calibrate" style="color:#4ea1ff; text-decoration:none; font-size:14px;">🎯 calibration</a></p>
<h1>JCB Control Panel</h1>
<div class="topbar">
  <button onclick="stopAdv()">STOP Advertising</button>
  <button onclick="addRow()">+ Add Action</button>
  <button onclick="correlate()">Pull & Correlate</button>
</div>

<h2>Byte Builder</h2>
<div class="builder">
  <div class="brow">
    <label>Direction</label>
    <select id="b_dir">
      <option value="00">None</option>
      <option value="01">Front</option>
      <option value="02">Back</option>
      <option value="04">Left</option>
      <option value="08">Right</option>
      <option value="10">Arm Down</option>
      <option value="20">Arm Up</option>
      <option value="40">Body Left</option>
      <option value="80">Body Right</option>
    </select>
    <label>Sound</label>
    <select id="b_sound">
      <option value="04">Off</option>
      <option value="05">On</option>
    </select>
    <label>Speed (hex byte)</label>
    <input type="text" id="b_speed" value="00" size="4">
    <label>Counter (hex byte)</label>
    <input type="text" id="b_counter" value="01" size="4">
    <label>Checksum (hex byte)</label>
    <input type="text" id="b_checksum" value="00" size="4">
  </div>
  <div class="brow">
    <label>Composed payload</label>
    <input type="text" id="b_composed" class="payload" readonly>
    <button onclick="builderSend()">Send</button>
    <button onclick="builderAddRow()">+ Add as Row</button>
  </div>
  <div class="brow">
    <label>Checksum brute-force: dwell (s)</label>
    <input type="text" id="b_dwell" value="1.2" size="4">
    <button onclick="bruteStart()">Start cycling checksum (0x00-0xFF)</button>
    <button onclick="bruteStop()">Stop cycling</button>
  </div>
  <div class="brow">
    <span style="color:#aaa; font-size:12px;">While cycling: click Rec Start right before you notice a reaction, Rec End right after -- the log will show which checksum was active.</span>
  </div>
</div>

<h2>Actions</h2>
<div id="rows"></div>
<h2>Log</h2>
<div id="log"></div>

<script>
function log(msg) {
  const el = document.getElementById('log');
  el.textContent += msg + "\\n";
  el.scrollTop = el.scrollHeight;
}

async function loadActions() {
  const r = await fetch('/actions');
  const actions = await r.json();
  const rows = document.getElementById('rows');
  rows.innerHTML = '';
  actions.forEach(a => addRow(a.name, a.payload));
}

const PREFIX = "0c07e925b5653130";

function parsePayload(hex) {
  hex = (hex || "").trim();
  if (hex.length !== 38) return null;
  return {
    dir: hex.substr(16, 2),
    sound: hex.substr(18, 2),
    speed: hex.substr(20, 2),
    counter: hex.substr(28, 2),
    checksum: hex.substr(36, 2),
  };
}

function composeFromFields(dir, sound, speed, counter, checksum) {
  dir = dir.padStart(2, '0').slice(-2);
  sound = sound.padStart(2, '0').slice(-2);
  speed = speed.padStart(2, '0').slice(-2);
  counter = counter.padStart(2, '0').slice(-2);
  checksum = checksum.padStart(2, '0').slice(-2);
  return PREFIX + dir + sound + speed + speed + "3c00" + counter + "000000" + checksum;
}

const SEGMENT_LENGTHS = [15, 2, 7, 2, 2, 2, 6, 2];
const DEFAULT_PAYLOAD = "0c07e925b5653130000400003c000100000000";

function splitSegments(hex) {
  hex = (hex || DEFAULT_PAYLOAD).trim();
  if (hex.length !== 38) hex = DEFAULT_PAYLOAD;
  const segs = [];
  let pos = 0;
  for (const len of SEGMENT_LENGTHS) {
    segs.push(hex.substr(pos, len));
    pos += len;
  }
  return segs;
}

function addRow(name = "New Action", payload = "") {
  const rows = document.getElementById('rows');
  const row = document.createElement('div');
  row.className = 'row';
  row.dataset.recStart = "";

  const segs = splitSegments(payload);

  const segInputs = segs.map((s, i) =>
    `<input type="text" class="seg s${i}" value="${s}" maxlength="${SEGMENT_LENGTHS[i]}" style="width:${SEGMENT_LENGTHS[i] + 1.5}ch;">`
  ).join('');

  row.innerHTML = `
    <input type="text" class="name" value="${name}" style="width:110px;">
    ${segInputs}
    <button class="fixcs" title="Auto-compute correct checksum">Fix CS</button>
    <button class="send">Send</button>
    <button class="recstart">Rec Start</button>
    <button class="recend" disabled>Rec End</button>
    <button class="del">X</button>
  `;
  const nameInput = row.querySelector('.name');
  const recStartBtn = row.querySelector('.recstart');
  const recEndBtn = row.querySelector('.recend');
  const segEls = SEGMENT_LENGTHS.map((_, i) => row.querySelector(`.s${i}`));

  function currentPayload() {
    return segEls.map(el => el.value).join('');
  }
  segEls.forEach(el => {
    el.addEventListener('input', saveActions);
    el.addEventListener('change', saveActions);
  });

  row.querySelector('.fixcs').onclick = () => {
    const full = currentPayload();
    if (full.length !== 38) { log('Cannot fix checksum: payload not 38 hex chars.'); return; }
    const bytes = [];
    for (let i = 0; i < 18; i++) bytes.push(parseInt(full.substr(i*2, 2), 16));
    let x = 0;
    for (const b of bytes) x ^= b;
    x ^= 0xe9;
    // checksum is the last segment (s7)
    segEls[7].value = x.toString(16).padStart(2, '0');
    saveActions();
    log(`Fixed checksum for '${nameInput.value}': ${currentPayload()}`);
  };

  row.querySelector('.send').onclick = async () => {
    const payload = currentPayload();
    const r = await fetch('/send', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({name: nameInput.value, payload})});
    const j = await r.json();
    log(j.ok ? `Sent '${nameInput.value}': ${payload}` : `ERROR: ${j.error}`);
  };

  recStartBtn.onclick = () => {
    row.dataset.recStart = (Date.now() / 1000).toString();
    log(`Recording started: '${nameInput.value}'`);
    recStartBtn.disabled = true;
    recEndBtn.disabled = false;
  };

  recEndBtn.onclick = async () => {
    const start = parseFloat(row.dataset.recStart);
    const end = Date.now() / 1000;
    row.dataset.recStart = "";
    recStartBtn.disabled = false;
    recEndBtn.disabled = true;
    log(`Recorded '${nameInput.value}' duration=${(end-start).toFixed(1)}s -- correlating...`);
    const r = await fetch('/record', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({name: nameInput.value, payload: currentPayload(), start, end})});
    const j = await r.json();
    log(j.correlation);
  };

  row.querySelector('.del').onclick = () => { row.remove(); saveActions(); };
  nameInput.oninput = saveActions;

  rows.appendChild(row);
}

async function saveActions() {
  const rows = [...document.querySelectorAll('#rows .row')].map(row => {
    const segEls = SEGMENT_LENGTHS.map((_, i) => row.querySelector(`.s${i}`));
    return {
      name: row.querySelector('.name').value,
      payload: segEls.map(el => el.value).join(''),
    };
  });
  await fetch('/actions', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(rows)});
}

async function stopAdv() {
  await fetch('/stop', {method:'POST'});
  log('Stopped advertising.');
}

async function correlate() {
  log('Correlating...');
  const r = await fetch('/correlate');
  const j = await r.json();
  log(j.result);
}

function composeByte() {
  const prefix = "0c07e925b5653130";
  const dir = document.getElementById('b_dir').value;
  const sound = document.getElementById('b_sound').value;
  const speed = document.getElementById('b_speed').value.padStart(2, '0').slice(-2);
  const counter = document.getElementById('b_counter').value.padStart(2, '0').slice(-2);
  const checksum = document.getElementById('b_checksum').value.padStart(2, '0').slice(-2);
  const composed = prefix + dir + sound + speed + speed + "3c00" + counter + "000000" + checksum;
  document.getElementById('b_composed').value = composed;
  return composed;
}

['b_dir', 'b_sound', 'b_speed', 'b_counter', 'b_checksum'].forEach(id => {
  document.getElementById(id).addEventListener('input', composeByte);
  document.getElementById(id).addEventListener('change', composeByte);
});

async function builderSend() {
  const payload = composeByte();
  const r = await fetch('/send', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({name: 'builder', payload})});
  const j = await r.json();
  log(j.ok ? `Sent (builder): ${payload}` : `ERROR: ${j.error}`);
}

function builderAddRow() {
  const payload = composeByte();
  addRow("New Action", payload);
  saveActions();
}

function base18() {
  const prefix = "0c07e925b5653130";
  const dir = document.getElementById('b_dir').value;
  const sound = document.getElementById('b_sound').value;
  const speed = document.getElementById('b_speed').value.padStart(2, '0').slice(-2);
  const counter = document.getElementById('b_counter').value.padStart(2, '0').slice(-2);
  return prefix + dir + sound + speed + speed + "3c00" + counter + "000000";
}

async function bruteStart() {
  const dwell = parseFloat(document.getElementById('b_dwell').value) || 1.2;
  const r = await fetch('/brute_start', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({base18: base18(), dwell})});
  await r.json();
  log(`Started cycling checksum 0x00-0xFF (base=${base18()}, dwell=${dwell}s). Watch the JCB!`);
}

async function bruteStop() {
  await fetch('/brute_stop', {method:'POST'});
  log('Stopped checksum cycling.');
}

composeByte();
loadActions();
</script>
</body></html>
"""


CONTROL_PAGE = """<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no">
<title>JCB Controller</title>
<style>
  :root {
    --bg:#0f1115; --panel:#1a1d24; --edge:#2a2f3a; --accent:#f5b301; --accent2:#3b82f6;
    --txt:#e8eaed; --dim:#8b93a3; --live:#22c55e; --danger:#ef4444;
  }
  * { box-sizing:border-box; -webkit-tap-highlight-color:transparent; }
  body { margin:0; font-family:-apple-system,Segoe UI,Roboto,sans-serif; background:var(--bg);
         color:var(--txt); overflow:hidden; height:100vh; }
  .wrap { max-width:900px; margin:0 auto; padding:14px; display:flex; flex-direction:column;
          height:100vh; gap:12px; }
  header { display:flex; align-items:center; justify-content:space-between; gap:10px; }
  h1 { font-size:18px; margin:0; letter-spacing:.5px; }
  h1 .jcb { color:var(--accent); }
  .status { font-size:12px; color:var(--dim); font-family:monospace; }
  .status b { color:var(--live); }
  .link-badge { display:flex; align-items:center; gap:6px; font-size:12px; font-weight:600;
                padding:4px 10px; border-radius:20px; border:1px solid var(--edge); background:#13161c; }
  .ldot { width:10px; height:10px; border-radius:50%; background:var(--dim); transition:background .2s; }
  .link-badge.down .ldot { background:var(--danger); }
  .link-badge.ready .ldot { background:var(--accent); }
  .link-badge.live .ldot { background:var(--live); box-shadow:0 0 10px var(--live); }
  .toprow { display:flex; gap:10px; flex-wrap:wrap; }
  .toprow button, .seg-btn { flex:1; min-width:90px; }
  button { font-family:inherit; font-size:15px; font-weight:600; color:var(--txt);
           background:var(--panel); border:1px solid var(--edge); border-radius:14px;
           padding:14px 10px; cursor:pointer; user-select:none; transition:transform .05s, background .1s; }
  button:active { transform:scale(.96); }
  .pad-btn { position:relative; touch-action:none; }
  .pad-btn.held { background:var(--accent2); border-color:var(--accent2); color:#fff;
                  box-shadow:0 0 18px rgba(59,130,246,.5); }
  .grid { flex:1; display:grid; grid-template-columns:1fr 1fr 1fr; gap:14px; align-content:center; }
  .cluster { background:#13161c; border:1px solid var(--edge); border-radius:20px; padding:14px;
             display:flex; flex-direction:column; gap:10px; }
  .cluster .title { font-size:11px; color:var(--dim); text-transform:uppercase; letter-spacing:1px;
                    text-align:center; margin-bottom:2px; }
  .dpad { display:grid; grid-template-columns:repeat(3,1fr); grid-template-rows:repeat(3,1fr);
          gap:8px; aspect-ratio:1; }
  .dpad .fl { grid-area:1/1; } .dpad .f { grid-area:1/2; } .dpad .fr { grid-area:1/3; }
  .dpad .l  { grid-area:2/1; }                            .dpad .r  { grid-area:2/3; }
  .dpad .bl { grid-area:3/1; } .dpad .b { grid-area:3/2; } .dpad .br { grid-area:3/3; }
  .dpad .c { grid-area:2/2; display:flex; align-items:center;
             justify-content:center; color:var(--dim); font-size:10px; border:1px dashed var(--edge);
             border-radius:12px; }
  .dpad .fl, .dpad .fr, .dpad .bl, .dpad .br { font-size:16px; color:var(--dim); }
  .dpad .fl.held, .dpad .fr.held, .dpad .bl.held, .dpad .br.held { color:#fff; }
  .pad-btn { height:100%; min-height:56px; font-size:20px; }
  .vpair, .hpair { display:flex; gap:10px; }
  .vpair { flex-direction:column; flex:1; } .hpair { flex:1; }
  .vpair .pad-btn, .hpair .pad-btn { flex:1; min-height:64px; }
  .mute { min-width:120px; }
  .mute.on { background:var(--panel); color:var(--dim); }
  .mute.off { background:var(--accent); color:#111; border-color:var(--accent); }
  .connect { background:#14532d; border-color:#166534; color:#dcfce7; }
  .stop { background:var(--danger); border-color:var(--danger); color:#fff; }
  .speedsel { display:flex; gap:6px; }
  .speedsel button { padding:8px; font-size:13px; }
  .speedsel button.active { background:var(--accent); color:#111; border-color:var(--accent); }
  a.debug { color:var(--dim); font-size:12px; text-decoration:none; }
  .voice { background:#4c1d95; border-color:#5b21b6; color:#ede9fe; min-width:110px; }
  .restart { background:#334155; border-color:#475569; color:#e2e8f0; min-width:80px; }
  .routines { background:#7c2d12; border-color:#9a3412; color:#ffedd5; min-width:110px; }
  .routines.recording { background:var(--danger); border-color:var(--danger); color:#fff; animation:pulse 1s infinite; }
  .rec-row { display:flex; gap:8px; align-items:center; margin:14px 0; }
  .rec-row input { flex:1; background:#333; color:#eee; border:1px solid #555; padding:8px; border-radius:8px; font-size:15px; }
  .routine-item { display:flex; align-items:center; gap:8px; padding:8px; border:1px solid var(--edge);
                  border-radius:10px; margin-bottom:6px; background:#13161c; }
  .routine-item .rname { flex:1; font-weight:600; }
  .routine-item .rmeta { color:var(--dim); font-size:12px; }
  .routine-item button { padding:6px 12px; font-size:14px; }
  .rplay { background:var(--live); border-color:var(--live); color:#052e16; }
  .rdel { background:#3a1212; border-color:#7f1d1d; color:#fca5a5; }
  .voice.live { background:#7c3aed; border-color:#8b5cf6; box-shadow:0 0 16px rgba(124,58,237,.6); }
  .modal-bg { position:fixed; inset:0; background:rgba(0,0,0,.7); display:flex;
              align-items:center; justify-content:center; z-index:50; }
  .modal { background:var(--panel); border:1px solid var(--edge); border-radius:20px;
           width:min(560px,92vw); max-height:88vh; overflow-y:auto; padding:18px; }
  .modal-head { display:flex; justify-content:space-between; align-items:center; }
  .modal-head h2 { margin:0; font-size:18px; }
  .modal-close { background:none; border:none; font-size:20px; color:var(--dim); padding:4px 8px; }
  .mic-state { display:flex; align-items:center; gap:10px; margin:14px 0; font-size:15px; font-weight:600; }
  .mic-state .dot { width:14px; height:14px; border-radius:50%; background:var(--dim); }
  .mic-state.armed .dot { background:var(--accent); box-shadow:0 0 10px var(--accent); }
  .mic-state.active .dot { background:var(--live); box-shadow:0 0 12px var(--live); animation:pulse 1s infinite; }
  @keyframes pulse { 0%,100%{opacity:1;} 50%{opacity:.4;} }
  .transcript { background:#0d0f13; border:1px solid var(--edge); border-radius:12px; padding:12px;
                min-height:44px; font-size:16px; color:var(--txt); }
  .transcript .interim { color:var(--dim); }
  .voice-controls { display:flex; align-items:center; gap:14px; margin:14px 0; }
  .voice-start { background:var(--live); border-color:var(--live); color:#052e16; flex:0 0 auto; }
  .voice-start.stopbtn { background:var(--danger); border-color:var(--danger); color:#fff; }
  .tts-toggle { font-size:13px; color:var(--dim); display:flex; align-items:center; gap:6px; }
  .cmd-log { background:#0d0f13; border:1px solid var(--edge); border-radius:12px; padding:10px;
             height:150px; overflow-y:auto; font-family:monospace; font-size:12px; color:#9ca3af; }
  .cmd-log .cmd { color:var(--live); } .cmd-log .miss { color:#6b7280; }
  .cmd-log .heard { color:#60a5fa; }
  .examples { font-size:12px; color:var(--dim); margin-top:12px; line-height:1.6; }
  @media (max-width:640px){ .grid{ grid-template-columns:1fr; } h1{font-size:16px;} }
</style></head>
<body>
<div class="wrap">
  <header>
    <h1><span class="jcb">JCB</span> Controller</h1>
    <div style="display:flex; align-items:center; gap:14px;">
      <div class="link-badge" id="link-badge"><span class="ldot" id="ldot"></span><span id="link-text">checking…</span></div>
      <div class="status">dir <b id="s-dir">00</b> · snd <b id="s-snd">off</b> · <span id="s-state">idle</span></div>
    </div>
  </header>

  <div class="toprow">
    <button class="connect" id="btn-connect">Start Engine</button>
    <button class="mute off" id="btn-mute">Sound: ON</button>
    <button class="voice" id="btn-voice">🎤 Voice</button>
    <button class="routines" id="btn-routines">🎬 Routines</button>
    <button class="routines" id="btn-code" onclick="location.href='/code'">🧩 Code</button>
    <button class="restart" id="btn-restart">↻ APK</button>
    <button class="restart" id="btn-shutdown" title="Fully stop the tablet app (BLE + server)">⏻ Shut Down</button>
    <div class="speedsel">
      <button data-spd="0b" id="spd-slow">Slow</button>
      <button data-spd="21" class="active" id="spd-norm">Normal</button>
      <button data-spd="35" id="spd-fast">Fast</button>
    </div>
    <button class="stop" id="btn-stop">STOP</button>
  </div>

  <div class="modal-bg" id="routines-modal" style="display:none;">
    <div class="modal">
      <div class="modal-head">
        <h2>🎬 Routines</h2>
        <button class="modal-close" id="routines-close">✕</button>
      </div>
      <div class="rec-row">
        <input type="text" id="routine-name" placeholder="routine name (e.g. dig)">
        <button id="rec-start" class="voice-start">● Record</button>
        <button id="rec-stop" class="voice-start stopbtn" style="display:none;">■ Stop &amp; Save</button>
      </div>
      <div id="rec-hint" class="examples">
        Press <b>Record</b>, then drive the JCB (buttons or voice) to perform the routine,
        then <b>Stop &amp; Save</b>. Replay it anytime with its Play button — or say
        <b>"run &lt;name&gt;"</b>. Voice: <b>"record routine dig"</b> … <b>"save routine"</b> … <b>"run dig"</b>.
      </div>
      <h3 style="font-size:14px; margin:14px 0 6px;">Saved routines</h3>
      <div id="routine-list"></div>
    </div>
  </div>

  <div class="modal-bg" id="voice-modal" style="display:none;">
    <div class="modal">
      <div class="modal-head">
        <h2>🎤 Voice Command Center</h2>
        <button class="modal-close" id="voice-close">✕</button>
      </div>
      <div class="mic-state" id="mic-state">
        <span class="dot" id="mic-dot"></span>
        <span id="mic-label">Off</span>
      </div>
      <div class="transcript" id="transcript">Say <b>"Hi JCB"</b> to start, <b>"Bye JCB"</b> to stop.</div>
      <div class="voice-controls">
        <button id="voice-toggle" class="voice-start">Start Listening</button>
        <label class="tts-toggle"><input type="checkbox" id="tts-check"> Assistant voice</label>
      </div>
      <div class="voice-controls">
        <span class="tts-toggle">Nudge size:</span>
        <div class="speedsel">
          <button data-nudge="40" id="nudge-tiny" class="active">Tiny</button>
          <button data-nudge="70" id="nudge-small">Small</button>
          <button data-nudge="120" id="nudge-med">Medium</button>
        </div>
      </div>
      <div class="cmd-log" id="cmd-log"></div>
      <div class="examples">
        <b>Say "Hi JCB" first (engine cranks = ready).</b> Then:<br>
        <b>Drive:</b> "forward", "back", "stop", "faster", "slower"<br>
        <b>Turn the whole vehicle (continuous):</b> "turn right", "turn left", "forward and right"<br>
        <b>Rotate the body/cab (small nudge):</b> say <u>"body right"</u> / "spin left" — then "bit more", "bit more", "stop"<br>
        <b>Arm:</b> "arm up", "dig" · <b>Sound:</b> "mute", "sound on" · <b>Sleep:</b> "bye JCB"
      </div>
    </div>
  </div>

  <div class="grid">
    <div class="cluster">
      <div class="title">Drive (8-way)</div>
      <div class="dpad">
        <button class="pad-btn fl" data-btns="forward,left">◤</button>
        <button class="pad-btn f"  data-btns="forward">▲</button>
        <button class="pad-btn fr" data-btns="forward,right">◥</button>
        <button class="pad-btn l"  data-btns="left">◄</button>
        <div class="c">DRIVE</div>
        <button class="pad-btn r"  data-btns="right">►</button>
        <button class="pad-btn bl" data-btns="back,left">◣</button>
        <button class="pad-btn b"  data-btns="back">▼</button>
        <button class="pad-btn br" data-btns="back,right">◢</button>
      </div>
    </div>

    <div class="cluster">
      <div class="title">Arm</div>
      <div class="vpair">
        <button class="pad-btn" data-btns="armup">Arm ▲</button>
        <button class="pad-btn" data-btns="armdown">Arm ▼</button>
      </div>
    </div>

    <div class="cluster">
      <div class="title">Body Rotate</div>
      <div class="vpair">
        <button class="pad-btn" data-btns="bodyleft">Body ↺</button>
        <button class="pad-btn" data-btns="bodyright">Body ↻</button>
      </div>
    </div>
  </div>

  <div style="text-align:center;"><a class="debug" href="/code">🧩 code panel</a> &nbsp;·&nbsp; <a class="debug" href="/calibrate">🎯 calibration panel</a> &nbsp;·&nbsp; <a class="debug" href="/debug">advanced / byte panel →</a></div>
</div>

<script>
// Surface any load-time JS error to the badge so it's visible (not silent).
window.onerror = function(msg, src, line){
  var lt = document.getElementById("link-text");
  var lb = document.getElementById("link-badge");
  if (lt) lt.textContent = "JS err L" + line + ": " + msg;
  if (lb) lb.className = "link-badge down";
  return false;
};
// Self-contained health poller that runs FIRST, independent of everything
// else, so the badge works even if later code throws.
(function(){
  async function poll(){
    var lb = document.getElementById("link-badge");
    var lt = document.getElementById("link-text");
    if (!lb || !lt) return;
    try{
      var j = await (await fetch("/health")).json();
      if(!j.tablet){ lb.className="link-badge down"; lt.textContent="tablet off"; }
      else if(j.apk_recent){ lb.className="link-badge live"; lt.textContent="APK live"; }
      else { lb.className="link-badge ready"; lt.textContent="ready"; }
    }catch(e){ lb.className="link-badge down"; lt.textContent="server?"; }
  }
  poll();
  setInterval(poll, 2000);
})();

const PREFIX = "0c07e925b5653130";
const BUTTONS = {
  forward:  {bit:0x01, group:"drive", keys:["w","W","ArrowUp"]},
  back:     {bit:0x02, group:"drive", keys:["s","S","ArrowDown"]},
  left:     {bit:0x04, group:"steer", keys:["a","A","ArrowLeft"]},
  right:    {bit:0x08, group:"steer", keys:["d","D","ArrowRight"]},
  armdown:  {bit:0x10, group:"arm",   keys:["k","K"]},
  armup:    {bit:0x20, group:"arm",   keys:["i","I"]},
  bodyleft: {bit:0x40, group:"body",  keys:["q","Q"]},
  bodyright:{bit:0x80, group:"body",  keys:["e","E"]},
};

let KNOWN_ROUTINES = [];   // populated from /routines, used for voice "run <name>"
let KNOWN_LOGICS = {};     // name -> blocks, from /logics (code panel), for voice "run <name>"
let muted = false;         // sound on by default
let speed = 0x21;          // normal
const active = new Map();  // btn -> press order
let pressCounter = 0;
let lastPayload = null;

function hex2(n){ return (n & 0xff).toString(16).padStart(2,"0"); }

function computeDir() {
  // within each conflict group, keep the most-recently pressed
  const byGroup = {};
  for (const [btn, order] of active) {
    const g = BUTTONS[btn].group;
    if (!byGroup[g] || order > byGroup[g].order) byGroup[g] = {btn, order};
  }
  let dir = 0;
  for (const g in byGroup) dir |= BUTTONS[byGroup[g].btn].bit;
  return dir;
}

function buildPayload(dir, sound, spd) {
  let hex = PREFIX + hex2(dir) + hex2(sound) + hex2(spd) + hex2(spd) + "3c00" + "01" + "000000";
  let x = 0;
  for (let i=0;i<18;i++) x ^= parseInt(hex.substr(i*2,2),16);
  x ^= 0xe9;
  return hex + hex2(x);
}

let streaming = false;  // whether we are actively holding the JCB in a state

async function pushState() {
  const dir = computeDir();
  const sound = muted ? 0x04 : 0x05;
  const driveActive = (dir & 0x03) !== 0;      // front or back
  const spd = driveActive ? speed : 0x00;

  document.getElementById("s-dir").textContent = hex2(dir);
  document.getElementById("s-snd").textContent = muted ? "off" : "on";

  // The JCB latches its last received frame when the broadcast stops, so we
  // must ALWAYS actively stream the current intended state (even "idle,
  // silent") rather than going quiet -- otherwise the toy keeps doing the
  // last thing it was told.
  const payload = buildPayload(dir, sound, spd);
  document.getElementById("s-state").textContent =
    dir === 0 ? (muted ? "idle (silent)" : "idle (engine)") : "driving";
  if (payload === lastPayload && streaming) return;
  lastPayload = payload;
  streaming = true;
  await fetch("/send",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({name:"controller",payload})});
}

function holdOne(btn){ if(!active.has(btn)) active.set(btn, ++pressCounter); }
function releaseOne(btn){ active.delete(btn); }

// a control may engage several base directions (e.g. a diagonal = forward+left)
function holdCtrl(btns){ btns.forEach(holdOne); markHeld(); pushState(); }
function releaseCtrl(btns){ btns.forEach(releaseOne); markHeld(); pushState(); }

function markHeld(){
  document.querySelectorAll(".pad-btn").forEach(el=>{
    const btns = el.dataset.btns.split(",");
    el.classList.toggle("held", btns.every(b=>active.has(b)));
  });
}

// pointer (mouse + touch, multi-touch capable) bindings
document.querySelectorAll(".pad-btn").forEach(el=>{
  const btns = el.dataset.btns.split(",");
  el.addEventListener("pointerdown", e=>{ e.preventDefault(); el.setPointerCapture(e.pointerId); holdCtrl(btns); });
  el.addEventListener("pointerup", e=>{ e.preventDefault(); releaseCtrl(btns); });
  el.addEventListener("pointercancel", ()=> releaseCtrl(btns));
  el.addEventListener("pointerleave", e=>{ if(e.pointerType==="mouse" && e.buttons) releaseCtrl(btns); });
});

// keyboard bindings
const keyMap = {};
for (const [btn,def] of Object.entries(BUTTONS)) for (const k of def.keys) keyMap[k]=btn;
window.addEventListener("keydown", e=>{ if(e.repeat) return; const b=keyMap[e.key]; if(b){ e.preventDefault(); holdCtrl([b]);} if(e.key===" "){e.preventDefault(); stopAll();} });
window.addEventListener("keyup", e=>{ const b=keyMap[e.key]; if(b){ e.preventDefault(); releaseCtrl([b]);} });

// mute toggle
const muteBtn = document.getElementById("btn-mute");
function setMute(m){
  muted = m;
  muteBtn.textContent = muted ? "Sound: OFF" : "Sound: ON";
  muteBtn.className = "mute " + (muted ? "on" : "off");
  lastPayload = null; // force resend
  pushState();
}
muteBtn.onclick = ()=> setMute(!muted);

// speed
document.querySelectorAll(".speedsel button").forEach(b=>{
  b.onclick = ()=>{
    speed = parseInt(b.dataset.spd,16);
    document.querySelectorAll(".speedsel button").forEach(x=>x.classList.remove("active"));
    b.classList.add("active");
    lastPayload = null; pushState();
  };
});

// connect / start engine (cranking start = idle with sound)
document.getElementById("btn-connect").onclick = async ()=>{
  const payload = buildPayload(0x00, 0x05, 0x00);
  lastPayload = payload;
  document.getElementById("s-state").textContent = "engine started";
  await fetch("/send",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({name:"connect",payload})});
};

// halt movement: send a neutral silent-idle frame so the JCB latches
// "stopped + silent" (not its last active state), then release the radio.
async function haltVehicle(){
  active.clear(); markHeld();
  const neutral = buildPayload(0x00, 0x04, 0x00);
  await fetch("/send",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({name:"stop-neutral",payload:neutral})});
  document.getElementById("s-state").textContent = "stopped";
  setTimeout(()=>{ fetch("/stop",{method:"POST"}); streaming=false; lastPayload=null; }, 500);
}
// stopAll also CANCELS any running voice sequence (interrupt).
function stopAll(){ seqToken++; haltVehicle(); }
document.getElementById("btn-stop").onclick = stopAll;

// Fully shut down the tablet app: stop BLE, mic, and the server, then the app
// exits. After this the Bluetooth signal is gone and port 8765 stops answering.
document.getElementById("btn-shutdown").onclick = async ()=>{
  if (!confirm("Shut the JCB app down completely?\\nBluetooth and the server will stop. You'll need to reopen the app to control the JCB again.")) return;
  try { if (micOn) fetch("/voice/stop",{method:"POST"}); } catch(e){}
  try { await fetch("/shutdown",{method:"POST"}); } catch(e){}
  document.body.innerHTML = "<div style='display:flex;height:100vh;align-items:center;justify-content:center;font:600 20px system-ui;color:#9aa;text-align:center;padding:24px'>JCB app shut down.<br>Bluetooth and server stopped.<br><br>Reopen the JCB app on the tablet to control it again.</div>";
};

// ---------------- Voice Command Center ----------------
const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
let recog = null, micOn = false, awake = false, speaking = false;
const micState = document.getElementById("mic-state");
const micLabel = document.getElementById("mic-label");
const transcriptEl = document.getElementById("transcript");
const cmdLog = document.getElementById("cmd-log");
const ttsCheck = document.getElementById("tts-check");

let voiceLogging = false;
function vlog(text, cls){
  const d=document.createElement("div"); if(cls)d.className=cls; d.textContent=text;
  cmdLog.appendChild(d); cmdLog.scrollTop=cmdLog.scrollHeight;
  if (voiceLogging) fetch("/voicelog",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({line:text})}).catch(()=>{});
}

function speak(text){
  if(!ttsCheck.checked || !window.speechSynthesis) return;
  speaking = true;
  const u = new SpeechSynthesisUtterance(text);
  u.rate = 1.05; u.pitch = 0.9;
  u.onend = ()=>{ setTimeout(()=>{ speaking=false; }, 250); };
  window.speechSynthesis.cancel();
  window.speechSynthesis.speak(u);
}

function setMicState(s){
  micState.className = "mic-state " + s;
  micLabel.textContent = s==="active" ? "Listening — awake" : (s==="armed" ? "Waiting for 'Hi JCB'" : "Off");
  const vb = document.getElementById("btn-voice");
  vb.classList.toggle("live", s!=="off");
}

// latched voice-set: within a conflict group, replace with the new direction
function voiceSet(btn){
  const g = BUTTONS[btn].group;
  for (const b of [...active.keys()]) if (BUTTONS[b].group===g) active.delete(b);
  active.set(btn, ++pressCounter);
  markHeld(); pushState();
}
function voiceClearGroup(g){ for (const b of [...active.keys()]) if (BUTTONS[b].group===g) active.delete(b); markHeld(); pushState(); }

function setSpeed(v){ speed=v; document.querySelectorAll(".speedsel button").forEach(x=>x.classList.toggle("active", parseInt(x.dataset.spd,16)===v)); lastPayload=null; pushState(); }

function sleepMs(ms){ return new Promise(r=>setTimeout(r,ms)); }
function rand(arr){ return arr[Math.floor(Math.random()*arr.length)]; }

// Movement-stopped frame with the engine sound ON (dir=0, snd=05) — the "stop"
// between tilts that keeps the engine running.
async function greetIdle(){
  streaming = true; lastPayload = null;
  await fetch("/send",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({name:"greet-idle",payload:buildPayload(0x00,0x05,0x00)})});
}
// Start a body tilt for `ms` with engine on; the tablet auto-stops after the pulse.
async function greetTilt(btn, ms){
  streaming = true; lastPayload = null;
  await fetch("/send",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({name:"greet-tilt",payload:buildPayload(BUTTONS[btn].bit,0x05,0x00),pulse_ms:ms})});
}

// "Hi JCB" acknowledgement — simple: crank the engine up (sound on), let it
// roar for a moment, then turn the sound off. No body movement.
let acking = false;
async function engineAck(){
  acking = true;
  setMute(false);                                            // crank up — sound ON
  await greetIdle();                                         // stream the engine roar
  await sleepMs(1400);                                       // let it roar
  setMute(true);                                             // turn the sound OFF
  await fetch("/send",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({name:"greet-end",payload:buildPayload(0x00,0x04,0x00)})});  // silent neutral
  setTimeout(()=>{ fetch("/stop",{method:"POST"}); streaming=false; lastPayload=null; }, 300);
  acking = false;
}
// Robust "JCB" detector — speech-to-text mangles it badly.
function jcbLike(t){
  if (/\\bj\w{0,3}\s?[csz]\s?\w?\s?[bpvd]?\\b/.test(t)) return true; // j..c..b-ish
  const toks = ["jcb","jcp","jcv","jcd","jsb","jsp","gcb","jc b","j c b","jaycee",
    "jay cee","jay see","jay c","jay b","jay p","jay bee","jazzy","jc","jesse",
    "jeep","jc bee","jc be","jaycb","jaisy","jaisi","chb","gb b","jc p","jc v","g c b",
    "jb","j b","jbb","jaybee","jaie b","jesse b","jessie","jessy"];
  return toks.some(x=> t.includes(x));
}

// PULSE mode for rotation/aim: one short burst per command ("one click"),
// repeatable with "bit more". lastPulse remembers what to repeat.
let lastPulse = null;
let PULSE_MS = 40;   // very light tap by default (tablet auto-stops after this)
// One-shot nudge: the tablet streams the rotation then auto-neutralizes
// after PULSE_MS, so it's precise and needs only a single command.
async function pulse(btn){
  const dir = BUTTONS[btn].bit;
  const sound = muted ? 0x04 : 0x05;
  const payload = buildPayload(dir, sound, 0x00);
  lastPayload = null; streaming = true;
  await fetch("/send",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({name:"nudge",payload,pulse_ms:PULSE_MS})});
  lastPulse = ()=>pulse(btn);
}

// ---- Vehicle turn model ----
let TURN_MS = 450;   // vehicle turn pivot ~90 degrees (calibrated)
let BODY_MS = 400;   // body tilt duration (tunable)
// A clean timed move on one direction bit: run it for `ms`, tablet auto-stops.
async function bodyTilt(btn){
  const my = ++seqToken;
  const sound = muted ? 0x04 : 0x05;
  const payload = buildPayload(BUTTONS[btn].bit, sound, 0x00);
  lastPayload = null; streaming = true;
  await fetch("/send",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({name:"tilt",payload,pulse_ms:BODY_MS})});
  lastPulse = ()=>bodyTilt(btn);   // "bit more" repeats the tilt
}
function currentDrive(){ return active.has("forward") ? "forward" : (active.has("back") ? "back" : null); }
// "turn"  = pivot ~90 then STOP.   "take" = pivot ~90 then RESUME the drive.
async function vehicleTurn(steerBtn, mode){
  const my = ++seqToken;                       // cancels on any new command / stop
  const resumeDrive = (mode === "take") ? currentDrive() : null;
  active.clear(); markHeld();                  // halt current drive during the pivot
  const sound = muted ? 0x04 : 0x05;
  const payload = buildPayload(BUTTONS[steerBtn].bit, sound, 0x00);
  lastPayload = null; streaming = true;
  await fetch("/send",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({name:"turn",payload,pulse_ms:TURN_MS})});   // tablet auto-stops the pivot
  await sleepMs(TURN_MS);
  if (my !== seqToken) return;                 // cancelled (e.g. "stop")
  if (resumeDrive) voiceSet(resumeDrive);      // resume forward/back
}
// "spin" = keep rotating the whole vehicle in place until stop.
function vehicleSpin(steerBtn){
  seqToken++;                                  // cancel any pivot maneuver
  active.clear(); active.set(steerBtn, ++pressCounter); markHeld(); pushState();
}

let lastCommand = null;   // last repeatable movement command, for "again"

// Decide (pure, NO side effects) what a spoken phrase means. Returns
// {sig, log, exec} or null. sig is used to de-dupe so we can safely act on
// fast-arriving interim (partial) speech results without double-firing.
function decideCommand(t){
  t = " " + t.toLowerCase().trim() + " ";
  const has = (...w)=> w.some(x=> t.includes(x));
  const greet = has("hi","hey","hello","yo","ok ","okay","wake","start listening");
  const byeJcb = has("bye","by ","by","buy","good bye","goodbye","good by") && jcbLike(t);
  const sleepCmd = has("stop listening","go to sleep"," sleep","shut down","power down","that's all","thats all","see you","see ya");

  if (!awake) {
    if (greet && jcbLike(t)) return {sig:"wake", log:"awake — engine ready", exec:()=>{ awake=true; setMicState("active"); engineAck(); }};
    return null;
  }
  if (byeJcb || sleepCmd) return {sig:"sleep", log:"asleep — stopped", exec:()=>{ awake=false; setMicState("armed"); stopAll(); }};
  // "Hi JCB" again while already awake -> re-acknowledge (crank the engine)
  if (greet && jcbLike(t)) return {sig:"reack:"+pressCounter, log:"engine ready", exec:()=>engineAck()};

  // ---- Routines by voice ----
  // "record routine <name>" — everything after "routine" is the name
  let mRec = t.match(/record (?:routine|a routine|the routine)?\s*([a-z0-9 ]*)/);
  if (t.includes("record") && (t.includes("routine") || t.includes("record a") || mRec)) {
    const nm = (mRec && mRec[1] ? mRec[1] : "").trim();
    return {sig:"rec-start", log:"recording"+(nm?" '"+nm+"'":""), exec:()=>startRecording(nm)};
  }
  if (t.includes("save routine") || t.includes("stop recording") || t.includes("save the routine") || t.includes("end routine") || t.includes("done recording")) {
    return {sig:"rec-stop", log:"saving routine", exec:()=>stopRecording()};
  }
  // "run/play/do/execute <name>"
  let mPlay = t.match(/\\b(?:run|play|execute|start|do)\s+(?:the\s+)?(?:routine\s+)?([a-z0-9 ]+)/);
  if (mPlay) {
    const nm = mPlay[1].trim();
    // only treat as routine if that name actually exists (avoid hijacking "do dig" etc.)
    if (KNOWN_ROUTINES.some(r => nm === r || nm.startsWith(r) || r.startsWith(nm))) {
      const match = KNOWN_ROUTINES.find(r => nm === r || nm.startsWith(r) || r.startsWith(nm));
      return {sig:"play:"+match, log:"play routine '"+match+"'", exec:()=>playRoutine(match)};
    }
    // then fuzzy-match a saved code-panel logic (tolerant of speech-to-text errors)
    const lg = bestLogicMatch(nm);
    if (lg) return {sig:"logic:"+lg, log:"run logic '"+lg+"'", exec:()=>runLogicBlocks(KNOWN_LOGICS[lg])};
  }

  // "again" / "repeat" -> replay the WHOLE last utterance (e.g. "take right and stop")
  if (has("again","repeat","do it again","do that again","same again","one more time","once again","same thing","redo")) {
    return {sig:"again:"+pressCounter, log:"again (replay last)", exec:()=>replayLast(), isAgain:true};
  }
  // "bit more" -> repeat the last BODY nudge (micro adjust)
  if (has("bit more","a bit","little more","little bit"," more","small more"," tiny")) {
    if (lastPulse) return {sig:"nudge-again:"+(pressCounter), log:"nudge again", exec:()=>lastPulse()};
  }

  if (has("full stop","stop everything","freeze","emergency","abort")) return {sig:"fullstop", log:"full stop", exec:stopAll};
  if (has("stop turn","stop turning","straighten","straight ahead")) return {sig:"straighten", log:"straighten", exec:()=>voiceClearGroup("steer")};
  // "stop" as a whole word only (so "stopping"/"stopped" in a question doesn't halt)
  if (/\\bstop\\b/.test(t) || has(" top ","staap","stahp","estop","halt","brake","whoa","hold on"," wait","that's enough","thats enough"," tops","stanp")) {
    // ABSOLUTE stop: clear EVERYTHING at once and send a single halt frame,
    // so there's never an in-between state (e.g. forward cleared but steer
    // still on = spin). stopAll() does the atomic clear + neutral + halt.
    return {sig:"stop", log:"stop", exec:()=>{ lastPulse=null; stopAll(); }};
  }

  if (has("mute","sound off","sound of","quiet","silence","shut up","be quiet","no sound")) return {sig:"mute", log:"muted", exec:()=>setMute(true)};
  if (has("unmute","sound on","sound one","engine on","make noise","let me hear","noise on")) return {sig:"unmute", log:"sound on", exec:()=>setMute(false)};
  if (has("start engine","crank","start up","start the engine")) return {sig:"crank", log:"engine crank", exec:engineAck};

  // BODY = "body" or "tilt" (incl. "till"/"tild" mishears). Else spin/turn = VEHICLE.
  const bodyWord = has("body","tilt","till ","tild","tilter","cab","cabin","turret","swivel");
  const moveCtx = has("take","turn","spin");   // a driving/turn maneuver word

  // "lift" = arm-up ONLY when there's no movement/body context. With "take"/
  // "turn"/"spin" present, "lift" is a mishear of "left" (e.g. "take a lift").
  const liftIsArm = has("lift") && !moveCtx && !bodyWord;

  // ARM: require an explicit up/down — bare "arm" waits (so interim "arm" doesn't
  // fire arm-up before "down" arrives).
  const armCtx = has("arm","boom","bucket","raise","lower","dig","scoop");
  if ((armCtx || liftIsArm) && !bodyWord) {
    if (has("down","lower","dig","big","digg","deg","dick","scoop","boom down","bucket down")) return {sig:"armdown", log:"arm down", exec:()=>voiceSet("armdown"), repeatable:true};
    if (has("up","raise","boom up","bucket up","upward","rise") || liftIsArm) return {sig:"armup", log:"arm up", exec:()=>voiceSet("armup"), repeatable:true};
    return null;  // just "arm" with no direction -> wait for up/down
  }

  const R = has("right","write","rite","ride");
  // "lift"/"let" count as "left" when in a body or movement context
  const L = has("left","laughed") || (has("lift","let ") && (bodyWord || moveCtx));
  const isSpin = has("spin","spinning");
  const isTurn = has("turn");   // explicit "turn" = pivot + STOP

  // BODY rotation (turret) — requires a body/tilt word. Timed tilt (~BODY_MS) then stop.
  if (bodyWord && (R || L)) {
    const bbtn = R ? "bodyright" : "bodyleft", dn = R ? "right":"left";
    if (isSpin || has("keep")) return {sig:"body-cont-"+bbtn, log:"body spin "+dn, exec:()=>voiceSet(bbtn), repeatable:true};
    return {sig:"body-tilt-"+bbtn+":"+pressCounter, log:"body tilt "+dn, exec:()=>bodyTilt(bbtn), repeatable:true};
  }

  // VEHICLE rotation: spin (continuous) / turn (pivot+stop) / take-or-bare (pivot+resume)
  if (R || L) {
    const sbtn = R ? "right" : "left", dn = R ? "right" : "left";
    if (isSpin) return {sig:"spin-"+sbtn, log:"spin "+dn+" (cont)", exec:()=>vehicleSpin(sbtn), repeatable:true};
    if (isTurn) return {sig:"turn-"+sbtn+":"+pressCounter, log:"turn "+dn+" (pivot+stop)", exec:()=>vehicleTurn(sbtn,"turn"), repeatable:true};
    // "take right" OR bare "right"/"left" = pivot then RESUME driving (stops if not driving)
    return {sig:"take-"+sbtn+":"+pressCounter, log:"take "+dn+" (pivot+resume)", exec:()=>vehicleTurn(sbtn,"take"), repeatable:true};
  }

  // SPEED word (optional, combinable with drive: "forward slow", "back fast")
  let spd=null, spdName="";
  if (has("fast","faster","full speed","quicker","quick","speed up")) { spd=0x35; spdName="fast"; }
  else if (has("slow","slower","crawl","easy","gentle","creep")) { spd=0x0b; spdName="slow"; }
  else if (has("normal","medium","regular")) { spd=0x21; spdName="normal"; }

  // DRIVE (forward / back). Bare "go" is NOT a trigger (so "go back" = back).
  let drive=null;
  if (has("forward","front","fund","fort","for word","fahward","go forward","go straight","go front","straight","ahead","advance","move forward","come forward","come front")) drive="forward";
  else if (has("back","bag","bak","backward","reverse","back up","retreat","behind","go back")) drive="back";

  if (drive) {
    const msg = [spdName, drive].filter(Boolean).join(" ");
    return {sig:"drive:"+drive+":"+(spd||""), log:msg,
      exec:()=>{ if(spd!=null) setSpeed(spd); voiceSet(drive); }, repeatable:true};
  }
  if (spd != null) return {sig:"speed:"+spd, log:spdName+" speed", exec:()=>setSpeed(spd)};

  // Bare logic name (no "run" needed): if what was said strongly matches a saved
  // logic, run it. High threshold so normal commands don't trigger a logic.
  const bareLogic = bestLogicMatch(t, 0.72);
  if (bareLogic) return {sig:"logic:"+bareLogic, log:"run logic '"+bareLogic+"'", exec:()=>runLogicBlocks(KNOWN_LOGICS[bareLogic])};

  return null;  // no match
}

// Stream processor: treat speech as a flowing sequence of commands. We only
// look at the NEW words since the last command fired, so you can chain
// commands in one breath ("forward ... turn right ... stop ... forward")
// without an old word (like "stop") sticking around and dominating.
let consumedWords = 0;
let lastTailSig = null;
// "again" replays the whole last utterance (its commands, with their timing).
let utterStartMs = 0;      // when the current utterance's first command fired
let utterCmds = [];        // [{t, exec}] captured during the current utterance
let utterHadAgain = false; // don't overwrite lastUtterance with an "again" utterance
let lastUtterance = [];    // saved commands of the last real utterance
function replayLast(){
  // If "again" is said within the same breath as a command
  // ("take left and stop again"), replay THIS utterance's commands so far;
  // otherwise (a standalone "again") replay the previous utterance.
  const src = utterCmds.length ? utterCmds.slice() : lastUtterance;
  if (!src.length) { vlog("nothing to repeat","miss"); return; }
  vlog("↻ replaying "+src.length+" step(s)","cmd");
  src.forEach(c => setTimeout(()=>c.exec(), c.t));
}
function processStream(full, isFinal){
  const words = full.toLowerCase().split(/\s+/).filter(Boolean);
  if (words.length < consumedWords) { consumedWords = 0; lastTailSig = null; } // transcript revised/reset
  const tail = words.slice(consumedWords).join(" ");
  if (tail) {
    const r = decideCommand(tail);
    if (r && r.sig !== lastTailSig) {
      lastTailSig = r.sig;
      vlog("✓ " + tail + "  → " + r.log, "cmd");
      seqToken++;   // a new spoken command interrupts any running sequence
      r.exec();
      if (r.isAgain) {
        utterHadAgain = true;   // this utterance is a replay, don't re-save it
      } else {
        if (utterCmds.length === 0) utterStartMs = Date.now();
        utterCmds.push({t: Date.now() - utterStartMs, exec: r.exec});
        if (r.repeatable) lastCommand = r;
      }
      if (ttsCheck.checked && r.log) speak(r.log);
      consumedWords = words.length;   // everything up to now is handled
      lastTailSig = null;             // ready for the next command in the flow
    }
  }
  if (isFinal) {
    // save this utterance's real commands for a later standalone "again"
    if (utterCmds.length) lastUtterance = utterCmds.slice();
    utterCmds = []; utterHadAgain = false;
    consumedWords = 0; lastTailSig = null;
  }
}

// ---------------- Command sequencer (durations / counts / sequences) --------
const NUM_WORDS = {zero:0,one:1,won:1,two:2,to:2,too:2,three:3,tree:3,four:4,
  five:5,six:6,seven:7,eight:8,ate:8,nine:9,ten:10,eleven:11,twelve:12,
  a:1,an:1,couple:2,few:3,once:1,twice:2,thrice:3};
function parseNumber(s){
  s = (s||"").trim();
  if (/^\d+(\.\d+)?$/.test(s)) return parseFloat(s);
  if (s in NUM_WORDS) return NUM_WORDS[s];
  return null;
}
function extractDuration(t){  // "for N second(s)" / "N second(s)" -> secs, capped 30
  const m = t.match(/(?:for\s+)?(\d+(?:\.\d+)?|[a-z]+)\s*(?:seconds?|secs?)\\b/);
  if (!m) return null;
  const n = parseNumber(m[1]);
  if (n == null) return null;
  return Math.min(30, Math.max(0.2, n));
}
function extractRepeat(t){  // "N time(s)" / twice / thrice -> count, capped 20
  if (/\\btwice\\b/.test(t)) return 2;
  if (/\\bthrice\\b/.test(t)) return 3;
  const m = t.match(/(\d+|[a-z]+)\s*times?\\b/);
  if (!m) return null;
  const n = parseNumber(m[1]);
  return n == null ? null : Math.min(20, Math.max(1, Math.round(n)));
}
// A phrase is a "script" if it has a duration, a count, or an explicit sequence.
function looksScripted(t){
  return /\\b(seconds?|secs?|times?|twice|thrice|then|after that)\\b/.test(t.toLowerCase());
}
function splitSteps(t){
  return t.toLowerCase()
    .replace(/\\band then\\b/g," | ").replace(/\\bafter that\\b/g," | ")
    .replace(/\\bthen\\b/g," | ").replace(/\\band\\b/g," | ").replace(/,/g," | ")
    .split("|").map(s=>s.trim()).filter(Boolean);
}
function parseStep(seg){
  const t = " " + seg.toLowerCase().trim() + " ";
  const has = (...w)=> w.some(x=> t.includes(x));
  const dur = extractDuration(t);
  const rep = extractRepeat(t);
  if (has("stop","halt","freeze","hold")) return {type:"stop"};
  if (has("mute","sound off","quiet","silence")) return {type:"sound", mute:true};
  if (has("unmute","sound on","engine on")) return {type:"sound", mute:false};

  let spd = null;
  if (has("fast","faster","full speed")) spd=0x35;
  else if (has("slow","slower","creep","gentle")) spd=0x0b;
  else if (has("normal","medium","regular")) spd=0x21;

  const bodyWord = has("body","cab","turret","swivel","spin","rotate","swing");

  // ARM priority (so "lift the arm" is arm-up, not "left")
  const armCtx = has("arm","boom","bucket","raise","lower","dig","scoop");
  if ((armCtx || has("lift")) && !bodyWord) {
    if (has("down","lower","dig","big","scoop")) return {type:"move", bits:0x10, speed:0x00, durationSec: dur||1, label:"arm down"};
    return {type:"move", bits:0x20, speed:0x00, durationSec: dur||1, label:"arm up"};
  }

  const R = has("right","write","rite");
  const L = has("left","laughed") || (has("lift") && bodyWord);

  if (bodyWord && R) return {type:"body", btn:"bodyright", repeat: rep||1};
  if (bodyWord && L) return {type:"body", btn:"bodyleft", repeat: rep||1};

  let bits=0, parts=[];
  if (has("forward","front","straight","ahead","advance","go forward","go straight")) { bits|=0x01; parts.push("forward"); }
  else if (has("back","reverse","backward")) { bits|=0x02; parts.push("back"); }
  if (R) { bits|=0x08; parts.push("right"); }
  else if (L) { bits|=0x04; parts.push("left"); }
  if (bits) {
    const driveSpd = (bits & 0x03) ? (spd!=null?spd:speed) : 0x00; // turns need speed 0
    return {type:"move", bits, speed:driveSpd, durationSec: dur||1, label:parts.join("+")};
  }
  if (spd != null) return {type:"speed", speed:spd};
  return {type:"noop", raw:seg};
}

async function sendTimed(bits, spd, durationSec){
  const sound = muted ? 0x04 : 0x05;
  const payload = buildPayload(bits, sound, spd);
  lastPayload = null; streaming = true;
  await fetch("/send",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({name:"seq",payload,pulse_ms:Math.round(durationSec*1000)})});
}

let seqToken = 0;
async function runSequence(steps){
  const my = ++seqToken;  // cancels any prior sequence and marks this one
  for (const step of steps){
    if (my !== seqToken) return;   // interrupted
    await execStep(step, my);
    if (my !== seqToken) return;
  }
  document.getElementById("s-state").textContent = "sequence done";
}
async function execStep(step, my){
  if (step.type === "stop") { haltVehicle(); return; }
  if (step.type === "sound") { setMute(step.mute); return; }
  if (step.type === "speed") { setSpeed(step.speed); return; }
  if (step.type === "body") {
    for (let i=0; i<step.repeat; i++){
      if (my !== seqToken) return;
      vlog("   · nudge "+step.btn.replace("body","")+" ("+(i+1)+"/"+step.repeat+")");
      await pulse(step.btn);
      await sleepMs(PULSE_MS + 200);
    }
    return;
  }
  if (step.type === "move") {
    vlog("   · "+step.label+" for "+step.durationSec+"s");
    await sendTimed(step.bits, step.speed, step.durationSec);
    await sleepMs(step.durationSec * 1000);  // tablet auto-stops via pulse_ms
    return;
  }
}

const IS_ANDROID = /Android/i.test(navigator.userAgent);
let nativeVoice = false;      // true when using the app's native SpeechRecognizer
let nativePollTimer = null;
let lastPartial = "";

// Shared transcript handler (used by BOTH native voice and Web Speech).
function onTranscript(finalT, interim){
  if (speaking || acking) return;
  const full = (finalT + " " + interim).trim();
  const isFinal = finalT.trim().length > 0;
  transcriptEl.innerHTML = (finalT?("<b>"+finalT+"</b> "):"") + "<span class='interim'>"+interim+"</span>";
  if (!full) return;
  if (isFinal) vlog('🗣 heard: "' + finalT.trim() + '"', "heard");
  if (awake && looksScripted(full)) {
    if (isFinal) {
      const steps = splitSteps(full).map(parseStep).filter(s=>s.type!=="noop");
      if (steps.length) { vlog("▶ sequence: " + full, "cmd"); runSequence(steps); }
      consumedWords = 0; lastTailSig = null;
    }
    return;
  }
  processStream(full, isFinal);
}

async function startRecog(){
  micOn = true; awake = false;
  setMicState("armed");
  document.getElementById("voice-toggle").textContent = "Stop Listening";
  document.getElementById("voice-toggle").classList.add("stopbtn");
  // Voice session logging disabled (no log files written on the tablet).
  voiceLogging = false;

  // Prefer the native Android recognizer (better, beep-muted, no single-shot gaps).
  try {
    const j = await (await fetch("/voice/start",{method:"POST"})).json();
    if (j && j.native) {
      nativeVoice = true; lastPartial = "";
      vlog("🎙️ native voice on");
      pollNative();
      return;
    }
  } catch(e){}

  startWebSpeech();
}

// Browser Web Speech API (desktop Chrome, or Android fallback when the native
// on-device recognizer isn't usable).
function startWebSpeech(){
  nativeVoice = false;
  if(!SR){ transcriptEl.innerHTML = "<b>Speech recognition not available here.</b>"; return; }
  recog = new SR();
  recog.continuous = !IS_ANDROID; recog.interimResults = true; recog.lang = "en-US";
  recog.onresult = (e)=>{
    let interim="", finalT="";
    for (let i=e.resultIndex;i<e.results.length;i++){
      const r=e.results[i];
      if (r.isFinal) finalT += r[0].transcript; else interim += r[0].transcript;
    }
    onTranscript(finalT, interim);
  };
  recog.onend = ()=>{ if(micOn && !nativeVoice){ setTimeout(()=>{ if(micOn){ try{recog.start();}catch(_){} } }, IS_ANDROID?150:0); } };
  recog.onerror = (e)=>{ if(e.error!=="no-speech" && e.error!=="aborted") vlog("[mic error: "+e.error+"]", "miss"); };
  try{recog.start();}catch(_){}
}

// Poll the app for native transcripts and feed them through the same handler.
function pollNative(){
  if (!micOn || !nativeVoice) return;
  fetch("/voice/poll").then(r=>r.json()).then(events=>{
    for (const ev of events){
      if (ev.kind === "fallback"){
        vlog("native voice unavailable → using browser voice", "miss");
        nativeVoice = false;
        if (nativePollTimer){ clearTimeout(nativePollTimer); nativePollTimer=null; }
        startWebSpeech();
        return;
      }
      if (ev.kind === "info"){ vlog(ev.text); }
      else if (ev.kind === "partial"){ lastPartial = ev.text; onTranscript("", ev.text); }
      else { onTranscript(ev.text, ""); lastPartial = ""; }
    }
  }).catch(()=>{}).finally(()=>{ if(micOn && nativeVoice) nativePollTimer = setTimeout(pollNative, 90); });
}

function stopRecog(){
  micOn = false; awake = false;
  if (nativeVoice) { fetch("/voice/stop",{method:"POST"}).catch(()=>{}); nativeVoice=false; }
  if (nativePollTimer) { clearTimeout(nativePollTimer); nativePollTimer=null; }
  if (recog) { try{recog.stop();}catch(_){} }
  setMicState("off");
  stopAll();
  document.getElementById("voice-toggle").textContent = "Start Listening";
  document.getElementById("voice-toggle").classList.remove("stopbtn");
  if (voiceLogging) {
    fetch("/voicelog/stop",{method:"POST"}).then(r=>r.json()).then(j=>{ if (j.path) vlog("📝 saved log: " + j.path); }).catch(()=>{});
    voiceLogging = false;
  }
}

document.querySelectorAll("[data-nudge]").forEach(b=>{
  b.onclick = ()=>{
    PULSE_MS = parseInt(b.dataset.nudge,10);
    document.querySelectorAll("[data-nudge]").forEach(x=>x.classList.remove("active"));
    b.classList.add("active");
  };
});
// ---- APK / tablet health badge ----
const linkBadge = document.getElementById("link-badge");
const linkText = document.getElementById("link-text");
async function pollHealth(){
  try{
    const j = await (await fetch("/health")).json();
    if(!j.tablet){ linkBadge.className="link-badge down"; linkText.textContent="tablet off"; }
    else if(j.apk_recent){ linkBadge.className="link-badge live"; linkText.textContent="APK live"; }
    else { linkBadge.className="link-badge ready"; linkText.textContent="ready"; }
  }catch(e){ linkBadge.className="link-badge down"; linkText.textContent="server?"; }
}
pollHealth();
setInterval(pollHealth, 2000);
refreshRoutines();  // populate KNOWN_ROUTINES for voice "run <name>"
refreshLogics();    // populate KNOWN_LOGICS for voice "run <name>"

// ---- Code-panel logics: load, fuzzy-match by voice, and replay ----
let _logicNamesKey = "";
async function refreshLogics(){
  try{
    const j = await (await fetch("/logics")).json();
    KNOWN_LOGICS = j.logics || {};
    // If the set of names changed while listening, restart native voice so the
    // recognizer's grammar picks up the new logic name(s).
    const key = Object.keys(KNOWN_LOGICS).sort().join("|");
    if(_logicNamesKey && key !== _logicNamesKey && micOn && nativeVoice){
      try{ await fetch("/voice/stop",{method:"POST"}); await fetch("/voice/start",{method:"POST"}); }catch(e){}
      vlog("↻ voice vocabulary updated with saved logics");
    }
    _logicNamesKey = key;
  }catch(e){}
}
setInterval(refreshLogics, 5000);   // pick up logics saved in the code panel

// Character-based fuzzy match (Dice bigram similarity) so a misheard name still
// maps to the right saved logic. Also honors substring/prefix overlaps.
function normName(s){ return (s||"").toLowerCase().replace(/[^a-z0-9]/g,""); }
function diceSim(a, b){
  a = normName(a); b = normName(b);
  if(!a.length || !b.length) return 0;
  if(a === b) return 1;
  if(a.length < 2 || b.length < 2) return a === b ? 1 : 0;
  const map = {}; for(let i=0;i<a.length-1;i++){ const g=a.substr(i,2); map[g]=(map[g]||0)+1; }
  let inter = 0, total = (a.length-1)+(b.length-1);
  for(let i=0;i<b.length-1;i++){ const g=b.substr(i,2); if(map[g]>0){ inter++; map[g]--; } }
  return (2*inter)/total;
}
function bestLogicMatch(spoken, thr){
  thr = (thr === undefined) ? 0.5 : thr;
  const names = Object.keys(KNOWN_LOGICS); let best=null, score=0;
  const a = normName(spoken);
  for(const nm of names){
    const b = normName(nm);
    let s = diceSim(a, b);
    if(a && b && (a.includes(b) || b.includes(a))) s = Math.max(s, 0.82);  // strong overlap
    if(s > score){ score = s; best = nm; }
  }
  return score >= thr ? best : null;
}
// Replay a saved logic's blocks (same model as the code panel).
const CODE_SPD = { forward:0x21, back:0x21 };
async function sendCode(p){ streaming=true; lastPayload=null;
  await fetch("/send",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({name:"code",payload:p})}); }
async function runLogicBlocks(blocks){
  if(!blocks || !blocks.length) return;
  const my = ++seqToken;                 // a "stop" (which bumps seqToken) cancels it
  let snd = 0x04; const stack=[]; let i=0, guard=0;
  while(i < blocks.length){
    if(my !== seqToken) break;
    if(++guard > 20000) break;
    const b = blocks[i];
    if(b.type==="repeat"){ stack.push({start:i, left:Math.max(1,b.n||1), forever:false}); i++; continue; }
    if(b.type==="forever"){ stack.push({start:i, forever:true}); i++; continue; }
    if(b.type==="endloop"){
      const top=stack[stack.length-1];
      if(!top){ i++; continue; }
      if(top.forever){ await sleepMs(10); i=top.start+1; continue; }
      top.left--; if(top.left>0){ i=top.start+1; continue; } stack.pop(); i++; continue;
    }
    if(b.type==="together"){
      let dep=0, end=blocks.length;
      for(let k=i+1;k<blocks.length;k++){ const tk=blocks[k].type; if(tk==="together")dep++; else if(tk==="endtogether"){ if(!dep){end=k;break;} dep--; } }
      const moves=[];
      for(let k=i+1;k<end;k++){ const bb=blocks[k];
        if(bb.type==="soundon") snd=0x05; else if(bb.type==="soundoff") snd=0x04;
        else { const btn=BUTTONS[bb.type]; if(btn) moves.push({bit:btn.bit, spd:CODE_SPD[bb.type]||0, ms:bb.ms||300}); } }
      if(moves.length){
        const times=[...new Set(moves.map(m=>m.ms))].sort((a,b)=>a-b); let prev=0;
        for(const ft of times){ if(my!==seqToken) break;
          let dir=0, spd=0; for(const m of moves){ if(m.ms>prev){ dir|=m.bit; if(m.spd) spd=m.spd; } }
          await sendCode(buildPayload(dir,snd,spd)); await sleepMs(ft-prev); prev=ft; }
        await sendCode(buildPayload(0x00,snd,0x00)); await sleepMs(120);
      }
      i=end+1; continue;
    }
    if(b.type==="endtogether"){ i++; continue; }
    if(b.type==="soundon"){ snd=0x05; await sendCode(buildPayload(0x00,snd,0x00)); await sleepMs(120); i++; continue; }
    if(b.type==="soundoff"){ snd=0x04; await sendCode(buildPayload(0x00,snd,0x00)); await sleepMs(120); i++; continue; }
    if(b.type==="wait"){ await sleepMs(b.ms||0); i++; continue; }
    if(b.type==="stop"){ await sendCode(buildPayload(0x00,0x04,0x00)); await sleepMs(150); i++; continue; }
    const btn = BUTTONS[b.type]; if(!btn){ i++; continue; }
    const spd = CODE_SPD[b.type] || 0x00; const ms = b.ms || 300;
    await fetch("/send",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({name:"code",payload:buildPayload(btn.bit,snd,spd),pulse_ms:ms})});
    await sleepMs(ms + 120); i++;
  }
  if(my === seqToken){ await sendCode(buildPayload(0x00,0x04,0x00)); setTimeout(()=>fetch("/stop",{method:"POST"}), 200); }
}

document.getElementById("btn-restart").onclick = async ()=>{
  linkText.textContent = "restarting…"; linkBadge.className="link-badge";
  try{
    const j = await (await fetch("/restart_apk",{method:"POST"})).json();
    linkText.textContent = j.ok ? "APK restarted" : "restart failed";
  }catch(e){ linkText.textContent = "restart failed"; }
  setTimeout(pollHealth, 500);
};

// ---- Routines (record / play) ----
let recording = false;
async function refreshRoutines(){
  try{
    const j = await (await fetch("/routines")).json();
    KNOWN_ROUTINES = j.names.slice();
    const list = document.getElementById("routine-list");
    list.innerHTML = j.names.length ? "" : "<div class='examples'>No routines yet.</div>";
    j.names.forEach(n=>{
      const div = document.createElement("div");
      div.className = "routine-item";
      div.innerHTML = `<span class="rname">${n}</span><span class="rmeta">${j.counts[n]} steps</span>
        <button class="rplay">▶ Play</button><button class="rdel">🗑</button>`;
      div.querySelector(".rplay").onclick = ()=>playRoutine(n);
      div.querySelector(".rdel").onclick = async ()=>{
        await fetch("/routine/delete",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({name:n})});
        refreshRoutines();
      };
      list.appendChild(div);
    });
  }catch(e){}
}
async function startRecording(name){
  await fetch("/routine/start",{method:"POST"});
  recording = true;
  document.getElementById("btn-routines").classList.add("recording");
  document.getElementById("rec-start").style.display="none";
  document.getElementById("rec-stop").style.display="";
  if(name) document.getElementById("routine-name").value = name;
  vlog("● recording routine…");
}
async function stopRecording(){
  const name = (document.getElementById("routine-name").value || "").trim();
  const j = await (await fetch("/routine/stop",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({name})})).json();
  recording = false;
  document.getElementById("btn-routines").classList.remove("recording");
  document.getElementById("rec-start").style.display="";
  document.getElementById("rec-stop").style.display="none";
  if(j.ok) vlog("■ saved routine '"+j.name+"' ("+j.events+" steps)","cmd");
  else vlog("routine save failed: "+(j.error||"?"),"miss");
  refreshRoutines();
}
async function playRoutine(name){
  seqToken++;  // cancel any sequence first
  const j = await (await fetch("/routine/play",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({name})})).json();
  vlog(j.ok ? ("🎬 playing '"+name+"' ("+j.events+" steps)") : ("routine '"+name+"' not found"), j.ok?"cmd":"miss");
}
document.getElementById("rec-start").onclick = ()=>startRecording();
document.getElementById("rec-stop").onclick = ()=>stopRecording();
document.getElementById("btn-routines").onclick = ()=>{ refreshRoutines(); document.getElementById("routines-modal").style.display="flex"; };
document.getElementById("routines-close").onclick = ()=>{ document.getElementById("routines-modal").style.display="none"; };

document.getElementById("btn-voice").onclick = ()=>{ document.getElementById("voice-modal").style.display="flex"; };
document.getElementById("voice-close").onclick = ()=>{ document.getElementById("voice-modal").style.display="none"; };
document.getElementById("voice-toggle").onclick = ()=>{ micOn ? stopRecog() : startRecog(); };
</script>
</body></html>
"""


CALIBRATE_PAGE = """<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>JCB Calibration</title>
<style>
  body { margin:0; font-family:-apple-system,Segoe UI,Roboto,sans-serif; background:#0f1115; color:#e8eaed; }
  .wrap { max-width:760px; margin:0 auto; padding:16px; }
  h1 { font-size:20px; } h1 .c { color:#f5b301; }
  .lead { color:#8b93a3; font-size:13px; margin-bottom:14px; }
  .dur { background:#1a1d24; border:1px solid #2a2f3a; border-radius:14px; padding:12px; margin-bottom:14px; }
  .dur .cur { font-size:26px; font-weight:700; color:#22c55e; text-align:center; margin-bottom:10px; }
  .presets { display:flex; flex-wrap:wrap; gap:6px; }
  .presets button { flex:1; min-width:64px; padding:8px 4px; border-radius:10px; border:1px solid #2a2f3a;
                    background:#242a33; color:#e8eaed; font-weight:600; cursor:pointer; }
  .presets button.active { background:#f5b301; color:#111; border-color:#f5b301; }
  .customrow { display:flex; gap:8px; align-items:center; margin-top:10px; }
  .customrow input { flex:1; background:#333; color:#eee; border:1px solid #555; padding:8px; border-radius:8px; }
  .grid { display:grid; grid-template-columns:repeat(2,1fr); gap:10px; }
  .grid button { padding:18px 10px; border-radius:14px; border:1px solid #2a2f3a; background:#1e2530;
                 color:#e8eaed; font-size:16px; font-weight:600; cursor:pointer; }
  .grid button:active { transform:scale(.97); }
  .grid button .bits { display:block; font-size:11px; color:#8b93a3; margin-top:3px; font-family:monospace; }
  .stop { width:100%; margin-top:12px; padding:16px; border-radius:14px; border:none; background:#ef4444;
          color:#fff; font-size:16px; font-weight:700; cursor:pointer; }
  #log { margin-top:14px; height:180px; overflow-y:auto; background:#0d0f13; border:1px solid #2a2f3a;
         border-radius:12px; padding:10px; font-family:monospace; font-size:12px; color:#22c55e; white-space:pre-wrap; }
  a { color:#8b93a3; font-size:13px; }
</style></head>
<body>
<div class="wrap">
  <h1><span class="c">JCB</span> Calibration</h1>
  <div class="lead">Pick a duration, then tap an action — it runs for exactly that time and auto-stops.
     Note how far it moves/turns to map time → angle.</div>

  <div class="dur">
    <div class="cur" id="cur-dur">400 ms</div>
    <div class="presets" id="presets"></div>
    <div class="customrow">
      <input type="number" id="custom-ms" placeholder="custom ms (e.g. 250)" min="10" max="5000">
      <button onclick="setCustom()" style="padding:8px 14px; border-radius:8px; border:1px solid #555; background:#242a33; color:#eee;">Use</button>
    </div>
  </div>

  <div class="grid" id="grid"></div>
  <button class="stop" onclick="stopAll()">STOP</button>
  <div id="log"></div>
  <p><a href="/">← back to controller</a> &nbsp; <a href="/debug">byte panel →</a></p>
</div>

<script>
const PREFIX = "0c07e925b5653130";
let durMs = 400;
const PRESETS = [10,50,100,200,300,400,500,700,1000,1500,2000,3000];
// bit, label, speed (drive needs throttle; turns/arm/body use 0)
const ACTIONS = [
  {bit:0x01, label:"▲ Forward", spd:0x21},
  {bit:0x02, label:"▼ Back",    spd:0x21},
  {bit:0x04, label:"◄ Left (turn)",  spd:0x00},
  {bit:0x08, label:"► Right (turn)", spd:0x00},
  {bit:0x20, label:"Arm ▲ Up",   spd:0x00},
  {bit:0x10, label:"Arm ▼ Down",  spd:0x00},
  {bit:0x40, label:"Body ↺ Left",  spd:0x00},
  {bit:0x80, label:"Body ↻ Right", spd:0x00},
];
function hex2(n){ return (n&0xff).toString(16).padStart(2,"0"); }
function buildPayload(bit, spd){
  const sound = 0x05;
  let hex = PREFIX + hex2(bit) + hex2(sound) + hex2(spd) + hex2(spd) + "3c00" + "01" + "000000";
  let x=0; for(let i=0;i<18;i++) x^=parseInt(hex.substr(i*2,2),16); x^=0xe9;
  return hex + hex2(x);
}
function log(m){ const el=document.getElementById("log"); el.textContent += m+"\\n"; el.scrollTop=el.scrollHeight; }
function setDur(ms){ durMs=ms; document.getElementById("cur-dur").textContent=ms+" ms";
  document.querySelectorAll("#presets button").forEach(b=>b.classList.toggle("active", parseInt(b.dataset.ms)===ms)); }
function setCustom(){ const v=parseInt(document.getElementById("custom-ms").value); if(v>=10){ setDur(v);
  document.querySelectorAll("#presets button").forEach(b=>b.classList.remove("active")); } }

const pres = document.getElementById("presets");
PRESETS.forEach(ms=>{ const b=document.createElement("button"); b.textContent=ms>=1000?(ms/1000+"s"):(ms+"ms");
  b.dataset.ms=ms; b.onclick=()=>setDur(ms); if(ms===400)b.classList.add("active"); pres.appendChild(b); });

const grid = document.getElementById("grid");
ACTIONS.forEach(a=>{ const b=document.createElement("button");
  b.innerHTML = a.label + "<span class='bits'>bit "+hex2(a.bit)+" spd "+hex2(a.spd)+"</span>";
  b.onclick = async ()=>{
    const payload = buildPayload(a.bit, a.spd);
    log("▶ "+a.label+"  for "+durMs+"ms  ["+payload+"]");
    await fetch("/send",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({name:"calib",payload,pulse_ms:durMs})});
  };
  grid.appendChild(b);
});
async function stopAll(){ await fetch("/stop",{method:"POST"}); log("■ stop"); }
</script>
</body></html>
"""


CODE_PAGE = """<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no">
<title>JCB Code</title>
<style>
  :root{ --bg:#0f1115; --panel:#171a21; --panel2:#1e222b; --line:#2a2f3a; --ink:#e8eaed; --dim:#9aa; --accent:#5b8cff; --go:#2ea043; --danger:#e5534b; --warn:#d29922; }
  *{ box-sizing:border-box; } html,body{ margin:0; }
  body{ background:var(--bg); color:var(--ink); font:15px/1.4 system-ui,-apple-system,sans-serif; padding:14px; }
  header{ display:flex; align-items:center; gap:14px; margin-bottom:12px; flex-wrap:wrap; }
  h1{ font-size:20px; margin:0; } h1 .c{ color:var(--accent); }
  a.back{ color:var(--dim); text-decoration:none; border:1px solid var(--line); padding:6px 10px; border-radius:8px; }
  .status{ color:var(--dim); font-size:13px; }
  .wrap{ display:grid; grid-template-columns: 220px 1fr; gap:14px; align-items:start; }
  @media(max-width:760px){ .wrap{ grid-template-columns:1fr; } }
  .card{ background:var(--panel); border:1px solid var(--line); border-radius:12px; padding:12px; }
  .card h2{ font-size:13px; text-transform:uppercase; letter-spacing:.05em; color:var(--dim); margin:0 0 10px; }
  .palette{ display:flex; flex-direction:column; gap:8px; }
  .palette button{ text-align:left; background:var(--panel2); color:var(--ink); border:1px solid var(--line); border-radius:9px; padding:10px 12px; font-size:14px; cursor:pointer; }
  .palette button:active{ transform:scale(.98); }
  .pal-move{ border-left:3px solid var(--accent); } .pal-arm{ border-left:3px solid var(--warn); }
  .pal-body{ border-left:3px solid #a371f7; } .pal-sound{ border-left:3px solid #3fb950; } .pal-flow{ border-left:3px solid var(--dim); }
  .pal-loop{ border-left:3px solid #f0883e; } .blk.loop{ background:#241d16; }
  .pal-combo{ border-left:3px solid #56d4dd; } .blk.combo{ background:#14232a; }
  .prog{ min-height:120px; display:flex; flex-direction:column; gap:8px; }
  .blk{ display:flex; align-items:center; gap:8px; background:var(--panel2); border:1px solid var(--line); border-radius:9px; padding:8px 10px; }
  .blk.dragging{ opacity:.5; } .blk .grip{ cursor:grab; color:var(--dim); font-size:18px; user-select:none; }
  .blk .lbl{ flex:1; font-size:14px; } .blk input{ width:78px; background:#0f1319; color:var(--ink); border:1px solid var(--line); border-radius:6px; padding:6px; font-size:13px; }
  .blk .unit{ color:var(--dim); font-size:12px; }
  .blk .mv, .blk .del{ background:none; border:1px solid var(--line); color:var(--dim); border-radius:6px; padding:4px 8px; cursor:pointer; }
  .blk .del{ color:var(--danger); }
  .empty{ color:var(--dim); text-align:center; padding:24px; font-style:italic; }
  .row{ display:flex; gap:8px; align-items:center; margin-top:12px; flex-wrap:wrap; }
  input.name{ flex:1; min-width:140px; background:#0f1319; color:var(--ink); border:1px solid var(--line); border-radius:8px; padding:10px; font-size:15px; }
  button.act{ border:none; border-radius:9px; padding:10px 14px; font-size:14px; cursor:pointer; color:#fff; }
  .save{ background:var(--accent); } .run{ background:var(--go); } .clear{ background:#3a3f4b; } .stop{ background:var(--danger); }
  .saved{ margin-top:14px; }
  .logic{ display:flex; align-items:center; gap:8px; padding:8px 10px; border:1px solid var(--line); border-radius:9px; background:var(--panel2); margin-bottom:8px; }
  .logic .nm{ flex:1; font-weight:600; } .logic .cnt{ color:var(--dim); font-size:12px; }
  .logic button{ border:none; border-radius:7px; padding:7px 11px; font-size:13px; cursor:pointer; color:#fff; }
  .lp{ background:var(--go); } .le{ background:var(--accent); } .ld{ background:var(--danger); }
</style></head>
<body>
  <header>
    <h1><span class="c">JCB</span> Code Panel</h1>
    <a class="back" href="/">&larr; Controller</a>
    <span class="status" id="status">ready</span>
  </header>
  <div class="wrap">
    <div class="card">
      <h2>Blocks — tap to add</h2>
      <div class="palette" id="palette"></div>
    </div>
    <div>
      <div class="card">
        <h2>Program</h2>
        <div class="prog" id="prog"></div>
        <div class="row">
          <input class="name" id="name" placeholder="logic name (e.g. dance)" autocomplete="off">
          <button class="act save" id="btn-save">💾 Save</button>
          <button class="act run" id="btn-run">▶ Run</button>
          <button class="act stop" id="btn-stop">■ Stop</button>
          <button class="act clear" id="btn-clear">✕ Clear</button>
        </div>
      </div>
      <div class="card saved">
        <h2>Saved logics</h2>
        <div id="saved"></div>
      </div>
    </div>
  </div>
<script>
const PREFIX = "0c07e925b5653130";
function hex2(n){ n&=0xff; return (n<16?"0":"")+n.toString(16); }
function csum(h18){ let x=0; for(let i=0;i<18;i++) x^=parseInt(h18.substr(i*2,2),16); return x^0xe9; }
function payload(dir, snd, spd){ let h = PREFIX+hex2(dir)+hex2(snd)+hex2(spd)+hex2(spd)+"3c00"+"01"+"000000"; return h+hex2(csum(h)); }

const DEFS = {
  forward:  {label:"▲ Forward",   cls:"pal-move", bit:0x01, spd:0x21, ms:600},
  back:     {label:"▼ Back",      cls:"pal-move", bit:0x02, spd:0x21, ms:600},
  left:     {label:"◄ Left",      cls:"pal-move", bit:0x04, spd:0x00, ms:450},
  right:    {label:"► Right",     cls:"pal-move", bit:0x08, spd:0x00, ms:450},
  armup:    {label:"Arm ▲ Up",    cls:"pal-arm",  bit:0x20, spd:0x00, ms:500},
  armdown:  {label:"Arm ▼ Down",  cls:"pal-arm",  bit:0x10, spd:0x00, ms:500},
  bodyleft: {label:"Body ↺ Left", cls:"pal-body", bit:0x40, spd:0x00, ms:400},
  bodyright:{label:"Body ↻ Right",cls:"pal-body", bit:0x80, spd:0x00, ms:400},
  soundon:  {label:"🔊 Sound On",  cls:"pal-sound", none:true},
  soundoff: {label:"🔇 Sound Off", cls:"pal-sound", none:true},
  wait:     {label:"⏱ Wait",      cls:"pal-flow",  waitonly:true, ms:500},
  stop:     {label:"■ Stop",       cls:"pal-flow",  none:true},
  repeat:   {label:"🔁 Repeat ×",  cls:"pal-loop",  count:true, n:2, loop:"start"},
  forever:  {label:"♾ Repeat until Stop", cls:"pal-loop", loop:"forever"},
  endloop:  {label:"⤴ End Loop",   cls:"pal-loop",  loop:"end"},
  together:    {label:"⊕ Do Together",  cls:"pal-combo", group:"start"},
  endtogether: {label:"⊕ End Together", cls:"pal-combo", group:"end"},
};

let program = [];
const progEl = document.getElementById("prog");
const savedEl = document.getElementById("saved");
const nameEl = document.getElementById("name");
function setStatus(t){ document.getElementById("status").textContent = t; }

// palette
const pal = document.getElementById("palette");
Object.keys(DEFS).forEach(type=>{
  const d = DEFS[type];
  const b = document.createElement("button");
  b.className = d.cls; b.textContent = d.label;
  b.onclick = ()=>{ const blk={type}; if(d.count) blk.n=d.n||2; else if(d.ms!==undefined) blk.ms=d.ms; program.push(blk); render(); };
  pal.appendChild(b);
});

function hasMs(type){ const d=DEFS[type]||{}; return d.ms!==undefined && !d.count; }
function isGroupStart(type){ const d=DEFS[type]||{}; return d.loop==="start"||d.loop==="forever"||d.group==="start"; }
function isGroupEnd(type){ const d=DEFS[type]||{}; return d.loop==="end"||d.group==="end"; }

function render(){
  progEl.innerHTML = "";
  if(program.length===0){ const e=document.createElement("div"); e.className="empty"; e.textContent="Tap blocks on the left to build your program."; progEl.appendChild(e); }
  let depth=0;
  program.forEach((blk, i)=>{
    const d = DEFS[blk.type] || {label:blk.type};
    if(isGroupEnd(blk.type)) depth=Math.max(0,depth-1);
    const row = document.createElement("div"); row.className="blk"+(d.loop?" loop":"")+(d.group?" combo":""); row.draggable=true; row.dataset.i=i;
    row.style.marginLeft = (depth*18)+"px";
    const grip=document.createElement("span"); grip.className="grip"; grip.textContent="≡"; row.appendChild(grip);
    const lbl=document.createElement("span"); lbl.className="lbl"; lbl.textContent=(i+1)+". "+d.label; row.appendChild(lbl);
    if(hasMs(blk.type)){
      const inp=document.createElement("input"); inp.type="number"; inp.min="10"; inp.step="10"; inp.value=blk.ms;
      inp.onchange=()=>{ blk.ms=parseInt(inp.value,10)||0; }; row.appendChild(inp);
      const u=document.createElement("span"); u.className="unit"; u.textContent="ms"; row.appendChild(u);
    }
    if(d.count){
      const inp=document.createElement("input"); inp.type="number"; inp.min="1"; inp.step="1"; inp.value=blk.n||2;
      inp.onchange=()=>{ blk.n=Math.max(1,parseInt(inp.value,10)||1); }; row.appendChild(inp);
      const u=document.createElement("span"); u.className="unit"; u.textContent="times"; row.appendChild(u);
    }
    if(isGroupStart(blk.type)) depth++;
    const up=document.createElement("button"); up.className="mv"; up.textContent="▲"; up.onclick=()=>move(i,-1); row.appendChild(up);
    const dn=document.createElement("button"); dn.className="mv"; dn.textContent="▼"; dn.onclick=()=>move(i,1); row.appendChild(dn);
    const del=document.createElement("button"); del.className="del"; del.textContent="✕"; del.onclick=()=>{ program.splice(i,1); render(); }; row.appendChild(del);
    // desktop drag reorder
    row.ondragstart=(e)=>{ dragFrom=i; row.classList.add("dragging"); e.dataTransfer.effectAllowed="move"; };
    row.ondragend=()=>{ row.classList.remove("dragging"); };
    row.ondragover=(e)=>{ e.preventDefault(); };
    row.ondrop=(e)=>{ e.preventDefault(); const to=i; if(dragFrom>=0 && dragFrom!==to){ const it=program.splice(dragFrom,1)[0]; program.splice(to,0,it); dragFrom=-1; render(); } };
    progEl.appendChild(row);
  });
}
let dragFrom=-1;
function move(i, dir){ const j=i+dir; if(j<0||j>=program.length) return; const t=program[i]; program[i]=program[j]; program[j]=t; render(); }

// ---- run a program ----
let running=false;
function sleepMs(ms){ return new Promise(r=>setTimeout(r, ms)); }
async function post(path, body){ try{ return await fetch(path,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body||{})}); }catch(e){} }
async function runProgram(blocks){
  if(running){ setStatus("already running"); return; }
  running=true; setStatus("running…");
  let snd=0x04; const stack=[]; let i=0, guard=0;
  while(i<blocks.length){
    if(!running) break;
    if(++guard>20000){ setStatus("stopped (loop guard)"); break; }
    const b=blocks[i]; const d=DEFS[b.type]; if(!d){ i++; continue; }
    if(b.type==="repeat"){ stack.push({start:i, left:Math.max(1,b.n||1), forever:false}); i++; continue; }
    if(b.type==="forever"){ stack.push({start:i, forever:true}); i++; continue; }
    if(b.type==="endloop"){
      const top=stack[stack.length-1];
      if(!top){ i++; continue; }
      if(top.forever){ await sleepMs(10); i=top.start+1; continue; }
      top.left--; if(top.left>0){ i=top.start+1; continue; } stack.pop(); i++; continue;
    }
    if(b.type==="together"){
      let dep=0, end=blocks.length;
      for(let k=i+1;k<blocks.length;k++){ const tk=blocks[k].type; if(tk==="together")dep++; else if(tk==="endtogether"){ if(!dep){end=k;break;} dep--; } }
      const moves=[];
      for(let k=i+1;k<end;k++){ const bb=blocks[k], dd=DEFS[bb.type]||{};
        if(bb.type==="soundon") snd=0x05; else if(bb.type==="soundoff") snd=0x04;
        else if(dd.bit!==undefined) moves.push({bit:dd.bit, spd:dd.spd||0, ms:bb.ms||300}); }
      if(moves.length){
        const times=[...new Set(moves.map(m=>m.ms))].sort((a,b)=>a-b); let prev=0;
        for(const ft of times){ if(!running) break;
          let dir=0, spd=0; for(const m of moves){ if(m.ms>prev){ dir|=m.bit; if(m.spd) spd=m.spd; } }
          setStatus("together: dir "+dir.toString(16));
          await post("/send",{name:"code",payload:payload(dir,snd,spd)}); await sleepMs(ft-prev); prev=ft; }
        await post("/send",{name:"code",payload:payload(0x00,snd,0x00)}); await sleepMs(120);
      }
      i=end+1; continue;
    }
    if(b.type==="endtogether"){ i++; continue; }
    setStatus("step "+(i+1)+": "+d.label);
    if(b.type==="soundon"){ snd=0x05; await post("/send",{name:"code",payload:payload(0x00,snd,0x00)}); await sleepMs(120); i++; continue; }
    if(b.type==="soundoff"){ snd=0x04; await post("/send",{name:"code",payload:payload(0x00,snd,0x00)}); await sleepMs(120); i++; continue; }
    if(b.type==="wait"){ await sleepMs(b.ms||0); i++; continue; }
    if(b.type==="stop"){ await post("/send",{name:"code",payload:payload(0x00,0x04,0x00)}); await sleepMs(150); i++; continue; }
    const ms=b.ms||300;
    await post("/send",{name:"code",payload:payload(d.bit,snd,d.spd),pulse_ms:ms});
    await sleepMs(ms+120); i++;
  }
  await post("/send",{name:"code",payload:payload(0x00,0x04,0x00)});
  setTimeout(()=>post("/stop",{}), 200);
  running=false; setStatus("done");
}

// ---- saved logics ----
async function loadSaved(){
  let j; try{ j=await (await fetch("/logics")).json(); }catch(e){ return; }
  const logics=j.logics||{}; savedEl.innerHTML="";
  const names=Object.keys(logics).sort();
  if(names.length===0){ savedEl.innerHTML="<div class='empty'>No saved logics yet.</div>"; return; }
  names.forEach(nm=>{
    const blocks=logics[nm]||[];
    const row=document.createElement("div"); row.className="logic";
    const n=document.createElement("span"); n.className="nm"; n.textContent=nm; row.appendChild(n);
    const c=document.createElement("span"); c.className="cnt"; c.textContent=blocks.length+" blocks"; row.appendChild(c);
    const p=document.createElement("button"); p.className="lp"; p.textContent="▶"; p.onclick=()=>runProgram(blocks); row.appendChild(p);
    const e=document.createElement("button"); e.className="le"; e.textContent="Edit"; e.onclick=()=>{ program=JSON.parse(JSON.stringify(blocks)); nameEl.value=nm; render(); setStatus("editing '"+nm+"'"); }; row.appendChild(e);
    const del=document.createElement("button"); del.className="ld"; del.textContent="Delete"; del.onclick=async()=>{ if(!confirm("Delete logic '"+nm+"'?")) return; await post("/logic/delete",{name:nm}); loadSaved(); }; row.appendChild(del);
    savedEl.appendChild(row);
  });
}

document.getElementById("btn-save").onclick=async()=>{
  const nm=nameEl.value.trim();
  if(!nm){ setStatus("enter a name first"); nameEl.focus(); return; }
  if(program.length===0){ setStatus("program is empty"); return; }
  await post("/logic/save",{name:nm, blocks:program});
  setStatus("saved '"+nm+"'"); loadSaved();
};
document.getElementById("btn-run").onclick=()=>{ if(program.length) runProgram(program); };
document.getElementById("btn-stop").onclick=async()=>{ running=false; await post("/send",{name:"code",payload:payload(0x00,0x04,0x00)}); setTimeout(()=>post("/stop",{}),150); setStatus("stopped"); };
document.getElementById("btn-clear").onclick=()=>{ program=[]; nameEl.value=""; render(); setStatus("cleared"); };

render(); loadSaved();
</script>
</body></html>
"""


class Handler(BaseHTTPRequestHandler):
    def _send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw or b"{}")

    def _send_html(self, html):
        body = html.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]  # ignore cache-busting query strings
        if path == "/":
            self._send_html(CONTROL_PAGE)
        elif path == "/debug":
            self._send_html(PAGE)
        elif path == "/calibrate":
            self._send_html(CALIBRATE_PAGE)
        elif path == "/code":
            self._send_html(CODE_PAGE)
        elif path == "/logics":
            d = load_logics()
            self._send_json({"names": sorted(d.keys()), "logics": d})
        elif path == "/health":
            self._send_json(health_status())
        elif path == "/routines":
            r = load_routines()
            self._send_json({"names": sorted(r.keys()),
                             "counts": {k: len(v) for k, v in r.items()}})
        elif path == "/actions":
            self._send_json(load_actions())
        elif path == "/correlate":
            try:
                result = correlate_live()
                self._send_json({"result": result})
            except Exception as e:
                self._send_json({"result": f"ERROR: {e}"})
        elif path == "/correlate_onepull":
            try:
                result = pull_and_correlate()
                self._send_json({"result": result})
            except Exception as e:
                self._send_json({"result": f"ERROR: {e}"})
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if self.path == "/send":
            data = self._read_json()
            try:
                send_payload(data["payload"], pulse_ms=data.get("pulse_ms", 0))
                routine_capture("send", data["payload"], data.get("pulse_ms", 0))
                self._send_json({"ok": True})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)})
        elif self.path == "/record":
            data = self._read_json()
            append_recording(data["name"], data["payload"], data["start"], data["end"])
            # give the poller a moment to catch up on anything right at the
            # tail edge of the window before we correlate
            time.sleep(POLL_INTERVAL + 0.2)
            entries = load_live_entries()
            rec = {"action": data["name"], "start": data["start"], "end": data["end"]}
            correlation = correlate_one(entries, rec)
            mid = (data["start"] + data["end"]) / 2
            cs = checksum_at(mid)
            if cs:
                correlation += f"\n  [brute-force] checksum active near midpoint: {cs['checksum']:#04x}  full payload={cs['payload']}"
            self._send_json({"time": time.strftime('%H:%M:%S'), "correlation": correlation})
        elif self.path == "/voicelog/start":
            path = voicelog_start()
            self._send_json({"path": path})
        elif self.path == "/voicelog/stop":
            path = voicelog_stop()
            self._send_json({"path": path})
        elif self.path == "/voicelog":
            data = self._read_json()
            try:
                voicelog_write(data.get("line", ""))
            except Exception:
                pass
            self._send_json({"ok": True})
        elif self.path == "/brute_start":
            data = self._read_json()
            start_brute_force(data["base18"], data.get("dwell", 1.2))
            self._send_json({"ok": True})
        elif self.path == "/brute_stop":
            stop_brute_force()
            self._send_json({"ok": True})
        elif self.path == "/stop":
            stop_advertising()
            routine_capture("stop")
            self._send_json({"ok": True})
        elif self.path == "/restart_apk":
            self._send_json(restart_apk())
        elif self.path == "/routine/start":
            self._send_json(routine_record_start())
        elif self.path == "/routine/stop":
            data = self._read_json()
            self._send_json(routine_record_stop(data.get("name", "")))
        elif self.path == "/routine/play":
            data = self._read_json()
            self._send_json(routine_play(data.get("name", "")))
        elif self.path == "/routine/cancel":
            self._send_json(routine_cancel_play())
        elif self.path == "/routine/delete":
            data = self._read_json()
            routines = load_routines()
            routines.pop((data.get("name", "") or "").strip().lower(), None)
            save_routines(routines)
            self._send_json({"ok": True})
        elif self.path == "/logic/save":
            data = self._read_json()
            self._send_json(logic_save(data.get("name", ""), data.get("blocks", [])))
        elif self.path == "/logic/delete":
            data = self._read_json()
            self._send_json(logic_delete(data.get("name", "")))
        elif self.path == "/actions":
            data = self._read_json()
            save_actions(data)
            self._send_json({"ok": True})
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):
        pass  # quiet


def _assert_no_control_chars():
    """Guard against the '\\b becomes backspace' trap: any control char (0x08
    backspace, 0x0c formfeed, 0x0b vtab) in a page means a regex like \\bstop\\b
    got corrupted by Python's string escaping. Fail loudly instead of shipping
    silently-broken JavaScript."""
    for name, page in (("CONTROL_PAGE", CONTROL_PAGE), ("CALIBRATE_PAGE", CALIBRATE_PAGE), ("PAGE", PAGE)):
        for code, label in ((0x08, "backspace \\b"), (0x0c, "formfeed \\f"), (0x0b, "vtab \\v")):
            if chr(code) in page:
                raise SystemExit("FATAL: %s contains a %s control char — a JS regex "
                                 "escape (\\b/\\f/\\v) was corrupted. Write it as \\\\b." % (name, label))


if __name__ == "__main__":
    _assert_no_control_chars()
    if not os.path.exists(CONFIG_PATH):
        save_actions(DEFAULT_ACTIONS)
    # The background dumpsys poller (for the debug correlation feature) hogs
    # the single adb channel and slows down control commands, so it's OFF by
    # default. Enable with JCB_MONITOR=1 only when debugging captures.
    if os.environ.get("JCB_MONITOR") == "1":
        threading.Thread(target=live_poll_loop, daemon=True).start()
        print(f"Live BLE monitor polling every {POLL_INTERVAL}s.")
    server = ThreadingHTTPServer(("localhost", PORT), Handler)
    url = f"http://localhost:{PORT}"
    print(f"Serving at {url}")
    webbrowser.open(url)
    server.serve_forever()
