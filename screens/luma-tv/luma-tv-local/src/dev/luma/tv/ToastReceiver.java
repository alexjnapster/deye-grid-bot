package dev.luma.tv.local;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.graphics.Color;
import android.graphics.PixelFormat;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.os.Handler;
import android.os.Looper;
import android.provider.Settings;
import android.view.Gravity;
import android.view.View;
import android.view.WindowManager;
import android.widget.LinearLayout;
import android.widget.TextView;

/** A small status pill over any app — «Тривога · шахеди», «Відбій», «Світло зникло», «Світло є · 4 год 35 хв».
 *  Sent by the Mac (tv-agent) the moment the hub sees a change, so nothing polls on the TV. Only the shell (adb) or
 *  the system can send it (android.permission.DUMP). It never takes focus or touch, fades out after ~5 s, and is
 *  skipped while the church kiosk or hall screen is full screen.
 *  Extras: kind = alert | clear | grid-off | grid-on | door, text = the line to show, dim = true at night. */
public final class ToastReceiver extends BroadcastReceiver {
    private static View showing;

    /** A system text toast: Google TV draws it over any app, video included (app overlays are hidden on this TV). */
    static void systemToast(Context c, Intent in) {
        String k = in.getStringExtra("kind");
        String mark = "alert".equals(k) ? "🔴  " : "clear".equals(k) ? "🟢  " : "grid-off".equals(k) ? "🟠  " : "door".equals(k) ? "🔔  " : "🟢  ";
        android.widget.Toast.makeText(c.getApplicationContext(), mark + in.getStringExtra("text"), android.widget.Toast.LENGTH_LONG).show();
    }
    /** Fallback: a high-priority notification, which Google TV shows as a small pop-up over any app. */
    static void notify(Context c, Intent in) {
        android.app.NotificationManager nm = (android.app.NotificationManager) c.getSystemService(Context.NOTIFICATION_SERVICE);
        android.app.NotificationChannel ch = new android.app.NotificationChannel("status", "Світло й тривоги", android.app.NotificationManager.IMPORTANCE_HIGH);
        ch.setSound(null, null); ch.enableVibration(false); nm.createNotificationChannel(ch);
        String kind = in.getStringExtra("kind");
        android.app.Notification n = new android.app.Notification.Builder(c, "status")
            .setSmallIcon(android.R.drawable.ic_dialog_info).setContentTitle(in.getStringExtra("text"))
            .setCategory(android.app.Notification.CATEGORY_STATUS).setTimeoutAfter(6000).setOnlyAlertOnce(false).build();
        nm.notify(kind == null ? 1 : kind.startsWith("grid") ? 2 : 3, n);
    }

    @Override public void onReceive(Context context, Intent intent) {
        android.util.Log.i("LumaToast", "kind=" + intent.getStringExtra("kind") + " kiosk=" + KioskActivity.inFront + " overlay=" + Settings.canDrawOverlays(context));
        if (KioskActivity.inFront) return;
        if ("notify".equals(intent.getStringExtra("via"))) { notify(context, intent); return; }
        // Default: the system toast (shown over any app; this TV hides app overlay windows). via=overlay tries the pill.
        if (!"overlay".equals(intent.getStringExtra("via")) || !Settings.canDrawOverlays(context)) { systemToast(context, intent); return; }
        final PendingResult done = goAsync();
        final Context app = context.getApplicationContext();
        final WindowManager wm = (WindowManager) app.getSystemService(Context.WINDOW_SERVICE);
        final float u = app.getResources().getDisplayMetrics().widthPixels / 960f;
        String kind = intent.getStringExtra("kind"), text = intent.getStringExtra("text");
        if (text == null || text.isEmpty()) { done.finish(); return; }
        int accent; String glyph;
        if ("alert".equals(kind)) { accent = 0xFFFF453A; glyph = "siren"; }
        else if ("clear".equals(kind)) { accent = 0xFF34C759; glyph = "siren"; }
        else if ("grid-off".equals(kind)) { accent = 0xFFFF9F0A; glyph = "bolt-off"; }
        else if ("door".equals(kind)) { accent = 0xFFFFC46E; glyph = "home"; }
        else { accent = 0xFF34C759; glyph = "bolt"; }

        LinearLayout pill = new LinearLayout(app);
        pill.setOrientation(LinearLayout.HORIZONTAL); pill.setGravity(Gravity.CENTER_VERTICAL);
        pill.setPadding(Math.round(12 * u), 0, Math.round(16 * u), 0);
        GradientDrawable bg = new GradientDrawable(GradientDrawable.Orientation.TOP_BOTTOM, new int[]{0xD92A2B31, 0xE61A1B20});
        bg.setCornerRadius(15 * u); bg.setStroke(Math.max(1, Math.round(.8f * u)), 0x40FFFFFF);
        pill.setBackground(bg); pill.setElevation(8 * u);
        View dot = new View(app);
        GradientDrawable d = new GradientDrawable(); d.setShape(GradientDrawable.OVAL); d.setColor(accent); dot.setBackground(d);
        LinearLayout.LayoutParams dl = new LinearLayout.LayoutParams(Math.round(6 * u), Math.round(6 * u)); dl.rightMargin = Math.round(8 * u);
        pill.addView(dot, dl);
        Glyph g = new Glyph(app).kind(glyph).color(Color.WHITE);
        LinearLayout.LayoutParams gl = new LinearLayout.LayoutParams(Math.round(13 * u), Math.round(13 * u)); gl.rightMargin = Math.round(8 * u);
        pill.addView(g, gl);
        TextView t = new TextView(app); t.setText(text); t.setTextColor(Color.WHITE); t.setSingleLine(true);
        t.setTextSize(android.util.TypedValue.COMPLEX_UNIT_PX, 14 * u); t.setTypeface(Typeface.create("sans-serif-medium", Typeface.NORMAL));
        t.setIncludeFontPadding(false);
        pill.addView(t);
        if (intent.getBooleanExtra("dim", false)) pill.setAlpha(.7f);

        WindowManager.LayoutParams lp = new WindowManager.LayoutParams(
            Math.round(Math.min(400, 70 + t.getPaint().measureText(text) / u) * u), Math.round(30 * u),
            WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE | WindowManager.LayoutParams.FLAG_NOT_TOUCHABLE | WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN,
            PixelFormat.TRANSLUCENT);
        lp.gravity = Gravity.TOP | Gravity.END; lp.x = Math.round(48 * u); lp.y = Math.round(28 * u);
        lp.windowAnimations = 0; lp.setTitle("Luma status");
        final Handler h = new Handler(Looper.getMainLooper());
        try {
            if (showing != null) { try { wm.removeView(showing); } catch (RuntimeException ignored) {} showing = null; }
            pill.setTranslationY(-8 * u);
            wm.addView(pill, lp); showing = pill;
            android.util.Log.i("LumaToast", "added; attached=" + pill.isAttachedToWindow());
            pill.addOnAttachStateChangeListener(new View.OnAttachStateChangeListener(){
                public void onViewAttachedToWindow(View v){android.util.Log.i("LumaToast","attached " + v.getWidth() + "x" + v.getHeight());}
                public void onViewDetachedFromWindow(View v){android.util.Log.i("LumaToast","detached");}});
            final float alpha = intent.getBooleanExtra("dim", false) ? .7f : 1f;
            pill.animate().alpha(alpha).translationY(0).setDuration(220).start();
            h.postDelayed(() -> pill.animate().alpha(0).translationY(-6 * u).setDuration(260).withEndAction(() -> {
                try { wm.removeView(pill); } catch (RuntimeException ignored) {}
                if (showing == pill) showing = null;
                done.finish();
            }).start(), 4800);
        } catch (RuntimeException e) { android.util.Log.w("LumaToast", "show failed", e); done.finish(); }
    }
}
