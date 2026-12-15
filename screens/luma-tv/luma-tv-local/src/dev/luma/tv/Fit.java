package dev.luma.tv.local;

/** Making text fit without an ellipsis: drop whole items instead of cutting words. */
final class Fit {
    private Fit(){}
    /** «A · B · C» or «A, B, C» → «A +2», then «A +2» stays. Null when nothing can be dropped. */
    static String fewer(String s){
        String base=s.replaceAll(" \\+\\d+$","");int extra=0;
        java.util.regex.Matcher m=java.util.regex.Pattern.compile(" \\+(\\d+)$").matcher(s);if(m.find())extra=Integer.parseInt(m.group(1));
        int i=Math.max(base.lastIndexOf(" · "),base.lastIndexOf(", "));if(i<=0)return null;
        return base.substring(0,i)+" +"+(extra+1);
    }
    /** «A · B · C» → «A · B». Null when only one part is left. */
    static String dropLast(String s){int i=s.lastIndexOf(" · ");return i>0?s.substring(0,i):null;}
}
