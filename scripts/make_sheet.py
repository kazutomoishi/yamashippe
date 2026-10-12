"""聞き取り用の用紙（A3横のPDF）を作る。

保存した航空写真から指定の縮尺で範囲を切り出し、四隅に位置合わせの印（ArUcoマーカー）、
右上にQRコード（用紙ID）、下に氏名・地番の記入欄を入れて印刷用のPDFにする。

使い方の例:
    # 1974年代の写真で、範囲の中心を縮尺1/2,500で
    python scripts/make_sheet.py --aerial data/aerial/sample_1974.json --scale 2500 --kozu data/kozu/sample.geojson

    # 中心を指定する（緯度,経度）
    python scripts/make_sheet.py --aerial data/aerial/sample_now.json --center 36.6960,140.6650 --scale 2500

出力（data/sheets/ の中）:
    <用紙ID>.pdf        印刷する用紙
    <用紙ID>.json       用紙の情報（範囲、紙の上の位置から緯度経度への変換に使う値）
    <用紙ID>_base.png   用紙に印刷した写真そのもの（あとで手書きの線を取り出すときに比べる）
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import uuid
from datetime import date
from io import BytesIO
from pathlib import Path

import cv2
import numpy as np
import qrcode
from PIL import Image, ImageEnhance
from reportlab.lib.colors import Color, black, white
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

TILE = 256

# ---- 用紙のレイアウト（単位: mm、原点は用紙の左上、下向きが +y）----
PAGE_W, PAGE_H = 420.0, 297.0  # A3横
MARKER = 18.0  # マーカーの一辺
MARGIN = 10.0
MARKERS = {  # ArUco の ID → マーカーの左上の位置
    0: (MARGIN, MARGIN),  # 左上
    1: (PAGE_W - MARGIN - MARKER, MARGIN),  # 右上
    2: (PAGE_W - MARGIN - MARKER, PAGE_H - MARGIN - MARKER),  # 右下
    3: (MARGIN, PAGE_H - MARGIN - MARKER),  # 左下
}
PHOTO = (MARGIN, 32.0, PAGE_W - 2 * MARGIN, 213.0)  # 写真の枠: x, y, 幅, 高さ
ARUCO_DICT = cv2.aruco.DICT_4X4_50
FONT = "JP"

# 用紙に埋め込む日本語フォント（見つかった最初のものを使う）
FONT_CANDIDATES = [
    ("C:/Windows/Fonts/msgothic.ttc", 0),  # MS ゴシック
    ("C:/Windows/Fonts/meiryo.ttc", 0),  # メイリオ
    ("C:/Windows/Fonts/YuGothM.ttc", 0),  # 游ゴシック
    ("/System/Library/Fonts/ヒラギノ角ゴシック W3.ttc", 0),  # Mac
    ("/usr/share/fonts/opentype/ipafont-gothic/ipag.ttf", None),  # Linux
]


def register_font() -> str:
    """日本語フォントをPDFに埋め込めるよう登録する。見つからなければ埋め込まないフォントにする。"""
    for path, index in FONT_CANDIDATES:
        if Path(path).exists():
            try:
                kw = {"subfontIndex": index} if index is not None else {}
                pdfmetrics.registerFont(TTFont(FONT, path, **kw))
                return FONT
            except Exception:
                continue
    pdfmetrics.registerFont(UnicodeCIDFont("HeiseiKakuGo-W5"))
    print("注意: 日本語フォントを埋め込めませんでした。印刷で文字が出ない場合はお知らせください。", file=sys.stderr)
    return "HeiseiKakuGo-W5"


# ---- 座標の計算（Webメルカトル）----
def lonlat_to_px(lon: float, lat: float, z: int) -> tuple[float, float]:
    n = TILE * 2**z
    s = math.radians(lat)
    return (lon + 180.0) / 360.0 * n, (1.0 - math.log(math.tan(s) + 1.0 / math.cos(s)) / math.pi) / 2.0 * n


def px_to_lonlat(x: float, y: float, z: int) -> tuple[float, float]:
    n = TILE * 2**z
    return x / n * 360.0 - 180.0, math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))


def meters_per_px(lat: float, z: int) -> float:
    return 156543.03392 * math.cos(math.radians(lat)) / 2**z


# ---- 部品 ----
def aruco_png(marker_id: int, size_px: int = 400) -> ImageReader:
    dic = cv2.aruco.getPredefinedDictionary(ARUCO_DICT)
    img = cv2.aruco.generateImageMarker(dic, marker_id, size_px)
    return ImageReader(Image.fromarray(img))


def qr_png(text: str) -> ImageReader:
    q = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=10, border=1)
    q.add_data(text)
    q.make(fit=True)
    return ImageReader(q.make_image(fill_color="black", back_color="white").convert("RGB"))


def soften(img: Image.Image) -> Image.Image:
    """手書きの線が目立つよう、写真の色を少し抜いて明るくする。"""
    img = ImageEnhance.Color(img).enhance(0.55)
    img = ImageEnhance.Contrast(img).enhance(0.85)
    return Image.blend(img, Image.new("RGB", img.size, (255, 255, 255)), 0.25)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--aerial", required=True, help="fetch_aerial.py が作った .json")
    ap.add_argument("--scale", type=int, default=2500, help="縮尺の分母（2500 → 1/2,500）")
    ap.add_argument("--center", help="用紙の中心 緯度,経度（省略時は写真の中心）")
    ap.add_argument("--kozu", help="重ねる公図の .geojson（省略可）")
    ap.add_argument("--labels", action="store_true", help="公図の地番も印刷する")
    ap.add_argument("--title", default="", help="用紙の見出し（例: 十王町山部 聞き取り用）")
    ap.add_argument("--out", default="data/sheets")
    args = ap.parse_args()

    meta_path = Path(args.aerial)
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    photo_img = Image.open(meta_path.parent / meta["image"]).convert("RGB")
    z = meta["zoom"]
    w, s, e, n = meta["bbox"]
    img_x0, img_y0 = lonlat_to_px(w, n, z)  # 保存画像の左上（全体ピクセル座標）

    if args.center:
        c_lat, c_lon = (float(v) for v in args.center.split(","))
    else:
        c_lat, c_lon = (s + n) / 2, (w + e) / 2

    # 縮尺から、用紙1mmあたりの画像ピクセル数を求める
    px_x, py_y, pw, ph = PHOTO
    mpp = meters_per_px(c_lat, z)
    px_per_mm = (args.scale / 1000.0) / mpp
    cx, cy = lonlat_to_px(c_lon, c_lat, z)
    gx0, gy0 = cx - pw * px_per_mm / 2, cy - ph * px_per_mm / 2  # 写真枠の左上（全体ピクセル座標）
    gx1, gy1 = gx0 + pw * px_per_mm, gy0 + ph * px_per_mm

    # 保存画像からの切り出し（はみ出した部分は白）
    box = tuple(round(v) for v in (gx0 - img_x0, gy0 - img_y0, gx1 - img_x0, gy1 - img_y0))
    if box[0] < 0 or box[1] < 0 or box[2] > photo_img.width or box[3] > photo_img.height:
        print("注意: 用紙の範囲が保存した写真からはみ出しています（はみ出た部分は白くなります）。", file=sys.stderr)
        print("      --scale を小さくするか、--center を写真の中央寄りにしてください。", file=sys.stderr)
    base = soften(photo_img.crop(box))
    dpi = base.width / (pw / 25.4)

    sheet_id = uuid.uuid4().hex[:12]
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    base.save(out / f"{sheet_id}_base.png")

    # ---- PDF ----
    font = register_font()
    pdf_path = out / f"{sheet_id}.pdf"
    c = canvas.Canvas(str(pdf_path), pagesize=(PAGE_W * mm, PAGE_H * mm))
    c.setTitle(f"ヤマシルベ 聞き取り用紙 {sheet_id}")
    Y = lambda y_mm, h_mm=0.0: (PAGE_H - y_mm - h_mm) * mm  # 上からのmm → reportlabのy

    # 写真
    c.drawImage(ImageReader(base), px_x * mm, Y(py_y, ph), pw * mm, ph * mm)

    # 公図（写真枠で切り抜いて、細い線で）
    if args.kozu:
        gj = json.loads(Path(args.kozu).read_text(encoding="utf-8"))
        c.saveState()
        p = c.beginPath()
        p.rect(px_x * mm, Y(py_y, ph), pw * mm, ph * mm)
        c.clipPath(p, stroke=0, fill=0)
        c.setStrokeColor(Color(1, 1, 1, alpha=0.9))
        c.setLineWidth(0.35)
        to_mm = lambda lon, lat: (
            px_x + (lonlat_to_px(lon, lat, z)[0] - gx0) / px_per_mm,
            py_y + (lonlat_to_px(lon, lat, z)[1] - gy0) / px_per_mm,
        )
        c.setFont("Helvetica", 5)
        c.setFillColor(white)
        for f in gj.get("features", []):
            geom = f.get("geometry") or {}
            polys = geom.get("coordinates", []) if geom.get("type") == "MultiPolygon" else [geom.get("coordinates", [])]
            for poly in polys:
                for ring in poly:
                    pts = [to_mm(lon, lat) for lon, lat in ring]
                    path = c.beginPath()
                    path.moveTo(pts[0][0] * mm, Y(pts[0][1]))
                    for x, y in pts[1:]:
                        path.lineTo(x * mm, Y(y))
                    c.drawPath(path, stroke=1, fill=0)
            if args.labels and polys and polys[0]:
                ring = polys[0][0]
                xs, ys = zip(*[to_mm(lon, lat) for lon, lat in ring])
                c.drawCentredString((sum(xs) / len(xs)) * mm, Y(sum(ys) / len(ys)), str(f["properties"].get("地番") or ""))
        c.restoreState()

    # 写真の枠線
    c.setStrokeColor(black)
    c.setLineWidth(0.8)
    c.rect(px_x * mm, Y(py_y, ph), pw * mm, ph * mm)

    # 四隅のマーカー
    for mid, (mx, my) in MARKERS.items():
        c.drawImage(aruco_png(mid), mx * mm, Y(my, MARKER), MARKER * mm, MARKER * mm)

    # 見出しとQRコード
    qr_size = 18.0
    qr_x = PAGE_W - MARGIN - MARKER - 4 - qr_size
    c.drawImage(qr_png(f"YAMASHIRUBE:{sheet_id}"), qr_x * mm, Y(MARGIN, qr_size), qr_size * mm, qr_size * mm)
    c.setFillColor(black)
    c.setFont(font, 15)
    c.drawString((MARGIN + MARKER + 6) * mm, Y(18.5), args.title or "山林の境界 聞き取り用紙")
    c.setFont(font, 8.5)
    c.drawString(
        (MARGIN + MARKER + 6) * mm, Y(25.5),
        f"縮尺 1/{args.scale:,}　写真：{meta.get('label', '')}（国土地理院）　用紙ID：{sheet_id}　作成日：{date.today():%Y-%m-%d}",
    )
    c.drawRightString((qr_x - 3) * mm, Y(25.5), "四隅の印とQRコードには書き込まないでください")

    # 記入欄
    fy = py_y + ph + 6
    c.setFont(font, 10.5)
    c.drawString((MARGIN + MARKER + 6) * mm, Y(fy + 5), "境界を、赤かピンクのペンで、線でつないで囲んでください。")
    fields = [("お名前", 70), ("地番", 60), ("記入日", 40)]
    x = MARGIN + MARKER + 6
    c.setFont(font, 10)
    for label, width in fields:
        c.drawString(x * mm, Y(fy + 16), label)
        c.line((x + 14) * mm, Y(fy + 17), (x + 14 + width) * mm, Y(fy + 17))
        x += 14 + width + 8

    # 縮尺の目盛り（100m）と方位
    bar_mm = 100.0 * 1000 / args.scale
    bx, by = PAGE_W - MARGIN - MARKER - 8 - bar_mm, fy + 16
    c.setLineWidth(1.2)
    c.line(bx * mm, Y(by), (bx + bar_mm) * mm, Y(by))
    for t in (bx, bx + bar_mm):
        c.line(t * mm, Y(by - 1.5), t * mm, Y(by + 1.5))
    c.setFont(font, 8)
    c.drawCentredString((bx + bar_mm / 2) * mm, Y(by - 2.5), "100 m")
    c.drawString((bx - 12) * mm, Y(by + 1), "↑北")

    c.showPage()
    c.save()

    # ---- 用紙の情報 ----
    corners = {
        name: px_to_lonlat(gx, gy, z)
        for name, (gx, gy) in {"左上": (gx0, gy0), "右上": (gx1, gy0), "右下": (gx1, gy1), "左下": (gx0, gy1)}.items()
    }
    record = {
        "sheet_id": sheet_id,
        "created": f"{date.today():%Y-%m-%d}",
        "paper": {"size": "A3", "orientation": "landscape", "width_mm": PAGE_W, "height_mm": PAGE_H},
        "markers": {
            "dictionary": "DICT_4X4_50",
            "size_mm": MARKER,
            "top_left_mm": {str(k): v for k, v in MARKERS.items()},  # 各マーカーの左上の位置
        },
        "photo": {
            "rect_mm": PHOTO,
            "base_image": f"{sheet_id}_base.png",
            "dpi": round(dpi, 1),
            "source": meta.get("label"),
            "source_json": str(meta_path.as_posix()),
        },
        "scale": args.scale,
        # 用紙の (x_mm, y_mm) → Webメルカトルの全体ピクセル (z) への変換:
        #   gx = origin_px[0] + (x_mm - rect_mm[0]) * px_per_mm
        #   gy = origin_px[1] + (y_mm - rect_mm[1]) * px_per_mm
        "georef": {"zoom": z, "origin_px": [gx0, gy0], "px_per_mm": px_per_mm},
        "corners_lonlat": corners,
        "kozu": args.kozu,
    }
    (out / f"{sheet_id}.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"用紙を作りました: {pdf_path}")
    print(f"  縮尺 1/{args.scale:,}、写真の範囲 約 {pw * args.scale / 1000:.0f}m × {ph * args.scale / 1000:.0f}m、印刷解像度 約 {dpi:.0f} dpi")
    if dpi < 100:
        print("  注意: 写真が粗く見えるかもしれません。縮尺を小さく（--scale 2000 など）すると細かくなります。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
