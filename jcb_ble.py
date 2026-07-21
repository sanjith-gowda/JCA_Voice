#!/usr/bin/env python3
"""
JCB BLE toy reverse-engineering toolkit.

Identification: the JCB's advertisement always carries Manufacturer Specific
Data with company_id 0x012d, payload starting with
020001107871dbf28d414679a808dc518d4c1c88... (the last 6 bytes vary per
advertisement -- a counter/nonce, not identity). This is a reliable
fingerprint independent of its rotating CoreBluetooth address.

Confirmed via CoreBluetooth's kCBAdvDataIsConnectable flag: the device
currently advertises as NOT CONNECTABLE at rest. It likely only accepts
connections for a short window right after power-on before dropping into
broadcast-only mode. `race` exploits that window.

Usage:
    venv/bin/python3 jcb_ble.py scan                  # one-shot scan, list devices + connectable flag
    venv/bin/python3 jcb_ble.py monitor [seconds]      # continuous timestamped log, flags JCB by mfg id
    venv/bin/python3 jcb_ble.py race [seconds]         # scan + connect-the-instant-connectable=True
    venv/bin/python3 jcb_ble.py gatt <address>         # connect to one address, dump GATT
    venv/bin/python3 jcb_ble.py write <address> <char_uuid> <hex_bytes>
                                                        # send a raw command
"""
import asyncio
import sys
import time

from bleak import BleakScanner, BleakClient

JCB_COMPANY_ID = 0x012D
JCB_DATA_PREFIX = bytes.fromhex("020001107871dbf28d414679a808dc518d4c1c88")


def is_connectable(adv):
    try:
        raw = adv.platform_data
        if raw and len(raw) > 1:
            return bool(raw[1]["kCBAdvDataIsConnectable"])
    except Exception:
        pass
    return None


def is_jcb(adv):
    data = adv.manufacturer_data.get(JCB_COMPANY_ID)
    if data is None:
        return False
    return data.startswith(JCB_DATA_PREFIX)


async def cmd_scan(_args):
    print("Scanning for 8 seconds...\n")
    devices = await BleakScanner.discover(timeout=8.0, return_adv=True)
    rows = []
    for address, (device, adv) in devices.items():
        name = device.name or adv.local_name or "(no name)"
        tag = "*** JCB ***" if is_jcb(adv) else ""
        rows.append((adv.rssi, address, name, is_connectable(adv), tag))
    rows.sort(reverse=True)
    print(f"{'RSSI':>5}  {'ADDRESS':38}  {'CONNECTABLE':11}  {'TAG':11} NAME")
    for rssi, address, name, connectable, tag in rows:
        print(f"{rssi:>5}  {address:38}  {str(connectable):11}  {tag:11} {name!r}")


async def cmd_monitor(args):
    run_seconds = float(args[0]) if args else 45.0
    start = time.monotonic()
    last_seen = {}

    def ts():
        return f"{time.monotonic() - start:6.1f}s"

    def callback(device, adv):
        addr = device.address
        if not is_jcb(adv):
            return
        connectable = is_connectable(adv)
        gap = time.monotonic() - last_seen.get(addr, 0)
        if addr not in last_seen or gap > 1.0:
            print(f"[{ts()}] JCB seen  {addr}  rssi={adv.rssi:>4}  connectable={connectable}")
        last_seen[addr] = time.monotonic()

    print(f"Monitoring for {run_seconds}s, filtering for JCB manufacturer data only.")
    print("Power-cycle the JCB now and watch the 'connectable' flag over time.\n")
    scanner = BleakScanner(detection_callback=callback)
    await scanner.start()
    await asyncio.sleep(run_seconds)
    await scanner.stop()
    print("\nDone.")


async def _dump_gatt(client):
    print(f"Connected: {client.is_connected}")
    for svc in client.services:
        print(f"\nService {svc.uuid}  ({svc.description})")
        for ch in svc.characteristics:
            props = ",".join(ch.properties)
            print(f"  Char {ch.uuid}  props=[{props}]  ({ch.description})")
            if "read" in ch.properties:
                try:
                    val = await client.read_gatt_char(ch.uuid)
                    print(f"    value: {val.hex()}")
                except Exception as e:
                    print(f"    (read failed: {e!r})")


async def cmd_race(args):
    """Scan continuously; the instant the JCB is seen advertising as
    connectable=True, connect immediately."""
    run_seconds = float(args[0]) if args else 30.0
    attempted_ok = asyncio.Event()
    result = {}

    async def try_connect(device, adv):
        print(f"[race] JCB connectable! attempting connect: {device.address}  rssi={adv.rssi}")
        try:
            client = BleakClient(device, timeout=6.0)
            await client.connect()
            if client.is_connected:
                print(f"[race] CONNECTED to {device.address}")
                result["client"] = client
                attempted_ok.set()
        except Exception as e:
            print(f"[race]   failed: {e!r}")

    trying = {"busy": False}

    def callback(device, adv):
        if attempted_ok.is_set() or trying["busy"]:
            return
        if not is_jcb(adv):
            return
        connectable = is_connectable(adv)
        print(f"[race] JCB seen  rssi={adv.rssi}  connectable={connectable}")
        if connectable:
            trying["busy"] = True

            async def go():
                try:
                    await try_connect(device, adv)
                finally:
                    trying["busy"] = False
            asyncio.create_task(go())

    print(f"Racing for {run_seconds}s. POWER ON THE JCB NOW (or power-cycle it).\n")
    scanner = BleakScanner(detection_callback=callback)
    await scanner.start()
    try:
        await asyncio.wait_for(attempted_ok.wait(), timeout=run_seconds)
    except asyncio.TimeoutError:
        print("\n[race] No connectable window caught within the time limit.")
        await scanner.stop()
        return
    await scanner.stop()

    client = result["client"]
    try:
        await _dump_gatt(client)
    finally:
        await client.disconnect()


async def cmd_gatt(args):
    if not args:
        print("usage: gatt <address>")
        return
    address = args[0]
    print(f"Connecting to {address} ...")
    async with BleakClient(address, timeout=15.0) as client:
        await _dump_gatt(client)


async def cmd_write(args):
    if len(args) < 3:
        print("usage: write <address> <char_uuid> <hex_bytes>")
        return
    address, char_uuid, hex_bytes = args[0], args[1], args[2]
    payload = bytes.fromhex(hex_bytes.replace(" ", ""))
    print(f"Connecting to {address} ...")
    async with BleakClient(address, timeout=15.0) as client:
        print(f"Connected: {client.is_connected}")
        print(f"Writing {payload.hex()} to {char_uuid} ...")
        await client.write_gatt_char(char_uuid, payload, response=False)
        print("Done.")


async def cmd_sniff_control(args):
    """Watch for any advertisement that ISN'T Apple's own continuity beacons
    and ISN'T the JCB's own beacon, and log manufacturer_data changes. If the
    phone is broadcasting control commands (connectionless scheme), this
    should reveal it while you actively move the joystick in the app."""
    run_seconds = float(args[0]) if args else 25.0
    start = time.monotonic()
    last_data = {}

    def ts():
        return f"{time.monotonic() - start:6.1f}s"

    def callback(device, adv):
        for company_id, data in adv.manufacturer_data.items():
            if company_id == 0x004C or company_id == JCB_COMPANY_ID:
                continue
            key = (device.address, company_id)
            if last_data.get(key) != data:
                print(f"[{ts()}] {device.address}  company=0x{company_id:04x}  data={data.hex()}  rssi={adv.rssi}")
                last_data[key] = data

    print(f"Sniffing non-Apple/non-JCB advertisements for {run_seconds}s.")
    print("Open RCCar, connect to the JCB, then wiggle joystick controls repeatedly.\n")
    scanner = BleakScanner(detection_callback=callback)
    await scanner.start()
    await asyncio.sleep(run_seconds)
    await scanner.stop()
    print("\nDone.")


COMMANDS = {
    "scan": cmd_scan,
    "monitor": cmd_monitor,
    "race": cmd_race,
    "gatt": cmd_gatt,
    "write": cmd_write,
    "sniff_control": cmd_sniff_control,
}


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        print(__doc__)
        sys.exit(1)
    cmd = sys.argv[1]
    args = sys.argv[2:]
    asyncio.run(COMMANDS[cmd](args))


if __name__ == "__main__":
    main()
