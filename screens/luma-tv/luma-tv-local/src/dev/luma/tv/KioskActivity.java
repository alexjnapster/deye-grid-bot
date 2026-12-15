package dev.luma.tv.local;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.graphics.Color;
import android.net.Uri;
import android.os.Bundle;
import android.view.*;
import android.webkit.*;
import android.widget.FrameLayout;
import android.widget.TextView;

/** The Church UA kiosk (churches.tools/checkin/dnipro) full screen, from the Church tab or the Церква card on Home.
 *  The remote works the page (D-pad between fields, OK to type or press); Back steps back inside the site, then
 *  returns to Luma. The screen closes and its WebView is destroyed as soon as it is left, so nothing stays in memory. */
public final class KioskActivity extends Activity {
    /** true: the hall screen (churches.tools/screen) instead of the guest check-in. Only these two pages open. */
    static final String EXTRA_HALL="hall";
    static final String HALL="https://churches.tools/screen";
    private String home;
    /** While true the status toasts stay away (the kiosk is full screen for people standing at it). */
    static volatile boolean inFront;
    private WebView web;
    private TextView status;

    @SuppressLint("SetJavaScriptEnabled")
    @Override protected void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().setFlags(WindowManager.LayoutParams.FLAG_FULLSCREEN, WindowManager.LayoutParams.FLAG_FULLSCREEN);
        getWindow().getDecorView().setSystemUiVisibility(View.SYSTEM_UI_FLAG_FULLSCREEN | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
            | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY | View.SYSTEM_UI_FLAG_LAYOUT_STABLE);
        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(0xFFF4F5F7);
        status = new TextView(this);
        status.setText(L10n.t("Loading the church page…"));
        status.setTextColor(0xFF5B6472); status.setTextSize(20); status.setGravity(Gravity.CENTER);
        root.addView(status, new FrameLayout.LayoutParams(-1, -1));
        try { web = new WebView(this); } catch (RuntimeException e) { status.setText(L10n.t("The church page can't be opened right now. Check the internet and try again.")); setContentView(root); return; }
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true); s.setDomStorageEnabled(true); s.setAllowFileAccess(false); s.setAllowContentAccess(false);
        s.setMediaPlaybackRequiresUserGesture(true); s.setSupportMultipleWindows(false); s.setGeolocationEnabled(false);
        CookieManager.getInstance().setAcceptThirdPartyCookies(web, false);
        web.setBackgroundColor(Color.TRANSPARENT);
        web.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) {
                Uri u = r.getUrl(); return !("https".equals(u.getScheme()) && "churches.tools".equals(u.getHost()));
            }
            @Override public void onPageFinished(WebView v, String url) { status.setVisibility(View.GONE); }
            @Override public void onReceivedError(WebView v, WebResourceRequest r, WebResourceError e) {
                if (r.isForMainFrame()) { status.setText(L10n.t("The church page can't be opened right now. Check the internet and try again.")); status.setVisibility(View.VISIBLE); v.setVisibility(View.INVISIBLE); }
            }
            @Override public boolean onRenderProcessGone(WebView v, RenderProcessGoneDetail d) { finish(); return true; }
        });
        root.addView(web, 0, new FrameLayout.LayoutParams(-1, -1));
        setContentView(root);
        web.requestFocus();
        home=getIntent().getBooleanExtra(EXTRA_HALL,false)?HALL:ChurchPage.KIOSK;
        CookieManager.getInstance().setAcceptCookie(true);
        web.loadUrl(home);
    }

    @Override public void onBackPressed() {
        if (web != null && web.canGoBack() && web.getUrl() != null && !web.getUrl().startsWith(home)) { web.goBack(); return; }
        finish();
    }
    /** Cookies and storage are written now, so the hall screen's pairing survives a restart. */
    @Override protected void onPause() { inFront = false; super.onPause(); if (web != null) web.onPause(); CookieManager.getInstance().flush(); }
    @Override protected void onResume() { inFront = true; super.onResume(); if (web != null) web.onResume(); }
    /** Left for another app or Home: close, so the browser does not stay in memory behind the home screen. */
    @Override protected void onStop() { super.onStop(); if (!isFinishing()) finish(); }
    @Override protected void onDestroy() {
        if (web != null) {
            WebView w = web; web = null;
            w.stopLoading(); w.loadUrl("about:blank");
            if (w.getParent() != null) ((ViewGroup) w.getParent()).removeView(w);
            w.removeAllViews(); w.destroy();
        }
        super.onDestroy();
    }
}
