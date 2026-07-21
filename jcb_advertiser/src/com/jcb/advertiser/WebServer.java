package com.jcb.advertiser;

import android.content.Context;
import android.util.Log;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.ServerSocket;
import java.net.Socket;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;

/** Minimal multi-threaded HTTP server hosting the JCB controller UI + API. */
public class WebServer extends Thread {
    private static final String TAG = "JcbWeb";
    private final Context ctx;
    private final int port;
    private ServerSocket server;
    private volatile boolean running = true;

    // routine recorder state
    private long recStart = -1;
    private JSONArray recEvents;
    private volatile boolean playCancel = false;

    public WebServer(Context ctx, int port) { this.ctx = ctx; this.port = port; }

    public void stopServer() {
        running = false;
        try { if (server != null) server.close(); } catch (Exception e) {}
    }

    @Override
    public void run() {
        try {
            server = new ServerSocket(port);
            while (running) {
                final Socket sock = server.accept();
                new Thread(new Runnable() { public void run() { handle(sock); } }).start();
            }
        } catch (Exception e) { if (running) Log.e(TAG, "server error", e); }
    }

    private void handle(Socket sock) {
        try {
            InputStream in = sock.getInputStream();
            // read headers (until CRLF CRLF)
            ByteArrayOutputStream head = new ByteArrayOutputStream();
            int prev3 = -1, prev2 = -1, prev1 = -1, b;
            while ((b = in.read()) != -1) {
                head.write(b);
                if (prev3 == '\r' && prev2 == '\n' && prev1 == '\r' && b == '\n') break;
                prev3 = prev2; prev2 = prev1; prev1 = b;
            }
            String headerText = head.toString("UTF-8");
            String[] lines = headerText.split("\r\n");
            if (lines.length == 0) { sock.close(); return; }
            String[] reqLine = lines[0].split(" ");
            String method = reqLine.length > 0 ? reqLine[0] : "GET";
            String path = reqLine.length > 1 ? reqLine[1] : "/";
            int qi = path.indexOf('?'); if (qi >= 0) path = path.substring(0, qi);
            int contentLength = 0;
            for (String l : lines) {
                int c = l.indexOf(':');
                if (c > 0 && l.substring(0, c).trim().equalsIgnoreCase("Content-Length"))
                    contentLength = Integer.parseInt(l.substring(c + 1).trim());
            }
            byte[] body = new byte[contentLength];
            int off = 0;
            while (off < contentLength) {
                int r = in.read(body, off, contentLength - off);
                if (r < 0) break; off += r;
            }
            route(sock, method, path, new String(body, "UTF-8"));
        } catch (Exception e) {
            Log.e(TAG, "handle error", e);
        } finally {
            try { sock.close(); } catch (Exception e) {}
        }
    }

    private void route(Socket sock, String method, String path, String body) throws Exception {
        if (method.equals("GET")) {
            if (path.equals("/")) { serveAsset(sock, "control.html"); return; }
            if (path.equals("/calibrate")) { serveAsset(sock, "calibrate.html"); return; }
            if (path.equals("/debug")) { serveAsset(sock, "debug.html"); return; }
            if (path.equals("/code")) { serveAsset(sock, "code.html"); return; }
            if (path.equals("/health")) {
                boolean recent = (System.currentTimeMillis() - AdvertiserService.lastSendMs) < 8000;
                sendJson(sock, "{\"tablet\":true,\"apk_recent\":" + recent + "}"); return;
            }
            if (path.equals("/actions")) { sendJson(sock, readFile("actions.json", "[]")); return; }
            if (path.equals("/routines")) { sendJson(sock, routinesList()); return; }
            if (path.equals("/logics")) { sendJson(sock, logicsList()); return; }
            if (path.equals("/voice/poll")) { sendJson(sock, voicePoll()); return; }
            if (path.equals("/voice/history")) { sendJson(sock, voiceHistory()); return; }
            send(sock, 404, "text/plain", "not found".getBytes()); return;
        }
        // POST
        JSONObject j = body.isEmpty() ? new JSONObject() : new JSONObject(body);
        if (path.equals("/send")) {
            String payload = j.optString("payload", "");
            int pulse = j.optInt("pulse_ms", 0);
            if (AdvertiserService.INSTANCE != null) AdvertiserService.INSTANCE.advertiseHex(payload, pulse);
            routineCapture("send", payload, pulse);
            sendJson(sock, "{\"ok\":true}"); return;
        }
        if (path.equals("/stop")) {
            if (AdvertiserService.INSTANCE != null) AdvertiserService.INSTANCE.stopAll();
            routineCapture("stop", null, 0);
            sendJson(sock, "{\"ok\":true}"); return;
        }
        if (path.equals("/shutdown")) {
            sendJson(sock, "{\"ok\":true,\"bye\":true}");
            if (AdvertiserService.INSTANCE != null) AdvertiserService.INSTANCE.shutdownAll();
            return;
        }
        if (path.equals("/restart_apk")) {
            if (AdvertiserService.INSTANCE != null) AdvertiserService.INSTANCE.stopAll();
            sendJson(sock, "{\"ok\":true}"); return;
        }
        if (path.equals("/actions")) { writeFile("actions.json", body); sendJson(sock, "{\"ok\":true}"); return; }
        if (path.equals("/routine/start")) { recStart = System.currentTimeMillis(); recEvents = new JSONArray(); sendJson(sock, "{\"ok\":true}"); return; }
        if (path.equals("/routine/stop")) { sendJson(sock, routineStop(j.optString("name", ""))); return; }
        if (path.equals("/routine/play")) { sendJson(sock, routinePlay(j.optString("name", ""))); return; }
        if (path.equals("/routine/cancel")) { playCancel = true; if (AdvertiserService.INSTANCE != null) AdvertiserService.INSTANCE.stopAll(); sendJson(sock, "{\"ok\":true}"); return; }
        if (path.equals("/routine/delete")) { routineDelete(j.optString("name", "")); sendJson(sock, "{\"ok\":true}"); return; }
        if (path.equals("/logic/save")) { sendJson(sock, logicSave(j.optString("name", ""), j.optJSONArray("blocks"))); return; }
        if (path.equals("/logic/delete")) { sendJson(sock, logicDelete(j.optString("name", ""))); return; }
        if (path.equals("/voice/start")) {
            if (AdvertiserService.INSTANCE != null && AdvertiserService.INSTANCE.voice != null) { AdvertiserService.INSTANCE.voice.start(); sendJson(sock, "{\"ok\":true,\"native\":true}"); }
            else sendJson(sock, "{\"ok\":false}");
            return;
        }
        if (path.equals("/voice/stop")) {
            if (AdvertiserService.INSTANCE != null && AdvertiserService.INSTANCE.voice != null) AdvertiserService.INSTANCE.voice.stop();
            sendJson(sock, "{\"ok\":true}"); return;
        }
        if (path.equals("/voicelog/start")) { sendJson(sock, "{\"path\":\"" + voicelogStart() + "\"}"); return; }
        if (path.equals("/voicelog/stop")) { sendJson(sock, "{\"path\":\"" + voicelogStop() + "\"}"); return; }
        if (path.equals("/voicelog")) { voicelogWrite(j.optString("line", "")); sendJson(sock, "{\"ok\":true}"); return; }
        send(sock, 404, "text/plain", "not found".getBytes());
    }

    // ---- routine recorder ----
    private void routineCapture(String kind, String payload, int pulse) {
        if (recStart < 0 || recEvents == null) return;
        try {
            JSONObject e = new JSONObject();
            e.put("t", (System.currentTimeMillis() - recStart) / 1000.0);
            e.put("kind", kind);
            if (payload != null) e.put("payload", payload);
            e.put("pulse_ms", pulse);
            recEvents.put(e);
        } catch (Exception ex) {}
    }
    private String routineStop(String name) {
        if (recEvents == null) return "{\"ok\":false,\"error\":\"not recording\"}";
        JSONArray ev = recEvents; recEvents = null; recStart = -1;
        name = name.trim().toLowerCase();
        if (name.isEmpty()) return "{\"ok\":false,\"error\":\"no name\"}";
        try {
            JSONObject all = new JSONObject(readFile("routines.json", "{}"));
            all.put(name, ev);
            writeFile("routines.json", all.toString());
            return "{\"ok\":true,\"name\":\"" + name + "\",\"events\":" + ev.length() + "}";
        } catch (Exception e) { return "{\"ok\":false,\"error\":\"save\"}"; }
    }
    private String routinePlay(String name) {
        try {
            JSONObject all = new JSONObject(readFile("routines.json", "{}"));
            final JSONArray ev = all.optJSONArray(name.trim().toLowerCase());
            if (ev == null) return "{\"ok\":false,\"error\":\"not found\"}";
            playCancel = false;
            new Thread(new Runnable() { public void run() {
                long t0 = System.currentTimeMillis();
                for (int i = 0; i < ev.length(); i++) {
                    JSONObject e = ev.optJSONObject(i);
                    double t = e.optDouble("t", 0);
                    while (!playCancel && (System.currentTimeMillis() - t0) < t * 1000) {
                        try { Thread.sleep(10); } catch (Exception ex) {}
                    }
                    if (playCancel) break;
                    if ("stop".equals(e.optString("kind")) && AdvertiserService.INSTANCE != null)
                        AdvertiserService.INSTANCE.stopAll();
                    else if (AdvertiserService.INSTANCE != null)
                        AdvertiserService.INSTANCE.advertiseHex(e.optString("payload"), e.optInt("pulse_ms", 0));
                }
                if (!playCancel && AdvertiserService.INSTANCE != null) AdvertiserService.INSTANCE.stopAll();
            }}).start();
            return "{\"ok\":true,\"events\":" + ev.length() + "}";
        } catch (Exception e) { return "{\"ok\":false,\"error\":\"play\"}"; }
    }
    private void routineDelete(String name) {
        try { JSONObject all = new JSONObject(readFile("routines.json", "{}"));
            all.remove(name.trim().toLowerCase()); writeFile("routines.json", all.toString());
        } catch (Exception e) {}
    }
    private String routinesList() {
        try {
            JSONObject all = new JSONObject(readFile("routines.json", "{}"));
            JSONArray names = new JSONArray(); JSONObject counts = new JSONObject();
            java.util.Iterator<String> it = all.keys();
            List<String> ks = new ArrayList<>(); while (it.hasNext()) ks.add(it.next());
            java.util.Collections.sort(ks);
            for (String k : ks) { names.put(k); counts.put(k, all.optJSONArray(k).length()); }
            JSONObject o = new JSONObject(); o.put("names", names); o.put("counts", counts);
            return o.toString();
        } catch (Exception e) { return "{\"names\":[],\"counts\":{}}"; }
    }

    // ---- code-panel logics (named drag-and-drop block programs) ----
    private String logicsList() {
        try {
            JSONObject all = new JSONObject(readFile("logics.json", "{}"));
            JSONArray names = new JSONArray();
            java.util.Iterator<String> it = all.keys();
            List<String> ks = new ArrayList<>(); while (it.hasNext()) ks.add(it.next());
            java.util.Collections.sort(ks);
            for (String k : ks) names.put(k);
            JSONObject o = new JSONObject(); o.put("names", names); o.put("logics", all);
            return o.toString();
        } catch (Exception e) { return "{\"names\":[],\"logics\":{}}"; }
    }
    private String logicSave(String name, JSONArray blocks) {
        name = name == null ? "" : name.trim();
        if (name.isEmpty()) return "{\"ok\":false,\"error\":\"no name\"}";
        try {
            JSONObject all = new JSONObject(readFile("logics.json", "{}"));
            all.put(name, blocks == null ? new JSONArray() : blocks);
            writeFile("logics.json", all.toString());
            return "{\"ok\":true}";
        } catch (Exception e) { return "{\"ok\":false}"; }
    }
    private String logicDelete(String name) {
        try {
            JSONObject all = new JSONObject(readFile("logics.json", "{}"));
            all.remove(name == null ? "" : name.trim());
            writeFile("logics.json", all.toString());
            return "{\"ok\":true}";
        } catch (Exception e) { return "{\"ok\":false}"; }
    }

    // ---- native voice: drain the transcript queue for the page ----
    private String voicePoll() {
        JSONArray arr = new JSONArray();
        if (AdvertiserService.INSTANCE != null && AdvertiserService.INSTANCE.voice != null) {
            String ev;
            while ((ev = AdvertiserService.INSTANCE.voice.queue.poll()) != null) {
                int sep = ev.indexOf('|');
                if (sep < 0) continue;
                try {
                    JSONObject o = new JSONObject();
                    o.put("kind", ev.substring(0, sep));
                    o.put("text", ev.substring(sep + 1));
                    arr.put(o);
                } catch (Exception e) {}
            }
        }
        return arr.toString();
    }

    private String voiceHistory() {
        JSONArray arr = new JSONArray();
        if (AdvertiserService.INSTANCE != null && AdvertiserService.INSTANCE.voice != null) {
            java.util.List<String> h = AdvertiserService.INSTANCE.voice.history;
            synchronized (h) { for (String s : h) arr.put(s); }
        }
        return arr.toString();
    }

    // ---- voice logging ----
    private String voiceLogPath = null;
    private String voicelogStart() {
        File dir = new File(ctx.getFilesDir(), "voice_logs"); dir.mkdirs();
        String fn = "session_" + System.currentTimeMillis() + ".txt";
        voiceLogPath = new File(dir, fn).getAbsolutePath();
        appendRaw(voiceLogPath, "=== Voice session started ===\n");
        return voiceLogPath;
    }
    private void voicelogWrite(String line) { if (voiceLogPath == null) voicelogStart(); appendRaw(voiceLogPath, line + "\n"); }
    private String voicelogStop() { String p = voiceLogPath; if (p != null) appendRaw(p, "=== ended ===\n"); voiceLogPath = null; return p == null ? "" : p; }
    private void appendRaw(String path, String s) {
        try (FileOutputStream f = new FileOutputStream(path, true)) { f.write(s.getBytes("UTF-8")); } catch (Exception e) {}
    }

    // ---- file storage ----
    private String readFile(String name, String dflt) {
        try {
            File f = new File(ctx.getFilesDir(), name);
            if (!f.exists()) return dflt;
            InputStream in = new java.io.FileInputStream(f);
            ByteArrayOutputStream o = new ByteArrayOutputStream(); byte[] buf = new byte[4096]; int r;
            while ((r = in.read(buf)) > 0) o.write(buf, 0, r); in.close();
            return o.toString("UTF-8");
        } catch (Exception e) { return dflt; }
    }
    private void writeFile(String name, String content) {
        try (FileOutputStream f = new FileOutputStream(new File(ctx.getFilesDir(), name))) {
            f.write(content.getBytes("UTF-8"));
        } catch (Exception e) {}
    }

    // ---- HTTP responses ----
    private void serveAsset(Socket sock, String asset) throws Exception {
        InputStream in = ctx.getAssets().open(asset);
        ByteArrayOutputStream o = new ByteArrayOutputStream(); byte[] buf = new byte[8192]; int r;
        while ((r = in.read(buf)) > 0) o.write(buf, 0, r); in.close();
        send(sock, 200, "text/html; charset=utf-8", o.toByteArray());
    }
    private void sendJson(Socket sock, String json) throws Exception {
        send(sock, 200, "application/json", json.getBytes("UTF-8"));
    }
    private void send(Socket sock, int code, String type, byte[] body) throws Exception {
        OutputStream out = sock.getOutputStream();
        String status = code == 200 ? "OK" : (code == 404 ? "Not Found" : "Error");
        StringBuilder h = new StringBuilder();
        h.append("HTTP/1.1 ").append(code).append(' ').append(status).append("\r\n");
        h.append("Content-Type: ").append(type).append("\r\n");
        h.append("Content-Length: ").append(body.length).append("\r\n");
        h.append("Cache-Control: no-store\r\n");
        h.append("Connection: close\r\n\r\n");
        out.write(h.toString().getBytes("UTF-8"));
        out.write(body);
        out.flush();
    }
}
