package dev.luma.proj;

import android.app.Activity;
import android.content.Intent;
import android.os.Bundle;

/** One-press tiles: «Фокус» opens Xiaomi's focus screen, «Трапеція» its keystone screen. Nothing else. */
public class Shortcut extends Activity {
    @Override protected void onCreate(Bundle b) {
        super.onCreate(b);
        boolean keystone = getComponentName().getClassName().endsWith(".Keystone");
        try {
            startActivity(new Intent("com.fengmi.projector.imaging.action." + (keystone ? "START_KEYSTONE" : "START_FOCUS"))
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
        } catch (RuntimeException missing) {
            android.widget.Toast.makeText(this, "Екран налаштування недоступний", android.widget.Toast.LENGTH_SHORT).show();
        }
        finish();
    }
}
