#!/bin/bash
# Pull fresh Bluetooth snoop ring-buffer from the tablet, decode it, and
# print the byte-diff table of control advertisement payloads.
set -e
cd "$(dirname "$0")"
TS=$(date +%s)
./platform-tools/adb shell dumpsys bluetooth_manager > /tmp/btdump_${TS}.txt 2>&1
python3 btsnooz_decode.py /tmp/btdump_${TS}.txt capture_${TS}.btsnoop
echo "--- ATT/connection summary ---"
python3 btsnoop_parse.py capture_${TS}.btsnoop | grep -i "Connection Complete" || true
echo ""
echo "--- Control byte diff table ---"
python3 analyze_control_bytes.py capture_${TS}.btsnoop
