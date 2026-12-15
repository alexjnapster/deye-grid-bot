package dev.luma.tv.local;

import android.content.Context;
import android.content.Intent;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.view.*;
import android.widget.*;
import org.json.*;

/** The «Церква» tab. Native, no browser until asked for: the schedule on the left; on the right the next service
 *  large, with a countdown and the address, and two buttons that open Church UA full screen — «Реєстрація гостей»
 *  (the walk-in check-in form) and «Екран залу» (songs and slides, paired once with the presenter's code).
 *  Data comes from the hub (the Church UA public schedule), so the tab costs no WebView memory at all. */
final class ChurchPage extends FrameLayout implements Hub.Listener {
    static final String KIOSK="https://churches.tools/checkin/dnipro";
    static final float X=48,Y=170,LIST_W=256,H=330,NEXT_X=320,NEXT_W=376,DON_X=712,DON_W=200;
    final WidgetBoard.Host host;
    final TextView name,place,nextLabel,nextTitle,nextWhen,nextIn,nextWhere;TextView verse;
    final LinearLayout list;
    final TextView checkin,hall,songs;
    boolean active;
    /** The service in front: live from start to end (90 min when the schedule gives no end); in the last 15 minutes a
     *  live mm:ss countdown, updated once a second by touching only that one TextView. */
    static final long SOON=900;
    double curStart=-1,curEnd=-1;boolean live,last5;
    final View bar,barFill,glow;
    android.animation.ObjectAnimator breathe;
    private final Runnable second=new Runnable(){public void run(){
        long now=System.currentTimeMillis()/1000;
        if(curStart<0||now>=curStart||(!last5&&curStart-now<=300)){JSONObject last=Hub.last(getContext());if(last!=null)fill(last.optJSONObject("church"));return;}
        long r=(long)Math.ceil(curStart-now);
        nextIn.setText((last5?"Починаємо за ":"Початок через ")+mmss(r));
        if(last5)barFill.setScaleX((float)Math.max(.005,r/300.0));
        if(!active)return;
        postDelayed(this,1000-System.currentTimeMillis()%1000+5);}};
    /** Test hook for the live states: `settings put global luma_church_test <seconds>` moves the next event so it starts
     *  that many seconds from now (negative = already running). Unset (the normal case) changes nothing. */
    static JSONObject testShift(Context c,JSONObject ch){
        try{String v=android.provider.Settings.Global.getString(c.getContentResolver(),"luma_church_test");if(v==null||ch==null)return ch;
            if(v.trim().equals("empty")){JSONObject o=new JSONObject(ch.toString());o.put("items",new JSONArray());return o;} // QA: a day with nothing scheduled
            JSONObject o=new JSONObject(ch.toString());JSONArray it=o.optJSONArray("items");if(it==null||it.length()==0)return ch;
            long now=System.currentTimeMillis()/1000;JSONObject e=null;
            for(int i=0;i<it.length();i++){JSONObject x=it.optJSONObject(i);if(x!=null&&x.optDouble("end",x.optDouble("start")+5400)>now){e=x;break;}}
            if(e==null)return ch;double st=e.optDouble("start"),len=e.optDouble("end",st+5400)-st,ns=now+Long.parseLong(v.trim());
            e.put("start",ns);e.put("end",ns+len);return o;}catch(Exception x){return ch;}
    }
    static String mmss(long s){s=Math.max(0,s);return (s/60)+":"+(s%60<10?"0":"")+(s%60);}
    private final Runnable tick=new Runnable(){public void run(){JSONObject last=Hub.last(getContext());if(last!=null)fill(last.optJSONObject("church"));postDelayed(this,60000);}};

    ChurchPage(Context context,WidgetBoard.Host host){
        super(context);this.host=host;setClipChildren(false);
        TextView title=text(L10n.t("Church"),42,ink(0xFF),"sans-serif-medium");title.setLetterSpacing(-.035f);addView(title,pos(500,52,48,84));
        name=text("",15,ink(0xD9),"sans-serif-medium");addView(name,pos(560,20,49,138));
        place=text("",13,ink(0xB3),"sans-serif");place.setGravity(Gravity.RIGHT);addView(place,pos(420,18,492,140));
        // Schedule card.
        FrameLayout card=new FrameLayout(context);card.setBackground(glass(22));addView(card,pos(LIST_W,H,X,Y));
        card.addView(text(L10n.t("Schedule"),13,ink(0xB3),"sans-serif-medium"),pos(LIST_W-36,18,18,16));
        list=new LinearLayout(context);list.setOrientation(LinearLayout.VERTICAL);card.addView(list,pos(LIST_W-36,H-52,18,44));
        // The next service, large.
        FrameLayout next=new FrameLayout(context);next.setBackground(glass(22));next.setClipChildren(false);addView(next,pos(NEXT_W,H,NEXT_X,Y));
        nextLabel=text("НАСТУПНЕ ЗІБРАННЯ",12,ink(0xB3),"sans-serif-medium");nextLabel.setLetterSpacing(.08f);next.addView(nextLabel,pos(NEXT_W-56,16,28,26));
        nextTitle=text("—",36,ink(0xFF),"sans-serif-medium");nextTitle.setLetterSpacing(-.03f);next.addView(nextTitle,pos(NEXT_W-56,46,28,50));
        nextWhen=text("",20,ink(0xF2),"sans-serif");nextWhen.setFontFeatureSettings("tnum");next.addView(nextWhen,pos(NEXT_W-56,26,28,104));
        // A quiet day (nothing scheduled): Church UA's public verse of the day in the big card instead of an empty one.
        verse=text("",17,ink(0xE6),"sans-serif");verse.setSingleLine(false);verse.setMaxLines(5);verse.setLineSpacing(0,1.18f);verse.setVisibility(GONE);next.addView(verse,pos(NEXT_W-56,130,28,104));
        nextIn=text("",14,0xFF8CC8FF,"sans-serif-medium");nextIn.setFontFeatureSettings("tnum");next.addView(nextIn,pos(NEXT_W-56,20,28,138));
        nextWhere=text("",13,ink(0xB3),"sans-serif");next.addView(nextWhere,pos(NEXT_W-56,18,28,172));
        // The last five minutes: a warm golden glow breathing slowly behind the card.
        glow=new View(context);glow.setBackground(new GradientDrawable(GradientDrawable.Orientation.TOP_BOTTOM,new int[]{0x00FFB340,0x00FFB340}){{setGradientType(RADIAL_GRADIENT);setColors(new int[]{0x66FFB340,0x00FFB340});setGradientRadius(px(260));}});
        glow.setAlpha(0);addView(glow,0,pos(NEXT_W+120,H+120,NEXT_X-60,Y-60));
        // Hairline progress through the live service.
        bar=new View(context);GradientDrawable bd=new GradientDrawable();bd.setColor(0x24FFFFFF);bd.setCornerRadius(px(2));bar.setBackground(bd);
        bar.setVisibility(GONE);next.addView(bar,pos(NEXT_W-56,3,28,162));
        barFill=new View(context);GradientDrawable fd=new GradientDrawable(GradientDrawable.Orientation.LEFT_RIGHT,new int[]{0xFFFF8A8A,0xFFFFD1D1});fd.setCornerRadius(px(2));
        barFill.setBackground(fd);barFill.setPivotX(0);barFill.setVisibility(GONE);next.addView(barFill,pos(NEXT_W-56,3,28,162));
        checkin=button("Church UA","Застосунок Church UA на весь екран");next.addView(checkin,pos(156,48,28,H-76));
        hall=button("Екран залу","Пісні та слайди служіння на весь екран");next.addView(hall,pos(156,48,28+156+12,H-76));
        songs=button("♪  Пісні","Пісні на весь екран: номер пісні, пісенник, обкладинки");addView(songs,pos(132,40,912-132,86));
        songs.setOnClickListener(v->getContext().startActivity(new Intent(getContext(),PresenterActivity.class)));
        songs.setOnKeyListener((v,k,e)->{if(e.getAction()!=KeyEvent.ACTION_DOWN)return false;if(k==KeyEvent.KEYCODE_DPAD_DOWN){focusTarget().requestFocus();return true;}return k==KeyEvent.KEYCODE_DPAD_RIGHT||k==KeyEvent.KEYCODE_DPAD_LEFT;});
        checkin.setOnClickListener(v->open(false));hall.setOnClickListener(v->open(true));
        checkin.setOnKeyListener((v,k,e)->{if(e.getAction()!=KeyEvent.ACTION_DOWN)return false;if(k==KeyEvent.KEYCODE_DPAD_RIGHT){hall.requestFocus();return true;}if(k==KeyEvent.KEYCODE_DPAD_UP){songs.requestFocus();return true;}return k==KeyEvent.KEYCODE_DPAD_LEFT||k==KeyEvent.KEYCODE_DPAD_DOWN;});
        hall.setOnKeyListener((v,k,e)->{if(e.getAction()!=KeyEvent.ACTION_DOWN)return false;if(k==KeyEvent.KEYCODE_DPAD_LEFT){checkin.requestFocus();return true;}if(k==KeyEvent.KEYCODE_DPAD_UP){songs.requestFocus();return true;}return k==KeyEvent.KEYCODE_DPAD_RIGHT||k==KeyEvent.KEYCODE_DPAD_DOWN;});
        // Donation: a scannable QR on a white tile (the tile is the quiet zone) plus the card number. Values live in
        // res/values/donate.xml; tools/make-donate-qr.py redraws the QR when the link changes.
        FrameLayout don=new FrameLayout(context);don.setBackground(glass(22));addView(don,pos(DON_W,H,DON_X,Y));
        TextView dl=text("ПОЖЕРТВА НА СЛУЖІННЯ",11,ink(0xB3),"sans-serif-medium");dl.setLetterSpacing(.06f);dl.setGravity(Gravity.CENTER_HORIZONTAL);don.addView(dl,pos(DON_W-24,16,12,24));
        FrameLayout tile=new FrameLayout(context);GradientDrawable td=new GradientDrawable();td.setColor(Color.WHITE);td.setCornerRadius(px(16));tile.setBackground(td);
        tile.setElevation(px(6));don.addView(tile,pos(156,156,(DON_W-156)/2,52));
        ImageView qr=new ImageView(context);qr.setScaleType(ImageView.ScaleType.CENTER);
        android.graphics.drawable.Drawable qd=context.getResources().getDrawable(R.drawable.donate_qr,null);qd.setFilterBitmap(false);qr.setImageDrawable(qd);
        qr.setContentDescription("QR-код для пожертви");tile.addView(qr,new FrameLayout.LayoutParams(-1,-1));
        TextView cap=text(context.getString(R.string.donate_caption),11,ink(0xE6),"sans-serif-medium");cap.setGravity(Gravity.CENTER_HORIZONTAL);don.addView(cap,pos(DON_W-20,16,10,222));
        TextView cl=text("Картка",10,ink(0x99),"sans-serif");cl.setGravity(Gravity.CENTER_HORIZONTAL);don.addView(cl,pos(DON_W-24,14,12,256));
        TextView cn=text(context.getString(R.string.donate_card),13,ink(0xF2),"monospace");cn.setGravity(Gravity.CENTER_HORIZONTAL);cn.setTextIsSelectable(false);don.addView(cn,pos(DON_W-16,20,8,272));
        TextView scan=text("Наведіть камеру телефона",10,ink(0x99),"sans-serif");scan.setGravity(Gravity.CENTER_HORIZONTAL);don.addView(scan,pos(DON_W-24,14,12,300));
        TextView hint=text("OK — відкрити на весь екран  ·  Назад — до вкладок",12,ink(0x99),"sans-serif");addView(hint,pos(NEXT_W,16,NEXT_X+2,Y+H+10));
        JSONObject last=Hub.last(context);fill(last==null?null:last.optJSONObject("church"));
    }
    int px(float v){return Math.round(v*host.unit());}
    /** White text on smoked glass in both themes: readable over any wallpaper. */
    int ink(int a){return (a<<24)|0xFFFFFF;}
    LayoutParams pos(float w,float h,float x,float y){LayoutParams p=new LayoutParams(px(w),px(h));p.leftMargin=px(x);p.topMargin=px(y);return p;}
    GradientDrawable glass(float r){GradientDrawable d=new GradientDrawable(GradientDrawable.Orientation.TOP_BOTTOM,new int[]{0x2BFFFFFF,0x17FFFFFF});d.setCornerRadius(px(r));d.setStroke(Math.max(1,px(.8f)),0x33FFFFFF);return d;}
    TextView text(String v,float size,int color,String family){
        TextView t=new TextView(getContext());t.setText(v);t.setTextColor(color);t.setTextSize(android.util.TypedValue.COMPLEX_UNIT_PX,px(size));t.setTypeface(Typeface.create(family,Typeface.NORMAL));
        t.setIncludeFontPadding(false);t.setSingleLine(true);t.setEllipsize(android.text.TextUtils.TruncateAt.END);t.setShadowLayer(px(2.5f),0,px(.5f),0x99000000);return t;
    }
    private GradientDrawable pill(boolean f){GradientDrawable d=new GradientDrawable();d.setCornerRadius(px(26));if(f)d.setColor(0xFAFFFFFF);else{d.setColor(0x24FFFFFF);d.setStroke(Math.max(1,px(.8f)),0x47FFFFFF);}return d;}
    private TextView button(String label,String says){
        final TextView b=text(label,14,Color.WHITE,"sans-serif-medium");b.setGravity(Gravity.CENTER);b.setBackground(pill(false));b.setFocusable(true);b.setContentDescription(says);
        b.setOnFocusChangeListener((v,f)->{b.setBackground(pill(f));b.setTextColor(f?0xFF1D1D1F:Color.WHITE);b.setShadowLayer(f?0:px(2.5f),0,f?0:px(.5f),0x99000000);
            v.setElevation(px(f?10:0));
            if(host.motion())v.animate().scaleX(f?1.05f:1).scaleY(f?1.05f:1).setDuration(f?380:240).start();else{v.setScaleX(f?1.05f:1);v.setScaleY(f?1.05f:1);}});
        return b;
    }
    /** The Church UA kiosk app (ua.church.kiosk), when installed, is what «Церква» opens; Back in it returns to Luma.
     *  Without it the built-in web kiosk opens as before. */
    static final String KIOSK_APP="ua.church.kiosk";
    static boolean openKioskApp(Context c){
        try{Intent i=c.getPackageManager().getLeanbackLaunchIntentForPackage(KIOSK_APP);
            if(i==null)i=c.getPackageManager().getLaunchIntentForPackage(KIOSK_APP);
            if(i==null)return false;
            c.startActivity(i.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));return true;}catch(RuntimeException e){return false;}
    }
    private void open(boolean hallScreen){
        if(!hallScreen&&openKioskApp(getContext()))return;
        getContext().startActivity(new Intent(getContext(),KioskActivity.class).putExtra(KioskActivity.EXTRA_HALL,hallScreen));}
    /** During the service the hall screen (songs and slides) is what is useful, so it gets the focus first. */
    View focusTarget(){return live||last5?hall:checkin;}
    private void setGlow(boolean on){
        if(on){if(breathe==null||!breathe.isRunning()){
                if(host.motion()){breathe=android.animation.ObjectAnimator.ofFloat(glow,"alpha",.45f,1f);breathe.setDuration(4000);
                    breathe.setRepeatMode(android.animation.ValueAnimator.REVERSE);breathe.setRepeatCount(android.animation.ValueAnimator.INFINITE);breathe.start();}
                else glow.setAlpha(.8f);}}
        else{if(breathe!=null){breathe.cancel();breathe=null;}if(glow.getAlpha()>0)glow.animate().alpha(0).setDuration(600).start();}
    }

    /** The tab is in front (true) or left / Home paused (false). */
    void setActive(boolean value){
        if(value==active)return;active=value;
        // The owner wants no screensaver while the «Церква» tab is open: keep the screen on exactly while it is in
        // front (a view flag, so Android drops it the moment the tab is left or Home pauses; no wake lock to leak).
        setKeepScreenOn(value);
        if(value){Hub.add(getContext(),this);Hub.refresh();removeCallbacks(tick);post(tick);}
        else{Hub.remove(this);removeCallbacks(tick);removeCallbacks(second);if(breathe!=null){breathe.cancel();breathe=null;}}
    }
    @Override protected void onDetachedFromWindow(){setActive(false);super.onDetachedFromWindow();}

    @Override public void onHub(JSONObject d,boolean online){fill(d==null?null:d.optJSONObject("church"));}
    private void fill(JSONObject ch){fillNow(testShift(getContext(),ch));}
    private static String kind(String k){switch(k){case "service":return "Богослужіння";case "study":return "Вивчення Біблії";case "youth":return "Молодь";case "prayer":return "Молитва";case "meeting":return "Зустріч";default:return "";}}
    private static String in(long s){
        if(s<3600)return "через "+Math.max(1,s/60)+" хв";
        long h=s/3600,m=(s%3600)/60;if(h<24)return "через "+h+" год"+(m>0&&h<6?" "+m+" хв":"");
        long d=(s+43200)/86400;return "через "+d+(d==1?" день":d<5?" дні":" днів");
    }
    private JSONArray lastItems;
    /** A service starts within the next hour, is on now, or ended less than an hour ago. */
    boolean nearService(){
        if(lastItems==null)return false;long now=System.currentTimeMillis()/1000;
        for(int i=0;i<lastItems.length();i++){JSONObject e=lastItems.optJSONObject(i);if(e==null)continue;double st=e.optDouble("start",0);if(st<=0)continue;double en=e.optDouble("end",st+5400);
            if(now>=st-3600&&now<=en+3600)return true;}
        return false;
    }
    private JSONObject lastCh;
    private void fillNow(JSONObject ch){
        lastCh=ch;
        lastItems=ch==null?null:ch.optJSONArray("items");
        list.removeAllViews();
        name.setText(ch==null?"":ch.optString("name",""));
        String addr=ch==null?"":ch.optString("address","");int cut=addr.indexOf(", 49");addr=cut>0?addr.substring(0,cut):addr;place.setText("");
        JSONArray items=ch==null?null:ch.optJSONArray("items");long now=System.currentTimeMillis()/1000;int shown=0;JSONObject first=null;
        if(items!=null)for(int i=0;i<items.length()&&shown<5;i++){
            JSONObject e=items.optJSONObject(i);if(e==null)continue;double st=e.optDouble("start",0),en=e.optDouble("end",st+5400);if(en<=now)continue;
            if(first==null)first=e;
            boolean live=st<=now;
            LinearLayout row=new LinearLayout(getContext());row.setOrientation(LinearLayout.HORIZONTAL);row.setGravity(Gravity.CENTER_VERTICAL);
            LinearLayout when=new LinearLayout(getContext());when.setOrientation(LinearLayout.VERTICAL);when.setGravity(Gravity.CENTER);
            when.setBackground(chip(live));
            TextView d=text(live?"зараз":GlanceRow.day(st,now),10.5f,live?Color.WHITE:ink(0xB3),"sans-serif-medium");d.setGravity(Gravity.CENTER);
            TextView t=text(GlanceRow.clock(st),15,ink(0xFF),"sans-serif-medium");t.setGravity(Gravity.CENTER);t.setFontFeatureSettings("tnum");
            when.addView(d,new LinearLayout.LayoutParams(-1,px(14)));when.addView(t,new LinearLayout.LayoutParams(-1,px(18)));
            row.addView(when,new LinearLayout.LayoutParams(px(64),px(42)));
            LinearLayout words=new LinearLayout(getContext());words.setOrientation(LinearLayout.VERTICAL);
            words.addView(text(e.optString("title",""),14,ink(0xF2),"sans-serif-medium"),new LinearLayout.LayoutParams(-1,px(18)));
            String k=kind(e.optString("kind",""));
            words.addView(text((k.isEmpty()?"":k+" · ")+"до "+GlanceRow.clock(en),11.5f,ink(0xB3),"sans-serif"),new LinearLayout.LayoutParams(-1,px(15)));
            LinearLayout.LayoutParams wl=new LinearLayout.LayoutParams(0,-2,1);wl.leftMargin=px(12);row.addView(words,wl);
            LinearLayout.LayoutParams rl=new LinearLayout.LayoutParams(-1,px(48));rl.bottomMargin=px(8);list.addView(row,rl);shown++;
        }
        if(shown==0)list.addView(text(L10n.t("No upcoming events"),13,ink(0xB3),"sans-serif"),new LinearLayout.LayoutParams(-1,px(20)));
        removeCallbacks(second);bar.setVisibility(GONE);barFill.setVisibility(GONE);nextIn.setTextColor(0xFF8CC8FF);nextLabel.setTextColor(ink(0xB3));
        boolean was5=last5;last5=false;nextIn.setTextSize(android.util.TypedValue.COMPLEX_UNIT_PX,px(14));
        verse.setVisibility(GONE);
        if(first==null){live=false;curStart=-1;nextWhen.setText("");nextIn.setText("");
            String[] v=ch==null?null:Votd.today(getContext(),()->{if(lastCh!=null)fillNow(lastCh);});
            if(v!=null){nextLabel.setText("ВІРШ ДНЯ");nextTitle.setText(v[0]);String src="Church UA · "+(v[2].startsWith("YV")||v[2].isEmpty()?"YouVersion":v[2]);
                android.text.SpannableStringBuilder sb=new android.text.SpannableStringBuilder("«"+v[1]+"»\n");int at=sb.length();sb.append(src);
                sb.setSpan(new android.text.style.AbsoluteSizeSpan(px(12)),at,sb.length(),0);sb.setSpan(new android.text.style.ForegroundColorSpan(ink(0x8C)),at,sb.length(),0);
                sb.setSpan(new android.text.style.LineHeightSpan.Standard(px(32)),at,sb.length(),0);
                verse.setText(sb);verse.setVisibility(VISIBLE);nextWhere.setText("");return;}
            nextLabel.setText("НАСТУПНЕ ЗІБРАННЯ");nextTitle.setText(ch==null?"Розклад завантажується":"Найближчих подій немає");nextWhere.setText(addr);return;}
        double st=first.optDouble("start",0),en=first.optDouble("end",st+5400);String k=kind(first.optString("kind",""));
        boolean wasLive=live;live=st<=now;boolean soon=!live&&st-now<=SOON;curStart=st;curEnd=en;last5=soon&&st-now<=300;
        if(live){
            android.text.SpannableString lab=new android.text.SpannableString("●  ЗАРАЗ ІДЕ");
            lab.setSpan(new android.text.style.ForegroundColorSpan(0xFFFF6B6B),0,1,0);nextLabel.setText(lab);nextLabel.setTextColor(0xFFFFB4B4);
        } else nextLabel.setText(last5?"ПОЧИНАЄМО":soon?"НЕЗАБАРОМ":("НАСТУПНЕ "+(k.isEmpty()?"ЗІБРАННЯ":k.toUpperCase(java.util.Locale.ROOT))));
        if(soon)nextLabel.setTextColor(0xFFFFD08A);
        nextTitle.setText(first.optString("title",""));
        nextWhen.setText((live?"":GlanceRow.day(st,now)+" · ")+GlanceRow.clock(st)+" – "+GlanceRow.clock(en));
        if(live){
            long left=(long)(en-now);nextIn.setText(left>=3600?"ще "+left/3600+" год"+(left%3600>=60?" "+(left%3600)/60+" хв":""):"ще "+Math.max(1,Math.round(left/60.0))+" хв");
            nextIn.setTextColor(0xFFFFB4B4);
            bar.setVisibility(VISIBLE);barFill.setVisibility(VISIBLE);barFill.setScaleX((float)Math.max(.01,Math.min(1,(now-st)/Math.max(60,en-st))));
            if(!wasLive&&checkin.hasFocus())hall.requestFocus();
        } else if(soon){nextIn.setTextColor(0xFFFFC46B);
            if(last5){nextIn.setTextSize(android.util.TypedValue.COMPLEX_UNIT_PX,px(19));
                GradientDrawable gd=new GradientDrawable(GradientDrawable.Orientation.LEFT_RIGHT,new int[]{0xFFFFB340,0xFFFFE0A3});gd.setCornerRadius(px(2));barFill.setBackground(gd);
                bar.setVisibility(VISIBLE);barFill.setVisibility(VISIBLE);
                if(!was5&&checkin.hasFocus())hall.requestFocus();}
            second.run();}
        if(!live){GradientDrawable fd=new GradientDrawable(GradientDrawable.Orientation.LEFT_RIGHT,new int[]{0xFFFF8A8A,0xFFFFD1D1});fd.setCornerRadius(px(2));if(!last5)barFill.setBackground(fd);}
        else{GradientDrawable fd=new GradientDrawable(GradientDrawable.Orientation.LEFT_RIGHT,new int[]{0xFFFF8A8A,0xFFFFD1D1});fd.setCornerRadius(px(2));barFill.setBackground(fd);}
        setGlow(last5);
        if((live&&!wasLive)||(last5&&!was5))for(View v:new View[]{nextLabel,nextTitle,nextWhen,nextIn,barFill}){
            if(host.motion()&&isShown()){v.setAlpha(0);v.animate().alpha(1).setDuration(700).start();}}
        else nextIn.setText(in((long)st-now));
        // Wake exactly at the next boundary (the countdown window, the start, the end) instead of waiting a minute.
        if(active){long b=(long)(live?en:soon?(last5?st:st-300):st-SOON)-now;if(b>0&&b<60){removeCallbacks(tick);postDelayed(tick,b*1000+300);}}
        nextWhere.setText(addr);
    }
    private GradientDrawable chip(boolean live){GradientDrawable d=new GradientDrawable();d.setCornerRadius(px(12));d.setColor(live?0xFF0A84FF:0x1FFFFFFF);return d;}
}
