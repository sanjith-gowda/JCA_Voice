#!/usr/bin/env python3
"""
Watch what the iPhone RCCar app broadcasts while it drives the JCB.

Run this, then drive the JCB from the iPhone. We log every advertisement that
looks like a control command (contains the JCB's known signature bytes) OR
whose data changes over time (= a live command channel). This tells us whether
iOS sends the command as manufacturer data (iOS-blocked for 3rd parties) or
inside a service UUID / service data (iOS-allowed => iPhone-alone is feasible).
"""
import asyncio
import time
from bleak import BleakScanner

# Known JCB command fingerprints (from our Android captures)
SIGS = ["653130", "e925b5", "871dbf28", "0c07e9"]

start = time.monotonic()
seen_data = {}   # (addr, kind) -> last hex, to detect changes
hits = 0


def ts():
    return f"{time.monotonic()-start:6.1f}s"


def note(addr, rssi, kind, hexdata, extra=""):
    global hits
    low = hexdata.lower()
    is_sig = any(s in low for s in SIGS)
    key = (addr, kind)
    changed = key in seen_data and seen_data[key] != low
    seen_data[key] = low
    if is_sig or changed:
        hits += 1
        tag = "  <<< SIGNATURE MATCH" if is_sig else "  (changing)"
        print(f"[{ts()}] {addr[:17]} rssi={rssi:>4} {kind}: {hexdata} {extra}{tag}")


def callback(device, adv):
    addr = device.address
    rssi = adv.rssi
    # manufacturer data (company_id -> bytes)
    for cid, data in adv.manufacturer_data.items():
        note(addr, rssi, f"mfg[0x{cid:04x}]", data.hex(), f"(name={device.name})")
    # service data (uuid -> bytes)
    for uuid, data in adv.service_data.items():
        note(addr, rssi, f"svcdata[{uuid[:8]}]", data.hex())
    # service uuids (128-bit ones can carry ~16 bytes of encoded command)
    for uuid in adv.service_uuids:
        note(addr, rssi, "svcuuid", uuid.replace("-", ""))


async def main():
    print("Scanning for the iPhone's control broadcasts...")
    print(">>> Now drive the JCB from the iPhone (RCCar app). Watch for matches. <<<\n")
    scanner = BleakScanner(detection_callback=callback)
    await scanner.start()
    await asyncio.sleep(40)
    await scanner.stop()
    print(f"\nDone. {hits} candidate frames flagged.")
    if hits == 0:
        print("No command-like broadcasts seen from any device — RCCar may be using")
        print("a GATT connection instead of advertising (worth checking separately).")


if __name__ == "__main__":
    asyncio.run(main())
