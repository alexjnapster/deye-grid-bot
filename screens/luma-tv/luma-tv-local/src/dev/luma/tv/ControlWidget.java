package dev.luma.tv.local;

import android.content.*;
import android.net.*;
import android.net.wifi.WifiInfo;
import android.net.wifi.WifiManager;
import android.provider.Settings;
import android.view.*;
import android.widget.*;

/** Control: the TV's connection, picture and sound, accessories and settings as four tiles, in the spirit of
 *  Control Center. Each shows its state and opens the matching page of the TV's own Settings. */
final class ControlWidget extends Widget {
    static final float PAD=18,GAP=12;
    final float tileW=(w-PAD*2-GAP)/2,tileH=(WidgetBoard.ROW_H-PAD*2-GAP)/2;
    final Tile network,picture,accessories,settings;
    final Runnable tick=new Runnable(){public void run(){if(!active)return;update();postDelayed(this,15000);}};

    ControlWidget(Context context,WidgetBoard.Host host){
        super(context,host,WidgetBoard.width("control"));
        network=tile("wifi","Wi-Fi",0,0,0,()->open(Settings.ACTION_WIFI_SETTINGS));
        picture=tile("tv",L10n.t("Picture & Sound"),1,1,0,()->open(Settings.ACTION_SOUND_SETTINGS));
        accessories=tile("remote",L10n.t("Accessories"),2,0,1,()->open("com.google.android.intent.action.CONNECT_INPUT"));
        settings=tile("gear",L10n.t("Settings"),3,1,1,()->open(Settings.ACTION_SETTINGS));
        accessories.set(L10n.t("Remotes, speakers, gamepads"),L10n.t("Pair a remote, Bluetooth speaker, headphones or a gamepad."),false);
        settings.set(L10n.t("Apps, storage and more"),L10n.t("All of the TV's settings: apps, storage, date, language and more."),false);
        update();
    }
    private Tile tile(String kind,String title,int index,int col,int row,Runnable action){Tile t=new Tile(kind,title,tileW,tileH,index,action);addView(t,pos(tileW,tileH,PAD+col*(tileW+GAP),PAD+row*(tileH+GAP)));return t;}
    private void open(String action){try{host.start(new Intent(action));}catch(RuntimeException e){host.start(new Intent(Settings.ACTION_SETTINGS));}}
    @Override void setActive(boolean value){boolean was=active;super.setActive(value);removeCallbacks(tick);if(value&&!was)post(tick);}
    @Override void refresh(){update();}

    @SuppressWarnings("deprecation")
    void update(){
        Context c=getContext();
        try{
            ConnectivityManager cm=(ConnectivityManager)c.getSystemService(Context.CONNECTIVITY_SERVICE);
            NetworkCapabilities caps=cm.getNetworkCapabilities(cm.getActiveNetwork());
            if(caps!=null&&caps.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET)){network.glyph.kind("ethernet");network.name.setText("Ethernet");network.set(L10n.t("Connected"),L10n.t("Connected by cable. OK opens network settings."),true);}
            else if(caps!=null&&caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)){
                WifiInfo info=((WifiManager)c.getApplicationContext().getSystemService(Context.WIFI_SERVICE)).getConnectionInfo();
                String ssid=info==null?null:info.getSSID();if(ssid!=null){ssid=ssid.replace("\"","");if(ssid.startsWith("<")||ssid.isEmpty())ssid=null;}
                int level=info==null?0:WifiManager.calculateSignalLevel(info.getRssi(),4);String signal=new String[]{L10n.t("Weak"),L10n.t("Fair"),L10n.t("Good"),L10n.t("Excellent")}[Math.max(0,Math.min(3,level))];
                boolean online=caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_VALIDATED);
                network.glyph.kind("wifi");network.name.setText("Wi-Fi");
                network.set(ssid!=null?ssid:online?signal+L10n.t(" signal"):L10n.t("No internet"),(ssid!=null?L10n.t("Connected to ")+ssid+". ":L10n.t("Connected. "))+signal+L10n.t(" signal")+(online?"":L10n.t(", no internet"))+L10n.t(". OK opens Wi-Fi settings."),true);
            } else {network.glyph.kind("offline");network.name.setText("Wi-Fi");network.set(L10n.t("Not connected"),L10n.t("The TV is offline. OK opens Wi-Fi settings to connect."),false);}
        }catch(RuntimeException e){network.set(L10n.t("Network settings"),L10n.t("OK opens network settings."),false);}
        try{
            Display.Mode mode=((android.app.Activity)host.activity()).getWindowManager().getDefaultDisplay().getMode();
            int h=Math.min(mode.getPhysicalHeight(),mode.getPhysicalWidth());String res=h>=2160?"4K":h>=1440?"1440p":h>=1080?"1080p":h>=720?"720p":h+"p";
            String hz=Math.round(mode.getRefreshRate())+L10n.t(" Hz");
            picture.set(res+" · "+hz,L10n.t("Output ")+res+L10n.t(" at ")+hz+L10n.t(". OK opens display and sound settings: resolution, HDR, audio output and volume."),false);
        }catch(RuntimeException e){picture.set(L10n.t("Display and audio"),L10n.t("OK opens display and sound settings."),false);}
    }
}
