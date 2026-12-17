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
    /** The width «s» needs at most «room» px: whole items dropped from the end with a count («A, B +1»); null when
     *  no list is left to drop. Pure, so it is testable without a TextView. */
    static String toWidth(String s,float room,java.util.function.ToDoubleFunction<String> width){
        if(s==null||room<=0||width.applyAsDouble(s)<=room)return s;
        String t=s;while(width.applyAsDouble(t)>room){String n=fewer(t);if(n==null||n.equals(t))return t;t=n;}
        return t;
    }
    /** A one-line label that never shows «…»: too long, it first shrinks (autosize, where set), then drops whole
     *  list items as «A +1». Re-checked whenever the text or the width changes; the full text stays the source. */
    static void noEllipsis(final android.widget.TextView t){noEllipsis(t,true);}
    /** lists=false for names and titles (an app, a song): no items are dropped, a long name fades out at the edge. */
    static void noEllipsis(final android.widget.TextView t,boolean lists){
        t.setEllipsize(null);t.setHorizontalFadingEdgeEnabled(true);t.setFadingEdgeLength(Math.round(t.getResources().getDisplayMetrics().widthPixels/960f*14));
        if(!lists||t.getTag(R.id.fit_full)!=null)return;
        t.setTag(R.id.fit_full,"");
        final Runnable check=()->{
            Object o=t.getTag(R.id.fit_full);String full=o==null?"":o.toString(),now=t.getText().toString();
            if(full.isEmpty()||!now.equals(t.getTag(R.id.fit_shown)))full=now; // text set from outside: that is the new source
            float room=t.getWidth()-t.getCompoundPaddingLeft()-t.getCompoundPaddingRight();if(room<=0)return;
            final android.graphics.Paint p=t.getPaint();String fit=toWidth(full,room,x->p.measureText(x));
            t.setTag(R.id.fit_full,full);t.setTag(R.id.fit_shown,fit);
            if(!fit.contentEquals(t.getText()))t.setText(fit);
        };
        t.addOnLayoutChangeListener((v,l,tp,r,b,ol,ot,or,ob)->{if(r-l!=or-ol)v.post(check);});
        t.addTextChangedListener(new android.text.TextWatcher(){
            public void beforeTextChanged(CharSequence s,int a,int b,int c){}
            public void onTextChanged(CharSequence s,int a,int b,int c){}
            public void afterTextChanged(android.text.Editable e){t.post(check);}
        });
    }
}
