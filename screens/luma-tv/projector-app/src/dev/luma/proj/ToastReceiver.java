package dev.luma.proj;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.widget.Toast;

/** Small toast for air-raid alerts and power, sent by the Mac agent over adb (DUMP-protected).
 *  Extras: kind, text, sub (optional second line), at (event time, epoch ms: older than 15 s is dropped; missing = fresh). */
public class ToastReceiver extends BroadcastReceiver {
    @Override public void onReceive(Context c, Intent in) {
        long at = in.getLongExtra("at", 0), age = System.currentTimeMillis() - at;
        if (at > 0 && age > 15000 && age < 3600000) return;
        String k = in.getStringExtra("kind"), t = in.getStringExtra("text"), s = in.getStringExtra("sub");
        if (t == null) t = "";
        if (s != null && !s.isEmpty()) t = t.isEmpty() ? s : t + "\n" + s;
        if (t.isEmpty()) return;
        String mark = "alert".equals(k) ? "🔴  " : "grid-off".equals(k) ? "🟠  " : "door".equals(k) ? "🔔  " : "🟢  ";
        Toast.makeText(c.getApplicationContext(), mark + t, Toast.LENGTH_LONG).show();
    }
}
