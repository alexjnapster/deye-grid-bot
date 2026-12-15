package dev.luma.tv.local;

import android.app.Activity;
import android.content.Context;
import android.content.SharedPreferences;
import android.graphics.*;
import android.graphics.drawable.GradientDrawable;
import android.os.Bundle;
import android.text.TextUtils;
import android.util.TypedValue;
import android.view.*;
import android.widget.*;
import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import org.json.*;

/** Songs on the big screen, run with the TV remote. Only the lyrics are on screen; Down brings a small glass bar
 *  (covers, slide and song controls, the song picker, text size) that hides again on Up, Back or 3 s idle.
 *  Right/OK = next slide, Left = previous; past the last slide the next song of the list follows.
 *  Song order follows Church UA's rule (src/lib/worship/stanzas.ts songSequence): a refrain written once is sung
 *  after every verse that is not already followed by it. Songs come from the Mac (/api/songs: Church UA's public,
 *  approved, public-domain songs); with none published yet, a clearly marked demo set shows the screens. */
public final class PresenterActivity extends Activity {
    static final String EXTRA_NUMBER="number";
    // ---- data ----
    /** A song: demo ones carry plain lyrics; Church UA ones carry an id and get their words (sections + sung order)
     *  from the Mac when first opened. plan = the set's verse plan (verse numbers to sing), or null for all. */
    static final class Song{int no;String id,title,lyrics,book,credit="";boolean allowed=true,loading;JSONArray sections;int[] order,plan;
        Song copyWithPlan(){Song c=copy();c.plan=plan;return c;}
        Song copy(){Song c=new Song();c.no=no;c.id=id;c.title=title;c.lyrics=lyrics;c.book=book;c.credit=credit;c.allowed=allowed;c.sections=sections;c.order=order;return c;}}
    final List<String> setNames=new ArrayList<>();final List<List<Song>> sets=new ArrayList<>();Song chosen;String apiBase;
    static final class Slide{String label,text;int song;boolean status;}
    final List<List<Song>> books=new ArrayList<>();final List<String> bookNames=new ArrayList<>();int book=0,ownBook=-1;
    final List<Song> queue=new ArrayList<>();int cur=0;List<Slide> slides=new ArrayList<>();int slide=0;
    boolean demo;
    // ---- views ----
    FrameLayout root,stage,bar,cover,picker;TextView label,meta,lyrics,hint,next,demoTag,credit;LinearLayout dots;
    final List<View> barItems=new ArrayList<>();int barFocus=0;
    int coverIdx=-1;final String[] COVERS={"church","supper","prayer","schedule","donate"};
    String digits="";TextView pkNum,pkTitle,pkSub,pkBook;GridLayout pad;
    int sizeStep;float unit;final android.os.Handler h=new android.os.Handler();
    final Runnable hideBar=()->showBar(false);
    final android.animation.TimeInterpolator ease=new android.view.animation.PathInterpolator(.2f,0,0,1);

    int px(float v){return Math.round(v*unit);}
    @Override protected void onCreate(Bundle s){
        super.onCreate(s);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON|WindowManager.LayoutParams.FLAG_FULLSCREEN);
        getWindow().getDecorView().setSystemUiVisibility(View.SYSTEM_UI_FLAG_FULLSCREEN|View.SYSTEM_UI_FLAG_HIDE_NAVIGATION|View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY);
        unit=getResources().getDisplayMetrics().widthPixels/960f;
        sizeStep=prefs().getInt("size",0);
        root=new FrameLayout(this);setContentView(root);
        // The backdrop is painted once into a bitmap: the TV's GPU then only copies it while the words fade.
        ImageView bg=new ImageView(this);bg.setScaleType(ImageView.ScaleType.FIT_XY);root.addView(bg,-1,-1);
        bg.post(()->{int w=Math.max(1,bg.getWidth()/2),hh=Math.max(1,bg.getHeight()/2);Bitmap b=Bitmap.createBitmap(w,hh,Bitmap.Config.ARGB_8888);Canvas c=new Canvas(b);Paint p=new Paint(Paint.ANTI_ALIAS_FLAG|Paint.DITHER_FLAG);c.drawColor(0xFF04050A);
            p.setShader(new RadialGradient(w*.3f,0,w*.9f,new int[]{0xFF1D2347,0xFF0A0D1C,0x0004050A},new float[]{0,.55f,1},Shader.TileMode.CLAMP));c.drawRect(0,0,w,hh,p);
            p.setShader(new RadialGradient(w*.85f,hh*1.05f,w*.6f,new int[]{0x332A1E5C,0x00000000},null,Shader.TileMode.CLAMP));c.drawRect(0,0,w,hh,p);bg.setImageBitmap(b);});
        stage=new FrameLayout(this);root.addView(stage,-1,-1);
        label=t("",13,0xFFFFD27A,true);label.setLetterSpacing(.14f);stage.addView(label,at(400,20,64,40));
        meta=t("",13,0x8CFFFFFF,false);meta.setGravity(Gravity.RIGHT);stage.addView(meta,at(420,20,960-64-420,40));
        lyrics=t("",40,Color.WHITE,true);lyrics.setSingleLine(false);lyrics.setMaxLines(20);lyrics.setEllipsize(null);lyrics.setGravity(Gravity.CENTER_VERTICAL|Gravity.LEFT);
        lyrics.setShadowLayer(px(14),0,px(2),0x99000000);lyrics.setLineSpacing(0,1.12f);lyrics.setLetterSpacing(-.01f);stage.addView(lyrics,at(960-128,540-200,64,96));
        next=t("",13,0x66FFFFFF,false);stage.addView(next,at(700,18,64,540-78));
        dots=new LinearLayout(this);dots.setGravity(Gravity.CENTER_VERTICAL);stage.addView(dots,at(960-128,6,64,540-44));
        hint=t("",14,Color.WHITE,true);hint.setPadding(px(16),px(9),px(16),px(9));hint.setBackground(glass(18,false));hint.setAlpha(0);
        stage.addView(hint,atR(360,40,64,540-104));
        credit=t("",11,0x80FFFFFF,false);credit.setGravity(Gravity.RIGHT);root.addView(credit,at(560,14,960-64-560,540-22));
        demoTag=t("Демо-пісні: справжні збірники з’являться, щойно Church UA під’єднано",10,0x59FFFFFF,false);root.addView(demoTag,at(600,14,64,540-22));
        cover=new FrameLayout(this);cover.setAlpha(0);cover.setVisibility(View.GONE);root.addView(cover,-1,-1);
        buildBar();buildPicker();
        load();
    }
    SharedPreferences prefs(){return getSharedPreferences("presenter",MODE_PRIVATE);}
    TextView t(String v,float size,int color,boolean bold){TextView x=new TextView(this);x.setText(v);x.setTextColor(color);x.setTextSize(TypedValue.COMPLEX_UNIT_PX,px(size));
        x.setTypeface(Typeface.create(bold?"sans-serif-medium":"sans-serif",Typeface.NORMAL));x.setIncludeFontPadding(false);x.setSingleLine(true);return x;}
    FrameLayout.LayoutParams at(float w,float hh,float x,float y){FrameLayout.LayoutParams p=new FrameLayout.LayoutParams(px(w),px(hh));p.leftMargin=px(x);p.topMargin=px(y);return p;}
    FrameLayout.LayoutParams atR(float w,float hh,float right,float y){FrameLayout.LayoutParams p=new FrameLayout.LayoutParams(-2,px(hh));p.gravity=Gravity.RIGHT|Gravity.TOP;p.rightMargin=px(right);p.topMargin=px(y);return p;}
    GradientDrawable glass(float r,boolean on){GradientDrawable d=new GradientDrawable(GradientDrawable.Orientation.TOP_BOTTOM,on?new int[]{0xFFFFFFFF,0xFFF2F2F5}:new int[]{0x33FFFFFF,0x17FFFFFF});
        d.setCornerRadius(px(r));if(!on)d.setStroke(Math.max(1,px(.7f)),0x38FFFFFF);return d;}

    // ---------- songs ----------
    void load(){
        String page=Hub.page(this);
        WidgetBoard.IO.execute(()->{
            JSONObject got=null;
            try{URL u=new URL(page);apiBase=u.getProtocol()+"://"+u.getAuthority()+"/api/songs%s?"+(u.getQuery()==null?"":u.getQuery());URL api=new URL(String.format(apiBase,""));
                HttpURLConnection c=(HttpURLConnection)api.openConnection();c.setConnectTimeout(4000);c.setReadTimeout(15000);
                if(c.getResponseCode()==200)try(InputStream in=c.getInputStream();ByteArrayOutputStream o=new ByteArrayOutputStream()){byte[] b=new byte[8192];int n;while((n=in.read(b))>0)o.write(b,0,n);got=new JSONObject(new String(o.toByteArray(),StandardCharsets.UTF_8));}
                c.disconnect();}catch(Exception ignored){}
            final JSONObject d=got;h.post(()->fill(d));
        });
    }
    void fill(JSONObject d){
        JSONArray bs=d==null?null:d.optJSONArray("books");
        if(bs!=null)for(int i=0;i<bs.length();i++){JSONObject b=bs.optJSONObject(i);JSONArray ss=b.optJSONArray("songs");if(ss==null)continue;List<Song> l=new ArrayList<>();
            for(int j=0;j<ss.length();j++){JSONObject o=ss.optJSONObject(j);Song s=new Song();s.no=o.optInt("no",0);s.id=o.optString("id",null);s.title=o.optString("title");s.book=b.optString("title");l.add(s);}
            if(!l.isEmpty()){books.add(l);bookNames.add(b.optString("title","Пісенник"));if("own".equals(b.optString("source"))&&ownBook<0)ownBook=books.size()-1;}}
        {String last=prefs().getString("book_name","");int at=last.isEmpty()?-1:bookNames.indexOf(last);book=at>=0?at:Math.max(0,ownBook);}
        JSONArray st=d==null?null:d.optJSONArray("sets");
        if(st!=null)for(int i=0;i<st.length();i++){JSONObject t=st.optJSONObject(i);JSONArray it=t.optJSONArray("items");if(it==null)continue;List<Song> l=new ArrayList<>();
            for(int j=0;j<it.length();j++){JSONObject o=it.optJSONObject(j);Song base=byId(o.optString("song"));if(base==null)continue;Song c=base.copy();
                JSONArray pl=o.optJSONArray("plan");if(pl!=null&&pl.length()>0){c.plan=new int[pl.length()];for(int q=0;q<pl.length();q++)c.plan[q]=pl.optInt(q);}l.add(c);}
            if(!l.isEmpty()){sets.add(l);setNames.add(t.optString("title","Збірка"));}}
        demo=books.isEmpty()||"1".equals(android.provider.Settings.Global.getString(getContentResolver(),"luma_presenter_demo"));
        if(demo){books.clear();bookNames.clear();books.add(demoSongs());bookNames.add("Демо-збірник");book=0;}
        demoTag.setVisibility(demo?View.VISIBLE:View.GONE);
        int want=getIntent().getIntExtra(EXTRA_NUMBER,-1);Song s=want>0?find(want):null;
        if(s!=null){queue.add(s.copy());openSong(0,0,false);}else openPicker();
    }
    static List<Song> demoSongs(){
        String[][] d={{"127","Демо-пісня перша","Куплет 1\nПерший рядок першого куплету\nДругий рядок продовжує думку\nТретій рядок, і ще трохи слів\nЧетвертий рядок завершує куплет\n\nПриспів\nРядок приспіву перший\nРядок приспіву другий\nТретій рядок приспіву\nОстанній рядок приспіву\n\nКуплет 2\nПерший рядок другого куплету\nДругий рядок другого куплету\nТретій рядок другого куплету\nЧетвертий рядок другого куплету\n\nКуплет 3\nПерший рядок третього куплету\nДругий рядок третього куплету\nТретій рядок третього куплету\nЧетвертий рядок третього куплету"},
            {"45","Демо-пісня друга","Куплет 1\nРядок один\nРядок два\nРядок три\nРядок чотири\n\nПриспів\nПриспів, рядок перший\nПриспів, рядок другий\n\nКуплет 2\nРядок п’ять\nРядок шість\nРядок сім\nРядок вісім"},
            {"302","Демо-пісня третя","Перший рядок\nДругий рядок\nТретій рядок\nЧетвертий рядок\n\nП’ятий рядок\nШостий рядок\nСьомий рядок\nВосьмий рядок"}};
        List<Song> l=new ArrayList<>();for(String[] x:d){Song s=new Song();s.no=Integer.parseInt(x[0]);s.title=x[1];s.lyrics=x[2];s.book="Демо-збірник";l.add(s);}return l;
    }
    Song byId(String id){if(id==null)return null;for(List<Song> l:books)for(Song s:l)if(id.equals(s.id))return s;return null;}
    /** Words for Church UA songs come from the Mac on first use (the whole list at once), then the slides are rebuilt. */
    void ensureWords(List<Song> list){
        final List<Song> need=new ArrayList<>();StringBuilder ids=new StringBuilder();
        for(Song s:list)if(s.id!=null&&s.sections==null&&s.allowed&&!s.loading&&need.size()<50){need.add(s);s.loading=true;if(ids.length()>0)ids.append(',');ids.append(s.id);}
        if(need.isEmpty()||apiBase==null)return;final String url=String.format(apiBase,"/words")+"&ids="+ids;
        WidgetBoard.IO.execute(()->{JSONObject got=null;
            try{HttpURLConnection c=(HttpURLConnection)new URL(url).openConnection();c.setConnectTimeout(4000);c.setReadTimeout(20000);
                if(c.getResponseCode()==200)try(InputStream in=c.getInputStream();ByteArrayOutputStream o=new ByteArrayOutputStream()){byte[] b=new byte[8192];int n;while((n=in.read(b))>0)o.write(b,0,n);got=new JSONObject(new String(o.toByteArray(),StandardCharsets.UTF_8));}
                c.disconnect();}catch(Exception ignored){}
            final JSONObject d=got;h.post(()->{
                JSONArray ss=d==null?null:d.optJSONArray("songs");
                for(Song s:need){s.loading=false;JSONObject w=null;if(ss!=null)for(int i=0;i<ss.length();i++)if(s.id.equals(ss.optJSONObject(i).optString("id")))w=ss.optJSONObject(i);
                    if(w==null){s.sections=new JSONArray();continue;}s.credit=w.optString("credit");s.allowed=w.optBoolean("allowed",true);s.sections=w.optJSONArray("sections");
                    JSONArray o=w.optJSONArray("order");s.order=new int[o==null?0:o.length()];for(int i=0;i<s.order.length;i++)s.order[i]=o.optInt(i);
                    for(List<Song> l:books)for(Song c:l)if(s.id.equals(c.id)&&c!=s){c.credit=s.credit;c.allowed=s.allowed;c.sections=s.sections;c.order=s.order;}
                    for(List<Song> l:sets)for(Song c:l)if(s.id.equals(c.id)&&c!=s){c.credit=s.credit;c.allowed=s.allowed;c.sections=s.sections;c.order=s.order;}
                    for(Song q:queue)if(s.id.equals(q.id)&&q!=s){q.credit=s.credit;q.allowed=s.allowed;q.sections=s.sections;q.order=s.order;}}
                if(!queue.isEmpty()&&!pickerShown())openSong(cur,slide,false);
            });});
    }
    Song find(int no){if(books.isEmpty())return null;for(Song s:books.get(book))if(s.no==no)return s;return null;}

    static final Pattern SECTION=Pattern.compile("^\\s*\\[?\\s*(куплет|приспів|бридж|вступ|кода|заспів|припев|verse|chorus|bridge|intro|outro)\\s*(\\d+)?\\s*\\]?\\s*[:.]?\\s*",Pattern.CASE_INSENSITIVE|Pattern.UNICODE_CASE);
    /** Port of Church UA's parseLyricSections + songSequence, then long stanzas split into slides of ≤5 lines. */
    /** Lines per slide for each text size step (−2…+5): bigger text, fewer lines, so it still fits without cutting. */
    static final int[] LINES={6,5,5,4,3,3,2,2};
    int maxLines(){return LINES[Math.max(0,Math.min(LINES.length-1,sizeStep+2))];}
    static List<Slide> slidesOf(Song s,int songIdx){return slidesOf(s,songIdx,5);}
    static List<Slide> slidesOf(Song s,int songIdx,int max){
        if(s.id!=null)return apiSlides(s,songIdx,max);
        return lyricSlides(s,songIdx,max);}
    /** Church UA's own sung order (refrain already repeated), the set's verse plan applied: a skipped verse takes the
     *  refrain right after it along. Words not allowed on screen: one slide with the title and credit. */
    static List<Slide> apiSlides(Song s,int songIdx,int max){
        List<Slide> out=new ArrayList<>();
        if(s.sections==null||!s.allowed||s.sections.length()==0){Slide sl=new Slide();sl.song=songIdx;sl.label=null;
            sl.status=true;sl.text=s.loading||(s.sections==null&&s.allowed)?s.title+"\nЗавантажуємо слова…":s.title+"\n"+(!s.allowed?(s.credit.isEmpty()?"Слова цієї пісні не показуються на екрані":s.credit):"Слова зараз недоступні");out.add(sl);return out;}
        int n=s.sections.length();int[] verseNo=new int[n];int v=0;for(int i=0;i<n;i++)if(!s.sections.optJSONObject(i).optBoolean("chorus"))verseNo[i]=++v;
        int[] order=s.order!=null&&s.order.length>0?s.order:null;if(order==null){order=new int[n];for(int i=0;i<n;i++)order[i]=i;}
        boolean skipped=false;
        for(int i:order){JSONObject sec=s.sections.optJSONObject(i);boolean ch=sec.optBoolean("chorus");
            if(!ch&&s.plan!=null){boolean in=false;for(int p:s.plan)if(p==verseNo[i])in=true;if(!in){skipped=true;continue;}}
            if(ch&&skipped){skipped=false;continue;}skipped=false;
            JSONArray ls=sec.optJSONArray("lines");List<String> b=new ArrayList<>();if(ls!=null)for(int k=0;k<ls.length();k++){String x=ls.optString(k).trim();if(!x.isEmpty())b.add(x);}
            if(b.isEmpty())continue;String lab=sec.optString("label","");if(lab.isEmpty()||"null".equals(lab))lab=ch?"Приспів":v>1?"Куплет "+verseNo[i]:"";
            int parts=(b.size()+max-1)/max,per=(b.size()+parts-1)/parts;
            for(int p=0;p<parts;p++){Slide sl=new Slide();sl.label=lab;sl.song=songIdx;sl.text=TextUtils.join("\n",b.subList(p*per,Math.min(b.size(),(p+1)*per)));out.add(sl);}}
        if(out.isEmpty()){Slide sl=new Slide();sl.song=songIdx;sl.text=s.title;out.add(sl);}
        return out;}
    static List<Slide> lyricSlides(Song s,int songIdx,int max){
        List<String> labels=new ArrayList<>();List<List<String>> bodies=new ArrayList<>();List<Boolean> chorus=new ArrayList<>();List<String> cur=null;
        for(String raw:s.lyrics.replace("\\n","\n").replace("\r","").split("\n")){String line=raw.trim();if(line.isEmpty()){cur=null;continue;}
            Matcher m=SECTION.matcher(line);
            if(m.find()&&(m.end()==line.length()||m.group().trim().endsWith(":")||m.group().trim().endsWith(".")||line.startsWith("["))){
                String w=m.group(1).toLowerCase(java.util.Locale.ROOT);String lab=Character.toUpperCase(w.charAt(0))+w.substring(1)+(m.group(2)!=null?" "+m.group(2):"");
                cur=new ArrayList<>();labels.add(lab);bodies.add(cur);chorus.add(w.startsWith("приспів")||w.startsWith("припев")||w.startsWith("chorus"));
                String rest=line.substring(m.end()).trim();if(!rest.isEmpty())cur.add(rest);continue;}
            if(cur==null){cur=new ArrayList<>();labels.add(null);bodies.add(cur);chorus.add(false);}cur.add(line);}
        int choruses=0,ch=-1;for(int i=0;i<chorus.size();i++)if(chorus.get(i)&&!bodies.get(i).isEmpty()){choruses++;ch=i;}if(choruses!=1)ch=-1;
        List<Integer> order=new ArrayList<>();
        for(int i=0;i<bodies.size();i++){if(bodies.get(i).isEmpty())continue;order.add(i);
            boolean nextIsChorus=i+1<bodies.size()&&chorus.get(i+1);if(ch>=0&&!chorus.get(i)&&!nextIsChorus)order.add(ch);}
        List<Slide> out=new ArrayList<>();int verse=0;int[] verseNo=new int[bodies.size()];for(int i=0;i<bodies.size();i++)if(!chorus.get(i)&&!bodies.get(i).isEmpty())verseNo[i]=++verse;
        for(int i:order){List<String> b=bodies.get(i);String lab=labels.get(i)!=null?labels.get(i):chorus.get(i)?"Приспів":verse>1?"Куплет "+verseNo[i]:"";
            int parts=(b.size()+max-1)/max,per=(b.size()+parts-1)/parts;
            for(int p=0;p<parts;p++){Slide sl=new Slide();sl.label=lab;sl.song=songIdx;sl.text=TextUtils.join("\n",b.subList(p*per,Math.min(b.size(),(p+1)*per)));out.add(sl);}}
        return out;
    }
    void openSong(int idx,int at,boolean fromEnd){
        ensureWords(queue);
        cur=Math.max(0,Math.min(queue.size()-1,idx));slides=slidesOf(queue.get(cur),cur,maxLines());slide=fromEnd?slides.size()-1:Math.max(0,Math.min(at,slides.size()-1));
        songSize=0;buildDots();show(true);
    }
    void buildDots(){dots.removeAllViews();for(int i=0;i<slides.size();i++){View v=new View(this);LinearLayout.LayoutParams lp=new LinearLayout.LayoutParams(0,px(3),1);if(i>0)lp.leftMargin=px(6);dots.addView(v,lp);}}
    void show(boolean animate){
        if(slides.isEmpty())return;h.removeCallbacks(saveSoon);h.postDelayed(saveSoon,600);/* saved on every slide: survives an update or a crash too */Slide s=slides.get(slide);Song song=queue.get(cur);
        Runnable apply=()->{label.setText(s.label==null?"":s.label.toUpperCase(java.util.Locale.ROOT));
            credit.setText(slide==0&&!song.credit.isEmpty()&&song.allowed?song.credit:"");
            meta.setText((song.no>0?"№ "+song.no+"  ·  ":"")+song.title+"     "+(slide+1)+" / "+slides.size()+(queue.size()>1?"     пісня "+(cur+1)+" з "+queue.size():""));
            if(s.status){int nl=s.text.indexOf('\n');android.text.SpannableString sp=new android.text.SpannableString(s.text);
                    if(nl>0){sp.setSpan(new android.text.style.RelativeSizeSpan(.42f),nl+1,s.text.length(),0);sp.setSpan(new android.text.style.ForegroundColorSpan(0x99FFFFFF),nl+1,s.text.length(),0);}
                    lyrics.setTextSize(TypedValue.COMPLEX_UNIT_PX,px(48));lyrics.setText(sp);songSize=0;}
            else{if(songSize==0)fitLyrics();lyrics.setText(hanging(s.text));}
            String peek=slide+1<slides.size()?slides.get(slide+1).text.split("\n")[0]:"";next.setText(peek.isEmpty()?"":peek+" …");
            for(int i=0;i<dots.getChildCount();i++){GradientDrawable g=new GradientDrawable();g.setCornerRadius(px(2));boolean ch=slides.get(i).label!=null&&slides.get(i).label.startsWith("Приспів");
                g.setColor(i==slide?(ch?0xFFFFD27A:0xFFFFFFFF):(ch?0x59FFD27A:0x2EFFFFFF));dots.getChildAt(i).setBackground(g);}
            boolean last=slide==slides.size()-1&&cur+1<queue.size();
            if(last){Song n=queue.get(cur+1);hint.setText("ДАЛІ   "+(n.no>0?"№ "+n.no+" · ":"")+n.title+"  →");hint.animate().alpha(1).setDuration(600).start();}else hint.animate().alpha(0).setDuration(300).start();};
        if(!animate){apply.run();return;}
        lyrics.animate().cancel();lyrics.animate().alpha(0).translationY(-px(6)).setDuration(140).withLayer().withEndAction(()->{apply.run();lyrics.setTranslationY(px(8));
            lyrics.animate().alpha(1).translationY(0).setDuration(320).setInterpolator(ease).withLayer().start();}).start();
    }
    /** As large as fits the box (never cut, never an ellipsis), times the remote's A−/A+ step. */
    /** A sung line that has to wrap continues indented, so the eye still reads it as one line. */
    CharSequence hanging(String txt){android.text.SpannableString sp=new android.text.SpannableString(txt);int st=0;
        for(String line:txt.split("\n",-1)){sp.setSpan(new android.text.style.LeadingMarginSpan.Standard(0,px(30)),st,st+line.length(),android.text.Spanned.SPAN_EXCLUSIVE_EXCLUSIVE);st+=line.length()+1;}return sp;}
    float songSize;
    void fitLyrics(){songSize=0;for(Slide sl:slides){float f=fitOne(sl.text);songSize=songSize==0?f:Math.min(songSize,f);}lyrics.setTextSize(TypedValue.COMPLEX_UNIT_PX,songSize);}
    float fitOne(String txt){
        float boxW=px(960-128),boxH=px(540-200);
        TextPaintProbe probe=new TextPaintProbe(lyrics);
        // Best: every written line on one line. Only when that would be too small to read from the room, let lines wrap.
        float lo=px(18),hi=px(76);probe.wraps=false;
        for(int i=0;i<14;i++){float mid=(lo+hi)/2;if(probe.fits(txt,mid,boxW,boxH))lo=mid;else hi=mid;}
        if(lo<px(34)){probe.wraps=true;lo=px(18);hi=px(76);for(int i=0;i<14;i++){float mid=(lo+hi)/2;if(probe.fits(txt,mid,boxW,boxH))lo=mid;else hi=mid;}}
        float size=lo*(sizeStep<0?1+.12f*sizeStep:1+.1f*sizeStep);if(sizeStep>0){probe.wraps=true;}while(size>px(14)&&!probe.fits(txt,size,boxW,boxH))size-=px(1);
        return size;
    }
    static final class TextPaintProbe{final android.text.TextPaint p;final float spacing;boolean wraps=true;float indent;TextPaintProbe(TextView v){indent=v.getResources().getDisplayMetrics().widthPixels/960f*30;p=new android.text.TextPaint(v.getPaint());spacing=v.getLineSpacingMultiplier();}
        boolean fits(String s,float size,float w,float hh){p.setTextSize(size);if(wraps)w-=indent;android.text.StaticLayout l=android.text.StaticLayout.Builder.obtain(s,0,s.length(),p,(int)w).setLineSpacing(0,spacing).setIncludePad(false).build();
            if(l.getHeight()>hh)return false;for(int i=0;i<l.getLineCount();i++){int st=l.getLineStart(i);if(i>0&&st>0&&s.charAt(st-1)!='\n'&&!Character.isWhitespace(s.charAt(st-1)))return false;}
            // no word may be broken across lines, and no more wrapped lines than twice the written ones
            return l.getLineCount()<=s.split("\n").length*(wraps?2:1);}}
    void step(int d){
        if(slides.isEmpty())return;int n=slide+d;
        if(n>=slides.size()){if(cur+1<queue.size())openSong(cur+1,0,false);return;}
        if(n<0){if(cur>0)openSong(cur-1,0,true);return;}
        slide=n;show(true);
    }

    // ---------- the bar ----------
    static final String[][] BAR={{"church","Церква"},{"supper","Спомин"},{"prayer","Молитва"},{"schedule","Розклад"},{"donate","Пожертва"},
        {"|",""},{"prevsong","Попередня"},{"prev","Назад"},{"next","Далі"},{"nextsong","Наступна"},{"|",""},{"note","Номер"},{"list","Список"},{"aminus","Менше"},{"aplus","Більше"},{"blank","Темно"}};
    void buildBar(){
        bar=new FrameLayout(this);GradientDrawable bd=new GradientDrawable(GradientDrawable.Orientation.TOP_BOTTOM,new int[]{0xF0262A3A,0xF2141622});bd.setCornerRadius(px(30));bd.setStroke(Math.max(1,px(.8f)),0x40FFFFFF);bar.setBackground(bd);bar.setElevation(px(20));bar.setAlpha(0);bar.setTranslationY(px(30));bar.setVisibility(View.GONE);
        LinearLayout row=new LinearLayout(this);row.setGravity(Gravity.CENTER_VERTICAL);row.setPadding(px(12),0,px(12),0);bar.addView(row,new FrameLayout.LayoutParams(-2,-1));
        for(String[] b:BAR){
            if(b[0].equals("|")){View sep=new View(this);sep.setBackgroundColor(0x2EFFFFFF);LinearLayout.LayoutParams lp=new LinearLayout.LayoutParams(Math.max(1,px(.8f)),px(34));lp.leftMargin=lp.rightMargin=px(6);row.addView(sep,lp);continue;}
            LinearLayout it=new LinearLayout(this);it.setOrientation(LinearLayout.VERTICAL);it.setGravity(Gravity.CENTER);it.setTag(b[0]);
            Icon ic=new Icon(this,b[0]);it.addView(ic,new LinearLayout.LayoutParams(px(22),px(22)));
            TextView tx=t(b[1],8.5f,0xB3FFFFFF,true);tx.setGravity(Gravity.CENTER);LinearLayout.LayoutParams tl=new LinearLayout.LayoutParams(-2,-2);tl.topMargin=px(4);it.addView(tx,tl);
            row.addView(it,new LinearLayout.LayoutParams(px(54),px(56)));barItems.add(it);}
        FrameLayout.LayoutParams lp=new FrameLayout.LayoutParams(-2,px(68));lp.gravity=Gravity.BOTTOM|Gravity.CENTER_HORIZONTAL;lp.bottomMargin=px(26);root.addView(bar,lp);
    }
    boolean barShown(){return bar.getVisibility()==View.VISIBLE&&bar.getAlpha()>0;}
    void showBar(boolean on){
        h.removeCallbacks(hideBar);
        if(on){if(bar.getVisibility()!=View.VISIBLE){bar.setVisibility(View.VISIBLE);barFocus=0;}paintBar();stage.animate().alpha(.35f).setDuration(260).withLayer().start();bar.animate().alpha(1).translationY(0).setDuration(260).setInterpolator(ease).withLayer().start();h.postDelayed(hideBar,3000);}
        else{if(coverIdx<0)stage.animate().alpha(1).setDuration(260).withLayer().start();bar.animate().alpha(0).translationY(px(30)).setDuration(220).withEndAction(()->bar.setVisibility(View.GONE)).start();}
    }
    void paintBar(){for(int i=0;i<barItems.size();i++){LinearLayout it=(LinearLayout)barItems.get(i);boolean f=i==barFocus;GradientDrawable g=new GradientDrawable();g.setCornerRadius(px(16));g.setColor(f?0xFFFFFFFF:0);it.setBackground(g);
        ((Icon)it.getChildAt(0)).color(f?0xFF141418:0xFFFFFFFF);((TextView)it.getChildAt(1)).setTextColor(f?0xFF141418:0xB3FFFFFF);
        it.animate().scaleX(f?1.08f:1).scaleY(f?1.08f:1).setDuration(180).start();}}
    void barAction(String id){
        switch(id){
            case "church":case "supper":case "prayer":case "schedule":case "donate":showCover(java.util.Arrays.asList(COVERS).indexOf(id));showBar(false);break;
            case "prev":step(-1);break;case "next":step(1);break;
            case "prevsong":if(cur>0)openSong(cur-1,0,false);break;case "nextsong":if(cur+1<queue.size())openSong(cur+1,0,false);break;
            case "note":showBar(false);openPicker();break;
            case "list":showBar(false);openList();break;
            case "aminus":case "aplus":{int was=sizeStep;sizeStep=Math.max(-2,Math.min(5,sizeStep+(id.equals("aplus")?1:-1)));
                if(was!=sizeStep){prefs().edit().putInt("size",sizeStep).apply();float frac=slides.size()>1?slide/(float)(slides.size()-1):0;
                    slides=slidesOf(queue.get(cur),cur,maxLines());slide=Math.round(frac*(slides.size()-1));songSize=0;buildDots();show(true);}
                toast("Розмір тексту  "+"●●●●●●●●".substring(0,sizeStep+3)+"○○○○○○○○".substring(0,5-sizeStep));break;}
            case "blank":showCover(99);showBar(false);break;
        }
    }

    TextView toastV;final Runnable toastOff=()->toastV.animate().alpha(0).setDuration(400).start();
    void toast(String m){if(toastV==null){toastV=t("",13,Color.WHITE,true);toastV.setPadding(px(18),px(10),px(18),px(10));GradientDrawable td=new GradientDrawable();td.setColor(0xF01C1F2C);td.setCornerRadius(px(18));td.setStroke(Math.max(1,px(.8f)),0x40FFFFFF);toastV.setBackground(td);toastV.setElevation(px(12));
            FrameLayout.LayoutParams lp=new FrameLayout.LayoutParams(-2,-2);lp.gravity=Gravity.TOP|Gravity.CENTER_HORIZONTAL;lp.topMargin=px(22);root.addView(toastV,lp);}
        toastV.setText(m);toastV.setAlpha(1);h.removeCallbacks(toastOff);h.postDelayed(toastOff,1600);}
    // ---------- covers ----------
    void showCover(int i){
        coverIdx=i;cover.removeAllViews();cover.setBackgroundColor(0xFF04050A);
        View glow=new View(this){final Paint p=new Paint(Paint.ANTI_ALIAS_FLAG);@Override protected void onDraw(Canvas c){int w=getWidth(),hh=getHeight();if(coverIdx==99||w<=0||hh<=0)return;
            p.setShader(new RadialGradient(w/2f,hh*.12f,w*.75f,new int[]{coverIdx==1?0xFF33240F:0xFF2A2350,0xFF0B0C1D,0xFF04050A},new float[]{0,.6f,1},Shader.TileMode.CLAMP));c.drawRect(0,0,w,hh,p);}};
        cover.addView(glow,-1,-1);
        LinearLayout box=new LinearLayout(this);box.setOrientation(LinearLayout.VERTICAL);box.setGravity(Gravity.CENTER);cover.addView(box,new FrameLayout.LayoutParams(-1,-1));
        if(i==0){Icon ic=new Icon(this,"church");ic.color(0xFFFFE2A8);box.addView(ic,new LinearLayout.LayoutParams(px(64),px(64)));
            box.addView(gap(26));JSONObject ch=church();box.addView(center(t("Церква Христова",46,Color.WHITE,true)));box.addView(gap(10));box.addView(center(t("м. Дніпро",22,0xA6FFFFFF,false)));}
        if(i==1){Icon ic=new Icon(this,"supper");ic.color(0xFFFFD27A);box.addView(ic,new LinearLayout.LayoutParams(px(70),px(70)));box.addView(gap(28));
            box.addView(center(t("Заповідь спомину",48,Color.WHITE,true)));box.addView(gap(18));
            // The verse's own words only from a checked Bible text; none is on this TV yet, so the reference alone.
            box.addView(center(t("1 Коринтян 11:23–26",17,0xB3FFE2A8,false)));}
        if(i==2){TextView a=t("МОЛИТВА",12,0xFFFFD27A,true);a.setLetterSpacing(.22f);box.addView(center(a));box.addView(gap(22));box.addView(center(t("Помолімося разом",46,Color.WHITE,true)));
            View line=new View(this);line.setBackgroundColor(0x99FFD27A);box.addView(gap(26));LinearLayout.LayoutParams lp=new LinearLayout.LayoutParams(px(56),Math.max(1,px(1.5f)));box.addView(line,lp);}
        if(i==3){TextView a=t("РОЗКЛАД",12,0xFFFFD27A,true);a.setLetterSpacing(.22f);box.addView(center(a));box.addView(gap(18));
            JSONObject ch=church();JSONArray it=ch==null?null:ch.optJSONArray("items");long now=System.currentTimeMillis()/1000;int n=0;
            if(it!=null)for(int k=0;k<it.length()&&n<4;k++){JSONObject e=it.optJSONObject(k);double st=e.optDouble("start");if(e.optDouble("end",st+5400)<=now)continue;n++;
                LinearLayout r=new LinearLayout(this);r.setGravity(Gravity.CENTER_VERTICAL);r.setBackground(glass(18,false));r.setPadding(px(22),0,px(22),0);
                TextView d=t(GlanceRow.day(st,now),15,0x99FFFFFF,false);r.addView(d,new LinearLayout.LayoutParams(px(96),-2));
                TextView c=t(GlanceRow.clock(st),24,Color.WHITE,true);c.setFontFeatureSettings("tnum");r.addView(c,new LinearLayout.LayoutParams(px(96),-2));
                r.addView(t(e.optString("title"),21,Color.WHITE,true));LinearLayout.LayoutParams lp=new LinearLayout.LayoutParams(px(600),px(58));lp.bottomMargin=px(10);box.addView(r,lp);}
            if(n==0)box.addView(t("Найближчих подій немає",20,0xB3FFFFFF,false));}
        if(i==4){LinearLayout r=new LinearLayout(this);r.setGravity(Gravity.CENTER_VERTICAL);box.addView(r,new LinearLayout.LayoutParams(-2,-2));
            FrameLayout tile=new FrameLayout(this);GradientDrawable td=new GradientDrawable();td.setColor(Color.WHITE);td.setCornerRadius(px(22));tile.setBackground(td);tile.setPadding(px(14),px(14),px(14),px(14));
            ImageView qr=new ImageView(this);android.graphics.drawable.Drawable q=getResources().getDrawable(R.drawable.donate_qr,null);q.setFilterBitmap(false);qr.setImageDrawable(q);tile.addView(qr,-1,-1);
            r.addView(tile,new LinearLayout.LayoutParams(px(230),px(230)));
            LinearLayout w=new LinearLayout(this);w.setOrientation(LinearLayout.VERTICAL);LinearLayout.LayoutParams wl=new LinearLayout.LayoutParams(px(380),-2);wl.leftMargin=px(48);r.addView(w,wl);
            TextView a=t("ПОЖЕРТВА НА СЛУЖІННЯ",12,0xFFFFD27A,true);a.setLetterSpacing(.18f);w.addView(a);w.addView(gap(16));
            TextView b=t("Наведіть камеру\nтелефона",36,Color.WHITE,true);b.setSingleLine(false);b.setMaxLines(2);b.setLineSpacing(0,1.1f);w.addView(b,new LinearLayout.LayoutParams(-1,-2));w.addView(gap(22));
            TextView c=t(getString(R.string.donate_card),22,0xD9FFFFFF,false);c.setTypeface(Typeface.MONOSPACE);w.addView(c);w.addView(gap(6));w.addView(t(getString(R.string.donate_caption),12,0x80FFFFFF,false));}
        if(i!=99){LinearLayout tabs=new LinearLayout(this);tabs.setGravity(Gravity.CENTER);String[] names={"Церква","Спомин","Молитва","Розклад","Пожертва"};
            for(int k=0;k<5;k++){TextView x=t(names[k],11,k==i?0xFF141418:0xCCFFFFFF,true);x.setPadding(px(14),px(7),px(14),px(7));x.setBackground(glass(14,k==i));LinearLayout.LayoutParams lp=new LinearLayout.LayoutParams(-2,-2);lp.leftMargin=lp.rightMargin=px(4);tabs.addView(x,lp);}
            FrameLayout.LayoutParams lp=new FrameLayout.LayoutParams(-1,-2);lp.gravity=Gravity.BOTTOM;lp.bottomMargin=px(30);cover.addView(tabs,lp);
            coverTabs=tabs;h.removeCallbacks(fadeTabs);h.postDelayed(fadeTabs,2500);}
        if(cover.getVisibility()==View.VISIBLE)cover.setAlpha(.15f);
        cover.setVisibility(View.VISIBLE);cover.animate().alpha(1).setDuration(450).setInterpolator(ease).withLayer().start();
        stage.animate().alpha(0).setDuration(300).withLayer().start();
    }
    View coverTabs;final Runnable fadeTabs=()->{if(coverTabs!=null)coverTabs.animate().alpha(0).translationY(px(10)).setDuration(500).start();};
    void hideCover(){h.removeCallbacks(fadeTabs);coverIdx=-1;cover.animate().alpha(0).setDuration(380).withLayer().withEndAction(()->cover.setVisibility(View.GONE)).start();stage.animate().alpha(1).setDuration(420).withLayer().start();}
    JSONObject church(){JSONObject l=Hub.last(this);return l==null?null:l.optJSONObject("church");}
    View gap(float hh){View v=new View(this);v.setLayoutParams(new LinearLayout.LayoutParams(1,px(hh)));return v;}
    TextView center(TextView v){v.setGravity(Gravity.CENTER);return v;}

    // ---------- the number picker ----------
    void buildPicker(){
        picker=new FrameLayout(this);
        GradientDrawable pg=new GradientDrawable(GradientDrawable.Orientation.TOP_BOTTOM,new int[]{0xFF141A36,0xFF070814,0xFF04050A});picker.setBackground(pg);picker.setVisibility(View.GONE);picker.setAlpha(0);root.addView(picker,-1,-1);
        TextView title=t("Пісенник",22,Color.WHITE,true);picker.addView(title,at(300,28,48,34));
        pkBook=t("",12,Color.WHITE,true);pkBook.setPadding(px(16),px(9),px(16),px(9));pkBook.setBackground(glass(16,false));picker.addView(pkBook,atR(300,34,48,30));
        pkNum=t("№",88,Color.WHITE,true);pkNum.setGravity(Gravity.CENTER);pkNum.setFontFeatureSettings("tnum");pkNum.setLetterSpacing(-.02f);picker.addView(pkNum,at(960,92,0,66));
        pkTitle=t("",21,Color.WHITE,true);pkTitle.setGravity(Gravity.CENTER);picker.addView(pkTitle,at(960,26,0,164));
        pkSub=t("",12,0x8CFFFFFF,false);pkSub.setGravity(Gravity.CENTER);picker.addView(pkSub,at(960,18,0,194));
        pad=new GridLayout(this);pad.setColumnCount(12);String[] keys={"1","2","3","4","5","6","7","8","9","0","⌫","OK"};
        for(String k:keys){TextView b=t(k.equals("OK")?"Відкрити":k,k.equals("OK")?14:20,Color.WHITE,true);b.setGravity(Gravity.CENTER);b.setTag(k);b.setFocusable(true);
            b.setBackground(k.equals("OK")?gold():glass(16,false));if(k.equals("OK"))b.setTextColor(0xFF141418);GridLayout.LayoutParams lp=new GridLayout.LayoutParams();lp.width=px(k.equals("OK")?110:52);lp.height=px(46);lp.setMargins(px(5),px(5),px(5),px(5));
                        b.setOnFocusChangeListener((v,f)->{boolean ok="OK".equals(v.getTag());v.setBackground(f?glass(16,true):ok?gold():glass(16,false));((TextView)v).setTextColor(f||ok?0xFF141418:Color.WHITE);v.animate().scaleX(f?1.08f:1).scaleY(f?1.08f:1).setDuration(160).start();});
            b.setOnClickListener(v->padKey((String)v.getTag()));pad.addView(b,lp);}
        FrameLayout.LayoutParams pl=new FrameLayout.LayoutParams(-2,-2);pl.gravity=Gravity.CENTER_HORIZONTAL|Gravity.TOP;pl.topMargin=px(218);picker.addView(pad,pl);
        TextView sl=t("ПІСНІ ЗБІРНИКА",10.5f,0x99FFFFFF,true);sl.setLetterSpacing(.16f);picker.addView(sl,at(400,16,48,292));
        chipScroll=new HorizontalScrollView(this);chipScroll.setHorizontalScrollBarEnabled(false);chipScroll.setClipToPadding(false);chipScroll.setPadding(px(48),px(8),px(48),px(8));
        chips=new LinearLayout(this);chipScroll.addView(chips);picker.addView(chipScroll,at(960,84,0,306));
        setLabel=t("ЗБІРКИ ГРОМАДИ",10.5f,0x99FFFFFF,true);setLabel.setLetterSpacing(.16f);picker.addView(setLabel,at(400,16,48,394));
        setScroll=new HorizontalScrollView(this);setScroll.setHorizontalScrollBarEnabled(false);setScroll.setClipToPadding(false);setScroll.setPadding(px(48),px(8),px(48),px(8));
        setRow=new LinearLayout(this);setScroll.addView(setRow);picker.addView(setScroll,at(960,84,0,408));
        pkBook.setFocusable(true);pkBook.setOnClickListener(v->{if(books.size()>1){book=(book+1)%books.size();prefs().edit().putString("book_name",bookNames.get(book)).apply();digits="";chosen=null;refreshPicker();}});
        pkBook.setOnFocusChangeListener((v,f)->{v.setBackground(glass(16,f));pkBook.setTextColor(f?0xFF141418:Color.WHITE);});
        TextView keysHint=t("Цифри на пульті або на екрані  ·  Назад — стерти  ·  OK — відкрити  ·  ↓ — вибрати зі списку",11,0x66FFFFFF,false);keysHint.setGravity(Gravity.CENTER);picker.addView(keysHint,at(960,16,0,506));
    }
    HorizontalScrollView chipScroll,setScroll;LinearLayout chips,setRow;TextView setLabel;int chipsFor=-1;boolean setsBuilt;
    void buildSets(){
        if(setsBuilt)return;setsBuilt=true;setRow.removeAllViews();String resume=resumeText();boolean any=!sets.isEmpty()||resume!=null;setLabel.setVisibility(any?View.VISIBLE:View.GONE);setScroll.setVisibility(any?View.VISIBLE:View.GONE);
        if(resume!=null){LinearLayout c=new LinearLayout(this);c.setOrientation(LinearLayout.VERTICAL);c.setGravity(Gravity.CENTER_VERTICAL);c.setPadding(px(18),0,px(18),0);c.setFocusable(true);c.setBackground(glass(18,false));
            TextView n=t("ПРОДОВЖИТИ",11,0xFFFFD27A,true);n.setLetterSpacing(.1f);c.addView(n);
            TextView tt=t(resume,15,Color.WHITE,true);LinearLayout.LayoutParams tl=new LinearLayout.LayoutParams(-2,-2);tl.topMargin=px(4);c.addView(tt,tl);
            c.setOnFocusChangeListener((v,f)->{v.setBackground(glass(18,f));tt.setTextColor(f?0xFF141418:Color.WHITE);n.setTextColor(f?0xFF8A5A00:0xFFFFD27A);v.animate().scaleX(f?1.05f:1).scaleY(f?1.05f:1).setDuration(160).start();
                if(f){chosen=null;digits="";pkNum.setText("↺");pkTitle.setText("Продовжити");pkTitle.setTextColor(Color.WHITE);pkSub.setText(resume);}});
            c.setOnClickListener(v->{queue.clear();closePicker();if(!restoreSession())openPicker();});
            LinearLayout.LayoutParams lp=new LinearLayout.LayoutParams(-2,px(68));lp.rightMargin=px(12);setRow.addView(c,lp);}
        for(int i=0;i<sets.size();i++){final List<Song> l=sets.get(i);
            LinearLayout c=new LinearLayout(this);c.setOrientation(LinearLayout.VERTICAL);c.setGravity(Gravity.CENTER_VERTICAL);c.setPadding(px(18),0,px(18),0);c.setFocusable(true);c.setBackground(glass(18,false));
            TextView n=t(l.size()+" "+(l.size()==1?"пісня":l.size()<5?"пісні":"пісень"),11,0xFFB9C6FF,true);c.addView(n);
            TextView tt=t(setNames.get(i),15,Color.WHITE,true);LinearLayout.LayoutParams tl=new LinearLayout.LayoutParams(-2,-2);tl.topMargin=px(4);c.addView(tt,tl);
            c.setOnFocusChangeListener((v,f)->{v.setBackground(glass(18,f));tt.setTextColor(f?0xFF141418:Color.WHITE);n.setTextColor(f?0xFF3C4FA8:0xFFB9C6FF);v.animate().scaleX(f?1.05f:1).scaleY(f?1.05f:1).setDuration(160).start();
                if(f){chosen=null;digits="";pkNum.setText("♪");pkTitle.setText(setNames.get(sets.indexOf(l)));pkTitle.setTextColor(Color.WHITE);
                    StringBuilder b=new StringBuilder();for(Song s:l){if(b.length()>0)b.append("  ·  ");b.append(s.no>0?"№ "+s.no:s.title);}pkSub.setText(b);}});
            c.setOnClickListener(v->{queue.clear();for(Song s:l)queue.add(s.copyWithPlan());closePicker();openSong(0,0,false);});
            LinearLayout.LayoutParams lp=new LinearLayout.LayoutParams(-2,px(68));lp.rightMargin=px(12);setRow.addView(c,lp);}
    }
    void buildChips(){
        if(chipsFor==book||books.isEmpty())return;chipsFor=book;chips.removeAllViews();
        for(Song s:books.get(book)){
            LinearLayout c=new LinearLayout(this);c.setOrientation(LinearLayout.VERTICAL);c.setGravity(Gravity.CENTER_VERTICAL);c.setPadding(px(18),0,px(18),0);c.setFocusable(true);c.setBackground(glass(18,false));
            TextView n=t(s.no>0?"№ "+s.no:"без номера",11,0xFFFFD27A,true);n.setFontFeatureSettings("tnum");c.addView(n);
            TextView tt=t(s.title,15,Color.WHITE,true);LinearLayout.LayoutParams tl=new LinearLayout.LayoutParams(-2,-2);tl.topMargin=px(4);c.addView(tt,tl);
            c.setOnFocusChangeListener((v,f)->{v.setBackground(glass(18,f));tt.setTextColor(f?0xFF141418:Color.WHITE);n.setTextColor(f?0xFFB86E12:0xFFFFD27A);v.animate().scaleX(f?1.05f:1).scaleY(f?1.05f:1).setDuration(160).start();
                if(f){chosen=s;digits=s.no>0?String.valueOf(s.no):"";refreshPicker();}});
            c.setOnClickListener(v->{chosen=s;padKey("OK");});
            LinearLayout.LayoutParams lp=new LinearLayout.LayoutParams(-2,px(68));lp.rightMargin=px(12);chips.addView(c,lp);}
    }
    GradientDrawable gold(){GradientDrawable d=new GradientDrawable(GradientDrawable.Orientation.TL_BR,new int[]{0xFFFFD27A,0xFFFF9F5A});d.setCornerRadius(px(16));return d;}
    /** Not while it fades out: words that arrive in those 240 ms (the Mac answers that fast) must still reach the slide. */
    boolean pickerShown(){return picker.getVisibility()==View.VISIBLE&&!pickerClosing;}boolean pickerClosing;
    void openPicker(){pickerClosing=false;digits="";refreshPicker();picker.setVisibility(View.VISIBLE);picker.animate().alpha(1).setDuration(300).start();pad.getChildAt(0).requestFocus();}
    void closePicker(){pickerClosing=true;picker.animate().alpha(0).setDuration(240).withEndAction(()->picker.setVisibility(View.GONE)).start();if(queue.isEmpty())finish();}
    void refreshPicker(){buildChips();buildSets();
        pkBook.setText("▤  "+(bookNames.isEmpty()?"Пісенник":bookNames.get(book))+(bookNames.size()>1?"  ▾":""));
        Song s=picked();pkNum.setText(s!=null&&s.no<=0?"♪":"№ "+(digits.isEmpty()?"—":digits));
        pkTitle.setText(s!=null?s.title:digits.isEmpty()?"Наберіть номер пісні":"немає такої пісні");pkTitle.setTextColor(s!=null||digits.isEmpty()?Color.WHITE:0x80FFFFFF);
        pkSub.setText(s==null?"":s.id==null?slidesOf(s,0).size()+" слайдів"+(s.lyrics.toLowerCase().contains("приспів")?" · з приспівом":""):s.book);
    }
    Song picked(){if(chosen!=null&&(digits.isEmpty()?chosen.no<=0:String.valueOf(chosen.no).equals(digits)))return chosen;return digits.isEmpty()?null:find(Integer.parseInt(digits));}
    void padKey(String k){
        if(!k.equals("OK"))chosen=null;
        if(k.equals("⌫")){if(!digits.isEmpty())digits=digits.substring(0,digits.length()-1);refreshPicker();return;}
        if(k.equals("OK")){Song s=picked();if(s==null)return;s=s.copy();
            if(queue.isEmpty()){queue.add(s);closePicker();openSong(0,0,false);}else{queue.add(cur+1,s);closePicker();openSong(cur+1,0,false);}return;}
        if(digits.length()<4){digits+=k;refreshPicker();}
    }

    // ---------- the set list (Down menu → «Список») ----------
    FrameLayout listOv;LinearLayout listBox;int listFocus;TextView listMore;
    boolean listShown(){return listOv!=null&&listOv.getVisibility()==View.VISIBLE;}
    void openList(){
        if(queue.isEmpty())return;
        if(listOv==null){listOv=new FrameLayout(this);listOv.setBackgroundColor(0xE6050611);listOv.setAlpha(0);root.addView(listOv,-1,-1);
            TextView hd=t("СПИСОК ПІСЕНЬ",12,0xFFFFD27A,true);hd.setLetterSpacing(.22f);listOv.addView(hd,at(400,20,280,46));
            TextView ft=t("OK — відкрити пісню  ·  Назад — закрити",11,0x80FFFFFF,false);ft.setGravity(Gravity.CENTER);listOv.addView(ft,at(400,16,280,506));
            listBox=new LinearLayout(this);listBox.setOrientation(LinearLayout.VERTICAL);listOv.addView(listBox,at(400,420,280,78));}
        listFocus=cur;paintList();listOv.setVisibility(View.VISIBLE);listOv.animate().alpha(1).setDuration(240).setInterpolator(ease).start();stage.animate().alpha(.2f).setDuration(240).withLayer().start();
    }
    void closeList(){listOv.animate().alpha(0).setDuration(200).withEndAction(()->listOv.setVisibility(View.GONE)).start();stage.animate().alpha(1).setDuration(260).withLayer().start();}
    void paintList(){
        listBox.removeAllViews();int n=queue.size(),win=7,from=Math.max(0,Math.min(listFocus-win/2,n-win));
        if(listMore==null){listMore=t("",11,0x99FFD27A,true);listMore.setLetterSpacing(.12f);listMore.setGravity(Gravity.RIGHT);listOv.addView(listMore,at(200,16,480,48));}
        int above=from,below=Math.max(0,n-(from+win));listMore.setText((above>0?"↑ "+above:"")+(above>0&&below>0?"   ":"")+(below>0?"↓ ще "+below:""));
        for(int i=from;i<Math.min(n,from+win);i++){Song q=queue.get(i);boolean f=i==listFocus,now=i==cur;
            LinearLayout r=new LinearLayout(this);r.setGravity(Gravity.CENTER_VERTICAL);r.setPadding(px(20),0,px(20),0);r.setBackground(glass(16,f));
            TextView no=t(q.no>0?"№ "+q.no:"♪",15,f?0xFF8A5A10:0xFFFFD27A,true);no.setFontFeatureSettings("tnum");r.addView(no,new LinearLayout.LayoutParams(px(70),-2));
            TextView ti=t(q.title,19,f?0xFF141418:Color.WHITE,true);ti.setEllipsize(android.text.TextUtils.TruncateAt.END);r.addView(ti,new LinearLayout.LayoutParams(0,-2,1));
            if(now){TextView nw=t("ЗАРАЗ",10,f?0xFF141418:0xFFFFD27A,true);nw.setLetterSpacing(.16f);r.addView(nw);}
            LinearLayout.LayoutParams lp=new LinearLayout.LayoutParams(-1,px(50));lp.bottomMargin=px(9);listBox.addView(r,lp);}
    }
    // ---------- the session survives leaving (Home, another app, a crash): back within 2 h → where you were ----------
    static List<Song> savedQueue;static int savedCur,savedSlide;static long savedAt;
    void saveSession(){
        if(queue.isEmpty())return;savedQueue=new ArrayList<>(queue);savedCur=cur;savedSlide=slide;savedAt=System.currentTimeMillis();
        try{JSONArray a=new JSONArray();for(Song q:queue){JSONObject o=new JSONObject();o.put("id",q.id==null?"":q.id);o.put("no",q.no);if(q.plan!=null){JSONArray pl=new JSONArray();for(int v:q.plan)pl.put(v);o.put("plan",pl);}a.put(o);}
            prefs().edit().putString("session",a.toString()).putInt("s_cur",cur).putInt("s_slide",slide).putLong("s_at",savedAt).apply();}catch(Exception ignored){}
    }
    /** Fills the queue from the last session if it is under 2 h old; true when it did. */
    /** «№ 77 · слайд 3/14» for the last session (under 2 h old), else null. */
    String resumeText(){
        if(System.currentTimeMillis()-prefs().getLong("s_at",0)>2*3600_000L)return null;
        try{JSONArray a=new JSONArray(prefs().getString("session","[]"));int ci=prefs().getInt("s_cur",0);if(a.length()==0)return null;
            JSONObject o=a.getJSONObject(Math.max(0,Math.min(ci,a.length()-1)));String id=o.optString("id","");Song b=id.isEmpty()?find(o.optInt("no")):byId(id);if(b==null)return null;
            return (b.no>0?"№ "+b.no+" · ":"")+b.title+"  ·  слайд "+(prefs().getInt("s_slide",0)+1);}catch(Exception e){return null;}
    }
    boolean restoreSession(){
        long at=prefs().getLong("s_at",0);if(System.currentTimeMillis()-at>2*3600_000L)return false;
        List<Song> got=new ArrayList<>();
        try{JSONArray a=new JSONArray(prefs().getString("session","[]"));
            for(int i=0;i<a.length();i++){JSONObject o=a.getJSONObject(i);String id=o.optString("id","");Song base=id.isEmpty()?find(o.optInt("no")):byId(id);if(base==null)continue;Song c=base.copy();
                JSONArray pl=o.optJSONArray("plan");if(pl!=null){c.plan=new int[pl.length()];for(int q=0;q<pl.length();q++)c.plan[q]=pl.optInt(q);}got.add(c);}}catch(Exception e){return false;}
        if(got.isEmpty())return false;queue.addAll(got);openSong(prefs().getInt("s_cur",0),prefs().getInt("s_slide",0),false);
        Song q=queue.get(cur);toast("Продовжуємо: "+(q.no>0?"№ "+q.no+" · ":"")+"слайд "+(slide+1)+"/"+slides.size());return true;
    }
    @Override protected void onPause(){super.onPause();saveSession();}
    final Runnable saveSoon=this::saveSession;
    boolean longArrow;int pressCur;

    // ---------- the remote ----------
    @Override public boolean dispatchKeyEvent(KeyEvent e){
        int k=e.getKeyCode();
        boolean arrow=k==KeyEvent.KEYCODE_DPAD_LEFT||k==KeyEvent.KEYCODE_DPAD_RIGHT;
        // On a slide (no menu, cover, list or picker): a tap of Left/Right turns one slide on release; held for about half
        // a second it jumps to the previous / next song's first slide instead.
        boolean plain=!pickerShown()&&coverIdx<0&&!barShown()&&!listShown()&&!slides.isEmpty();
        if(plain&&arrow){
            int d=k==KeyEvent.KEYCODE_DPAD_RIGHT?1:-1;
            if(e.getAction()==KeyEvent.ACTION_DOWN){if(e.getRepeatCount()==0){longArrow=false;pressCur=cur;step(d);}
                else if(!longArrow&&(e.isLongPress()||e.getRepeatCount()>=6)){longArrow=true;int to=pressCur+d;if(to>=0&&to<queue.size()){openSong(to,0,false);Song q=queue.get(cur);toast((q.no>0?"№ "+q.no+"  ":"")+q.title);}}
                return true;}
            if(e.getAction()==KeyEvent.ACTION_UP){longArrow=false;return true;}
        }
        if(e.getAction()!=KeyEvent.ACTION_DOWN)return super.dispatchKeyEvent(e);
        if(pickerShown()){
            if(k>=KeyEvent.KEYCODE_0&&k<=KeyEvent.KEYCODE_9){padKey(String.valueOf(k-KeyEvent.KEYCODE_0));return true;}
            if(k==KeyEvent.KEYCODE_BACK||k==KeyEvent.KEYCODE_DEL){if(digits.isEmpty()){closePicker();}else padKey("⌫");return true;}
            if(k==KeyEvent.KEYCODE_ENTER&&!digits.isEmpty()){padKey("OK");return true;}
            if(k==KeyEvent.KEYCODE_DPAD_UP&&pad.getFocusedChild()!=null&&bookNames.size()>1){pkBook.requestFocus();return true;}
            if(k==KeyEvent.KEYCODE_DPAD_DOWN&&pkBook.hasFocus()){pad.getChildAt(0).requestFocus();return true;}
            return super.dispatchKeyEvent(e);
        }
        if(listShown()){
            if(k==KeyEvent.KEYCODE_DPAD_UP&&listFocus>0){listFocus--;paintList();}
            else if(k==KeyEvent.KEYCODE_DPAD_DOWN&&listFocus+1<queue.size()){listFocus++;paintList();}
            else if(k==KeyEvent.KEYCODE_DPAD_CENTER||k==KeyEvent.KEYCODE_ENTER){closeList();openSong(listFocus,0,false);}
            else if(k==KeyEvent.KEYCODE_BACK)closeList();
            return true;
        }
        if(coverIdx>=0){
            if(k==KeyEvent.KEYCODE_BACK||k==KeyEvent.KEYCODE_DPAD_CENTER||k==KeyEvent.KEYCODE_ENTER){hideCover();return true;}
            if(coverIdx!=99&&(k==KeyEvent.KEYCODE_DPAD_LEFT||k==KeyEvent.KEYCODE_DPAD_RIGHT)){showCover((coverIdx+(k==KeyEvent.KEYCODE_DPAD_RIGHT?1:4))%5);return true;}
            return true;
        }
        if(barShown()){
            h.removeCallbacks(hideBar);h.postDelayed(hideBar,3000);
            if(k==KeyEvent.KEYCODE_DPAD_LEFT){barFocus=(barFocus+barItems.size()-1)%barItems.size();paintBar();return true;}
            if(k==KeyEvent.KEYCODE_DPAD_RIGHT){barFocus=(barFocus+1)%barItems.size();paintBar();return true;}
            if(k==KeyEvent.KEYCODE_DPAD_CENTER||k==KeyEvent.KEYCODE_ENTER){barAction((String)barItems.get(barFocus).getTag());return true;}
            if(k==KeyEvent.KEYCODE_DPAD_UP||k==KeyEvent.KEYCODE_BACK){showBar(false);return true;}
            return true;
        }
        if(k>=KeyEvent.KEYCODE_0&&k<=KeyEvent.KEYCODE_9){openPicker();padKey(String.valueOf(k-KeyEvent.KEYCODE_0));return true;}
        switch(k){
            case KeyEvent.KEYCODE_DPAD_CENTER:case KeyEvent.KEYCODE_ENTER:case KeyEvent.KEYCODE_MEDIA_NEXT:step(1);return true;
            case KeyEvent.KEYCODE_MEDIA_PREVIOUS:step(-1);return true;
            case KeyEvent.KEYCODE_DPAD_DOWN:case KeyEvent.KEYCODE_MENU:showBar(true);return true;
            case KeyEvent.KEYCODE_DPAD_UP:return true;
        }
        return super.dispatchKeyEvent(e);
    }

    // ---------- line icons ----------
    static final class Icon extends View{
        final String kind;final Paint p=new Paint(Paint.ANTI_ALIAS_FLAG);final Path path=new Path();final RectF r=new RectF();
        Icon(Context c,String k){super(c);kind=k;p.setStyle(Paint.Style.STROKE);p.setStrokeCap(Paint.Cap.ROUND);p.setStrokeJoin(Paint.Join.ROUND);p.setColor(Color.WHITE);}
        void color(int c){p.setColor(c);invalidate();}
        @Override protected void onDraw(Canvas c){
            float s=Math.min(getWidth(),getHeight())/24f,cx=getWidth()/2f,cy=getHeight()/2f;p.setStrokeWidth(1.7f*s);path.reset();p.setStyle(Paint.Style.STROKE);
            switch(kind){
                case "church":c.drawLine(cx,cy-11*s,cx,cy-5*s,p);c.drawLine(cx-2.4f*s,cy-8.6f*s,cx+2.4f*s,cy-8.6f*s,p);
                    path.moveTo(cx-6*s,cy+9*s);path.lineTo(cx-6*s,cy-1*s);path.lineTo(cx,cy-5*s);path.lineTo(cx+6*s,cy-1*s);path.lineTo(cx+6*s,cy+9*s);path.moveTo(cx-10*s,cy+9*s);path.lineTo(cx+10*s,cy+9*s);c.drawPath(path,p);break;
                case "supper": // a cup and a loaf
                    cx+=1.8f*s;
                    path.moveTo(cx-1*s,cy-9*s);path.lineTo(cx+9*s,cy-9*s);path.cubicTo(cx+9*s,cy-2*s,cx+6.5f*s,cy+.5f*s,cx+4*s,cy+.5f*s);path.cubicTo(cx+1.5f*s,cy+.5f*s,cx-1*s,cy-2*s,cx-1*s,cy-9*s);
                    path.moveTo(cx+4*s,cy+.5f*s);path.lineTo(cx+4*s,cy+7*s);path.moveTo(cx+.5f*s,cy+8*s);path.lineTo(cx+7.5f*s,cy+8*s);c.drawPath(path,p);
                    path.reset();path.moveTo(cx-12.5f*s,cy+8*s);path.lineTo(cx-12.5f*s,cy+5*s);path.cubicTo(cx-12.5f*s,cy-.5f*s,cx-3*s,cy-.5f*s,cx-3*s,cy+5*s);path.lineTo(cx-3*s,cy+8*s);path.close();c.drawPath(path,p);
                    c.drawLine(cx-10*s,cy+4.5f*s,cx-9*s,cy+2.5f*s,p);c.drawLine(cx-7*s,cy+4.5f*s,cx-6*s,cy+2.5f*s,p);break;
                case "prayer": // folded hands
                    path.moveTo(cx,cy+9*s);path.lineTo(cx,cy-6*s);path.cubicTo(cx,cy-9*s,cx-3*s,cy-9*s,cx-3*s,cy-6*s);path.lineTo(cx-6*s,cy+3*s);path.lineTo(cx-9*s,cy+6*s);
                    path.moveTo(cx,cy-6*s);path.cubicTo(cx,cy-9*s,cx+3*s,cy-9*s,cx+3*s,cy-6*s);path.lineTo(cx+6*s,cy+3*s);path.lineTo(cx+9*s,cy+6*s);c.drawPath(path,p);break;
                case "schedule":r.set(cx-9*s,cy-7*s,cx+9*s,cy+9*s);c.drawRoundRect(r,3*s,3*s,p);c.drawLine(cx-9*s,cy-2*s,cx+9*s,cy-2*s,p);c.drawLine(cx-4.5f*s,cy-10*s,cx-4.5f*s,cy-5*s,p);c.drawLine(cx+4.5f*s,cy-10*s,cx+4.5f*s,cy-5*s,p);
                    p.setStyle(Paint.Style.FILL);c.drawCircle(cx-4*s,cy+3*s,1.2f*s,p);c.drawCircle(cx,cy+3*s,1.2f*s,p);c.drawCircle(cx+4*s,cy+3*s,1.2f*s,p);break;
                case "donate":for(float[] q:new float[][]{{-9,-9},{3,-9},{-9,3}}){r.set(cx+q[0]*s,cy+q[1]*s,cx+(q[0]+6)*s,cy+(q[1]+6)*s);c.drawRoundRect(r,1.5f*s,1.5f*s,p);}
                    p.setStyle(Paint.Style.FILL);c.drawRect(cx+3*s,cy+3*s,cx+5.5f*s,cy+5.5f*s,p);c.drawRect(cx+6.5f*s,cy+6.5f*s,cx+9*s,cy+9*s,p);break;
                case "prev":case "next":{float d=kind.equals("next")?1:-1;path.moveTo(cx-3*d*s,cy-7*s);path.lineTo(cx+4*d*s,cy);path.lineTo(cx-3*d*s,cy+7*s);c.drawPath(path,p);break;}
                case "prevsong":case "nextsong":{float d=kind.equals("nextsong")?1:-1;p.setStyle(Paint.Style.FILL);path.moveTo(cx-6*d*s,cy-6.5f*s);path.lineTo(cx+3*d*s,cy);path.lineTo(cx-6*d*s,cy+6.5f*s);path.close();c.drawPath(path,p);
                    r.set(d>0?cx+4.5f*s:cx-7*s,cy-6.5f*s,d>0?cx+7*s:cx-4.5f*s,cy+6.5f*s);c.drawRoundRect(r,1*s,1*s,p);break;}
                case "list":for(int q=-1;q<=1;q++){c.drawCircle(cx-7*s,cy+q*6*s,1.2f*s,p);c.drawLine(cx-3*s,cy+q*6*s,cx+9*s,cy+q*6*s,p);}break;
                case "note":c.drawCircle(cx-4*s,cy+6*s,3*s,p);path.moveTo(cx-1*s,cy+6*s);path.lineTo(cx-1*s,cy-9*s);path.lineTo(cx+7*s,cy-6.5f*s);c.drawPath(path,p);break;
                case "aminus":case "aplus":{p.setStyle(Paint.Style.FILL);p.setTextSize(15*s);p.setTypeface(Typeface.create("sans-serif-medium",Typeface.NORMAL));p.setTextAlign(Paint.Align.CENTER);
                    c.drawText("A",cx-2.5f*s,cy+5.5f*s,p);p.setStyle(Paint.Style.STROKE);c.drawLine(cx+5*s,cy-5*s,cx+10*s,cy-5*s,p);if(kind.equals("aplus"))c.drawLine(cx+7.5f*s,cy-7.5f*s,cx+7.5f*s,cy-2.5f*s,p);break;}
                case "blank":r.set(cx-9*s,cy-6.5f*s,cx+9*s,cy+6.5f*s);c.drawRoundRect(r,2.5f*s,2.5f*s,p);p.setStyle(Paint.Style.FILL);r.inset(3*s,3*s);c.drawRoundRect(r,1*s,1*s,p);break;
            }
        }
    }
}
