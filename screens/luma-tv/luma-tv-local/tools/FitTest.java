package dev.luma.tv.local;

import java.net.URL;

/** Overflow without «…» and the LAN fallback hosts. Plain Java: javac/java with android.jar on the classpath. */
public final class FitTest {
    public static void main(String[] args) throws Exception {
        java.util.function.ToDoubleFunction<String> w=String::length; // one unit a character
        eq("КАБ, ударні БпЛА",Fit.toWidth("КАБ, ударні БпЛА",20,w));
        eq("КАБ, ударні БпЛА +1",Fit.toWidth("КАБ, ударні БпЛА, балістика",20,w));
        eq("КАБ +2",Fit.toWidth("КАБ, ударні БпЛА, балістика",12,w));
        eq("Поруч: дрон +1",Fit.toWidth("Поруч: дрон · над містом",16,w));
        eq("Kettle",Fit.toWidth("Kettle",3,w)); // a single word cannot drop items: left to fade at the edge
        if(Fit.toWidth("a",0,w)!="a")throw new AssertionError("no room: unchanged");
        if(!Fit.toWidth("x, y, z",3,w).contains("+"))throw new AssertionError("count kept");
        eq("[192.168.86.216, opi.local:8787]",HubHosts.parse(" 192.168.86.216, opi.local:8787  bad/host,http://x, 192.168.86.216").toString());
        eq("[]",HubHosts.parse("").toString());eq("[]",HubHosts.parse(null).toString());
        URL u=new URL("http://192.168.86.20:8790/hub?k=SECRET");
        eq("http://192.168.86.216:8790/api/hub?k=SECRET",HubHosts.withHost(u,"192.168.86.216"));
        eq("http://opi.local:9000/api/hub?k=SECRET",HubHosts.withHost(u,"opi.local:9000"));
        eq("http://h/api/hub?",HubHosts.withHost(new URL("http://mac/hub"),"h"));
        System.out.println("Fit + hub hosts: 13 cases passed");
    }
    private static void eq(String want,String got){if(!want.equals(got))throw new AssertionError("want «"+want+"» got «"+got+"»");}
}
