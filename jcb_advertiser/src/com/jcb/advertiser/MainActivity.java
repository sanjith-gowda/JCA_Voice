package com.jcb.advertiser;

import android.Manifest;
import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.view.Gravity;
import android.view.View;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.TextView;

public class MainActivity extends Activity {
    private static final String URL = "http://localhost:8765/";

    @Override
    protected void onCreate(Bundle b) {
        super.onCreate(b);

        // simple UI: title + big "Open Controller" button
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setGravity(Gravity.CENTER);
        root.setPadding(48, 48, 48, 48);
        root.setBackgroundColor(0xFF0F1115);

        TextView t = new TextView(this);
        t.setText("JCB Controller\n\nServer running on this tablet.\nOpens in Chrome for full voice control.");
        t.setTextColor(0xFFE8EAED);
        t.setTextSize(18);
        t.setGravity(Gravity.CENTER);
        root.addView(t);

        Button open = new Button(this);
        open.setText("▶  Open JCB Controller");
        open.setTextSize(18);
        open.setPadding(40, 40, 40, 40);
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        lp.topMargin = 60;
        open.setLayoutParams(lp);
        open.setOnClickListener(new View.OnClickListener() {
            public void onClick(View v) { openController(); }
        });
        root.addView(open);
        setContentView(root);

        requestPermsThenStart();
    }

    private void requestPermsThenStart() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            String[] perms = {Manifest.permission.BLUETOOTH_ADVERTISE, Manifest.permission.BLUETOOTH_CONNECT};
            boolean need = false;
            for (String p : perms) if (checkSelfPermission(p) != PackageManager.PERMISSION_GRANTED) need = true;
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU
                    && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) need = true;
            if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) need = true;
            if (need) {
                requestPermissions(new String[]{
                        Manifest.permission.BLUETOOTH_ADVERTISE, Manifest.permission.BLUETOOTH_CONNECT,
                        Manifest.permission.POST_NOTIFICATIONS, Manifest.permission.RECORD_AUDIO}, 1);
                return;
            }
        } else if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO}, 1);
            return;
        }
        startServiceAndOpen();
    }

    @Override
    public void onRequestPermissionsResult(int req, String[] p, int[] r) {
        startServiceAndOpen();
    }

    private void startServiceAndOpen() {
        Intent svc = new Intent(this, AdvertiserService.class);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) startForegroundService(svc);
        else startService(svc);
        // give the server a moment, then open Chrome
        new android.os.Handler().postDelayed(new Runnable() {
            public void run() { openController(); }
        }, 800);
    }

    private void openController() {
        Intent i = new Intent(Intent.ACTION_VIEW, Uri.parse(URL));
        i.setPackage("com.android.chrome");
        try { startActivity(i); }
        catch (ActivityNotFoundException e) {
            i.setPackage(null);
            try { startActivity(i); } catch (Exception e2) {}
        }
    }
}
