package dev.luma.tv.local;

import android.accessibilityservice.AccessibilityService;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.os.Handler;
import android.os.Looper;
import android.os.PowerManager;
import android.os.SystemClock;
import android.provider.Settings;
import android.view.accessibility.AccessibilityEvent;
import java.io.FileDescriptor;
import java.io.PrintWriter;
import java.util.ArrayDeque;

/** Opens Luma when the stock Home window appears. No nodes, text, key filtering or network access. */
public final class SafeHomeService extends AccessibilityService {
    private static SafeHomeService instance;
    private final Handler handler = new Handler(Looper.getMainLooper());
    private String foregroundPackage, foregroundClass;
    private long lastLaunch;
    private final ArrayDeque<String> recent = new ArrayDeque<>();
    private final ArrayDeque<String> bootChecks = new ArrayDeque<>();
    private long connectedAt;
    private final Runnable redirect = () -> {
        if (HomeBridgePolicy.isHome(foregroundPackage, foregroundClass)) openHome();
    };

    private final Runnable redirectGeneric = () -> {
        if (HomeBridgePolicy.isGenericHomeWindow(foregroundPackage, foregroundClass)) openHome();
    };

    static boolean enabled(Context context) {
        if (!context.getSharedPreferences("luma", MODE_PRIVATE).getBoolean("safe_home_enabled", true)) return false;
        String services = Settings.Secure.getString(context.getContentResolver(), Settings.Secure.ENABLED_ACCESSIBILITY_SERVICES);
        ComponentName name = new ComponentName(context, SafeHomeService.class);
        if (services != null) for (String component : services.split(":"))
            if (name.equals(ComponentName.unflattenFromString(component))) return true;
        return false;
    }

    static void stopBridge() {
        if (instance != null) {
            instance.handler.removeCallbacksAndMessages(null);
            instance.disableSelf();
        }
    }

    @Override protected void onServiceConnected() {
        instance = this;
        connectedAt=SystemClock.elapsedRealtime();
        // Home can precede binding or emit a generic root window at boot. Never wake the display.
        // Local9: also after a later bind (Luma updated, the bridge switched back on): stock Home may already be in
        // front then, and pressing Home on it sends only generic root-window events, never HomeActivity again.
        for (long delay : new long[]{1500L,4000L,8000L}) handler.postDelayed(() -> {
            // local11: after Luma is updated (its process killed and the bridge bound again) Android puts the stock Home
            // in front and sends no event. The window that was in front before the restart, kept on disk, tells us:
            // Luma or a home screen then means Home now. Another app (a film playing) is left alone.
            String before=getSharedPreferences("bridge",MODE_PRIVATE).getString("fg","");
            boolean wasHome=before.startsWith(getPackageName()+"/")||HomeBridgePolicy.isHome(before.split("/",2)[0],before.contains("/")?before.split("/",2)[1]:null);
            boolean home=(foregroundPackage==null&&(connectedAt<180000L||wasHome)) || HomeBridgePolicy.isHome(foregroundPackage,foregroundClass)
                || HomeBridgePolicy.isGenericHomeWindow(foregroundPackage,foregroundClass);
            bootChecks.add(SystemClock.elapsedRealtime()+" home="+home+" foreground="+foregroundPackage+"/"+foregroundClass);
            if(home)openHome();
        },delay);
    }

    @Override public void onAccessibilityEvent(AccessibilityEvent event) {
        if (event.getEventType() != AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED) return;
        String pkg=event.getPackageName()==null?null:event.getPackageName().toString();
        String cls=event.getClassName()==null?null:event.getClassName().toString();
        if(recent.size()==12)recent.removeFirst();
        recent.add(SystemClock.elapsedRealtime()+" "+pkg+"/"+cls);
        // Keep an observed activity or dialog through its own generic root-window events.
        // A dialog, a different activity or any other app still cancels the queued redirect.
        if(HomeBridgePolicy.isGenericHomeWindow(pkg,cls) && pkg.equals(foregroundPackage)
                && foregroundClass!=null && !HomeBridgePolicy.isGenericHomeWindow(foregroundPackage,foregroundClass))return;
        boolean firstSinceBind=foregroundPackage==null;
        foregroundPackage=pkg;foregroundClass=cls;
        if(pkg!=null&&cls!=null&&!HomeBridgePolicy.isGenericHomeWindow(pkg,cls))getSharedPreferences("bridge",MODE_PRIVATE).edit().putString("fg",pkg+"/"+cls).apply();
        handler.removeCallbacks(redirect);handler.removeCallbacks(redirectGeneric);
        if (HomeBridgePolicy.isHome(foregroundPackage, foregroundClass))
            // local10: redirect at once (was 80–250 ms, long enough to show a frame of the Google home screen).
            // Only a launch within the last 400 ms waits, so a bounce can never loop.
            handler.postDelayed(redirect, SystemClock.uptimeMillis() - lastLaunch < 400L ? 120L : 0L);
        // Local9: the first event after binding is the stock Home's own root window (Home pressed while stock Home
        // was already in front, e.g. right after Luma was updated): that is Home too.
        else if (firstSinceBind && HomeBridgePolicy.isGenericHomeWindow(pkg, cls))
            handler.postDelayed(redirectGeneric, 250L);
    }

    private boolean openHome() {
        PowerManager power = (PowerManager) getSystemService(POWER_SERVICE);
        if (!enabled(this) || power == null || !power.isInteractive()) return false;
        Intent home = new Intent(this, MainActivity.class).setAction(Intent.ACTION_MAIN)
            .addCategory(Intent.CATEGORY_LAUNCHER).putExtra("luma.safe_home", true)
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TOP | Intent.FLAG_ACTIVITY_SINGLE_TOP
                | Intent.FLAG_ACTIVITY_NO_ANIMATION);
        try {
            startActivity(home);
            lastLaunch = SystemClock.uptimeMillis();
            return true;
        } catch (RuntimeException unavailable) {
            // Keep the functioning stock Home visible if Android refuses a launch.
            return false;
        }
    }

    @Override protected void dump(FileDescriptor fd,PrintWriter writer,String[] args) {
        writer.println("Luma bridge connectedAtMs="+connectedAt+" lastLaunchUptimeMs="+lastLaunch);
        for(String entry:bootChecks)writer.println("boot: "+entry);
        for(String entry:recent)writer.println("window-class: "+entry);
    }

    @Override public void onInterrupt() { handler.removeCallbacksAndMessages(null); }
    @Override public void onDestroy() {
        handler.removeCallbacksAndMessages(null);
        if (instance == this) instance = null;
        super.onDestroy();
    }
}
