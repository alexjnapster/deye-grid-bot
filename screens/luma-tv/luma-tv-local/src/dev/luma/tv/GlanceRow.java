package dev.luma.tv.local;

import android.animation.ValueAnimator;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.view.*;
import android.view.animation.PathInterpolator;
import android.widget.*;
import java.util.*;
import org.json.*;

/** The house at a glance, beside the greeting: power from the grid, the battery, air-raid alerts and the next
 *  church service, from the home hub on the Mac (Hub). Four small glass cards in Luma's style; each is a control:
 *  focus tells the whole story in the greeting line, OK opens that page of the house dashboard app. With no data
 *  ever received the row stays hidden; with the Mac offline it dims and says how old its data is. */
final class GlanceRow extends FrameLayout implements Hub.Listener {
    static final float W=456,H=82,CARD_W=108,GAP=8;
    static final String DASH_PKG="com.deye.tvdash";
    interface Nav { View up(); View down(float screenX); }
    final WidgetBoard.Host host;
    final Nav nav;
    final ArrayList<Card> cards=new ArrayList<>();
    final Card grid,battery,air,church;
    final PathInterpolator ease=new PathInterpolator(.22f,1f,.36f,1f);
    final android.view.animation.Interpolator spring=t->{if(t>=1)return 1;double time=t*.42,f=24,d=.7,q=f*Math.sqrt(1-d*d);return (float)(1-Math.exp(-d*f*time)*(Math.cos(q*time)+d*f/q*Math.sin(q*time)));};
    JSONObject data;boolean online=true,active;
    ValueAnimator pulse;

    GlanceRow(Context context,WidgetBoard.Host host,Nav nav){
        super(context);this.host=host;this.nav=nav;setClipChildren(false);setClipToPadding(false);
        grid=add("bolt","Світло","energy");battery=add("battery","Батарея","energy");air=add("siren","Тривога","energy");church=add("church","Церква","church");
        setVisibility(INVISIBLE);
        data=Hub.last(context);if(data!=null)fill();
    }
    private Card add(String glyph,String label,String tab){Card c=new Card(cards.size(),glyph,label,tab);addView(c,pos(CARD_W,H,cards.size()*(CARD_W+GAP),0));cards.add(c);return c;}
    /** Equal cards; always equal: the reason shrinks to fit rather than widening its card. */
    private void layoutCards(){
        float wide=CARD_W,rest=(W-wide-3*GAP)/3f,x=0;
        for(Card c:cards){float w=c==air?wide:rest;if(!air.alarm)w=CARD_W;c.resize(w,x);x+=w+GAP;}
    }
    int px(float v){return Math.round(v*host.unit());}
    LayoutParams pos(float w,float h,float x,float y){LayoutParams p=new LayoutParams(px(w),px(h));p.leftMargin=px(x);p.topMargin=px(y);return p;}
    int ink(int alpha){return (alpha<<24)|(host.light()?0x1D1D1F:0xFFFFFF);}

    void setActive(boolean value){
        if(value==active)return;active=value;
        if(value){Hub.add(getContext(),this);Hub.refresh();}else{Hub.remove(this);removeCallbacks(churchSecond);removeCallbacks(churchBoundary);}
        syncPulse(); // inactive: resets, so the next return to Home breathes again
    }
    @Override protected void onDetachedFromWindow(){setActive(false);super.onDetachedFromWindow();}
    @Override public void onHub(JSONObject d,boolean on){data=d;online=on;fill();}
    /** The last 15 minutes before a service: a live mm:ss on the church card, one TextView touched once a second. */
    private double churchStart=-1;
    private final Runnable churchSecond=new Runnable(){public void run(){
        if(!active||churchStart<0)return;long now=System.currentTimeMillis()/1000;
        if(now>=churchStart||(churchStart-now<=300&&!"Починаємо".contentEquals(church.label.getText()))){fill();return;}
        church.value.setText(ChurchPage.mmss((long)Math.ceil(churchStart-now)));
        church.dot.progress((float)Math.max(.04,1-(churchStart-now)/900.0));
        postDelayed(this,1000-System.currentTimeMillis()%1000+5);}};
    private final Runnable churchBoundary=()->{if(active)fill();};
    View first(){return cards.get(0);}
    View nearest(float x){Card best=null;float d=Float.MAX_VALUE;int[] l=new int[2];for(Card c:cards){c.getLocationOnScreen(l);float e=Math.abs(l[0]+c.getWidth()/2f-x);if(e<d){d=e;best=c;}}return best;}
    boolean shown(){return getVisibility()==VISIBLE;}

    /* ---------- the words ---------- */
    static String dur(long sec){
        sec=Math.max(0,sec);long d=sec/86400,h=sec%86400/3600,m=sec%3600/60;
        if(d>0)return d+" д "+h+" год";if(h>0)return m>0?h+" год "+m+" хв":h+" год";return m+" хв";
    }
    static String clock(double ts){Calendar c=Calendar.getInstance();c.setTimeInMillis((long)(ts*1000));return String.format(Locale.US,"%02d:%02d",c.get(Calendar.HOUR_OF_DAY),c.get(Calendar.MINUTE));}
    static String kw(double w){w=Math.abs(w);return w>=1000?String.format(Locale.US,"%.1f",w/1000).replace('.',',')+" кВт":Math.round(w)+" Вт";}
    private static final String[] DAYS={"Нд","Пн","Вт","Ср","Чт","Пт","Сб"};
    static String day(double ts,long now){
        Calendar a=Calendar.getInstance(),b=Calendar.getInstance();a.setTimeInMillis(now*1000);b.setTimeInMillis((long)(ts*1000));
        int diff=(b.get(Calendar.YEAR)-a.get(Calendar.YEAR))*400+b.get(Calendar.DAY_OF_YEAR)-a.get(Calendar.DAY_OF_YEAR);
        return diff==0?"Сьогодні":diff==1?"Завтра":DAYS[b.get(Calendar.DAY_OF_WEEK)-1];
    }

    private void fill(){
        if(data==null)return;
        long now=System.currentTimeMillis()/1000,age=Hub.ageSeconds();
        // Old measurements must never look live: the data's own age (power.collected_at, else written) counts too,
        // not only the Mac link. «дані N хв тому» from 5 min, dimmed from 10 min. A missing field = fresh.
        JSONObject p0=data.optJSONObject("power");
        double mAt=p0==null?0:p0.optDouble("collected_at",p0.optDouble("written",0));if(Double.isNaN(mAt))mAt=0;
        long mAge=mAt>0?Math.max(0,now-(long)mAt):0;
        boolean lost=!online&&age>300,old=!lost&&mAge>=600;
        boolean stale=lost||old;
        if(getVisibility()!=VISIBLE){setVisibility(VISIBLE);if(host.motion()){setAlpha(0);setTranslationX(px(12));animate().alpha(stale?.55f:1).translationX(0).setDuration(420).setInterpolator(ease).start();}}
        else{animate().cancel();setAlpha(stale?.55f:1);setTranslationX(0);}
        String ago=lost?"Немає зв’язку · дані "+dur(age)+" тому":mAge>=300?"дані "+dur(mAge)+" тому":"";
        JSONObject p=data.optJSONObject("power"),a=data.optJSONObject("air"),s=data.optJSONObject("schedule"),ch=ChurchPage.testShift(getContext(),data.optJSONObject("church"));
        String next=s==null?"":s.optString("next","");
        // Power from the grid.
        if(p!=null&&p.has("grid")){
            boolean on="on".equals(p.optString("grid"));double since=p.optDouble("since",0);String lasting=since>0?dur(now-(long)since):"";
            int v=(int)Math.round(p.optDouble("voltage",0));
            grid.dot.progress(1f);
            String bad=p.optString("unusable","");
            // The bot's «good time for heavy appliances», only with a full battery and no alert (an alert always wins).
            JSONObject sm0=data.optJSONObject("smart"),ah=sm0==null?null:sm0.optJSONObject("appliance_hint");
            JSONObject air0=data.optJSONObject("air");
            boolean goNow=on&&ah!=null&&"go".equals(ah.optString("kind"))&&p.optDouble("soc",0)>=90&&(air0==null||!air0.optBoolean("active"));
            grid.set(on?"bolt":"bolt-off",on?"Є":"Немає",on?(lasting+(v>100?" · "+v+" В":"")):!bad.isEmpty()?bad:(lasting.isEmpty()?"":"вже "+lasting),on?0xFF34C759:0xFFFF9F0A,false,
                "Світло"+(lasting.isEmpty()?"":" · "+(on?"уже ":"вже ")+lasting)+"\u001F"+(on?"Світло є":"Світла немає"),
                join(ago,goNow?"гарний час для потужних приладів":"",!on&&!bad.isEmpty()?bad:"",since>0?(on?"з ":"з ")+clock(since):"",on&&v>100?v+" В":"",next));
        } else {grid.dot.progress(1f);grid.set("bolt","—","немає даних",ink(0x66),false,"Світло","Немає даних від інвертора");}
        // Battery.
        if(p!=null&&!p.isNull("soc")){
            int soc=(int)Math.round(p.optDouble("soc"));double bw=p.optDouble("battery_w",0),left=p.optDouble("hours_left",0),load=p.optDouble("load_w",0);
            JSONObject tl=p.optJSONObject("time_left_smoothed");
            if(tl!=null&&!tl.isNull("hours")){left=tl.optDouble("hours",left);bw=Math.max(bw,tl.optDouble("load_w",bw));}
            // The bot's own estimate when it has one, so every screen agrees with Telegram.
            JSONObject sm=data.optJSONObject("smart"),rd=sm==null?null:sm.optJSONObject("readiness");
            boolean gridOn="on".equals(p.optString("grid",""));
            if(!gridOn&&rd!=null&&rd.optDouble("hours",-1)>0)left=rd.optDouble("hours");
            // The bot's learned runtime (from real outages) wins over every local estimate while the light is out.
            JSONObject rl=sm==null?null:sm.optJSONObject("runtime_learned");
            if(!gridOn&&rl!=null&&rl.optLong("seconds",0)>0){long u=rl.optLong("until",0),tn=System.currentTimeMillis()/1000;left=(u>tn?u-tn:rl.optLong("seconds"))/3600.0;}
            // Rounded the way people say it: minutes to 10 under 3 h, half hours under a day, then days.
            String lasts=left>=48?"≈ "+Math.round(left/24)+" доби":left>=24?"понад добу":left>=3?"≈ "+(Math.round(left*2)/2.0+"").replace(".0","").replace(".5",",5")+" год":"≈ "+dur((long)(Math.round(left*6)*600));
            // With the grid on, the bot's readiness: how long the battery would last if the light went out now.
            double rh=rd==null?-1:rd.optDouble("hours",-1);
            if(gridOn&&rl!=null&&rl.optLong("seconds",0)>0){long u=rl.optLong("until",0),tn=System.currentTimeMillis()/1000;rh=(u>tn?u-tn:rl.optLong("seconds"))/3600.0;}
            String ready=gridOn&&rh>0?(rh>=24?"понад добу":rh>=3?"≈ "+(Math.round(rh*2)/2.0+"").replace(".0","").replace(".5",",5")+" год":"≈ "+dur((long)(Math.round(rh*6)*600)))+" у запасі":"";
            // Charging: time to 100% at the current speed (the bot's figure when it has one, else the Hub's estimate).
            JSONObject ef=p.optJSONObject("eta_full");long efm=ef==null?0:ef.optLong("minutes",0);
            String efs=ef==null?"":ef.optString("short","");if("null".equals(efs))efs="";
            String full=efm>0?"до 100% ≈ "+(efs.isEmpty()?dur(efm*60):efs):"";
            long fm=ef==null?0:ef.optLong("fast_minutes",0);
            String fast=fm>0?"на "+ef.optInt("fast_amps")+" А ≈ "+dur(fm*60):"";
            // The light is on but the battery isn't charging (bot: weak grid, over the grid limit, BMS, relay). Shown after
            // 5 min on the grid, never for the BMS resting near full. Rides on smart.charging_check from the Hub feed.
            JSONObject cc=sm==null?null:sm.optJSONObject("charging_check");
            String ccr=cc==null||cc.optBoolean("ok",true)?"":cc.optString("reason","not_charging");
            if("bms_limit".equals(ccr)&&cc.optDouble("soc",0)>=90)ccr="";
            if(!gridOn||p.optDouble("since",0)>now-300)ccr="";
            String nc="weak_grid".equals(ccr)?"мережа слабка · вимкніть потужні прилади":"over_limit".equals(ccr)?"понад ліміт мережі · вимкніть прилад"
                :"bms_limit".equals(ccr)?"BMS не дозволяє заряд":ccr.isEmpty()?"":"не заряджається";
            String sub=!nc.isEmpty()?nc:bw>30&&left>0&&!gridOn?lasts:!full.isEmpty()?full:!ready.isEmpty()?ready:bw>30&&left>0?lasts:bw<-30?"заряджається":soc>=99?"повна":"у спокої";
            battery.glyph.level(soc/100f);battery.dot.progress(soc/100f);
            battery.set("battery",soc+"%",sub,!nc.isEmpty()?0xFFFF9F0A:soc<25?0xFFFF453A:soc<50?0xFFFF9F0A:0xFF34C759,false,
                "Батарея · "+soc+"%"+"\u001F"+(!nc.isEmpty()?cap(cc.optString("text",nc)):bw>30&&left>0?"Вистачить "+lasts.replace("≈ ","≈ на "):bw<-30||!full.isEmpty()?"Заряджається"+(full.isEmpty()?"":" · "+full+" · "+clock(ef.optLong("at"))):soc>=99?"Повна":"У спокої"),
                join(ago,tl!=null&&!tl.isNull("avg_load_w")&&bw>30?"середнє "+kw(tl.optDouble("avg_load_w"))+" за годину":"",bw<-30?kw(bw):"",fast));
        } else {battery.dot.progress(1f);battery.set("battery","—","немає даних",ink(0x66),false,"Батарея","Немає даних від інвертора");}
        // Air-raid alert, with its reason.
        if(a!=null&&a.optBoolean("known",false)){
            boolean on=a.optBoolean("active");double since=a.optDouble("since",0);String why=a.optString("threats","").trim();
            java.util.List<String> tl=threats(a);String card=why,all=why;
            if(!tl.isEmpty()){card=tl.size()>2?tl.get(0)+", "+tl.get(1)+" +"+(tl.size()-2):android.text.TextUtils.join(", ",tl);all=android.text.TextUtils.join(" · ",tl);}
            String lasting=since>0?dur(now-(long)since):"";
            air.label.setText(on&&!lasting.isEmpty()?"уже "+lasting:"Тривога");air.fitLabel();
            air.dot.progress(1f);
            boolean neptun="neptun".equals(a.optString("threat_source",""))&&!why.isEmpty();
            // What flies at the city beats what is merely near: «Шахеди ×2 · 60 км · ≈ 21 хв до міста».
            String in=inbound(a.optJSONObject("inbound"));
            String near=on?(!in.isEmpty()?in:nearby(a.optJSONArray("nearby"))):"";
            // Alert data older than 3 min never reads as «усе спокійно» (the bot or both sources may be down).
            double chk=a.optDouble("checked",0);long airAge=chk>0?now-(long)chk:-1;
            String airOld=airAge>=180?"дані тривог застарілі · "+dur(airAge):"";
            // alerts.in.ua yellow level (a threat nearby, no alert here): calm true yellow #FFD60A, no pulse, no sound.
            boolean yel=!on&&"yellow".equals(a.optString("level",""));
            if(yel){
                JSONObject w=a.optJSONObject("warn");String wt=a.optString("warn_text","").trim();
                if(wt.isEmpty()||"null".equals(wt))wt=w!=null?w.optString("place","").trim():"";
                if(wt.isEmpty())wt=card.replaceAll("[\\x{1F300}-\\x{1FAFF}\\x{2600}-\\x{27BF}]\\s*","").trim();
                wt=wt.replaceFirst("^Загроза\\s*·?\\s*","");
                air.label.setText("Загроза");air.fitLabel();
                air.set("siren","Загроза",wt.isEmpty()?"поруч є загроза":cap(wt),0xFFFFD60A,false,
                    "Загроза"+(wt.isEmpty()?"":" · "+cap(wt))+"\u001F"+"Тривоги тут немає, але поруч є загроза",
                    join(ago,a.optString("place","").replace(" область"," обл.")));
            } else
            air.set("siren",on?"Тривога":"Немає",on?(why.isEmpty()?"причина невідома":cap(card)):(lasting.isEmpty()?"усе спокійно":"спокійно "+lasting),
                on?0xFFFF453A:0xFF34C759,on,
                on?a.optString("kind","Повітряна тривога")+(lasting.isEmpty()?"":" · уже "+lasting)+"\u001F"+(why.isEmpty()?"Причина невідома":cap(all))
                  :"Тривоги немає"+"\u001F"+"Усе спокійно",
                on&&(neptun||!near.isEmpty())
                  // NEPTUN's credit lives in Settings → About Luma (the owner asked for it off the alert itself).
                  ?join(ago,near,airOld)
                  :join(ago,a.optString("place","").replace(" область"," обл."),!on&&!lasting.isEmpty()?"без тривоги "+lasting:""));
        } else {air.label.setText("Тривога");air.dot.progress(1f);air.set("siren","—","немає даних",ink(0x66),false,"Тривога","Немає даних про тривоги");}
        if(a!=null&&a.optBoolean("known",false)&&!a.optBoolean("active")&&!"yellow".equals(a.optString("level",""))){
            double chk=a.optDouble("checked",0);long airAge=chk>0?now-(long)chk:-1;
            if(airAge>=180)air.set("siren","—","дані застарілі",ink(0x99),false,"Тривога"+"\u001F"+"Дані тривог застарілі · "+dur(airAge),join(ago,"оновлено "+dur(airAge)+" тому"));
        }
        // The next church service or meeting.
        JSONObject ev=null;JSONArray items=ch==null?null:ch.optJSONArray("items");
        if(items!=null)for(int i=0;i<items.length();i++){JSONObject e=items.optJSONObject(i);if(e!=null&&e.optDouble("end",e.optDouble("start",0)+5400)>now){ev=e;break;}}
        removeCallbacks(churchSecond);churchStart=-1;
        if(ev!=null){
            double st=ev.optDouble("start",0),en=ev.optDouble("end",st+5400);boolean now_=st<=now,soon=!now_&&st-now<=900;String title=ev.optString("title","");
            church.label.setText(now_?"Зараз іде":soon?(st-now<=300?"Починаємо":"Незабаром"):day(st,now));church.fitLabel();
            church.dot.progress(now_?(float)Math.min(1,(now-st)/Math.max(60,en-st)):soon?(float)Math.max(.04,1-(st-now)/900.0):(float)Math.max(.04,1-(st-now)/86400.0));
            long left=(long)(en-now);String rest=left>=3600?"ще "+dur(left):"ще "+Math.max(1,Math.round(left/60.0))+" хв";
            church.set("church",now_?"Зараз":soon?ChurchPage.mmss((long)Math.ceil(st-now)):clock(st),now_?title+" · "+rest:title,
                now_?0xFFFF6B6B:soon?(st-now<=300?0xFFFFC94D:0xFFFFB340):0xFF0A84FF,false,
                "Церква · "+(now_?"зараз іде":soon?"початок о "+clock(st):day(st,now))+"\u001F"+title,
                join(clock(st)+"–"+clock(en),now_?rest:"",street(ch.optString("address",""))));
            if(soon){churchStart=st;postDelayed(churchSecond,1000-System.currentTimeMillis()%1000+5);}
            else if(active){long b=(long)(now_?en:st-900)-now;if(b>0&&b<3600){removeCallbacks(churchBoundary);postDelayed(churchBoundary,b*1000+300);}}
        } else {church.label.setText("Церква");church.dot.progress(1f);church.set("church","—","немає подій",ink(0x66),false,"Церква","Найближчих подій немає");}
        boolean wasWide=cards.get(2).w>CARD_W;if(wasWide!=air.alarm||cards.get(0).w==0)layoutCards();
        syncPulse();
    }
    /** "Далі: Біблійне вивчення, ср о 18:30" for the event after the next one. */
    private static String following(JSONArray items,JSONObject ev,long now){
        boolean seen=false;
        for(int i=0;i<items.length();i++){JSONObject e=items.optJSONObject(i);if(e==null)continue;if(e==ev){seen=true;continue;}
            if(seen){double st=e.optDouble("start",0);return "Далі: "+e.optString("title","")+", "+day(st,now).toLowerCase(Locale.ROOT)+" о "+clock(st);}}
        return "";
    }
    /** Threat types, short, from the bot's codes; falls back to the reason text without its emoji. */
    static java.util.List<String> threats(JSONObject a){
        java.util.List<String> out=new java.util.ArrayList<>();JSONArray c=a.optJSONArray("threat_codes");
        if(c!=null)for(int i=0;i<c.length();i++){String n=SHORT.get(c.optString(i));if(n!=null)out.add(n);}
        if(out.isEmpty())for(String x:a.optString("threats","").split("\\s*[,;]\\s*")){String t=x.replaceAll("^[^\\p{L}\\p{N}(]+","").trim();if(!t.isEmpty())out.add(t);}
        return out;
    }
    static final java.util.Map<String,String> SHORT=new java.util.HashMap<>();
    static{String[] k={"guided_aerial_bombs","КАБ","drones","ударні БпЛА","ballistic_missiles","балістика","cruise_missiles","крилаті ракети",
        "unspecified_missiles","ракети","mig31k_departure","МіГ-31К","strategic_aircraft_activity","стратегічна авіація",
        "tactic_aircraft_activity","тактична авіація","air_defense","робота ППО","recon_drones","розвідувальні БпЛА"};
        for(int i=0;i<k.length;i+=2)SHORT.put(k[i],k[i+1]);}
    /** The closest track near Dnipro: «Поруч: шахед · 25 км · → пн-зх». Empty when there is none. */
    /** The nearest track heading at the city (live.json air_alert.inbound), else "". */
    static String inbound(JSONObject ib){
        if(ib==null||ib.isNull("km"))return "";
        String t=ib.optString("type","").toLowerCase(Locale.ROOT);
        String what=t.contains("fpv")?"FPV-дрон":t.contains("drone")?"дрон":t.contains("ballistic")?"балістика":t.contains("missile")?"ракета":t.contains("bomb")?"КАБ":"ціль";
        int cnt=ib.optInt("count",1);
        StringBuilder b=new StringBuilder("На місто: ").append(what);
        if(cnt>1)b.append(" ×").append(cnt);
        b.append(" · ").append(Math.round(ib.optDouble("km"))).append(" км");
        if(!ib.isNull("eta_min")&&ib.optDouble("eta_min",-1)>=0)b.append(" · ≈ ").append(Math.round(ib.optDouble("eta_min"))).append(" хв до міста");
        return b.toString();
    }

    static String nearby(JSONArray list){
        if(list==null||list.length()==0)return "";JSONObject n=list.optJSONObject(0);if(n==null)return "";
        String t=n.optString("type","").toLowerCase(Locale.ROOT);
        String what=t.contains("shahed")||t.contains("drone")?"дрон":t.contains("missile")||t.contains("rocket")?"ракета":t.contains("kab")||t.contains("bomb")?"КАБ":t.contains("aircraft")||t.contains("plane")?"літак":"ціль";
        StringBuilder b=new StringBuilder("Поруч: ").append(what);
        // Under 3 km reads «над містом» (the owner's wording); an unknown distance is left out.
        boolean over=false;
        if(!n.isNull("km")&&n.optDouble("km",-1)>=0){double km=n.optDouble("km");over=km<3;b.append(" · ").append(over?"над містом":Math.round(km)+" км");}
        Object h=n.opt("heading");String dir="";
        if(h instanceof Number){String[] c={"пн","пн-сх","сх","пд-сх","пд","пд-зх","зх","пн-зх"};dir=c[(int)Math.round(((((Number)h).doubleValue()%360)+360)%360/45.0)%8];}
        else if(h instanceof String&&!((String)h).trim().isEmpty()&&!"null".equals(h))dir=((String)h).trim();
        if(!dir.isEmpty()&&!over)b.append(" · → ").append(dir);
        return b.toString();
    }
    /** «Пасічна вулиця, 39, Дніпро, 49000» → «Пасічна вулиця, 39». */
    private static String street(String a){String[] p=a.split(",");return p.length>=2?(p[0].trim()+", "+p[1].trim()):a;}
    private static String cap(String s){return s.isEmpty()?s:Character.toUpperCase(s.charAt(0))+s.substring(1);}
    private static String join(String... parts){StringBuilder b=new StringBuilder();for(String s:parts)if(s!=null&&!s.isEmpty()){if(b.length()>0)b.append(" · ");b.append(s);}return b.toString();}

    /** The alert's dot breathes three times when an alert starts or Home comes to the front, then stays lit: an
     *  endless pulse would redraw the whole launcher every frame for the hours an alert can last. */
    private boolean pulsed;
    private void syncPulse(){
        boolean want=false; // local10: no pulse; the ring and its colour glow carry the state, nothing animates.
        if(!want){pulsed=false;if(pulse!=null){pulse.cancel();pulse=null;}air.dot.setAlpha(1);return;}
        if(pulsed||pulse!=null)return;pulsed=true;
        pulse=ValueAnimator.ofFloat(1f,.2f);pulse.setDuration(700);pulse.setRepeatMode(ValueAnimator.REVERSE);pulse.setRepeatCount(5);
        pulse.addUpdateListener(v->air.dot.setAlpha((float)v.getAnimatedValue()));
        pulse.addListener(new android.animation.AnimatorListenerAdapter(){@Override public void onAnimationEnd(android.animation.Animator x){air.dot.setAlpha(1);pulse=null;}});
        pulse.start();
    }

    /** A thin status ring: a faint full track plus an arc in the state colour with a soft glow of the same colour.
     *  Battery = charge, alert / outage = time into the current hour, church = the day counting down to the service.
     *  Static: it draws only when its value changes. */
    static final class Ring extends View {
        private final android.graphics.Paint track=new android.graphics.Paint(android.graphics.Paint.ANTI_ALIAS_FLAG),
            arc=new android.graphics.Paint(android.graphics.Paint.ANTI_ALIAS_FLAG),core=new android.graphics.Paint(android.graphics.Paint.ANTI_ALIAS_FLAG);
        private final android.graphics.RectF box=new android.graphics.RectF();
        private int color=0xFF34C759;private float frac=1;
        Ring(android.content.Context c){super(c);
            track.setStyle(android.graphics.Paint.Style.STROKE);arc.setStyle(android.graphics.Paint.Style.STROKE);arc.setStrokeCap(android.graphics.Paint.Cap.ROUND);}
        void color(int c){if(c!=color){color=c;invalidate();}}
        void progress(float f){f=Math.max(0,Math.min(1,f));if(Math.abs(f-frac)>.002f){frac=f;invalidate();}}
        @Override protected void onDraw(android.graphics.Canvas c){
            float w=getWidth(),sw=Math.max(3f,w*.12f),pad=sw*1.5f;box.set(pad,pad,w-pad,getHeight()-pad);
            track.setStrokeWidth(sw);track.setColor(0x4DFFFFFF);c.drawOval(box,track);
            // Glow: a radial gradient in the state colour (GPU-friendly; no software layer, no shadow layer).
            float cx=w/2,cy=getHeight()/2f,gr=w/2;
            core.setShader(new android.graphics.RadialGradient(cx,cy,gr,new int[]{(color&0x00FFFFFF)|0x59000000,(color&0x00FFFFFF)|0x26000000,color&0x00FFFFFF},new float[]{.35f,.7f,1f},android.graphics.Shader.TileMode.CLAMP));
            c.drawCircle(cx,cy,gr,core);core.setShader(null);
            arc.setStrokeWidth(sw);arc.setColor(color);
            if(frac>=.999f)c.drawOval(box,arc);else c.drawArc(box,-90,360*Math.max(.03f,frac),false,arc);
        }
    }

    final class Card extends FrameLayout {
        final int index;final String tab;
        final Glyph glyph;final TextView label,value,sub;final Ring dot;
        boolean focused,alarm,warn;int accent=0xFF34C759;String heroTitle="",heroDetail="";float w;
        Card(int index,String kind,String name,String tab){
            super(GlanceRow.this.getContext());this.index=index;this.tab=tab;setClipChildren(false);
            glyph=new Glyph(getContext()).kind(kind);addView(glyph,pos(15,15,11,11));
            label=text(name,11,"sans-serif-medium");addView(label,pos(CARD_W-57,14,31,12));
            dot=new Ring(getContext());addView(dot,pos(16,16,CARD_W-24,10));
            value=text("—",22,"sans-serif-medium");value.setLetterSpacing(-.02f);value.setFontFeatureSettings("tnum");addView(value,pos(CARD_W-22,27,11,31));
            sub=text("",11,"sans-serif");sub.setFontFeatureSettings("tnum");addView(sub,pos(CARD_W-20,14,11,61));
            label.setFontFeatureSettings("tnum");
                        setPivotX(px(CARD_W/2));setPivotY(px(H/2));
            setFocusable(true);setFocusableInTouchMode(true);setSoundEffectsEnabled(false);
            setOnFocusChangeListener((v,f)->{
                focused=f;paint();animate().cancel();float s=f?1.05f:1;
                if(host.motion())animate().scaleX(s).scaleY(s).setDuration(f?460:300).setInterpolator(f?spring:ease).start();else{setScaleX(s);setScaleY(s);}
                if(f){host.hero("glance:"+index+":"+heroTitle+heroDetail,heroTitle,heroDetail);host.step(index);}
            });
            setOnClickListener(v->{host.open();open();});
            setOnKeyListener((v,key,e)->{
                if(e.getAction()!=KeyEvent.ACTION_DOWN)return false;
                if(key==KeyEvent.KEYCODE_DPAD_LEFT){if(index>0)cards.get(index-1).requestFocus();return true;}
                if(key==KeyEvent.KEYCODE_DPAD_RIGHT){if(index<cards.size()-1)cards.get(index+1).requestFocus();return true;}
                if(key==KeyEvent.KEYCODE_DPAD_UP){View up=nav.up();if(up!=null)up.requestFocus();return true;}
                if(key==KeyEvent.KEYCODE_DPAD_DOWN){int[] l=new int[2];getLocationOnScreen(l);View down=nav.down(l[0]+getWidth()/2f);if(down!=null)down.requestFocus();return true;}
                return false;
            });
            setContentDescription(name);
            paint();
        }
        TextView text(String v,float size,String family){
            TextView t=new TextView(getContext());t.setText(v);t.setTextSize(android.util.TypedValue.COMPLEX_UNIT_PX,px(size));t.setTypeface(Typeface.create(family,Typeface.NORMAL));
            t.setIncludeFontPadding(false);t.setSingleLine(true);Fit.noEllipsis(t);return t;
        }
        /** Width and position of the card (design units); its parts follow. */
        void resize(float width,float x){
            if(width==w&&getLayoutParams()!=null&&((LayoutParams)getLayoutParams()).leftMargin==px(x))return;w=width;
            LayoutParams me=(LayoutParams)getLayoutParams();me.width=px(width);me.leftMargin=px(x);setLayoutParams(me);
            ((LayoutParams)label.getLayoutParams()).width=px(width-57);((LayoutParams)dot.getLayoutParams()).leftMargin=px(width-24);
            ((LayoutParams)value.getLayoutParams()).width=px(width-22);((LayoutParams)sub.getLayoutParams()).width=px(width-20);
            setPivotX(px(width/2));requestLayout();fitValue();fitSub();fitLabel();
        }
        /** The big number shrinks (to 15 units at most) rather than being cut off: «Немає» in a narrow card. */
        void fitValue(){
            float room=px((w>0?w:CARD_W)-22),size=px(22);android.graphics.Paint p=new android.graphics.Paint(value.getPaint());
            p.setTextSize(size);while(size>px(15)&&p.measureText(value.getText().toString())>room){size-=1;p.setTextSize(size);}
            if(Math.abs(value.getTextSize()-size)>.1f)value.setTextSize(android.util.TypedValue.COMPLEX_UNIT_PX,size);
        }
        /** «Батарея» in a narrow card: smaller (to 9 units) before any ellipsis. */
        void fitLabel(){
            float room=px((w>0?w:CARD_W)-57),size=px(11);android.graphics.Paint p=new android.graphics.Paint(label.getPaint());
            p.setTextSize(size);while(size>px(9)&&p.measureText(label.getText().toString())>room){size-=.5f;p.setTextSize(size);}
            // Still too long at the smallest size: shorten the words, never an ellipsis («уже 5 год 25 хв» → «5 год 25 хв» → «5 год»).
            String t=label.getText().toString();
            while(p.measureText(t)>room){String n=t.startsWith("уже ")?t.substring(4):t.matches(".*\\d+ год \\d+ хв$")?t.replaceAll(" \\d+ хв$",""):null;if(n==null)break;t=n;}
            if(!t.contentEquals(label.getText()))label.setText(t);
            if(Math.abs(label.getTextSize()-size)>.1f)label.setTextSize(android.util.TypedValue.COMPLEX_UNIT_PX,size);
        }
        void fitSub(){
            float room=px((w>0?w:CARD_W)-20),size=px(11);android.graphics.Paint p=new android.graphics.Paint(sub.getPaint());
            p.setTextSize(size);while(size>px(9)&&p.measureText(sub.getText().toString())>room){size-=.5f;p.setTextSize(size);}
            // Still too long at the smallest size: show fewer items and a count («Ударні БпЛА +1»), never an ellipsis.
            String t=sub.getText().toString();
            while(p.measureText(t)>room){String c=Fit.fewer(t);if(c==null||c.equals(t))break;t=c;}
            if(!t.contentEquals(sub.getText()))sub.setText(t);
            if(Math.abs(sub.getTextSize()-size)>.1f)sub.setTextSize(android.util.TypedValue.COMPLEX_UNIT_PX,size);
        }
        void set(String kind,String v,String s,int color,boolean alarm,String title,String detail){
            glyph.kind(kind);
            if(!v.contentEquals(value.getText())){boolean had=value.getText().length()>0&&!"—".contentEquals(value.getText());value.setText(v);fitValue();
                if(had&&host.motion()&&isShown()){value.setAlpha(0);value.setTranslationY(px(3));value.animate().alpha(1).translationY(0).setDuration(260).setInterpolator(ease).start();}}
            if(!s.contentEquals(sub.getText())){sub.setText(s);fitSub();}
            warn=color==0xFFFF9F0A&&index==0;
            accent=color;this.alarm=alarm;heroTitle=title;heroDetail=detail;
            setContentDescription(title+". "+detail);
            paint();
            if(focused)host.hero("glance:"+index+":"+title+detail,title,detail);
        }
        void paint(){
            // Seamless glass, as Luma's own cards: light and translucent so the wallpaper shows through. Legibility
            // comes from the text itself (white with a soft dark shadow), not from darkening the card.
            GradientDrawable bg=new GradientDrawable(GradientDrawable.Orientation.TOP_BOTTOM,
                alarm?new int[]{0x66FF3B55,0x40B3122E}:focused?new int[]{0x47FFFFFF,0x2EFFFFFF}:new int[]{0x2BFFFFFF,0x17FFFFFF});
            bg.setCornerRadius(px(18));
            bg.setStroke(Math.max(1,px(focused?1.6f:.8f)),focused?0xE6FFFFFF:alarm?0xA6FF6B7F:warn?0x8CFF9F0A:0x33FFFFFF);
            setBackground(bg);
            if(android.os.Build.VERSION.SDK_INT>=28){int glow=alarm?0xFFFF2D46:focused?0xFFFFFFFF:0xFF000000;setOutlineSpotShadowColor(glow);setOutlineAmbientShadowColor(glow);}
            setElevation(px(focused?14:alarm?6:0));
            value.setTextColor(Color.WHITE);label.setTextColor(0xE6FFFFFF);sub.setTextColor(0xE6FFFFFF);
            if(value.getShadowRadius()==0)for(TextView t:new TextView[]{value,label,sub})t.setShadowLayer(px(3),0,px(.6f),0xB3000000);
            glyph.color(Color.WHITE);
            dot.color(accent);
        }
        void open(){
            if("church".equals(tab)){if(ChurchPage.openKioskApp(getContext()))return;host.start(new Intent(getContext(),KioskActivity.class).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));return;}
            Intent i=new Intent().setComponent(new ComponentName(DASH_PKG,DASH_PKG+".MainActivity")).putExtra("tab",tab).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            host.start(i);
        }
    }
}
