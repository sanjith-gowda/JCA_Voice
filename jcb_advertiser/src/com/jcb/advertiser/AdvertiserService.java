package com.jcb.advertiser;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.Service;
import android.bluetooth.BluetoothAdapter;
import android.bluetooth.BluetoothManager;
import android.bluetooth.le.AdvertiseData;
import android.bluetooth.le.AdvertisingSet;
import android.bluetooth.le.AdvertisingSetCallback;
import android.bluetooth.le.AdvertisingSetParameters;
import android.bluetooth.le.BluetoothLeAdvertiser;
import android.content.Intent;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.util.Log;

/**
 * Foreground service that (a) does the JCB BLE advertising and (b) hosts the
 * embedded web server so the whole controller runs on the tablet with no Mac.
 * Advertising is driven directly via advertiseHex()/stopAll() (called from the
 * web server), not via broadcasts.
 */
public class AdvertiserService extends Service {
    private static final String TAG = "JcbAdvertiser";
    private static final String CHANNEL_ID = "jcb_advertiser_channel";
    private static final int NOTIF_ID = 1;

    public static AdvertiserService INSTANCE;
    public static volatile long lastSendMs = 0;   // for /health
    public VoskRecognizer voice;

    private BluetoothLeAdvertiser advertiser;
    private AdvertisingSet currentSet;
    private AdvertisingSetCallback setCallback;
    private Handler handler;
    private Runnable ticker, neutralizer;
    private byte[] streamPayload;
    private int intervalMs = 100;
    private int pulseMs = 0;
    private boolean stream = true;

    private WebServer webServer;

    @Override
    public IBinder onBind(Intent intent) { return null; }

    @Override
    public void onCreate() {
        super.onCreate();
        INSTANCE = this;
        handler = new Handler(Looper.getMainLooper());
        voice = new VoskRecognizer(this);
        ensureForeground();
        // start the embedded web server
        try {
            webServer = new WebServer(this, 8765);
            webServer.start();
            Log.i(TAG, "Web server started on 8765");
        } catch (Exception e) {
            Log.e(TAG, "web server failed", e);
        }
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        ensureForeground();
        return START_STICKY;
    }

    @Override
    public void onDestroy() {
        if (webServer != null) webServer.stopServer();
        fullStopAdvertising();
        INSTANCE = null;
        super.onDestroy();
    }

    /** Full shut down: stop mic, BLE, web server, and the service itself. */
    public void shutdownAll() {
        try { if (voice != null) voice.stop(); } catch (Exception e) {}
        try { fullStopAdvertising(); } catch (Exception e) {}
        // give the HTTP response a moment to flush, then tear everything down
        handler.postDelayed(new Runnable() { public void run() {
            try { if (webServer != null) webServer.stopServer(); } catch (Exception e) {}
            try {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N)
                    stopForeground(Service.STOP_FOREGROUND_REMOVE);
                else stopForeground(true);
            } catch (Exception e) {}
            INSTANCE = null;
            stopSelf();
            // Fully exit the process so no cached process, BLE, or mic lingers.
            handler.postDelayed(new Runnable() { public void run() {
                android.os.Process.killProcess(android.os.Process.myPid());
            }}, 200);
        }}, 400);
    }

    private void ensureForeground() {
        NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            nm.createNotificationChannel(new NotificationChannel(
                    CHANNEL_ID, "JCB Controller", NotificationManager.IMPORTANCE_MIN));
        }
        Notification n = new Notification.Builder(this, CHANNEL_ID)
                .setContentTitle("JCB Controller running")
                .setContentText("Open Chrome to http://localhost:8765")
                .setSmallIcon(android.R.drawable.stat_sys_data_bluetooth)
                .build();
        // Declare the microphone type so the service may record audio even while
        // Chrome (the web UI) is the foreground app; otherwise the OS mutes the mic.
        if (Build.VERSION.SDK_INT >= 30) {
            int type = android.content.pm.ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE
                     | android.content.pm.ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE;
            startForeground(NOTIF_ID, n, type);
        } else {
            startForeground(NOTIF_ID, n);
        }
    }

    // ---- Public control API (called from the web server) ----
    public void advertiseHex(final String hex, final int reqPulseMs) {
        final byte[] payload = hexToBytes(hex);
        lastSendMs = System.currentTimeMillis();
        handler.post(new Runnable() { public void run() { startAdvertise(payload, reqPulseMs); } });
    }

    public void stopAll() {
        handler.post(new Runnable() { public void run() { stopEverything(); } });
    }

    // ---- BLE advertising (runs on main thread) ----
    // ONE persistent advertising set for the whole app life. Each command just
    // updates its data — we never start/stop a set per command, which is what
    // leaked advertisers (async stop racing async start) and jammed the radio.
    private boolean starting = false;

    private void ensureRunnables() {
        if (ticker != null) return;
        neutralizer = new Runnable() {
            public void run() {
                if (streamPayload != null && streamPayload.length == 19) {
                    streamPayload[8] = 0x00; streamPayload[10] = 0x00; streamPayload[11] = 0x00;
                    streamPayload[18] = checksum(streamPayload);
                    if (currentSet != null) {
                        try { currentSet.setAdvertisingData(buildData(streamPayload)); } catch (Exception e) {}
                    }
                }
            }
        };
        ticker = new Runnable() {
            public void run() {
                if (currentSet == null || streamPayload == null) return;
                streamPayload[14] = (byte) ((streamPayload[14] + 1) & 0xFF);
                streamPayload[18] = checksum(streamPayload);
                try { currentSet.setAdvertisingData(buildData(streamPayload)); } catch (Exception e) {}
                if (stream) handler.postDelayed(this, intervalMs);
            }
        };
    }

    private void startAdvertise(byte[] payload, int reqPulseMs) {
        BluetoothManager btm = (BluetoothManager) getSystemService(BLUETOOTH_SERVICE);
        BluetoothAdapter adapter = btm == null ? null : btm.getAdapter();
        if (adapter == null || !adapter.isEnabled()) { Log.e(TAG, "BT off"); return; }

        ensureRunnables();
        streamPayload = payload;
        pulseMs = reqPulseMs;
        stream = streamPayload.length == 19;

        // cancel pending timers but KEEP the advertising set alive
        handler.removeCallbacks(ticker);
        handler.removeCallbacks(neutralizer);

        if (currentSet != null) {                     // reuse: just push new data
            try { currentSet.setAdvertisingData(buildData(streamPayload)); } catch (Exception e) {}
            if (stream) handler.postDelayed(ticker, intervalMs);
            if (pulseMs > 0) handler.postDelayed(neutralizer, pulseMs);
            return;
        }
        if (starting) return;                          // a start is already in flight

        starting = true;
        advertiser = adapter.getBluetoothLeAdvertiser();
        if (advertiser == null) { starting = false; Log.e(TAG, "no advertiser"); return; }
        AdvertisingSetParameters params = new AdvertisingSetParameters.Builder()
                .setLegacyMode(true).setConnectable(false).setScannable(false)
                .setInterval(AdvertisingSetParameters.INTERVAL_MIN)
                .setTxPowerLevel(AdvertisingSetParameters.TX_POWER_HIGH).build();
        setCallback = new AdvertisingSetCallback() {
            public void onAdvertisingSetStarted(AdvertisingSet set, int txPower, int status) {
                starting = false;
                if (status == AdvertisingSetCallback.ADVERTISE_SUCCESS) {
                    currentSet = set;
                    try { set.setAdvertisingData(buildData(streamPayload)); } catch (Exception e) {}
                    if (stream) handler.postDelayed(ticker, intervalMs);
                    if (pulseMs > 0) handler.postDelayed(neutralizer, pulseMs);
                } else {
                    Log.e(TAG, "advertise start failed status=" + status);
                }
            }
            public void onAdvertisingSetStopped(AdvertisingSet set) { currentSet = null; }
        };
        try { advertiser.startAdvertisingSet(params, buildData(streamPayload), null, null, null, setCallback); }
        catch (Exception e) { starting = false; Log.e(TAG, "startAdvertisingSet failed", e); }
    }

    // /stop: keep the single set alive but advertise a neutral, silent, stopped
    // frame. No start/stop churn -> no leaked advertisers.
    private void stopEverything() {
        ensureRunnables();
        if (handler != null) {
            handler.removeCallbacks(ticker);
            handler.removeCallbacks(neutralizer);
        }
        // neutral idle: dir=0, sound off, speed 0
        byte[] n = hexToBytes("0c07e925b5653130" + "00" + "04" + "00" + "00" + "3c00" + "00" + "000000" + "00");
        n[18] = checksum(n);
        streamPayload = n; stream = true; pulseMs = 0;
        if (currentSet != null) {
            try { currentSet.setAdvertisingData(buildData(streamPayload)); } catch (Exception e) {}
            handler.postDelayed(ticker, intervalMs);
        }
    }

    // Full teardown of the radio — only for shutdown / service destroy.
    private void fullStopAdvertising() {
        if (handler != null && ticker != null) {
            handler.removeCallbacks(ticker);
            handler.removeCallbacks(neutralizer);
        }
        if (advertiser != null && setCallback != null) {
            try { advertiser.stopAdvertisingSet(setCallback); } catch (Exception e) {}
        }
        currentSet = null; starting = false;
    }

    private AdvertiseData buildData(byte[] payload) {
        return new AdvertiseData.Builder()
                .setIncludeDeviceName(false).setIncludeTxPowerLevel(false)
                .addManufacturerData(0, payload).build();
    }

    private static byte checksum(byte[] p) {
        int x = 0; for (int i = 0; i < 18; i++) x ^= (p[i] & 0xFF); x ^= 0xE9; return (byte) (x & 0xFF);
    }
    private static byte[] hexToBytes(String hex) {
        int len = hex.length(); byte[] out = new byte[len / 2];
        for (int i = 0; i < len; i += 2)
            out[i / 2] = (byte) ((Character.digit(hex.charAt(i), 16) << 4) + Character.digit(hex.charAt(i + 1), 16));
        return out;
    }
}
