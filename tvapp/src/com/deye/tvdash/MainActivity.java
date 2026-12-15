package com.deye.tvdash;

import android.app.Activity;
import android.content.ComponentCallbacks2;
import android.content.Intent;
import android.os.Bundle;
import android.view.WindowManager;

/** Opens the dashboard full screen. Leaving it (Home/Back) ends the activity and frees the WebView,
 *  so nothing stays in memory behind the home screen. Extra "tab" = energy|details|church. */
public class MainActivity extends Activity {
    private Dash dash;

    @Override protected void onCreate(Bundle b) {
        super.onCreate(b);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        dash = new Dash(this, true);  // the remote's ◀ ▶ switch tabs
        dash.setTab(getIntent().getStringExtra("tab"));
        setContentView(dash.web);
        dash.web.requestFocus();
    }

    @Override protected void onNewIntent(Intent i) {
        super.onNewIntent(i);
        if (dash != null) { dash.setTab(i.getStringExtra("tab")); dash.start(); }
    }

    @Override protected void onResume() { super.onResume(); if (dash != null) dash.start(); }

    @Override protected void onStop() {
        super.onStop();
        if (!isChangingConfigurations()) finish();  // not kept in the background
    }

    @Override protected void onDestroy() {
        if (dash != null) { dash.stop(); dash = null; }
        super.onDestroy();
        // A WebView process keeps ~140 MB even when idle; on a 2 GB TV give it all back at once.
        if (isFinishing()) new android.os.Handler(android.os.Looper.getMainLooper())
            .postDelayed(new Runnable() { public void run() { android.os.Process.killProcess(android.os.Process.myPid()); } }, 400);
    }

    @Override public void onTrimMemory(int level) {
        super.onTrimMemory(level);
        if (dash != null && level >= ComponentCallbacks2.TRIM_MEMORY_RUNNING_LOW) dash.web.clearCache(true);
    }
}
