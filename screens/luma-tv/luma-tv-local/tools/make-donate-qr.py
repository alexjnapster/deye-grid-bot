#!/usr/bin/env python3
"""Regenerate res/drawable-nodpi/donate_qr.png from res/values/donate.xml (donate_url).
Needs `segno` (pip install segno). Error correction M, no border (the white tile in Luma is the quiet zone)."""
import re, sys, os, segno
root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
xml = open(os.path.join(root, "res/values/donate.xml"), encoding="utf-8").read()
url = re.search(r'name="donate_url"[^>]*>([^<]+)<', xml).group(1).replace("&amp;", "&")
qr = segno.make(url, error="m", micro=False)
size = qr.symbol_size(border=0)[0]
scale = max(1, 264 // size)
qr.save(os.path.join(root, "res/drawable-nodpi/donate_qr.png"), scale=scale, border=0, dark="#111114", light="#FFFFFF")
print("version", qr.version, "modules", size, "scale", scale, "px", size * scale)
