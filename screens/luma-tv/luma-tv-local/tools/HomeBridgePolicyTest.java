package dev.luma.tv.local;

public final class HomeBridgePolicyTest {
    public static void main(String[] args) {
        expect(true, "com.google.android.apps.tv.launcherx", "com.google.android.apps.tv.launcherx.home.HomeActivity");
        expect(false, "com.google.android.apps.tv.launcherx", "com.google.android.apps.tv.launcherx.settings.SettingsActivity");
        expect(false, "com.google.android.tungsten.setupwraith", "com.google.android.tungsten.setupwraith.RecoveryActivity");
        expect(false, "com.google.android.youtube.tv", "com.google.android.youtube.tv.MainActivity");
        expect(false, "com.android.tv.settings", "com.android.tv.settings.MainSettings");
        expect(false, "com.google.android.permissioncontroller", "android.app.AlertDialog");
        expect(false, null, null);
        expect(false, "com.google.android.apps.tv.launcherx", null);
        generic(true,"com.google.android.apps.tv.launcherx","android.widget.FrameLayout");
        generic(true,"com.google.android.apps.tv.launcherx","android.view.View");
        generic(true,"com.google.android.apps.tv.launcherx",null);
        generic(false,"com.google.android.apps.tv.launcherx","android.app.AlertDialog");
        generic(false,"com.google.android.apps.tv.launcherx","com.google.android.apps.tv.launcherx.settings.SettingsActivity");
        generic(false,"com.google.android.youtube.tv","android.widget.FrameLayout");
        generic(false,null,null);
        System.out.println("Home bridge policy: 15 cases passed");
    }
    private static void generic(boolean expected,String pkg,String cls){
        if(HomeBridgePolicy.isGenericHomeWindow(pkg,cls)!=expected)throw new AssertionError("Unexpected generic window policy");
    }
    private static void expect(boolean expected, String pkg, String cls) {
        if (HomeBridgePolicy.isHome(pkg, cls) != expected) throw new AssertionError("Unexpected Home interception: " + pkg + " / " + cls);
    }
}
