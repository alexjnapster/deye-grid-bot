package com.deye.tvdash;

import java.net.HttpURLConnection;
import java.net.URL;

/** The dashboard from the cloud server first, this Mac's hub as the fallback. Addresses carry the private key and are
 *  never logged or shown. */
final class Failover {
    final String cloud, mac;
    boolean onCloud;
    long cloudFailedAt;
    Failover(String cloud, String mac) {
        this.cloud = cloud != null && cloud.startsWith("https") ? cloud : null;
        this.mac = mac;
        onCloud = this.cloud != null;
    }
    String page() { return onCloud ? cloud : mac; }
    /** Moves to the Mac; true if it changed. */
    boolean toMac() { if (!onCloud) return false; onCloud = false; cloudFailedAt = System.currentTimeMillis(); return true; }
    boolean toCloud() { if (onCloud || cloud == null) return false; onCloud = true; return true; }
    /** The page's own /api/hub answers (blocking; call off the main thread). */
    static boolean alive(String page) {
        if (page == null || !page.startsWith("http")) return false;
        HttpURLConnection c = null;
        try {
            URL u = new URL(page);
            String q = u.getQuery() == null ? "" : u.getQuery().replaceAll("(^|&)(tv|tab)=[^&]*", "");
            c = (HttpURLConnection) new URL(u.getProtocol() + "://" + u.getAuthority() + "/api/hub?" + q).openConnection();
            c.setConnectTimeout(4000); c.setReadTimeout(6000); c.setUseCaches(false);
            return c.getResponseCode() == 200;
        } catch (Exception e) { return false; } finally { if (c != null) c.disconnect(); }
    }
}
