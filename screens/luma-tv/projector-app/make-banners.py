from PIL import Image, ImageDraw, ImageFont
import sys
def font(sz):
    for f in ["/System/Library/Fonts/SFNS.ttf","/System/Library/Fonts/Supplemental/Arial Unicode.ttf","/Library/Fonts/Arial Unicode.ttf"]:
        try: return ImageFont.truetype(f, sz)
        except Exception: pass
    return ImageFont.load_default()
def banner(name, label, top, bot, glyph):
    W,H=320,180; im=Image.new("RGB",(W,H)); d=ImageDraw.Draw(im)
    for y in range(H):
        t=y/H; d.line([(0,y),(W,y)],fill=tuple(int(top[i]*(1-t)+bot[i]*t) for i in range(3)))
    glyph(d)
    f=font(34); w=d.textlength(label,font=f); d.text(((W-w)/2,118),label,font=f,fill=(255,255,255))
    im.save(f"res/drawable-nodpi/{name}.png")
def focus(d):
    cx,cy=160,64; d.ellipse([cx-34,cy-34,cx+34,cy+34],outline=(255,255,255),width=5); d.ellipse([cx-9,cy-9,cx+9,cy+9],fill=(255,255,255))
    for a,b in [((cx-50,cy),(cx-38,cy)),((cx+38,cy),(cx+50,cy)),((cx,cy-50),(cx,cy-38)),((cx,cy+38),(cx,cy+50))]: d.line([a,b],fill=(255,255,255),width=5)
def keystone(d):
    d.polygon([(112,34),(208,40),(222,96),(98,92)],outline=(255,255,255),width=5)
    for p in [(112,34),(208,40),(222,96),(98,92)]: d.ellipse([p[0]-7,p[1]-7,p[0]+7,p[1]+7],fill=(255,255,255))
def dash(d):
    for i,(x,y,w,h) in enumerate([(98,28,58,40),(164,28,58,40),(98,74,124,30)]): d.rounded_rectangle([x,y,x+w,y+h],radius=8,outline=(255,255,255),width=4)
banner("b_focus","Фокус",(30,64,120),(10,20,45),focus)
banner("b_keystone","Трапеція",(90,40,120),(25,12,40),keystone)
banner("b_dash","Дім · панель",(20,110,90),(6,35,30),dash)
