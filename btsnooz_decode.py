#!/usr/bin/env python3
"""
Port of AOSP's system/bt/tools/scripts/btsnooz.py to Python 3.
Decodes the base64 blob embedded in `adb shell dumpsys bluetooth_manager`
(between --- BEGIN:BTSNOOP_LOG_SUMMARY --- and --- END --- markers) into a
standard .btsnoop file openable in Wireshark.

Usage:
    python3 btsnooz_decode.py <dumpsys_output.txt> <output.btsnoop>
"""
import base64
import struct
import sys
import zlib

TYPE_IN_EVT = 0x10
TYPE_IN_ACL = 0x11
TYPE_IN_SCO = 0x12
TYPE_OUT_CMD = 0x20
TYPE_OUT_ACL = 0x21
TYPE_OUT_SCO = 0x22


def type_to_direction(t):
    return 1 if t in (TYPE_IN_EVT, TYPE_IN_ACL, TYPE_IN_SCO) else 0


def type_to_hci(t):
    if t == TYPE_OUT_CMD:
        return b'\x01'
    if t in (TYPE_IN_ACL, TYPE_OUT_ACL):
        return b'\x02'
    if t in (TYPE_IN_SCO, TYPE_OUT_SCO):
        return b'\x03'
    if t == TYPE_IN_EVT:
        return b'\x04'
    return b'\x00'


def decode_snooz(snooz: bytes) -> bytes:
    version, last_timestamp_ms = struct.unpack_from('=bQ', snooz)
    if version not in (1, 2):
        raise ValueError(f'Unsupported btsnooz version: {version}')
    decompressed = zlib.decompress(snooz[9:])
    out = bytearray()
    out += b'btsnoop\x00\x00\x00\x00\x01\x00\x00\x03\xea'
    if version == 1:
        out += decode_v1(decompressed, last_timestamp_ms)
    else:
        out += decode_v2(decompressed, last_timestamp_ms)
    return bytes(out)


def decode_v1(decompressed, last_timestamp_ms):
    first_ts = last_timestamp_ms + 0x00dcddb30f2f8000
    offset = 0
    while offset < len(decompressed):
        length, delta, typ = struct.unpack_from('=HIb', decompressed, offset)
        offset += 7 + length - 1
        first_ts -= delta
    out = bytearray()
    offset = 0
    while offset < len(decompressed):
        length, delta, typ = struct.unpack_from('=HIb', decompressed, offset)
        first_ts += delta
        offset += 7
        out += struct.pack('>II', length, length)
        out += struct.pack('>II', type_to_direction(typ), 0)
        out += struct.pack('>II', (first_ts >> 32) & 0xFFFFFFFF, first_ts & 0xFFFFFFFF)
        out += type_to_hci(typ)
        out += decompressed[offset:offset + length - 1]
        offset += length - 1
    return out


def decode_v2(decompressed, last_timestamp_ms):
    first_ts = last_timestamp_ms + 0x00dcddb30f2f8000
    offset = 0
    while offset < len(decompressed):
        length, packet_length, delta, typ = struct.unpack_from('=HHIb', decompressed, offset)
        offset += 9 + length - 1
        first_ts -= delta
    out = bytearray()
    offset = 0
    while offset < len(decompressed):
        length, packet_length, delta, typ = struct.unpack_from('=HHIb', decompressed, offset)
        first_ts += delta
        offset += 9
        out += struct.pack('>II', packet_length, length)
        out += struct.pack('>II', type_to_direction(typ), 0)
        out += struct.pack('>II', (first_ts >> 32) & 0xFFFFFFFF, first_ts & 0xFFFFFFFF)
        out += type_to_hci(typ)
        out += decompressed[offset:offset + length - 1]
        offset += length - 1
    return out


def extract_b64_from_dumpsys(text: str) -> str:
    lines = text.splitlines()
    found = False
    b64_parts = []
    for line in lines:
        if found:
            if 'END:BTSNOOP_LOG_SUMMARY' in line:
                break
            b64_parts.append(line.strip())
        if 'BEGIN:BTSNOOP_LOG_SUMMARY' in line:
            found = True
    if not found:
        raise ValueError('No BTSNOOP_LOG_SUMMARY section found')
    return ''.join(b64_parts)


def main():
    if len(sys.argv) != 3:
        print("usage: btsnooz_decode.py <dumpsys_output.txt> <output.btsnoop>")
        sys.exit(1)
    with open(sys.argv[1]) as f:
        text = f.read()
    b64 = extract_b64_from_dumpsys(text)
    snooz = base64.b64decode(b64)
    btsnoop = decode_snooz(snooz)
    with open(sys.argv[2], 'wb') as f:
        f.write(btsnoop)
    print(f"Wrote {len(btsnoop)} bytes to {sys.argv[2]}")


if __name__ == '__main__':
    main()
