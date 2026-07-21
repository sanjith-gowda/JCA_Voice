# JCB Voice-Controlled Excavator — Complete System Reference

A reverse-engineered control system for a made-in-China toy JCB excavator (sold under
various names; controlled by the iOS **RCCar** app). This document captures the whole
system end to end: the BLE protocol, the standalone Android app, the offline voice
pipeline, how to build/run it, and every hard-won fix.

Last updated: 2026-07-19

---

## 1. What this is

The toy JCB has no obvious markings and does **not** expose a normal Bluetooth pairing.
It is driven entirely by **connectionless BLE advertising** — the controller broadcasts
command bytes as Manufacturer Specific Data and the toy passively listens. There is never
a GATT connection.

We built our own controller so the JCB can be driven from **buttons, recorded routines,
and natural voice commands** — running **entirely on an Android tablet, no Mac and no
internet required.**

**Devices**
- **Toy JCB** — 1:64-ish scale excavator, BLE beacon listener.
- **Android tablet** — Xiaomi Pad 6 (`model 23043RP34I` / `pipa`, Android 14 / API 34,
  arm64-v8a, adb id `99ee5e08`). Acts as the BLE radio **and** hosts the whole UI.
- **Mac** — only used as the **build machine** (compiles the APK). Not needed to drive.
- **iPhone** — original RCCar app. A standalone iPhone controller was investigated but
  **parked** (would need native Swift + GATT/broadcast work; iOS blocks custom
  manufacturer-data broadcasting via public APIs).

---

## 2. BLE control protocol (reverse-engineered)

Control is **connectionless advertising**: broadcast command bytes as Manufacturer
Specific Data (**company id `0x0000`**). The JCB advertises `connectable=false` and just
listens; it never connects. (macOS/iOS block broadcasting custom manufacturer data via
public APIs — which is *why* an Android tablet is required as the radio.)

### 19-byte payload (hex)
```
0c07e925b5653130 [dir] [snd] [spd][spd] 3c00 [counter] 000000 [checksum]
```
| Field | Byte | Meaning |
|-------|------|---------|
| prefix | 0–7 | constant `0c07e925b5653130` |
| **dir** | 8 | **direction bitmask** (see below) |
| **snd** | 9 | `04` = engine sound OFF, `05` = engine sound ON (overlay) |
| **spd** | 10–11 | throttle for Front/Back, repeated. `0x21` normal, `0x0b` slow, `0x08` ultra-slow. Turns/arm/body use `0x00` |
| const | 12–13 | `3c00` |
| **counter** | 14 | increments every packet |
| const | 15–17 | `000000` |
| **checksum** | 18 | `XOR(bytes[0:18]) XOR 0xe9` |

### Direction bitmask (byte 8) — OR movements together
| Bit | Movement | | Bit | Movement |
|-----|----------|-|-----|----------|
| `01` | Front | | `10` | Arm Down |
| `02` | Back  | | `20` | Arm Up |
| `04` | Left  | | `40` | Body Left |
| `08` | Right | | `80` | Body Right |

**Conflicting pairs (never OR together):** Front/Back, Left/Right, ArmUp/ArmDown,
BodyLeft/BodyRight. **Cross-group combos work:** e.g. Front|Right = `09`,
Front|ArmUp = `21`.

### Checksum — CRACKED
```
checksum = XOR(all of bytes[0..17]) XOR 0xe9
```
Verified against **542/551** real captured frames. This lets any new command be built
from scratch.

### ⚠️ Must STREAM, not send one static frame
The real app **continuously re-broadcasts** with `counter++` each frame (~every 100 ms).
A single frozen frame makes the engine sound stutter/glitch. The app therefore uses
`startAdvertisingSet` (legacy mode) + a ~100 ms ticker that increments the counter and
recomputes the checksum via `setAdvertisingData`.

The "sound on/off" toggle sends **no** BLE command by itself — it is just byte 9 overlaid
on whatever is currently streaming.

### Auto-stop / pulse
Timed moves (turns, nudges, calibration) pass a `pulse_ms`; after that many ms the
service zeros the dir/speed bytes and pushes a neutral frame immediately, so the JCB stops
without waiting for a manual Stop.

---

## 3. System architecture (standalone tablet)

Everything runs **on the tablet**. The Mac is not involved at runtime.

```
┌──────────────────────── Android tablet ────────────────────────┐
│                                                                 │
│  Chrome ──HTTP──▶  Embedded web server (port 8765)              │
│  (control.html)    inside foreground Service                    │
│   • buttons           │                                         │
│   • voice UI          ├─▶ BLE AdvertisingSet  ──📡──▶  JCB toy   │
│   • routines          │   (streaming, counter++, checksum)      │
│   • calibrate         │                                         │
│         ▲             └─▶ VoskRecognizer (offline STT)          │
│         │                    • own AudioRecord (16 kHz)         │
│         └──poll /voice/poll──• bundled English model            │
│            (partial/final)   • command grammar                  │
└─────────────────────────────────────────────────────────────────┘
```

### Components (`com.jcb.advertiser`)
- **MainActivity** — launcher; requests permissions (BLE advertise/connect,
  notifications, **RECORD_AUDIO**), starts the foreground service, opens Chrome to
  `http://localhost:8765/`.
- **AdvertiserService** — foreground service. Does the BLE advertising/streaming, hosts
  the web server, owns the `VoskRecognizer`. **Declared as a `microphone|connectedDevice`
  foreground service** (critical — see §5).
- **WebServer** — minimal thread-per-connection HTTP server. Serves the HTML pages and
  the JSON API. Stores `actions.json`, `routines.json`, and voice logs in `getFilesDir()`.
- **VoskRecognizer** — offline speech-to-text (see §4).
- **assets/** — `control.html`, `calibrate.html`, `debug.html`, and `model/` (the Vosk
  English model). The HTML is generated from `jcb_web_panel.py` page strings.

### Relationship to the Mac panel
`jcb_web_panel.py` was the original Mac control panel. Its HTML pages are the **source of
truth** for the UI; the tablet assets are **extracted** from its `CONTROL_PAGE` /
`CALIBRATE_PAGE` / `PAGE` strings. **After editing a page string in the Python file,
re-extract the asset** before rebuilding the APK (see §6).

---

## 4. Voice control (offline, on-device)

### Why Vosk (and not Android's SpeechRecognizer)
This tablet's built-in speech stack is **unusable for transcription**:
- The **default** recognizer is `GoogleTTSRecognitionService` — a dud that fires zero
  callbacks.
- The real on-device engine is `com.google.android.as` (Android System Intelligence), but
  it's the **`oemminimal`** build (`versionName=U.42.playstore.oemminimal…`) — it detects
  that you're speaking but has **no speech models to transcribe with**.
- There is **no Google app** installed, so browser Web Speech / cloud recognition can't
  work either.

So we bundle **[Vosk](https://alphacephei.com/vosk/)** — a self-contained offline
recognizer — directly in the APK. It:
- ships its **own English model** (`vosk-model-small-en-us-0.15`, ~40 MB, in
  `assets/model/`),
- records audio with its **own `AudioRecord`** (so **no system "beep"** at all),
- streams **live partial results continuously** (no session restarts, no
  `ERROR_RECOGNIZER_BUSY`, no gaps),
- needs **no internet**.

### Command grammar
Vosk is constrained to the command **vocabulary** (a JSON grammar in
`VoskRecognizer.GRAMMAR`) so it can only output real commands — this makes accuracy far
higher than open dictation. `"[unk]"` lets it reject noise/other speech. Extend this list
to teach it new words or your pronunciations.

### Flow
1. Page → `POST /voice/start` → `VoskRecognizer.start()` unpacks the model (once, copied
   to `filesDir/vosk-model`) and begins streaming.
2. Recognizer pushes `partial|<text>` / `final|<text>` events into a queue.
3. Page polls `GET /voice/poll` (~90 ms) and feeds text through the same command
   dispatcher used by typed/scripted commands.
4. `GET /voice/history` returns a **non-draining, timestamped** event log — used for
   diagnostics (READY / PARTIAL / FINAL / errors).

### Native libraries in the APK
- `lib/arm64-v8a/libvosk.so`, `lib/arm64-v8a/libjnidispatch.so` (JNA).
- `AndroidManifest` sets `android:extractNativeLibs="true"`.

---

## 5. 🔑 THE root cause behind every early voice failure: muted mic

For a long time **no** engine (Google's or Vosk) produced any text — empty partials,
NO_MATCH, or nothing. The reason was **not** the recognizer:

> The recording ran inside a **background** service while **Chrome** was the foreground
> app. Android's `RECORD_AUDIO` app-op was in **`foreground`-only** mode, so the OS fed
> the recorder **silence**. Every engine was decoding pure muted audio.

Proof, from `AudioRecordImpl` logs:
- Broken: `[audioRecordData][mute] … m:55200 …` (muted samples)
- Fixed:  `[audioRecordData][fine] … f:15002 m:0 …` (real samples)

**The fix:** declare the service as a **microphone foreground service** so it may record
while another app is in front:
- Manifest: `android:foregroundServiceType="microphone|connectedDevice"` on the service,
  plus `FOREGROUND_SERVICE_MICROPHONE` / `FOREGROUND_SERVICE_CONNECTED_DEVICE` permissions.
- `AdvertiserService.ensureForeground()` calls the 3-arg
  `startForeground(id, notif, TYPE_MICROPHONE | TYPE_CONNECTED_DEVICE)` on API ≥ 30.

**Note on target SDK:** the app is built with **`targetSdk 30`**. At `targetSdk 34` on
Android 14, `startForeground()` throws unless the service type is declared and the runtime
permission held — which crashed the app on launch. `targetSdk 30` keeps foreground-service
behavior lenient while the on-device recognizer APIs (gated by the *device* API level, 34)
still work.

---

## 6. Build & run

Everything is self-contained under `/Users/sanjith/Documents/JCB/` — no system installs.

### Toolchain
- `platform-tools/adb` — Mac ↔ tablet over USB.
- `jdk17/Contents/Home` — portable Temurin JDK 17 (`JAVA_HOME`).
- `android-sdk/` — cmdline-tools + `build-tools;34.0.0` + `platforms;android-34`.
- `debug.keystore` — signing key (password: `android`).
- `vendor/vosk/` — downloaded Vosk AAR, JNA AAR, and the English model.
- `jcb_advertiser/libs/{vosk.jar,jna.jar}` — compile/dex inputs.
- `jcb_advertiser/jnilibs/arm64-v8a/{libvosk.so,libjnidispatch.so}` — packaged into APK.
- `jcb_advertiser/assets/model/` — the Vosk model (copied from `vendor/vosk/…`).

### If you edited a UI page (`jcb_web_panel.py`)
Re-extract the HTML asset before building:
```python
src = open("jcb_web_panel.py").read()
ns = {"__file__": "jcb_web_panel.py"}
cut = src.index('if __name__ == "__main__":')
exec(compile(src[:cut], "jcb_web_panel.py", "exec"), ns)
open("jcb_advertiser/assets/control.html","w").write(ns["CONTROL_PAGE"])
# sanity: must be 0
print("backspace chars:", ns["CONTROL_PAGE"].count(chr(8)))
```
⚠️ **Python triple-quoted string trap:** `\b`, `\f`, `\v` become control characters and
silently corrupt JS regexes (a `\b` word boundary becomes a backspace `0x08`). Always
write `\\b` in the page strings; the extractor checks that the output has **0** backspace
chars.

### Build + install (APK)
```bash
cd /Users/sanjith/Documents/JCB
export JAVA_HOME=$PWD/jdk17/Contents/Home; export PATH=$JAVA_HOME/bin:$PATH
SDK=./android-sdk; BT=$SDK/build-tools/34.0.0; PLATFORM=$SDK/platforms/android-34/android.jar
PROJ=./jcb_advertiser; VOSK=$PROJ/libs/vosk.jar; JNA=$PROJ/libs/jna.jar

rm -rf $PROJ/build; mkdir -p $PROJ/build/classes $PROJ/build/gen $PROJ/build/apk
$BT/aapt2 link -o $PROJ/build/apk/base.apk -I $PLATFORM --manifest $PROJ/AndroidManifest.xml \
   -A $PROJ/assets --java $PROJ/build/gen --min-sdk-version 26 --target-sdk-version 30
javac -source 8 -target 8 -bootclasspath $PLATFORM -classpath "$PLATFORM:$VOSK:$JNA" \
   -d $PROJ/build/classes $PROJ/src/com/jcb/advertiser/*.java $(find $PROJ/build/gen -name '*.java')
$BT/d8 --output $PROJ/build/apk --min-api 26 --lib $PLATFORM \
   $(find $PROJ/build/classes -name '*.class') $VOSK $JNA
cd $PROJ/build/apk
cp base.apk app-unsigned.apk && zip -j app-unsigned.apk classes*.dex >/dev/null
mkdir -p lib/arm64-v8a && cp ../../jnilibs/arm64-v8a/*.so lib/arm64-v8a/
zip -r app-unsigned.apk lib >/dev/null
cd /Users/sanjith/Documents/JCB
$BT/zipalign -f -p 4 $PROJ/build/apk/app-unsigned.apk $PROJ/build/apk/app-aligned.apk
$BT/apksigner sign --ks debug.keystore --ks-pass pass:android --key-pass pass:android \
   --out $PROJ/build/apk/app-signed.apk $PROJ/build/apk/app-aligned.apk
./platform-tools/adb install -r $PROJ/build/apk/app-signed.apk
./platform-tools/adb shell pm grant com.jcb.advertiser android.permission.RECORD_AUDIO
```
Then launch: `adb shell am start -n com.jcb.advertiser/.MainActivity` (or tap the app).
The signed build is also copied to `jcb_advertiser/build/apk/JCB-Controller.apk`.

Notes: d8 currently fits in a **single** `classes.dex` (Vosk + JNA + app). The model makes
the APK ~44 MB. `org.json` is provided by the Android framework (no jar needed).

---

## 7. Using it

Open the app → it opens Chrome to the controller. Pages:
- **`/`** — control panel: movement/arm/body/sound buttons, record-per-button, voice
  center, routines.
- **`/calibrate`** — pick a duration (10 ms … 3 s) then a button to map **time → angle**.
- **`/debug`** — raw byte/advanced panel.

**"Hi JCB" acknowledgement** — on wake it **cranks the engine up (sound on)** for ~1.4 s,
then **turns the sound off**. Simple, no body movement. Defined in `engineAck()`. (An
earlier body-tilt "wave" version was dropped — the 100 ms tilts weren't reliable/visible.)

**Shut down completely** — the **⏻ Shut Down** button (or `POST /shutdown`) stops BLE, the
mic, and the server and exits the app. Just closing the Chrome tab does **not** stop it
(the foreground service keeps BLE + server alive). Works from tablet and laptop.

**Voice logging is disabled** — the page no longer calls `/voicelog/*`, so no session
`.txt` files are written. (Endpoints still exist; re-enable by setting `voiceLogging` back
on in the page if ever needed.)

### Voice commands (say **"Hi JCB"** to wake, **"Bye JCB"** to sleep)
| Category | Say |
|----------|-----|
| Drive | "forward", "back", "stop", "faster", "slower" |
| Steer (pivot + resume) | "take right" / "take left", or bare "right"/"left" |
| Turn (pivot + stop) | "turn right", "turn left", "straighten" |
| Spin (keep rotating) | "spin right", "spin left" … "bit more" … "stop" |
| Body/turret (small nudge) | "body right" / "tilt left" … "bit more" |
| Arm | "arm up", "arm down" (explicit up/down required) |
| Sound | "mute" / "sound on" |
| Timed | "back for 3 seconds", "turn right 90 degrees" |
| Repeat | "again" / "repeat" (replays the last utterance) |
| Routines | "record routine <name>", "save routine", "run <name>" |
| Emergency | "full stop", "freeze", "stop everything" |

Tips: hold the tablet ~30–50 cm away and speak clearly. To teach a new word or a
pronunciation, add it to `VoskRecognizer.GRAMMAR` and rebuild.

---

## 8. HTTP API (port 8765)

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/`, `/calibrate`, `/debug` | serve HTML assets |
| GET | `/health` | `{tablet, apk_recent}` |
| GET | `/actions`, `/routines` | saved buttons / routine list |
| POST | `/send`, `/stop` | stream a payload / halt |
| POST | `/routine/{start,stop,play,cancel,delete}` | routine recorder |
| POST | `/voice/start`, `/voice/stop` | start/stop the recognizer |
| GET | `/voice/poll` | drain queued `partial`/`final`/`info` events |
| GET | `/voice/history` | **non-draining** timestamped diagnostic log |
| POST | `/voicelog/{start,stop}`, `/voicelog` | session voice logs (`.txt`) — **currently disabled in the UI** |
| POST | `/shutdown` | **fully stop**: mic + BLE + web server, then the app exits (kills its process; no auto-restart) |
| POST | `/restart_apk` | force-stop + re-arm the advertiser |

---

## 9. Fixes & device quirks (so we don't relearn them)

- **BLE advertiser leak → radio jams (major).** The service used to `startAdvertisingSet`
  a **new** set on every command and stop the previous one. `stopAdvertisingSet` is
  **async**, so under rapid commands (the "Hi JCB" greeting fires ~7 sends; every
  button/voice command adds more) the stop was issued before the previous start finished
  and that advertiser **leaked**. Android's stack has a hard limit (~10–15 concurrent
  advertisers); once hit, `startAdvertisingSet` silently fails and **no command reaches the
  JCB** — the tablet looks "stuck." **Fix:** use **ONE persistent advertising set** for the
  whole app life and only ever call `setAdvertisingData` to update it (`startAdvertise`
  reuses `currentSet`; `/stop` advertises a neutral idle frame instead of tearing the set
  down; only shutdown/onDestroy calls `fullStopAdvertising`). Verified: 15 commands + a stop
  → **1** advertiser started, 0 leaked.
  - **Recovering a stuck tablet WITHOUT rebooting:** leaked advertisers live in the BT
    stack and are **not** released by force-stopping the app. Cycle Bluetooth instead:
    `adb shell svc bluetooth disable && adb shell svc bluetooth enable` (or just toggle
    Bluetooth off/on in the tablet's quick settings). Check leak count with
    `dumpsys bluetooth_manager | grep 'advertise(started'`.
- **Muted mic (the big one)** — background service couldn't record while Chrome was
  foreground. Fixed with a **microphone foreground service**. See §5.
- **Wrong recognizer** — the device default (`GoogleTTS`) is a dud with zero callbacks;
  the real on-device engine is `oemminimal` with no models; no Google app for cloud.
  → switched to bundled **Vosk**.
- **`ERROR_RECOGNIZER_BUSY` loop** — Android `SpeechRecognizer` jammed when restarted too
  fast; a stale session held the mic. Moot now (Vosk streams continuously), but the lesson:
  fully destroy/recreate on busy, back off, never hammer.
- **`targetSdk 34` crash on launch** — Android 14 requires a declared
  `foregroundServiceType`. Use `targetSdk 30`.
- **`\b` in Python page strings** — becomes backspace `0x08`, silently breaking JS
  regexes (e.g. `stop` never fired). Use `\\b`; extractor asserts 0 control chars.
- **`pulse_ms` auto-stop lost** — an old broadcast receiver dropped extras. Now the
  service reads `pulse_ms` and zeroes dir/speed after the pulse.
- **Voice logs** are `.txt` (per request).
- **Xiaomi logcat suppression** — this HyperOS build hides app `Log.*` output, so
  diagnostics go through `/voice/history` instead of logcat.
- **Turn timing** — ~450 ms ≈ a clean 90° pivot (per calibration).

---

## 10. Parked / future

- **iPhone-alone control** — feasible via a native Swift app but parked; would need
  GATT/broadcast work and iOS blocks custom manufacturer-data broadcasting.
- **Pure-laptop control** — the Mac's BT chip has no working raw-HCI path; Linux + a USB
  BT dongle could broadcast directly if ever wanted.
- **Voice accuracy tuning** — trim/extend `VoskRecognizer.GRAMMAR` to match how commands
  are actually spoken; consider the larger Vosk model if accuracy needs a boost.

---

## 11. Key files

| File | Role |
|------|------|
| `jcb_web_panel.py` | UI source of truth (HTML/JS page strings) + original Mac panel |
| `jcb_advertiser/src/com/jcb/advertiser/AdvertiserService.java` | BLE streaming + web server + mic FGS |
| `jcb_advertiser/src/com/jcb/advertiser/WebServer.java` | HTTP API |
| `jcb_advertiser/src/com/jcb/advertiser/VoskRecognizer.java` | offline voice (model, grammar, streaming) |
| `jcb_advertiser/src/com/jcb/advertiser/MainActivity.java` | launcher + permissions |
| `jcb_advertiser/AndroidManifest.xml` | permissions + mic FGS type |
| `jcb_advertiser/assets/{control,calibrate,debug}.html`, `assets/model/` | UI + Vosk model |
| `jcb_advertiser/{libs,jnilibs}/` | Vosk/JNA jars + native `.so` |
| `btsnooz_decode.py` | decodes Android btsnoop ring buffer for capture analysis |
| `debug.keystore`, `jdk17/`, `android-sdk/`, `platform-tools/` | self-contained toolchain |
| `VoiceRecognizer.java.bak` | old Android-SpeechRecognizer impl (superseded by Vosk) |
