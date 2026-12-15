package dev.luma.tv.local;

/** Only stock launchers' actual Home activities can trigger the bridge. */
final class HomeBridgePolicy {
    static boolean isStockPackage(String pkg) {
        return "com.google.android.apps.tv.launcherx".equals(pkg)
            || "com.google.android.tvlauncher".equals(pkg)
            || "com.google.android.leanbacklauncher".equals(pkg);
    }
    /** Generic root-window events can follow HomeActivity before a queued redirect runs. */
    static boolean isGenericHomeWindow(String pkg, String cls) {
        return isStockPackage(pkg) && (cls == null || cls.startsWith("android.view.") || cls.startsWith("android.widget."));
    }
    static boolean isHome(String pkg, String cls) {
        if (pkg == null || cls == null) return false;
        return (pkg.equals("com.google.android.apps.tv.launcherx")
                && cls.equals("com.google.android.apps.tv.launcherx.home.HomeActivity"))
            || (pkg.equals("com.google.android.tvlauncher")
                && cls.equals("com.google.android.tvlauncher.MainActivity"))
            || (pkg.equals("com.google.android.leanbacklauncher")
                && cls.equals("com.google.android.leanbacklauncher.MainActivity"));
    }
}
