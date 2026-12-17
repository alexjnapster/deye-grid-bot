package dev.luma.tv.local;

import java.net.URL;
import java.util.ArrayList;
import java.util.List;

/** The LAN hubs tried after the Mac (build-time list, e.g. the Orange Pi): plain Java, so it is tested off the TV. */
final class HubHosts {
    private HubHosts(){}
    /** «192.168.86.216, opi.local:8787» → hosts; anything that is not a bare host or host:port is ignored. */
    static List<String> parse(String raw){
        ArrayList<String> out=new ArrayList<>();if(raw==null)return out;
        for(String h:raw.split("[,\\s]+")){h=h.trim();if(!h.isEmpty()&&h.matches("[A-Za-z0-9.\\-]+(:\\d{1,5})?")&&!out.contains(h))out.add(h);}
        return out;
    }
    /** The page's api address on another host (host or host:port; without a port, the page's own). */
    static String withHost(URL u,String host){
        if(host==null||host.isEmpty())return null;String auth=host.contains(":")?host:host+(u.getPort()>0?":"+u.getPort():"");
        return u.getProtocol()+"://"+auth+"/api/hub?"+(u.getQuery()==null?"":u.getQuery());
    }
}
