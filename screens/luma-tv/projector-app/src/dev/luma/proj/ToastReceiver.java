package dev.luma.proj;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.widget.Toast;

/** Small one-line toast for air-raid alerts and power, sent by the Mac agent over adb (DUMP-protected). */
public class ToastReceiver extends BroadcastReceiver {
    @Override public void onReceive(Context c, Intent in) {
        String k = in.getStringExtra("kind"), t = in.getStringExtra("text");
        if (t == null || t.isEmpty()) return;
        String mark = "alert".equals(k) ? "🔴  " : "grid-off".equals(k) ? "🟠  " : "🟢  ";
        Toast.makeText(c.getApplicationContext(), mark + t, Toast.LENGTH_LONG).show();
    }
}
