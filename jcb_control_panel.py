#!/usr/bin/env python3
"""
JCB control panel: configurable action buttons, each with an editable hex
payload. "Send" broadcasts it to the tablet (which transmits it as a BLE
advertisement to the JCB). "Record" timestamps the exact moment you press a
real button on the JCB/app, so a later "Pull & Correlate" can match your
real actions against the actual captured Bluetooth traffic precisely.

Requires: the tablet connected via USB with the jcb.advertiser app installed
(see jcb_ble project), and platform-tools/adb in this same folder.
"""
import json
import os
import struct
import subprocess
import time
import tkinter as tk
from tkinter import ttk, messagebox

import btsnooz_decode

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ADB = os.path.join(BASE_DIR, "platform-tools", "adb")
CONFIG_PATH = os.path.join(BASE_DIR, "actions_config.json")
RECORDINGS_PATH = os.path.join(BASE_DIR, "recordings.jsonl")
RECEIVER = "com.jcb.advertiser/.AdvertiserReceiver"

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


def append_recording(action_name, payload):
    with open(RECORDINGS_PATH, "a") as f:
        f.write(json.dumps({
            "ts": time.time(),
            "action": action_name,
            "payload": payload,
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


def send_payload(payload_hex):
    payload_hex = payload_hex.strip().replace(" ", "")
    if payload_hex == "" or len(payload_hex) % 2 != 0:
        raise ValueError("payload must be non-empty, even-length hex")
    bytes.fromhex(payload_hex)  # validates hex
    r = adb("shell", "am", "broadcast", "--include-stopped-packages",
            "-n", RECEIVER, "-a", "com.jcb.advertiser.START",
            "--ei", "company_id", "0", "--es", "data", payload_hex)
    return r.stdout + r.stderr


def stop_advertising():
    r = adb("shell", "am", "broadcast", "--include-stopped-packages",
            "-n", RECEIVER, "-a", "com.jcb.advertiser.STOP")
    return r.stdout + r.stderr


def extract_adv_changes(btsnoop_bytes):
    """Parse decoded btsnoop bytes -> list of (raw_ts, adv_data_bytes) for
    each distinct LE Set Extended Advertising Data payload change."""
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

        if not payload or payload[0] != 0x01:
            continue
        if len(payload) < 4:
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


def pull_and_correlate(log_fn):
    t_pull = time.time()
    log_fn(f"Pulling capture at {time.strftime('%H:%M:%S', time.localtime(t_pull))}...")
    r = adb("shell", "dumpsys", "bluetooth_manager", timeout=30)
    dumpsys_text = r.stdout
    b64 = btsnooz_decode.extract_b64_from_dumpsys(dumpsys_text)
    import base64
    snooz = base64.b64decode(b64)
    btsnoop_bytes = btsnooz_decode.decode_snooz(snooz)

    changes = extract_adv_changes(btsnoop_bytes)
    if not changes:
        log_fn("No advertising data found in capture.")
        return

    raw_ts_last = changes[-1][0]

    def real_time_of(raw_ts):
        delta_s = (raw_ts_last - raw_ts) / 1_000_000.0
        return t_pull - delta_s

    recordings = load_recordings()
    if not recordings:
        log_fn("No recordings yet -- press Record next to an action while driving the JCB first.")
        return

    log_fn(f"\n{len(changes)} distinct payloads in capture. Matching {len(recordings)} recording(s):\n")
    for rec in recordings:
        best = None
        best_diff = None
        for raw_ts, adv_data in changes:
            rt = real_time_of(raw_ts)
            diff = abs(rt - rec["ts"])
            if best_diff is None or diff < best_diff:
                best_diff = diff
                best = adv_data
        ts_str = time.strftime('%H:%M:%S', time.localtime(rec["ts"]))
        log_fn(f"  [{ts_str}] {rec['action']:20s} -> closest match Δ={best_diff:6.2f}s  data={best.hex() if best else 'none'}")


class ControlPanel:
    def __init__(self, root):
        self.root = root
        root.title("JCB Control Panel")
        self.actions = load_actions()
        self.rows = []

        top = ttk.Frame(root, padding=8)
        top.pack(fill="x")
        ttk.Button(top, text="STOP Advertising", command=self.on_stop).pack(side="left", padx=4)
        ttk.Button(top, text="+ Add Action", command=self.add_row).pack(side="left", padx=4)
        ttk.Button(top, text="Pull & Correlate", command=self.on_correlate).pack(side="left", padx=4)

        self.list_frame = ttk.Frame(root, padding=8)
        self.list_frame.pack(fill="both", expand=False)

        header = ttk.Frame(self.list_frame)
        header.pack(fill="x")
        ttk.Label(header, text="Name", width=16).pack(side="left")
        ttk.Label(header, text="Hex payload").pack(side="left", padx=4)

        for a in self.actions:
            self.add_row(a["name"], a["payload"])

        self.log_text = tk.Text(root, height=16, width=100)
        self.log_text.pack(fill="both", expand=True, padx=8, pady=8)
        self.log("Ready.")

    def log(self, msg):
        self.log_text.insert("end", msg + "\n")
        self.log_text.see("end")

    def add_row(self, name="New Action", payload=""):
        row = ttk.Frame(self.list_frame)
        row.pack(fill="x", pady=2)

        name_var = tk.StringVar(value=name)
        payload_var = tk.StringVar(value=payload)

        name_entry = ttk.Entry(row, textvariable=name_var, width=16)
        name_entry.pack(side="left")
        payload_entry = ttk.Entry(row, textvariable=payload_var, width=50)
        payload_entry.pack(side="left", padx=4)

        def on_send():
            try:
                out = send_payload(payload_var.get())
                self.log(f"Sent '{name_var.get()}': {payload_var.get()}")
                self.persist()
            except Exception as e:
                messagebox.showerror("Send failed", str(e))

        def on_record():
            append_recording(name_var.get(), payload_var.get())
            ts_str = time.strftime('%H:%M:%S')
            self.log(f"Recorded '{name_var.get()}' @ {ts_str}")

        def on_delete():
            row.destroy()
            self.rows.remove(entry)
            self.persist()

        ttk.Button(row, text="Send", command=on_send).pack(side="left", padx=2)
        ttk.Button(row, text="Record", command=on_record).pack(side="left", padx=2)
        ttk.Button(row, text="X", width=2, command=on_delete).pack(side="left", padx=2)

        entry = {"name_var": name_var, "payload_var": payload_var, "frame": row}
        self.rows.append(entry)

        name_var.trace_add("write", lambda *a: self.persist())
        payload_var.trace_add("write", lambda *a: self.persist())

    def persist(self):
        actions = [{"name": r["name_var"].get(), "payload": r["payload_var"].get()} for r in self.rows]
        save_actions(actions)

    def on_stop(self):
        out = stop_advertising()
        self.log("Stopped advertising.")

    def on_correlate(self):
        try:
            pull_and_correlate(self.log)
        except Exception as e:
            messagebox.showerror("Correlate failed", str(e))


if __name__ == "__main__":
    root = tk.Tk()
    app = ControlPanel(root)
    root.mainloop()
