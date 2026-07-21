#!/usr/bin/env python3
"""
Extract every distinct LE Set Extended Advertising Data payload from the
capture, with relative timestamps, and print a byte-position diff table so
we can see exactly which bytes change and when.
"""
import struct
import sys


def parse_btsnoop(path):
    with open(path, 'rb') as f:
        data = f.read()
    offset = 16
    packets = []
    while offset < len(data):
        if offset + 24 > len(data):
            break
        orig_len, incl_len, flags, drops, ts_hi, ts_lo = struct.unpack_from('>IIIIII', data, offset)
        offset += 24
        payload = data[offset:offset + incl_len]
        offset += incl_len
        ts = (ts_hi << 32) | ts_lo
        packets.append((ts, payload))
    return packets


def extract_adv_payloads(path):
    packets = parse_btsnoop(path)
    t0 = packets[0][0]
    results = []
    last = None
    for i, (ts, payload) in enumerate(packets):
        if not payload or payload[0] != 0x01:
            continue
        opcode = struct.unpack_from('<H', payload, 1)[0]
        if opcode != 0x2037:
            continue
        plen = payload[3]
        params = payload[4:4 + plen]
        adv_len = params[3]
        adv_data = params[4:4 + adv_len]
        if adv_data == last:
            continue
        last = adv_data
        rel_ms = (ts - t0) / 1000.0
        results.append((i, rel_ms, adv_data))
    return results


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "jcb_capture2.btsnoop"
    results = extract_adv_payloads(path)

    # strip the leading AD-structure length+type (2 bytes: e.g. 16 ff) -- keep
    # from company id onward, since that's the part carrying real content.
    rows = []
    for idx, ts, adv in results:
        if len(adv) < 3 or adv[1] != 0xFF:
            continue  # not manufacturer-specific data
        content = adv[2:]  # company_id(2) + payload
        rows.append((idx, ts, content))

    if not rows:
        print("No manufacturer-specific advertising payloads found.")
        return

    max_len = max(len(c) for _, _, c in rows)
    print(f"{'idx':>6} {'t(ms)':>10}  " + " ".join(f"{b:2d}" for b in range(max_len)))
    prev = None
    for idx, ts, content in rows:
        cells = []
        for b in range(max_len):
            val = f"{content[b]:02x}" if b < len(content) else "--"
            if prev and b < len(prev) and b < len(content) and prev[b] != content[b]:
                val = val.upper()
            cells.append(val)
        print(f"{idx:>6} {ts:>10.1f}  " + " ".join(cells))
        prev = content


if __name__ == '__main__':
    main()
