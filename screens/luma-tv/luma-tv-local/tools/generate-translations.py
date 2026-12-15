import hashlib,json,pathlib,re,xml.etree.ElementTree as ET
r=pathlib.Path(__file__).resolve().parents[1]
def unique_pairs(items):
 out={}
 for k,v in items:
  assert k not in out,'Duplicate translation key: '+k
  out[k]=v
 return out
catalog=json.loads((r/'tools/translations-uk.json').read_text(),object_pairs_hook=unique_pairs)
for en,uk in catalog.items():
 assert uk.strip(),en
 assert re.findall(r'%\d*\$?[ds]',en)==re.findall(r'%\d*\$?[ds]',uk),'Placeholder mismatch: '+en
names={en:'ui_'+hashlib.sha1(en.encode()).hexdigest()[:12] for en in catalog}
assert len(set(names.values()))==len(names)
for language in ['en','uk']:
 resources=ET.Element('resources')
 for en,uk in catalog.items():
  item=ET.SubElement(resources,'string',name=names[en],formatted='false')
  item.text=json.dumps(en if language=='en' else uk,ensure_ascii=False)
 if language=='uk':
  ET.SubElement(resources,'string',name='greeting').text='Вітаю'
  ET.SubElement(resources,'string',name='home_bridge_label').text='Кнопка «Дім» Luma'
  ET.SubElement(resources,'string',name='safe_home_description').text='Відкриває Luma замість головного екрана Google TV, зберігаючи служби Cast. Стежить лише за зміною вікон. Не читає вміст екрана й не перехоплює кнопки пульта. Вимкніть цю службу, щоб повернути Google TV.'
 folder=r/'res'/('values' if language=='en' else 'values-uk');folder.mkdir(exist_ok=True)
 ET.indent(resources,space='    ');ET.ElementTree(resources).write(folder/'translations.xml',encoding='utf-8',xml_declaration=True)
token=re.compile(r'//[^\n]*|/\*[\s\S]*?\*/|"(?:\\.|[^"\\])*"')
changed=0
for p in (r/'src').rglob('*.java'):
 if p.name in ['L10n.java','LocalApplication.java']:continue
 source=p.read_text()
 def replace(m):
  global changed
  text=m.group()
  if not text.startswith('"'):return text
  try:en=json.loads(text)
  except ValueError:return text
  if en not in catalog:return text
  # A previous localization pass may already have wrapped this literal.
  if source[:m.start()].endswith('L10n.t('):return text
  changed+=1
  return 'L10n.t('+text+')'
 p.write_text(token.sub(replace,source))
p=r/'src/dev/luma/tv/MainActivity.java';source=p.read_text()
lines=source.splitlines()
for i,line in enumerate(lines):
 if 'static final String[] WALLPAPERS=' in line:
  lines[i]=re.sub(r'L10n\.t\(("(?:\\.|[^"\\])*")\)',r'\1',line)
source='\n'.join(lines)+'\n'
source=re.sub(r'(?<!L10n\.t\()WALLPAPERS\[([^\]]+)\]',r'L10n.t(WALLPAPERS[\1])',source)
source=source.replace('text(c.length>1?c[1]:"",','text(c.length>1?L10n.t(c[1]):"",')
p.write_text(source)
mapping='\n'.join('        IDS.put('+json.dumps(en,ensure_ascii=False)+', R.string.'+names[en]+');' for en in catalog)
java='''package dev.luma.tv.local;

import android.content.Context;
import android.graphics.Rect;
import android.util.TypedValue;
import android.view.View;
import android.view.ViewGroup;
import android.widget.TextView;
import java.io.PrintWriter;
import java.text.SimpleDateFormat;
import java.util.*;

/** Native Android resources select Ukrainian or the English fallback. Metadata remains untouched. */
final class L10n {
    private static Context app;
    private static final Map<String,Integer> IDS=new HashMap<>();
    static {
MAPPING
    }
    static void init(Context context){app=context.getApplicationContext();}
    static String t(String english){
        Integer id=IDS.get(english);
        return app==null||id==null?english:app.getString(id);
    }
    static String f(String pattern,Object... args){return String.format(Locale.getDefault(),t(pattern),args);}
    static String today(){
        Locale locale=Locale.getDefault();
        String pattern=android.text.format.DateFormat.getBestDateTimePattern(locale,"EEEEdMMMM");
        String value=new SimpleDateFormat(pattern,locale).format(new Date());
        return value.isEmpty()?value:value.substring(0,1).toUpperCase(locale)+value.substring(1);
    }
    static void fit(TextView view,float size){
        float unit=view.getResources().getDisplayMetrics().widthPixels/960f;
        int max=Math.max(1,Math.round(size));
        int min=Math.min(max,Math.max(Math.round(size*.85f),Math.round(12*unit)));
        if(min<max)view.setAutoSizeTextTypeUniformWithConfiguration(min,max,1,TypedValue.COMPLEX_UNIT_PX);
    }
    private static boolean interfaceText(String text){
        String plain=text.replaceFirst("^✓\\\\s*","").replace("›","").trim();
        for(String key:IDS.keySet())if(key.trim().equals(plain)||t(key).trim().equals(plain))return true;
        return false;
    }
    static void audit(View root,PrintWriter writer,String prefix){
        int[] counts=new int[2];auditView(root,writer,prefix,counts);
        writer.println(prefix+"Luma text fit: checked="+counts[0]+" overflow="+counts[1]);
    }
    private static void auditView(View view,PrintWriter writer,String prefix,int[] counts){
        if(view==null||!view.isShown())return;
        if(view instanceof TextView){
            TextView t=(TextView)view;Rect visible=new Rect();
            if(t.getGlobalVisibleRect(visible)&&visible.width()>=t.getWidth()-2&&visible.height()>=t.getHeight()-2&&interfaceText(t.getText().toString())){
                counts[0]++;android.text.Layout layout=t.getLayout();boolean overflow=false;
                if(layout!=null&&layout.getLineCount()>0){
                    int availableHeight=t.getHeight()-t.getCompoundPaddingTop()-t.getCompoundPaddingBottom();
                    overflow=layout.getLineBottom(layout.getLineCount()-1)>availableHeight+2;
                    for(int i=0;i<layout.getLineCount();i++)overflow|=layout.getEllipsisCount(i)>0;
                    if(t.getMaxLines()==1)overflow|=t.getPaint().measureText(t.getText().toString())>t.getWidth()-t.getCompoundPaddingLeft()-t.getCompoundPaddingRight()+2;
                }
                if(overflow){counts[1]++;writer.println(prefix+"Luma text overflow: "+t.getText());}
            }
        }
        if(view instanceof ViewGroup){ViewGroup group=(ViewGroup)view;for(int i=0;i<group.getChildCount();i++)auditView(group.getChildAt(i),writer,prefix,counts);}
    }
}
'''.replace('MAPPING',mapping)
(r/'src/dev/luma/tv/L10n.java').write_text(java)
print('Generated',len(catalog),'translation pairs; localized',changed,'source literals')
