package com.jcb.advertiser;

import android.content.Context;
import android.os.Handler;
import android.os.Looper;
import android.util.Log;

import android.content.res.AssetManager;

import org.json.JSONObject;
import org.vosk.LogLevel;
import org.vosk.LibVosk;
import org.vosk.Model;
import org.vosk.Recognizer;
import org.vosk.android.RecognitionListener;
import org.vosk.android.SpeechService;

import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.util.ArrayList;
import java.util.concurrent.ConcurrentLinkedQueue;

/**
 * Offline speech recognition using Vosk. Bundles its own English acoustic model
 * (assets/model) and records audio directly via AudioRecord, so it does NOT depend
 * on the device's (broken / oemminimal) Google speech stack. It streams live partial
 * results continuously — no session restarts, no ERROR_RECOGNIZER_BUSY, no beep.
 *
 * Public surface matches the old VoiceRecognizer so WebServer / AdvertiserService
 * don't need to change: {@link #queue}, {@link #history}, {@link #start}, {@link #stop}.
 */
public class VoskRecognizer {
    private static final String TAG = "JcbVosk";
    private static final float SAMPLE_RATE = 16000.0f;

    private final Context ctx;
    private final Handler main;

    private Model model;
    private SpeechService speech;
    private volatile boolean active = false;   // user wants to listen
    private volatile boolean loading = false;  // model unpack in progress
    private String lastPartial = "";

    public final ConcurrentLinkedQueue<String> queue = new ConcurrentLinkedQueue<>();
    public final java.util.List<String> history =
            java.util.Collections.synchronizedList(new ArrayList<String>());

    private static long t0 = System.currentTimeMillis();
    private static long now() { return System.currentTimeMillis() - t0; }
    private void hist(String s) { history.add(now() + " " + s); while (history.size() > 250) history.remove(0); }

    public VoskRecognizer(Context ctx) {
        this.ctx = ctx;
        this.main = new Handler(Looper.getMainLooper());
        try { LibVosk.setLogLevel(LogLevel.WARNINGS); } catch (Throwable t) {}
    }

    private void push(String kind, String text) {
        queue.add(kind + "|" + text);
        while (queue.size() > 60) queue.poll();
    }

    /** Begin listening. Unpacks the model on first use, then streams continuously. */
    public void start() { main.post(new Runnable() { public void run() {
        active = true;
        if (speech != null) { hist("resume"); return; }   // already running
        if (model != null) { beginListening(); return; }
        if (loading) return;
        loading = true;
        hist("unpack model…");
        push("info", "loading voice model…");
        // Copy assets/model -> filesDir/model (once) and build a Model, off the main thread.
        new Thread(new Runnable() { public void run() {
            try {
                final File dir = new File(ctx.getFilesDir(), "vosk-model");
                File done = new File(dir, ".ready");
                if (!done.exists()) {
                    hist("copying model assets…");
                    copyAssetDir("model", dir);
                    new FileOutputStream(done).close();
                }
                final Model m = new Model(dir.getAbsolutePath());
                main.post(new Runnable() { public void run() {
                    model = m; loading = false; hist("model ready");
                    if (active) beginListening();
                }});
            } catch (final Throwable e) {
                Log.e(TAG, "model load failed", e);
                main.post(new Runnable() { public void run() {
                    loading = false;
                    hist("model FAIL " + e.getMessage());
                    push("info", "voice model failed to load");
                }});
            }
        }}).start();
    }}); }

    /** Recursively copy an assets subtree to a filesystem dir. */
    private void copyAssetDir(String assetPath, File outDir) throws Exception {
        AssetManager am = ctx.getAssets();
        String[] items = am.list(assetPath);
        if (items == null || items.length == 0) {   // it's a file
            outDir.getParentFile().mkdirs();
            InputStream in = am.open(assetPath);
            OutputStream out = new FileOutputStream(outDir);
            byte[] buf = new byte[65536]; int n;
            while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
            out.close(); in.close();
            return;
        }
        outDir.mkdirs();
        for (String it : items) copyAssetDir(assetPath + "/" + it, new File(outDir, it));
    }

    public void stop() { main.post(new Runnable() { public void run() {
        active = false;
        if (speech != null) {
            try { speech.stop(); } catch (Exception e) {}
            try { speech.shutdown(); } catch (Exception e) {}
            speech = null;
        }
        lastPartial = "";
        hist("stopped");
    }}); }

    // Constrain recognition to the command vocabulary so accuracy is high (the
    // engine can only output these words). "[unk]" lets it reject noise/other speech.
    private static final String GRAMMAR =
        "[\"hi jcb\",\"hey jcb\",\"hello jcb\",\"okay jcb\",\"bye jcb\",\"jcb\"," +
        "\"forward\",\"ahead\",\"go forward\",\"back\",\"backward\",\"reverse\",\"go back\"," +
        "\"stop\",\"halt\",\"wait\",\"freeze\",\"full stop\",\"stop everything\"," +
        "\"left\",\"right\",\"turn left\",\"turn right\",\"take left\",\"take right\"," +
        "\"turn\",\"take\",\"spin\",\"spin left\",\"spin right\",\"straight\",\"straighten\"," +
        "\"body left\",\"body right\",\"tilt left\",\"tilt right\",\"body\",\"tilt\",\"cabin\",\"turret\"," +
        "\"arm up\",\"arm down\",\"lift\",\"boom up\",\"boom down\",\"up\",\"down\"," +
        "\"faster\",\"slower\",\"fast\",\"slow\"," +
        "\"mute\",\"unmute\",\"sound on\",\"sound off\",\"quiet\",\"engine on\",\"start engine\",\"crank\"," +
        "\"record\",\"routine\",\"save routine\",\"stop recording\",\"run\",\"play\",\"again\",\"repeat\",\"more\",\"bit more\"," +
        "\"one\",\"two\",\"three\",\"four\",\"five\",\"six\",\"seven\",\"eight\",\"nine\",\"ten\"," +
        "\"second\",\"seconds\",\"degree\",\"degrees\",\"and\",\"then\",\"a\",\"the\",\"for\"," +
        "\"[unk]\"]";

    // Base command grammar + words from saved code-panel logic names, so voice
    // "run <name>" can actually be recognized. Read fresh each time we start.
    private String buildGrammar() {
        try {
            org.json.JSONArray arr = new org.json.JSONArray(GRAMMAR);
            File f = new File(ctx.getFilesDir(), "logics.json");
            if (f.exists()) {
                java.io.FileInputStream in = new java.io.FileInputStream(f);
                java.io.ByteArrayOutputStream bo = new java.io.ByteArrayOutputStream();
                byte[] buf = new byte[8192]; int n;
                while ((n = in.read(buf)) > 0) bo.write(buf, 0, n);
                in.close();
                org.json.JSONObject o = new org.json.JSONObject(bo.toString("UTF-8"));
                java.util.Set<String> words = new java.util.HashSet<String>();
                java.util.Iterator<String> it = o.keys();
                while (it.hasNext()) {
                    for (String w : it.next().toLowerCase().split("[^a-z0-9]+"))
                        if (w.length() > 0) words.add(w);
                }
                for (String w : words) arr.put(w);
            }
            return arr.toString();
        } catch (Throwable t) { return GRAMMAR; }
    }

    private void beginListening() {
        try {
            Recognizer rec = new Recognizer(model, SAMPLE_RATE, buildGrammar());
            speech = new SpeechService(rec, SAMPLE_RATE);
            speech.startListening(listener);
            hist("listening");
            push("info", "voice ready");
        } catch (Exception e) {
            Log.e(TAG, "beginListening", e);
            hist("start FAIL " + e.getMessage());
            push("info", "microphone failed");
        }
    }

    private final RecognitionListener listener = new RecognitionListener() {
        public void onPartialResult(String json) {
            String p = field(json, "partial");
            if (p != null && !p.isEmpty() && !p.equals(lastPartial)) {
                lastPartial = p;
                hist("PARTIAL=" + p);
                push("partial", p);
            }
        }
        public void onResult(String json) {
            String t = field(json, "text");
            lastPartial = "";
            if (t != null && !t.isEmpty()) { hist("FINAL=" + t); push("final", t); }
        }
        public void onFinalResult(String json) {
            String t = field(json, "text");
            lastPartial = "";
            if (t != null && !t.isEmpty()) { hist("FINAL=" + t); push("final", t); }
        }
        public void onError(Exception e) { Log.e(TAG, "vosk error", e); hist("ERROR " + e.getMessage()); }
        public void onTimeout() { /* continuous mode auto-continues */ }
    };

    private static String field(String json, String key) {
        if (json == null) return null;
        try { return new JSONObject(json).optString(key, ""); } catch (Exception e) { return null; }
    }
}
