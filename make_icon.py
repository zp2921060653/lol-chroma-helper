# -*- coding: utf-8 -*-
"""生成应用图标 assets/app.ico（仅构建时使用 Pillow，运行时不需要）。"""
from pathlib import Path
from PIL import Image, ImageDraw

S = 4
N = 256 * S
ROOT = Path(__file__).resolve().parent
OUT = ROOT / 'assets'
OUT.mkdir(exist_ok=True)

def sc(v): return int(round(v * S))

img = Image.new('RGBA', (N, N), (0, 0, 0, 0))
d = ImageDraw.Draw(img)
# 圆角深蓝底
d.rounded_rectangle([sc(6), sc(6), sc(250), sc(250)], radius=sc(44), fill=(9, 21, 38, 255))
# 内层渐变感色块
d.rounded_rectangle([sc(16), sc(16), sc(240), sc(240)], radius=sc(36), fill=(12, 30, 54, 255))
# 金色描边
d.rounded_rectangle([sc(6), sc(6), sc(250), sc(250)], radius=sc(44), outline=(200, 170, 110, 255), width=sc(6))
d.rounded_rectangle([sc(15), sc(15), sc(241), sc(241)], radius=sc(37), outline=(38, 66, 102, 255), width=sc(2))
# 中心宝石
top, right, bottom, left, center = (122, 42), (186, 92), (122, 214), (58, 92), (122, 96)
def sp(points):
    return [(sc(x), sc(y)) for x, y in points]

d.polygon(sp([top, left, center]), fill=(196, 235, 255, 255))
d.polygon(sp([top, right, center]), fill=(108, 206, 255, 255))
d.polygon(sp([left, center, bottom]), fill=(46, 148, 222, 255))
d.polygon(sp([right, center, bottom]), fill=(26, 100, 176, 255))
# 宝石高光
d.line(sp([top, center, bottom]), fill=(224, 244, 255, 255), width=sc(2))
d.line(sp([left, center, right]), fill=(160, 220, 255, 255), width=sc(2))
d.line(sp([left, bottom]), fill=(100, 190, 250, 255), width=sc(2))
# 金色对勾（先画深色描边再画金色）
check = [(98, 130), (130, 162), (196, 92)]
d.line(sp(check), fill=(9, 21, 38, 255), width=sc(30), joint='curve')
d.line(sp(check), fill=(240, 210, 142, 255), width=sc(18), joint='curve')
for x, y in check:
    r = sc(9)
    d.ellipse([sc(x)-r, sc(y)-r, sc(x)+r, sc(y)+r], fill=(240, 210, 142, 255))
# 星芒
def star(cx, cy, r, color):
    pts = [(cx, cy-r), (cx+r*0.22, cy-r*0.22), (cx+r, cy), (cx+r*0.22, cy+r*0.22),
           (cx, cy+r), (cx-r*0.22, cy+r*0.22), (cx-r, cy), (cx-r*0.22, cy-r*0.22)]
    d.polygon([(sc(x), sc(y)) for x, y in pts], fill=color)
star(202, 58, 20, (255, 228, 164, 255))
star(58, 176, 13, (122, 211, 255, 255))
star(214, 176, 10, (122, 211, 255, 255))

img = img.resize((256, 256), Image.Resampling.LANCZOS)
img.save(OUT / 'app.ico', format='ICO', sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (24, 24), (16, 16)])
img.save(OUT / 'app.png', format='PNG')
print('icon saved:', OUT / 'app.ico')
