package com.deye.tvdash;

import android.service.dreams.DreamService;

/** Optional screensaver with the dashboard (not set by default). The WebView lives only while dreaming. */
public class DashDream extends DreamService {
    private Dash dash;

    @Override public void onAttachedToWindow() {
        super.onAttachedToWindow();
        setInteractive(false);
        setFullscreen(true);
        setScreenBright(true);
    }

    @Override public void onDreamingStarted() {
        super.onDreamingStarted();
        dash = new Dash(this, false);
        setContentView(dash.web);
        dash.start();
    }

    @Override public void onDreamingStopped() {
        if (dash != null) { dash.stop(); dash = null; }
        super.onDreamingStopped();
    }

    @Override public void onDetachedFromWindow() {
        if (dash != null) { dash.stop(); dash = null; }
        super.onDetachedFromWindow();
    }
}
