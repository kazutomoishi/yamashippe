"""審査・お試し用の「見本の紙の写真」を作る（docs/sample/）。

国土地理院の 1974〜78年の空中写真（地理院タイル gazo1）を並べ、
  ・目印の青い●（4つ。緯度・経度は sample_points.json と docs/MANUAL.md に書く）
  ・架空の境界（赤い線）
  ・縮尺バーと北の矢印
を描き、白い紙の余白を付けて少し傾け、机の上で撮ったような写真にする。
場所は日立市のかみね公園のあたり（公開の場所）。境界は架空で、実在の土地の境界ではない。

使い方: python scripts/make_demo_sheet.py
"""
import io
import json
import math
from pathlib import Path

import requests
from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "sample"
Z = 16
LAT0, LON0 = 36.6000, 140.6460   # かみね公園のあたり
NX, NY = 4, 3
URL = "https://cyberjapandata.gsi.go.jp/xyz/gazo1/{z}/{x}/{y}.jpg"


def lonlat_to_tile(lon, lat, z):
    n = 2 ** z
    x = (lon + 180) / 360 * n
    y = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n
    return x, y


def px_to_lonlat(px, py, tx0, ty0, z):
    n = 2 ** z
    x = tx0 + px / 256
    y = ty0 + py / 256
    lon = x / n * 360 - 180
    lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))
    return lon, lat


def font(size):
    for f in ["C:/Windows/Fonts/meiryo.ttc", "C:/Windows/Fonts/YuGothM.ttc", "C:/Windows/Fonts/msgothic.ttc"]:
        if Path(f).exists():
            return ImageFont.truetype(f, size)
    return ImageFont.load_default()


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    cx, cy = lonlat_to_tile(LON0, LAT0, Z)
    tx0, ty0 = int(cx) - NX // 2, int(cy) - NY // 2
    img = Image.new("RGB", (NX * 256, NY * 256), "white")
    s = requests.Session()
    s.headers["User-Agent"] = "yamashippe-demo"
    for i in range(NX):
        for j in range(NY):
            r = s.get(URL.format(z=Z, x=tx0 + i, y=ty0 + j), timeout=30)
            r.raise_for_status()
            img.paste(Image.open(io.BytesIO(r.content)).convert("RGB"), (i * 256, j * 256))
    W, H = img.size
    d = ImageDraw.Draw(img)

    # 目印の青い●（紙の四すみ寄り）
    dots = [("左上", 150, 140), ("右上", 880, 150), ("左下", 160, 610), ("右下", 870, 630)]
    pts = []
    for k, x, y in dots:
        d.ellipse([x - 10, y - 10, x + 10, y + 10], fill=(10, 50, 230))
        lon, lat = px_to_lonlat(x, y, tx0, ty0, Z)
        pts.append({"場所": k, "x": x, "y": y, "緯度": round(lat, 6), "経度": round(lon, 6)})

    # 架空の境界（赤い線）
    ring = [(430, 250), (560, 215), (650, 290), (640, 420), (560, 500), (450, 470), (390, 360)]
    d.line(ring + [ring[0]], fill=(225, 25, 25), width=6, joint="curve")

    # 縮尺バーと北
    mpp = 156543.03392 * math.cos(math.radians(LAT0)) / 2 ** Z
    bar = int(round(200 / mpp))
    x0, y0 = 40, H - 40
    d.rectangle([x0 - 8, y0 - 34, x0 + bar + 70, y0 + 12], fill="white")
    d.line([x0, y0, x0 + bar, y0], fill="black", width=5)
    d.line([x0, y0 - 10, x0, y0 + 6], fill="black", width=3)
    d.line([x0 + bar, y0 - 10, x0 + bar, y0 + 6], fill="black", width=3)
    d.text((x0 + bar + 8, y0 - 22), "200 m", fill="black", font=font(20))
    d.rectangle([W - 70, 18, W - 22, 92], fill="white")
    d.polygon([(W - 46, 26), (W - 60, 62), (W - 32, 62)], fill="black")
    d.text((W - 56, 62), "北", fill="black", font=font(22))

    # 白い紙の余白と、見本の説明
    paper = Image.new("RGB", (W + 120, H + 170), (250, 249, 244))
    paper.paste(img, (60, 90))
    pd = ImageDraw.Draw(paper)
    pd.text((60, 30), "見本：1974〜78年の空中写真に描いた境界（架空）　日立市かみね公園のあたり", fill=(40, 40, 40), font=font(26))
    pd.text((60, H + 110), "出典：国土地理院 地理院タイル（空中写真 1974〜1978年）を加工して作成。赤い線は説明用の架空の線です。",
            fill=(70, 70, 70), font=font(18))

    # 机の上で少し傾けて撮った写真のようにする
    rot = paper.convert("RGBA").rotate(-3, expand=True, resample=Image.BICUBIC)
    desk = Image.new("RGB", (rot.width + 160, rot.height + 160), (96, 88, 80))
    shadow = Image.new("RGBA", rot.size, (0, 0, 0, 0))
    shadow.paste((0, 0, 0, 120), mask=rot.split()[3])
    desk.paste(shadow.filter(ImageFilter.GaussianBlur(12)), (92, 96), shadow.filter(ImageFilter.GaussianBlur(12)))
    desk.paste(rot, (80, 80), rot)
    desk.save(OUT / "sample_old_aerial.jpg", quality=90)
    (OUT / "sample_points.json").write_text(json.dumps({"説明": "見本の紙の青い●の緯度・経度（世界測地系）", "縮尺バー_m": 200,
                                                        "目印": [{k: p[k] for k in ("場所", "緯度", "経度")} for p in pts]},
                                                       ensure_ascii=False, indent=1), encoding="utf-8")
    print("saved", OUT / "sample_old_aerial.jpg")
    for p in pts:
        print(p["場所"], p["緯度"], p["経度"])


if __name__ == "__main__":
    main()
