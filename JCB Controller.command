#!/bin/bash
# ============================================================================
#  JCB Controller — double-click launcher (macOS)
#  Opens the tablet's control app in this Mac's browser by forwarding the
#  tablet's web server (port 8765) over adb. Buttons/routines/calibrate drive
#  the JCB directly; voice uses the TABLET's microphone.
#
#  It first TERMINATES any previous instance/forward, then opens fresh.
# ============================================================================

cd "$(dirname "$0")" || exit 1
BASE="$(pwd)"
ADB="$BASE/platform-tools/adb"
PORT=8765
URL="http://localhost:$PORT"

echo "=============================================="
echo "   JCB Controller launcher"
echo "=============================================="

# --- 1. Terminate any previous instance -------------------------------------
echo "• Cleaning up previous instance..."
# drop any stale adb port-forward
"$ADB" forward --remove tcp:$PORT >/dev/null 2>&1
# kill any non-adb process still holding the port (e.g. an old Mac web panel)
for pid in $(lsof -ti tcp:$PORT 2>/dev/null); do
  cmd=$(ps -p "$pid" -o comm= 2>/dev/null)
  case "$cmd" in
    *adb*) : ;;                                   # never kill the adb server
    "")    : ;;
    *) echo "    terminating $cmd ($pid) on port $PORT"; kill "$pid" 2>/dev/null ;;
  esac
done
sleep 1

# --- 2. Check the tablet is connected ---------------------------------------
if [ ! -x "$ADB" ]; then
  echo "❌ adb not found at $ADB"
  read -n1 -r -p "Press any key to close..."; exit 1
fi
STATE=$("$ADB" get-state 2>/dev/null)
if [ "$STATE" != "device" ]; then
  echo "❌ Tablet not connected."
  echo "   • Plug the tablet into this Mac by USB"
  echo "   • Unlock it and tap 'Allow USB debugging' if asked"
  echo "   • Then double-click this file again."
  read -n1 -r -p "Press any key to close..."; exit 1
fi
DEV=$("$ADB" devices | sed -n '2p' | awk '{print $1}')
echo "✅ Tablet connected ($DEV)"

# --- 3. Forward the tablet's web server to this Mac -------------------------
"$ADB" forward tcp:$PORT tcp:$PORT >/dev/null

# --- 4. Make sure the app/server is up (only nudge it if not already alive) --
if ! curl -s "$URL/health" >/dev/null 2>&1; then
  echo "• Starting the JCB app on the tablet..."
  "$ADB" shell am start -n com.jcb.advertiser/.MainActivity >/dev/null 2>&1
fi

echo -n "• Waiting for the controller"
READY=0
for i in $(seq 1 30); do
  if curl -s "$URL/health" >/dev/null 2>&1; then READY=1; echo " — ready!"; break; fi
  echo -n "."; sleep 0.5
done

# --- 5. Open it in the browser ----------------------------------------------
if [ "$READY" = "1" ]; then
  echo "• Opening $URL"
  open "$URL"
  echo ""
  echo "You can close this window. To restart, just double-click this file again."
else
  echo ""
  echo "⚠️  Couldn't reach the controller."
  echo "   Make sure the tablet is unlocked and the JCB app is installed."
  read -n1 -r -p "Press any key to close..."
fi
