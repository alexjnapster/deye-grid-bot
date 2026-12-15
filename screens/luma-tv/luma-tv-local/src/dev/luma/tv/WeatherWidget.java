package dev.luma.tv.local;

import android.content.Context;
import android.graphics.*;
import android.graphics.drawable.GradientDrawable;
import android.text.SpannableString;
import android.text.Spanned;
import android.text.style.ForegroundColorSpan;
import android.view.*;
import android.widget.*;
import java.io.*;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.text.SimpleDateFormat;
import java.util.*;
import org.json.*;

/** Weather for the configured city (also used by Daylight for sunrise): no location permission.
 *  Forecasts come from Open-Meteo (open-meteo.com, free, no account or key); the request carries only the city's
 *  rounded coordinates. The last forecast is kept, so Home shows it at once and offline. OK switches between
 *  the next hours and the coming days.
 *  Local9: the home hub on the Mac (Hub) is the first source: the same Open-Meteo forecast, refreshed every
 *  30 s with feels-like and the chance of rain, at no extra request. When the hub is offline or its forecast is
 *  older than 45 minutes, the widget asks Open-Meteo itself, as before. A forecast older than 3 hours says so. */
final class WeatherWidget extends Widget implements Hub.Listener {
    static final long FRESH=30*60000L;
    static final float PAD=18,SLOTS_Y=114;
    final TextView city,temp,condition,range,error;
    final Glyph glyph;
    final LinearLayout slots;
    final View divider;
    boolean daily,loading,focused;
    JSONObject data;
    final Runnable tick=new Runnable(){public void run(){if(!active)return;load(false);postDelayed(this,FRESH);}};

    WeatherWidget(Context context,WidgetBoard.Host host){
        super(context,host,WidgetBoard.width("weather"));
        Glyph pin=new Glyph(context).kind("pin").color(ink(0xB3));addView(pin,pos(10,10,PAD,18));
        city=text(city(),13,ink(0xE6),"sans-serif-medium");addView(city,pos(150,16,PAD+15,15));
        temp=text("—",44,ink(0xFF),"sans-serif-light");temp.setLetterSpacing(-.03f);addView(temp,pos(140,50,PAD-3,36));
        glyph=new Glyph(context).kind("partly").color(ink(0xF2));addView(glyph,pos(34,34,w-PAD-34,14));
        condition=text("",12.5f,ink(0xD9),"sans-serif-medium");condition.setGravity(Gravity.RIGHT);addView(condition,pos(140,16,w-PAD-140,56));
        range=text("",12,ink(0x99),"sans-serif");range.setGravity(Gravity.RIGHT);addView(range,pos(140,15,w-PAD-140,76));
        divider=new View(context);divider.setBackgroundColor(ink(0x1F));addView(divider,pos(w-PAD*2,1,PAD,103));
        slots=new LinearLayout(context);addView(slots,pos(w-PAD*2,62,PAD,SLOTS_Y));
        error=text("",12.5f,ink(0x99),"sans-serif");error.setGravity(Gravity.CENTER);error.setVisibility(GONE);addView(error,pos(w-PAD*2,16,PAD,134));
        setFocusable(true);setFocusableInTouchMode(true);setSoundEffectsEnabled(false);setPivotX(px(w/2));setPivotY(px(WidgetBoard.ROW_H/2));
        setOnFocusChangeListener((v,f)->{focused=f;paintFocus();if(f){heroNow();host.step(0);}});
        setOnClickListener(v->{host.open();press(this,1.04f);if(data==null){load(true);return;}daily=!daily;fillSlots(true);heroNow();});
        try{String raw=host.prefs().getString("weather_json","");if(!raw.isEmpty()&&key().equals(host.prefs().getString("weather_key",""))){data=new JSONObject(raw);fill();}}catch(JSONException ignored){}
        if(data==null)placeholder();
    }
    @Override void setActive(boolean value){
        boolean was=active;super.setActive(value);removeCallbacks(tick);
        if(value&&!was){Hub.add(getContext(),this);post(tick);}
        if(!value)Hub.remove(this);
    }
    @Override protected void onDetachedFromWindow(){Hub.remove(this);super.onDetachedFromWindow();}
    /** A new answer from the hub: shown when its forecast is newer than the one on screen. */
    @Override public void onHub(JSONObject hub,boolean online){
        JSONObject w=fromHub(hub);if(w==null)return;
        if(data!=null&&"hub".equals(data.optString("source"))&&data.optDouble("at")==w.optDouble("at"))return;
        apply(w,(long)(w.optDouble("at")*1000));
    }
    /** The hub's weather in Open-Meteo's shape (what fill() reads), or null when absent, older than 45 minutes or in
     *  the wrong unit (the hub forecasts in Celsius). */
    JSONObject fromHub(JSONObject hub){
        if(hub==null||fahrenheit(host.prefs())||Promo.on)return null;
        JSONObject w=hub.optJSONObject("weather");if(w==null||w.isNull("temp"))return null;
        double at=w.optDouble("at",0);if(System.currentTimeMillis()/1000.0-at>45*60)return null;
        try{
            String today=new SimpleDateFormat("yyyy-MM-dd",Locale.US).format(new Date()),nowH=new SimpleDateFormat("yyyy-MM-dd'T'HH:00",Locale.US).format(new Date());
            JSONObject cur=new JSONObject().put("temperature_2m",w.getDouble("temp")).put("weather_code",w.optInt("code")).put("is_day",w.optInt("day",1));
            // JSON has no NaN: absent values stay absent.
            if(!Double.isNaN(w.optDouble("feels",Double.NaN)))cur.put("apparent_temperature",w.optDouble("feels"));
            if(!Double.isNaN(w.optDouble("wind",Double.NaN)))cur.put("wind_speed_10m",w.optDouble("wind"));
            if(w.has("humidity")&&!w.isNull("humidity"))cur.put("relative_humidity_2m",w.optInt("humidity"));
            JSONArray ht=new JSONArray().put(nowH),htemp=new JSONArray().put(w.getDouble("temp")),hcode=new JSONArray().put(w.optInt("code")),hday=new JSONArray().put(w.optInt("day",1)),hpop=new JSONArray().put(JSONObject.NULL);
            JSONArray hours=w.optJSONArray("hours");
            if(hours!=null)for(int i=0;i<hours.length();i++){JSONObject h=hours.getJSONObject(i);if(h.isNull("temp"))continue;ht.put(today+"T"+h.optString("t","00:00"));htemp.put(h.getDouble("temp"));hcode.put(h.optInt("code"));hday.put(h.optInt("day",1));hpop.put(h.isNull("pop")?JSONObject.NULL:h.opt("pop"));}
            JSONArray dt=new JSONArray(),dcode=new JSONArray(),dmax=new JSONArray(),dmin=new JSONArray(),dpop=new JSONArray();
            JSONArray days=w.optJSONArray("days");if(days==null||days.length()==0)return null;
            for(int i=0;i<days.length();i++){JSONObject d=days.getJSONObject(i);dt.put(d.getString("date"));dcode.put(d.optInt("code"));dmax.put(d.getDouble("max"));dmin.put(d.getDouble("min"));dpop.put(d.isNull("pop")?JSONObject.NULL:d.opt("pop"));}
            JSONObject air=w.optJSONObject("air");
            return new JSONObject().put("source","hub").put("at",at).put("current",cur)
                .put("nowcast",w.optString("nowcast","")).put("air",air==null?"":"повітря "+air.optString("label")+" (AQI "+air.optInt("aqi")+")")
                .put("hourly",new JSONObject().put("time",ht).put("temperature_2m",htemp).put("weather_code",hcode).put("is_day",hday).put("precipitation_probability",hpop))
                .put("daily",new JSONObject().put("time",dt).put("weather_code",dcode).put("temperature_2m_max",dmax).put("temperature_2m_min",dmin).put("precipitation_probability_max",dpop));
        }catch(Exception e){return null;}
    }
    private void apply(JSONObject done,long at){
        host.prefs().edit().putString("weather_json",done.toString()).putLong("weather_at",at).putString("weather_key",key()).apply();
        data=done;fill();if(focused)heroNow();
    }
    private void paintFocus(){
        GradientDrawable bg=round(focused?(light()?0xF2FFFFFF:0x38FFFFFF):(light()?0x8CFFFFFF:0x1FFFFFFF),22);
        bg.setStroke(Math.max(1,px(focused?1.2f:.8f)),focused?(light()?0x33000000:0xB3FFFFFF):(light()?0x14000000:0x1FFFFFFF));setBackground(bg);
        animate().cancel();float s=focused?1.04f:1;
        // A modest shadow: the card is large, and its shadow is drawn every frame.
        if(motion())animate().scaleX(s).scaleY(s).translationY(focused?-px(3):0).setDuration(focused?460:300).setInterpolator(focused?spring:ease).start();else{setScaleX(s);setScaleY(s);}
        setElevation(px(focused?10:0));
    }
    /** The time zone's main city, or Miami in the promo demo (Promo). */
    String city(){return Promo.on?Promo.CITY:Daylight.city();}
    double[] place(){return Promo.on?Promo.MIAMI:Daylight.place(getContext());}
    static boolean fahrenheit(android.content.SharedPreferences prefs){
        String unit=prefs.getString("temp_unit","auto");if(!unit.equals("auto"))return unit.equals("f");
        if(Promo.on)return true;
        // By the TV's time zone, not its language: many TVs outside the US run in US English.
        String zone=TimeZone.getDefault().getID();
        if(zone.startsWith("US/")||zone.equals("Pacific/Honolulu")||zone.startsWith("America/Indiana/")||zone.startsWith("America/Kentucky/")||zone.startsWith("America/North_Dakota/"))return true;
        return zone.startsWith("America/")&&Arrays.asList("New_York","Chicago","Denver","Los_Angeles","Phoenix","Anchorage","Adak","Boise","Detroit","Juneau","Menominee","Metlakatla","Nome","Sitka","Yakutat").contains(zone.substring(8));
    }
    private String key(){double[] p=place();return (p==null?"?":String.format(Locale.US,"%.2f,%.2f",p[0],p[1]))+(fahrenheit(host.prefs())?"F":"C");}
    void load(boolean force){
        JSONObject hub=fromHub(Hub.last(getContext()));
        if(hub!=null){if(data==null||!"hub".equals(data.optString("source"))||data.optDouble("at")!=hub.optDouble("at"))apply(hub,(long)(hub.optDouble("at")*1000));return;}
        long at=host.prefs().getLong("weather_at",0);
        if(loading||!force&&data!=null&&System.currentTimeMillis()-at<FRESH)return;
        final double[] place=place();if(place==null){showError(L10n.t("Set the TV's time zone to see the weather"));return;}
        loading=true;final boolean f=fahrenheit(host.prefs());final String key=key();
        WidgetBoard.IO.execute(()->{
            JSONObject result=null;
            try{
                String url=String.format(Locale.US,"https://api.open-meteo.com/v1/forecast?latitude=%.2f&longitude=%.2f&current=temperature_2m,weather_code,is_day"
                    +"&hourly=temperature_2m,weather_code,is_day&daily=weather_code,temperature_2m_max,temperature_2m_min&timezone=auto&forecast_days=6&forecast_hours=6%s",
                    place[0],place[1],f?"&temperature_unit=fahrenheit":"");
                HttpURLConnection c=(HttpURLConnection)new URL(url).openConnection();c.setConnectTimeout(8000);c.setReadTimeout(10000);c.setRequestProperty("User-Agent","LumaTV");
                try(InputStream in=c.getInputStream();BufferedReader r=new BufferedReader(new InputStreamReader(in,StandardCharsets.UTF_8))){StringBuilder sb=new StringBuilder();String line;while((line=r.readLine())!=null)sb.append(line);result=new JSONObject(sb.toString());}
                if(!result.has("current"))result=null;
            }catch(Exception ignored){}
            final JSONObject done=result;
            post(()->{loading=false;
                if(done!=null){if(!key.equals(key()))return;apply(done,System.currentTimeMillis());}
                else if(data==null)showError(L10n.t("Weather is unavailable right now"));});
        });
    }
    private void placeholder(){temp.setText("—");condition.setText(L10n.t("Loading…"));range.setText("");slots.removeAllViews();}
    private void showError(String message){temp.setText("—");condition.setText("");range.setText("");slots.removeAllViews();error.setText(message);error.setVisibility(VISIBLE);}
    private String deg(double v){return Math.round(v)+"°";}
    private void fill(){
        try{
            error.setVisibility(GONE);
            JSONObject now=data.getJSONObject("current"),day=data.getJSONObject("daily");
            int code=now.optInt("weather_code");
            temp.setText(deg(now.getDouble("temperature_2m")));glyph.kind(Glyph.weather(code,now.optInt("is_day",1)==1));condition.setText(Glyph.weatherName(code));
            long age=System.currentTimeMillis()-host.prefs().getLong("weather_at",System.currentTimeMillis());
            if(age>3*3600000L)range.setText(L10n.t("as of ")+new SimpleDateFormat("HH:mm",Locale.getDefault()).format(new Date(System.currentTimeMillis()-age)));
            else range.setText(L10n.t("H:")+deg(day.getJSONArray("temperature_2m_max").getDouble(0))+L10n.t("   L:")+deg(day.getJSONArray("temperature_2m_min").getDouble(0)));
            fillSlots(false);
        }catch(JSONException e){showError(L10n.t("Weather is unavailable right now"));}
    }
    /** Five columns: the next hours (Now first), or the coming days (Today first). */
    private void fillSlots(boolean animate){
        if(data==null)return;
        Runnable build=()->{
            slots.removeAllViews();
            try{
                JSONObject series=data.getJSONObject(daily?"daily":"hourly");JSONArray times=series.getJSONArray("time"),codes=series.getJSONArray("weather_code");
                SimpleDateFormat in=new SimpleDateFormat("yyyy-MM-dd",Locale.US),dayName=new SimpleDateFormat("EEE",Locale.getDefault());
                for(int i=0;i<Math.min(5,times.length());i++){
                    LinearLayout col=new LinearLayout(getContext());col.setOrientation(LinearLayout.VERTICAL);col.setGravity(Gravity.CENTER_HORIZONTAL);
                    String t=times.getString(i),label=daily?(i==0?L10n.t("Today"):dayName.format(in.parse(t))):(i==0?L10n.t("Now"):t.substring(11,13));
                    TextView l=text(label,11,ink(0x99),"sans-serif-medium");l.setGravity(Gravity.CENTER);col.addView(l,new LinearLayout.LayoutParams(-1,px(14)));
                    boolean isDay=daily||series.optJSONArray("is_day")==null||series.getJSONArray("is_day").optInt(i,1)==1;
                    Glyph g=new Glyph(getContext()).kind(Glyph.weather(codes.optInt(i),isDay)).color(ink(0xE6));LinearLayout.LayoutParams gp=new LinearLayout.LayoutParams(px(19),px(19));gp.topMargin=px(5);gp.bottomMargin=px(5);col.addView(g,gp);
                    TextView v;
                    if(daily){String hi=deg(series.getJSONArray("temperature_2m_max").getDouble(i)),lo=deg(series.getJSONArray("temperature_2m_min").getDouble(i));
                        SpannableString s=new SpannableString(hi+" "+lo);s.setSpan(new ForegroundColorSpan(ink(0x80)),hi.length()+1,s.length(),Spanned.SPAN_EXCLUSIVE_EXCLUSIVE);v=text("",12,ink(0xF2),"sans-serif-medium");v.setText(s);}
                    else v=text(deg(series.getJSONArray("temperature_2m").getDouble(i)),12.5f,ink(0xF2),"sans-serif-medium");
                    v.setGravity(Gravity.CENTER);col.addView(v,new LinearLayout.LayoutParams(-1,px(16)));
                    slots.addView(col,new LinearLayout.LayoutParams(0,-1,1));
                }
            }catch(Exception ignored){}
        };
        if(!animate||!motion()){build.run();return;}
        slots.animate().cancel();slots.animate().alpha(0).translationY(px(3)).setDuration(110).withEndAction(()->{build.run();slots.setTranslationY(-px(3));slots.animate().alpha(1).translationY(0).setDuration(300).setInterpolator(ease).start();}).start();
    }
    private void heroNow(){
        if(data==null){host.hero("weather",city(),error.getVisibility()==VISIBLE?error.getText()+L10n.t(". OK tries again."):L10n.t("Loading the forecast…"));return;}
        try{JSONObject now=data.getJSONObject("current"),day=data.getJSONObject("daily");
            String title=city()+"  "+deg(now.getDouble("temperature_2m"));
            String extra="";
            if(!Double.isNaN(now.optDouble("apparent_temperature",Double.NaN)))extra+=L10n.t(", feels like ")+deg(now.getDouble("apparent_temperature"));
            JSONArray pops=day.optJSONArray("precipitation_probability_max");if(pops!=null&&!pops.isNull(0))extra+=L10n.t(", chance of rain ")+pops.optInt(0)+"%";
            if("hub".equals(data.optString("source"))){
                // One line beside the row of cards: what happens next first, then how it feels, then the air.
                String first=data.optString("nowcast").isEmpty()?Glyph.weatherName(now.optInt("weather_code")):data.optString("nowcast");
                String d=first;
                if(!Double.isNaN(now.optDouble("apparent_temperature",Double.NaN)))d+=" · відчувається як "+deg(now.getDouble("apparent_temperature"));
                if(!data.optString("air").isEmpty())d+=" · "+data.optString("air");
                host.hero("weather:"+daily+d,title,d);return;
            }
            String detail=Glyph.weatherName(now.optInt("weather_code"))+extra+L10n.t(". High ")+deg(day.getJSONArray("temperature_2m_max").getDouble(0))+L10n.t(", low ")+deg(day.getJSONArray("temperature_2m_min").getDouble(0))+L10n.t(" · OK shows ")+(daily?L10n.t("the next hours"):L10n.t("the next days"));
            host.hero("weather:"+daily,title,detail);
        }catch(JSONException ignored){}
    }
}
