package dev.luma.tv.local;

import android.content.Context;
import android.content.SharedPreferences;
import android.os.Handler;
import android.os.Looper;
import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.Locale;
import org.json.JSONObject;

/** Church UA's public verse of the day (its own Bible proxy, the app's public key; nothing private), fetched once a day
 *  and kept, so the Church tab has a real word to show on a day with nothing scheduled. */
final class Votd {
    private static boolean loading;
    private static long lastTry;
    /** {reference, text, translation} for today, or null (then asks in the background and calls back once it has it). */
    static String[] today(Context c, Runnable ready) {
        SharedPreferences p = c.getSharedPreferences("votd", Context.MODE_PRIVATE);
        String day = new SimpleDateFormat("yyyy-MM-dd", Locale.US).format(new Date());
        if (day.equals(p.getString("day", "")) && !p.getString("text", "").isEmpty())
            return new String[]{p.getString("ref", ""), p.getString("text", ""), p.getString("tr", "")};
        String api = c.getString(R.string.church_public).trim();
        if (loading || api.isEmpty() || System.currentTimeMillis() - lastTry < 600000) return null;
        loading = true; lastTry = System.currentTimeMillis();
        final Context app = c.getApplicationContext();
        WidgetBoard.IO.execute(() -> {
            String[] got = null;
            try {
                String[] a = api.split("\\|", 2);
                HttpURLConnection h = (HttpURLConnection) new URL(a[0] + "/functions/v1/youversion-proxy").openConnection();
                h.setConnectTimeout(5000); h.setReadTimeout(12000); h.setDoOutput(true); h.setRequestMethod("POST");
                h.setRequestProperty("content-type", "application/json"); h.setRequestProperty("apikey", a[1]); h.setRequestProperty("authorization", "Bearer " + a[1]);
                try (OutputStream o = h.getOutputStream()) { o.write("{\"action\":\"votd\",\"language\":\"uk\"}".getBytes(StandardCharsets.UTF_8)); }
                if (h.getResponseCode() == 200) try (InputStream in = h.getInputStream(); ByteArrayOutputStream out = new ByteArrayOutputStream()) {
                    byte[] b = new byte[8192]; int n; while ((n = in.read(b)) > 0) out.write(b, 0, n);
                    JSONObject d = new JSONObject(new String(out.toByteArray(), StandardCharsets.UTF_8));
                    String ref = d.optString("reference", ""), text = d.optString("text", "").replaceAll("\\s+", " ").trim();
                    if (!ref.isEmpty() && !text.isEmpty()) got = new String[]{ref, text, tr(d.optString("translation", ""))};
                }
                h.disconnect();
            } catch (Exception ignored) {}
            final String[] g = got;
            new Handler(Looper.getMainLooper()).post(() -> {
                loading = false;
                if (g == null) return;
                app.getSharedPreferences("votd", Context.MODE_PRIVATE).edit().putString("day", day).putString("ref", g[0]).putString("text", g[1]).putString("tr", g[2]).apply();
                ready.run();
            });
        });
        return null;
    }
    private static String tr(String id) {
        switch (id) { case "CUV23": return "переклад Огієнка"; default: return id.isEmpty() || id.startsWith("YV") ? "YouVersion" : id; }
    }
}
