package dev.luma.tv.local;

import android.content.Context;
import android.content.SharedPreferences;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import java.io.*;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import org.json.JSONObject;

/** The home hub on the Mac (deye-grid-bot hubcast.py): power, air-raid alerts, the outage schedule, weather and the
 *  church schedule, from one small JSON every 30 s. Polls only while something on screen listens (Home in front),
 *  keeps the last answer in this app's preferences so Home shows it at once after a restart, and reports the
 *  Mac as offline after two failed polls in a row. The address, with its private key, is baked in at build time
 *  (res string hub_page) and never shown on screen. */
final class Hub {
    interface Listener { void onHub(JSONObject data, boolean online); }
    static final long PERIOD=30000, OFFLINE_AFTER=75000;
    private static final Handler MAIN=new Handler(Looper.getMainLooper());
    private static final ArrayList<Listener> LISTENERS=new ArrayList<>();
    private static String api, cloud;
    /** The Mac fallback and any other LAN hubs (the Orange Pi), tried in turn; the one that answered last goes first.
     *  Hosts come from the build (res string hub_fallback: comma-separated host or host:port, e.g. 192.168.86.216),
     *  each asked with the baked page's own port, path and key. Never shown on screen. */
    private static final ArrayList<String> LAN=new ArrayList<>();
    /** The cloud server answers first; after it fails, the Mac's hub is used and the server is asked again every 2 min. */
    private static volatile long cloudDownSince;static String source="";
    private static SharedPreferences prefs;
    private static JSONObject last;
    private static long lastOkElapsed;
    private static boolean loading, online=true;
    static int polls, failures;

    /** The dashboard page (with its key) as built in, or "" when this build has none. */
    static String page(Context c){return c.getString(R.string.hub_page).trim();}
    static boolean configured(Context c){return page(c).startsWith("http");}
    private static void init(Context c){
        if(prefs!=null)return;
        prefs=c.getApplicationContext().getSharedPreferences("luma_hub",Context.MODE_PRIVATE);
        String p=page(c);
        if(p.startsWith("http")){try{URL u=new URL(p);api=u.getProtocol()+"://"+u.getAuthority()+"/api/hub?"+(u.getQuery()==null?"":u.getQuery());LAN.add(api);
            for(String h:fallbackHosts(c)){String a=HubHosts.withHost(u,h);if(a!=null&&!LAN.contains(a))LAN.add(a);}}catch(Exception ignored){}}
        try{String cp=c.getString(R.string.hub_cloud).trim();if(cp.startsWith("https")){URL u=new URL(cp);cloud=u.getProtocol()+"://"+u.getAuthority()+"/api/hub?"+(u.getQuery()==null?"":u.getQuery());}}catch(Exception ignored){}
        try{String raw=prefs.getString("json","");if(!raw.isEmpty())last=new JSONObject(raw);}catch(Exception ignored){}
        String good=prefs.getString("lan_ok","");int i=LAN.indexOf(good);if(i>0){LAN.remove(i);LAN.add(0,good);}
        // A saved answer from long ago must not look live while the first poll is still on its way.
        online=last!=null&&ageSeconds()*1000<OFFLINE_AFTER;
    }
    static java.util.List<String> fallbackHosts(Context c){
        String raw="";try{raw=c.getString(R.string.hub_fallback);}catch(Exception ignored){}
        return HubHosts.parse(raw);
    }
    /** The last answer (possibly from a previous run), or null. */
    static JSONObject last(Context c){init(c);return last;}
    static boolean online(){return online;}
    /** Seconds since the hub last answered, by the hub's own clock in the data (survives restarts). */
    static long ageSeconds(){if(last==null)return Long.MAX_VALUE;return Math.max(0,System.currentTimeMillis()/1000-(long)last.optDouble("now",0));}

    static void add(Context c,Listener l){
        init(c);if((api==null&&cloud==null)||LISTENERS.contains(l))return;
        LISTENERS.add(l);
        if(last!=null)l.onHub(last,online);
        if(LISTENERS.size()==1){MAIN.removeCallbacks(TICK);MAIN.post(TICK);}
    }
    static void remove(Listener l){LISTENERS.remove(l);if(LISTENERS.isEmpty())MAIN.removeCallbacks(TICK);}
    /** Asks again now (Home came back from an app), unless an answer is less than 10 s old. */
    static void refresh(){if(!LISTENERS.isEmpty()&&SystemClock.elapsedRealtime()-lastOkElapsed>10000){MAIN.removeCallbacks(TICK);MAIN.post(TICK);}}

    private static final Runnable TICK=new Runnable(){public void run(){
        if(LISTENERS.isEmpty())return;
        poll();MAIN.postDelayed(this,PERIOD);
    }};
    private static JSONObject fetch(String url,int read){
        HttpURLConnection c=null;
        try{
            c=(HttpURLConnection)new URL(url).openConnection();c.setConnectTimeout(4000);c.setReadTimeout(read);c.setUseCaches(false);
            if(c.getResponseCode()!=200)return null;
            try(InputStream in=c.getInputStream();ByteArrayOutputStream out=new ByteArrayOutputStream(16384)){
                byte[] buf=new byte[8192];int n;while((n=in.read(buf))>0){out.write(buf,0,n);if(out.size()>1<<20)throw new IOException("too large");}
                return new JSONObject(new String(out.toByteArray(),StandardCharsets.UTF_8));
            }
        }catch(Exception e){return null;}finally{if(c!=null)c.disconnect();}
    }
    private static void poll(){
        if(loading||(api==null&&cloud==null))return;loading=true;polls++;
        final ArrayList<String> lan=new ArrayList<>(LAN);final String srv=cloud;final boolean tryCloud=srv!=null&&(cloudDownSince==0||SystemClock.elapsedRealtime()-cloudDownSince>120000);
        WidgetBoard.IO.execute(()->{
            JSONObject got=null;String from="";
            if(tryCloud){got=fetch(srv,6000);if(got!=null){from="cloud";cloudDownSince=0;}else if(cloudDownSince==0)cloudDownSince=SystemClock.elapsedRealtime();else cloudDownSince=SystemClock.elapsedRealtime();}
            String lanOk=null;
            for(int i=0;got==null&&i<lan.size();i++){got=fetch(lan.get(i),i==0?8000:5000);if(got!=null){from=i==0&&lan.get(0).equals(api)?"mac":"lan";lanOk=lan.get(i);}}
            final JSONObject done=got;final String src=from,okLan=lanOk;
            MAIN.post(()->{
                loading=false;
                if(done!=null){
                    done.remove("details");done.remove("history"); // not used here; keeps the saved copy small
                    source=src;last=done;lastOkElapsed=SystemClock.elapsedRealtime();online=true;
                    SharedPreferences.Editor e=prefs.edit().putString("json",done.toString());
                    if(okLan!=null&&!okLan.equals(LAN.isEmpty()?null:LAN.get(0))){LAN.remove(okLan);LAN.add(0,okLan);e.putString("lan_ok",okLan);}
                    e.apply();
                }else{
                    failures++;
                    online=lastOkElapsed!=0&&SystemClock.elapsedRealtime()-lastOkElapsed<OFFLINE_AFTER;
                }
                if(last!=null)for(Listener l:new ArrayList<>(LISTENERS))l.onHub(last,online);
            });
        });
    }
}
