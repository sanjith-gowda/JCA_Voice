#!/usr/bin/env python3
"""
Minimal btsnoop file parser focused on pulling out ATT (GATT) operations
and LE connection events, since we mainly care about GATT writes sent to
the JCB and which connection handle / peer address they belong to.

Usage: python3 btsnoop_parse.py <file.btsnoop>
"""
import struct
import sys

ATT_OPCODES = {
    0x01: "Error Response",
    0x02: "Exchange MTU Request",
    0x03: "Exchange MTU Response",
    0x08: "Read By Type Request",
    0x09: "Read By Type Response",
    0x0A: "Read Request",
    0x0B: "Read Response",
    0x10: "Read By Group Type Request",
    0x11: "Read By Group Type Response",
    0x12: "Write Request",
    0x13: "Write Response",
    0x1B: "Write Command",
    0x1D: "Handle Value Notification",
    0x1E: "Handle Value Indication",
    0x1F: "Handle Value Confirmation",
    0x52: "Write Command (signed/alt)",
}


def parse_btsnoop(path):
    with open(path, 'rb') as f:
        data = f.read()

    assert data[:8] == b'btsnoop\x00', "not a btsnoop file"
    offset = 16  # 8 magic + 4 version + 4 datalink type

    packets = []
    while offset < len(data):
        if offset + 24 > len(data):
            break
        orig_len, incl_len, flags, drops, ts_hi, ts_lo = struct.unpack_from('>IIIIII', data, offset)
        offset += 24
        payload = data[offset:offset + incl_len]
        offset += incl_len
        direction = flags & 1  # 0 = sent (host->controller), 1 = received
        packets.append((orig_len, flags, direction, payload))
    return packets


def parse_acl_for_att(payload):
    """payload here is the HCI packet including the leading H4 type byte."""
    if len(payload) < 1:
        return None
    hci_type = payload[0]
    if hci_type != 0x02:  # ACL data
        return None
    if len(payload) < 5:
        return None
    handle_flags = struct.unpack_from('<H', payload, 1)[0]
    conn_handle = handle_flags & 0x0FFF
    acl_len = struct.unpack_from('<H', payload, 3)[0]
    acl_data = payload[5:5 + acl_len]
    if len(acl_data) < 4:
        return None
    l2cap_len = struct.unpack_from('<H', acl_data, 0)[0]
    cid = struct.unpack_from('<H', acl_data, 2)[0]
    l2cap_payload = acl_data[4:4 + l2cap_len]
    if cid != 0x0004:  # ATT channel
        return None
    if len(l2cap_payload) < 1:
        return None
    opcode = l2cap_payload[0]
    value = l2cap_payload[1:]
    return conn_handle, opcode, value


def parse_le_connection_complete(payload):
    """Look for HCI LE Meta Event / Connection Complete to map handle->address."""
    if len(payload) < 4:
        return None
    hci_type = payload[0]
    if hci_type != 0x04:  # Event
        return None
    event_code = payload[1]
    if event_code != 0x3E:  # LE Meta Event
        return None
    subevent = payload[3]
    if subevent not in (0x01, 0x0A):  # LE Connection Complete / Enhanced
        return None
    # LE Connection Complete: status(1) handle(2) role(1) peer_addr_type(1) peer_addr(6) ...
    body = payload[4:]
    if len(body) < 11:
        return None
    status = body[0]
    handle = struct.unpack_from('<H', body, 1)[0]
    peer_addr = body[4:10]
    addr_str = ":".join(f"{b:02X}" for b in reversed(peer_addr))
    return handle, addr_str, status


def main():
    if len(sys.argv) != 2:
        print("usage: btsnoop_parse.py <file.btsnoop>")
        sys.exit(1)

    packets = parse_btsnoop(sys.argv[1])
    print(f"Total packets: {len(packets)}\n")

    handle_to_addr = {}

    for i, (orig_len, flags, direction, payload) in enumerate(packets):
        conn = parse_le_connection_complete(payload)
        if conn:
            handle, addr, status = conn
            if status == 0:
                handle_to_addr[handle] = addr
                print(f"[{i}] LE Connection Complete: handle={handle} addr={addr}")
            else:
                print(f"[{i}] LE Connection Complete FAILED: status=0x{status:02x} addr={addr}")

        att = parse_acl_for_att(payload)
        if att:
            conn_handle, opcode, value = att
            addr = handle_to_addr.get(conn_handle, "?")
            dirn = "host->periph" if direction == 0 else "periph->host"
            opname = ATT_OPCODES.get(opcode, f"0x{opcode:02x}")
            print(f"[{i}] {dirn}  handle={conn_handle} addr={addr}  ATT {opname}  data={value.hex()}")


if __name__ == '__main__':
    main()
