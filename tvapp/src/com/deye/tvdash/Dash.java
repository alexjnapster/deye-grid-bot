package com.deye.tvdash;

import android.content.Context;
import android.graphics.Color;
import android.os.Handler;
import android.os.Looper;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;

/** One full-screen WebView showing the Mac's dashboard; retries every 30 s while the Mac is unreachable. */
final class Dash {
    final WebView web;
    private final String base;
    private String tab;
    private final Failover route;
    private int cloudMisses;
    /** Every minute: on the cloud, two failed checks move the page to the Mac; on the Mac, the cloud is tried every
     *  2 min and taken back as soon as it answers. */
    private final Runnable watch = new Runnable() { public void run() {
        if (stopped) return;
        final boolean onCloud = route.onCloud;
        new Thread(new Runnable() { public void run() {
            boolean move = false;
            if (onCloud) { if (Failover.alive(route.cloud)) cloudMisses = 0; else move = ++cloudMisses >= 2; }
            else if (route.cloud != null && System.currentTimeMillis() - route.cloudFailedAt > 120000) move = Failover.alive(route.cloud);
            final boolean m = move;
            handler.post(new Runnable() { public void run() { if (stopped) return;
                if (m) { cloudMisses = 0; if (onCloud) route.toMac(); else route.toCloud(); start(); }
                handler.removeCallbacks(watch); handler.postDelayed(watch, 60000); } });
        } }).start();
    }};
    private final Handler handler = new Handler(Looper.getMainLooper());
    private final Runnable retry = new Runnable() { public void run() { start(); } };
    private boolean stopped;

    Dash(Context ctx, boolean keys) {
        base = ctx.getString(R.string.dashboard_url);
        route = new Failover(ctx.getString(R.string.dashboard_cloud).trim(), base);
        web = new WebView(ctx);
        web.setBackgroundColor(Color.BLACK);
        web.setFocusable(keys);
        web.setFocusableInTouchMode(keys);
        web.setVerticalScrollBarEnabled(false);
        web.setHorizontalScrollBarEnabled(false);
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setCacheMode(WebSettings.LOAD_NO_CACHE);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setUseWideViewPort(true);
        s.setLoadWithOverviewMode(true);
        web.setWebViewClient(new WebViewClient() {
            @Override public void onPageFinished(WebView v, String u) {
                if (u != null && u.startsWith("http")) handler.removeCallbacks(retry);
            }
            @Override public void onReceivedError(WebView v, WebResourceRequest req, WebResourceError err) {
                if (req != null && req.isForMainFrame()) { if (route.toMac()) start(); else showOffline(); }
            }
            @Override public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest req) {
                return false;
            }
        });
    }

    /** energy | details | church: the page opens on that tab. */
    void setTab(String tab) {
        this.tab = tab;
    }

    void start() {
        if (stopped) return;
        handler.removeCallbacks(retry);
        if (!route.onCloud && route.cloud != null && System.currentTimeMillis() - route.cloudFailedAt > 120000) route.toCloud();
        String page = route.page();
        web.loadUrl((tab == null || tab.isEmpty()) ? page : page + "&tab=" + tab);
        handler.removeCallbacks(watch); handler.postDelayed(watch, 60000);
    }

    private void showOffline() {
        web.loadDataWithBaseURL(null,
            "<html><body style='margin:0;background:#05070a;color:rgba(247,248,250,.7);"
            + "font-family:sans-serif;display:flex;align-items:center;justify-content:center;height:100vh'>"
            + "<div style='font-size:28px'>Підключаюся до Mac…</div></body></html>",
            "text/html", "utf-8", null);
        handler.removeCallbacks(retry);
        if (!stopped) handler.postDelayed(retry, 30000);
    }

    void blank() {
        handler.removeCallbacks(retry); handler.removeCallbacks(watch);
        web.loadUrl("about:blank");
    }

    void stop() {
        if (stopped) return;
        stopped = true;
        handler.removeCallbacks(retry); handler.removeCallbacks(watch);
        web.stopLoading();
        web.loadUrl("about:blank");
        if (web.getParent() instanceof android.view.ViewGroup) ((android.view.ViewGroup) web.getParent()).removeView(web);
        web.removeAllViews();
        web.destroy();
    }
}
