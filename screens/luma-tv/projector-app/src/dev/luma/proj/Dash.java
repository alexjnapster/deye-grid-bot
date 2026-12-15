package dev.luma.proj;

import android.app.Activity;
import android.graphics.Color;
import android.os.Bundle;
import android.view.KeyEvent;
import android.view.View;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;

/** The home hub (power, alerts, weather, church) full screen, like the Nest Hub. The address is built in and never shown. */
public class Dash extends Activity {
    private WebView web;
    private Failover route;
    private int misses;
    private final android.os.Handler handler = new android.os.Handler();
    /** Cloud first; two failed checks a minute apart move to the Mac; the cloud is retried every 2 min. */
    private final Runnable watch = new Runnable() { public void run() {
        if (web == null) return;
        final boolean onCloud = route.onCloud;
        new Thread(new Runnable() { public void run() {
            boolean move = false;
            if (onCloud) { if (Failover.alive(route.cloud)) misses = 0; else move = ++misses >= 2; }
            else if (route.cloud != null && System.currentTimeMillis() - route.cloudFailedAt > 120000) move = Failover.alive(route.cloud);
            final boolean m = move;
            handler.post(new Runnable() { public void run() { if (web == null) return;
                if (m) { misses = 0; if (onCloud) route.toMac(); else route.toCloud(); load(); }
                handler.removeCallbacks(watch); handler.postDelayed(watch, 60000); } });
        } }).start();
    } };
    private void load() {
        String page = route.page();
        if (page != null && page.startsWith("http")) web.loadUrl(page + (page.contains("?") ? "&" : "?") + "tv=1");
        else web.loadData("<body style='background:#000;color:#fff;font:28px sans-serif;padding:60px'>Панель недоступна</body>", "text/html; charset=utf-8", null);
        handler.removeCallbacks(watch); handler.postDelayed(watch, 60000);
    }
    @Override protected void onCreate(Bundle b) {
        super.onCreate(b);
        web = new WebView(this);
        web.setBackgroundColor(Color.BLACK);
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true); s.setDomStorageEnabled(true); s.setMediaPlaybackRequiresUserGesture(true);
        web.setWebViewClient(new WebViewClient() {
            @Override public void onReceivedError(WebView v, android.webkit.WebResourceRequest req, android.webkit.WebResourceError err) {
                if (req != null && req.isForMainFrame() && route.toMac()) load();
            }
        });
        setContentView(web);
        route = new Failover(getString(R.string.hub_cloud).trim(), getString(R.string.hub_page).trim());
        load();
        getWindow().getDecorView().setSystemUiVisibility(View.SYSTEM_UI_FLAG_FULLSCREEN | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY);
    }
    @Override protected void onResume() { super.onResume(); if (web != null) web.onResume(); }
    @Override protected void onPause() { if (web != null) web.onPause(); super.onPause(); }
    @Override protected void onStop() { super.onStop(); finish(); }
    @Override protected void onDestroy() { handler.removeCallbacks(watch); if (web != null) { web.destroy(); web = null; } super.onDestroy(); }
    @Override public boolean onKeyDown(int code, KeyEvent e) { if (code == KeyEvent.KEYCODE_BACK) { finish(); return true; } return super.onKeyDown(code, e); }
}
