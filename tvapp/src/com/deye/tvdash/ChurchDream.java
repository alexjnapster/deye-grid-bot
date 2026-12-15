package com.deye.tvdash;

import android.graphics.Color;
import android.graphics.Typeface;
import android.net.Uri;
import android.os.Handler;
import android.os.Looper;
import android.service.dreams.DreamService;
import android.text.format.DateFormat;
import android.view.Gravity;
import android.view.View;
import android.webkit.*;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.TextView;
import java.util.Date;

/** Screensaver: the Dnipro congregation's Church UA kiosk page (churches.tools/checkin/dnipro), full screen.
 *  Display only: any key wakes the TV back to Home. The page drifts a few pixels every few minutes so nothing
 *  stays burnt in one place; without internet a calm clock with the church's name shows instead and the page is
 *  tried again every minute. The WebView exists only while the screensaver runs. */
public class ChurchDream extends DreamService {
    static final String KIOSK = "https://churches.tools/checkin/dnipro";
    private final Handler h = new Handler(Looper.getMainLooper());
    private FrameLayout root;
    private WebView web;
    private LinearLayout offline;
    private TextView clock;
    private boolean failed;
    private int step;

    @Override public void onAttachedToWindow() {
        super.onAttachedToWindow();
        setInteractive(false);
        setFullscreen(true);
        setScreenBright(true);
    }

    @Override public void onDreamingStarted() {
        super.onDreamingStarted();
        root = new FrameLayout(this);
        root.setBackgroundColor(Color.BLACK);
        offline = new LinearLayout(this);
        offline.setOrientation(LinearLayout.VERTICAL);
        offline.setGravity(Gravity.CENTER);
        clock = new TextView(this);
        clock.setTextColor(0xF2FFFFFF); clock.setTextSize(96); clock.setTypeface(Typeface.create("sans-serif-light", Typeface.NORMAL));
        clock.setGravity(Gravity.CENTER);
        TextView name = new TextView(this);
        name.setText("Церква Христова м.Дніпро"); name.setTextColor(0x99FFFFFF); name.setTextSize(22); name.setGravity(Gravity.CENTER);
        offline.addView(clock); offline.addView(name);
        offline.setVisibility(View.GONE);
        root.addView(offline, new FrameLayout.LayoutParams(-1, -1));
        setContentView(root);
        load();
        h.postDelayed(drift, 180000);
        h.post(tick);
    }

    @SuppressWarnings("SetJavaScriptEnabled")
    private void load() {
        if (root == null) return;
        if (web == null) {
            try { web = new WebView(this); } catch (RuntimeException e) { showOffline(); return; }
            WebSettings s = web.getSettings();
            s.setJavaScriptEnabled(true); s.setDomStorageEnabled(true);
            s.setAllowFileAccess(false); s.setAllowContentAccess(false);
            s.setMediaPlaybackRequiresUserGesture(true); s.setGeolocationEnabled(false);
            CookieManager.getInstance().setAcceptThirdPartyCookies(web, false);
            web.setBackgroundColor(Color.BLACK);
            web.setFocusable(false);
            web.setWebViewClient(new WebViewClient() {
                @Override public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) {
                    Uri u = r.getUrl(); return !("https".equals(u.getScheme()) && "churches.tools".equals(u.getHost()));
                }
                @Override public void onPageFinished(WebView v, String url) {
                    if (failed || web == null) return;
                    offline.setVisibility(View.GONE); web.setVisibility(View.VISIBLE);
                }
                @Override public void onReceivedError(WebView v, WebResourceRequest r, WebResourceError e) {
                    if (r.isForMainFrame()) showOffline();
                }
                @Override public boolean onRenderProcessGone(WebView v, RenderProcessGoneDetail d) {
                    stopWeb(); showOffline(); return true;
                }
            });
            root.addView(web, 0, new FrameLayout.LayoutParams(-1, -1));
        }
        failed = false;
        web.loadUrl(KIOSK);
    }

    private void showOffline() {
        failed = true;
        if (web != null) web.setVisibility(View.INVISIBLE);
        offline.setVisibility(View.VISIBLE);
        h.removeCallbacks(retry); h.postDelayed(retry, 60000);
    }
    private final Runnable retry = new Runnable() { public void run() { load(); } };

    /** Every 3 minutes the whole picture moves to another of nine spots within 12 px. */
    private final Runnable drift = new Runnable() { public void run() {
        if (root == null) return;
        step = (step + 4) % 9;
        float d = getResources().getDisplayMetrics().density * 6;
        root.animate().translationX((step % 3 - 1) * d).translationY((step / 3 - 1) * d).setDuration(2000).start();
        h.postDelayed(this, 180000);
    }};
    private final Runnable tick = new Runnable() { public void run() {
        if (clock == null) return;
        clock.setText(DateFormat.format("HH:mm", new Date()));
        h.postDelayed(this, 15000);
    }};

    private void stopWeb() {
        if (web == null) return;
        WebView w = web; web = null;
        w.stopLoading(); w.loadUrl("about:blank");
        if (w.getParent() != null) ((FrameLayout) w.getParent()).removeView(w);
        w.removeAllViews(); w.destroy();
    }

    @Override public void onDreamingStopped() {
        h.removeCallbacksAndMessages(null);
        stopWeb(); root = null; clock = null;
        super.onDreamingStopped();
    }

    @Override public void onDetachedFromWindow() {
        h.removeCallbacksAndMessages(null);
        stopWeb(); root = null; clock = null;
        super.onDetachedFromWindow();
    }
}
