"""印刷用の成果図（PDF 1枚）を作る。

地図（今の航空写真など）＋ 重ねた紙の写真 ＋ 聞き取った境界 ＋ 境界の杭と「ずれ（m）」を、A4 または A3 の横1枚にまとめる。
背景の地図は国土地理院の地理院タイル（data/tiles に保存したもの。無ければ取ってきて保存する）。
"""
from __future__ import annotations

import io
import math
from datetime import datetime
from pathlib import Path

from PIL import Image
from reportlab.lib.colors import Color, HexColor, white
from reportlab.lib.pagesizes import A3, A4, landscape
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

PINK = HexColor("#E8336B")
GREEN = HexColor("#1E9E4A")
INK = HexColor("#142218")
MUTED = HexColor("#5B665E")
KIND_TEXT = {"GPS": "GPS", "数字": "受信機などの数字", "写真": "紙に書いた数字", "行けない": "行けなかった（地図で指した）"}


# ---------- 座標 ----------
def lonlat_to_px(lon: float, lat: float, z: int) -> tuple[float, float]:
    """経度・緯度を、ズーム z の地図タイル全体での画素の位置にする。"""
    n = 256 * 2 ** z
    x = (lon + 180) / 360 * n
    y = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n
    return x, y


def rings_of(geom: dict) -> list[list]:
    if geom["type"] == "Polygon":
        return geom["coordinates"]
    if geom["type"] == "MultiPolygon":
        return [r for p in geom["coordinates"] for r in p]
    return []


def nearest_m(lon: float, lat: float, boundaries: list[dict]) -> float | None:
    """杭から、いちばん近い境界の線までの距離（m）。数百 m の範囲なので平らとみなす（地図の画面と同じ計算）。"""
    kx, ky = 111320 * math.cos(math.radians(lat)), 110540
    best = None
    for f in boundaries:
        for ring in rings_of(f["geometry"]):
            for (x0, y0), (x1, y1) in zip(ring, ring[1:]):
                ax, ay = (x0 - lon) * kx, (y0 - lat) * ky
                dx, dy = (x1 - lon) * kx - ax, (y1 - lat) * ky - ay
                L = dx * dx + dy * dy
                t = max(0.0, min(1.0, -(ax * dx + ay * dy) / L)) if L else 0.0
                d = math.hypot(ax + t * dx, ay + t * dy)
                best = d if best is None or d < best else best
    return best


# ---------- 背景の地図 ----------
def make_base(bbox: list[float], frame_wh: tuple[float, float], layer: str, fetch_tile, max_z: int) -> tuple[Image.Image, list[float], int]:
    """bbox（西,南,東,北）を、枠の縦横の比に広げて、背景の地図の画像を作る。返り値：画像・広げた bbox・ズーム。"""
    w, s, e, n = bbox
    lat0 = (s + n) / 2
    fw, fh = frame_wh
    # 枠の縦横比に合わせて広げる（地上の m で考える）
    span_x = (e - w) * 111320 * math.cos(math.radians(lat0))
    span_y = (n - s) * 110540
    if span_x / span_y < fw / fh:
        add = (span_y * fw / fh - span_x) / (111320 * math.cos(math.radians(lat0))) / 2
        w, e = w - add, e + add
    else:
        add = (span_x * fh / fw - span_y) / 110540 / 2
        s, n = s - add, n + add
    # 画像の幅が 2400 画素くらいになるズーム（印刷で 200dpi くらい）
    m_per_px = (e - w) * 111320 * math.cos(math.radians(lat0)) / 2400
    z = int(min(max_z, max(12, math.floor(math.log2(156543.03 * math.cos(math.radians(lat0)) / m_per_px)))))
    x0, y0 = lonlat_to_px(w, n, z)
    x1, y1 = lonlat_to_px(e, s, z)
    tx0, ty0, tx1, ty1 = int(x0 // 256), int(y0 // 256), int(x1 // 256), int(y1 // 256)
    mosaic = Image.new("RGB", ((tx1 - tx0 + 1) * 256, (ty1 - ty0 + 1) * 256), (226, 226, 220))
    for tx in range(tx0, tx1 + 1):
        for ty in range(ty0, ty1 + 1):
            try:
                p = fetch_tile(layer, z, tx, ty)
            except Exception:
                p = None
            if p:
                with Image.open(p) as t:
                    mosaic.paste(t.convert("RGB"), ((tx - tx0) * 256, (ty - ty0) * 256))
    crop = mosaic.crop((int(x0 - tx0 * 256), int(y0 - ty0 * 256), int(x1 - tx0 * 256), int(y1 - ty0 * 256)))
    return crop, [w, s, e, n], z


def paste_overlay(base: Image.Image, bbox: list[float], z: int, overlay: dict, opacity: float) -> None:
    """重ねた紙の写真（aligned.png、北が上・四隅の緯度経度つき）を、背景の地図にのせる。"""
    path = Path(overlay["path"])
    if not path.exists():
        return
    c = overlay["coordinates"]  # 北西・北東・南東・南西
    bx0, by0 = lonlat_to_px(bbox[0], bbox[3], z)
    ox0, oy0 = lonlat_to_px(c[0][0], c[0][1], z)
    ox1, oy1 = lonlat_to_px(c[2][0], c[2][1], z)
    sx, sy = base.width / (lonlat_to_px(bbox[2], bbox[1], z)[0] - bx0), base.height / (lonlat_to_px(bbox[2], bbox[1], z)[1] - by0)
    left, top = (ox0 - bx0) * sx, (oy0 - by0) * sy
    size = (max(1, int((ox1 - ox0) * sx)), max(1, int((oy1 - oy0) * sy)))
    with Image.open(path) as im:
        im = im.convert("RGBA").resize(size)
    a = im.getchannel("A").point(lambda v: int(v * opacity))
    im.putalpha(a)
    base.paste(im, (int(left), int(top)), im)


# ---------- PDF ----------
def build(boundaries: list[dict], stakes: list[dict], overlays: list[dict], fetch_tile, font: str,
          size: str = "A4", base_layer: str = "photo", with_overlay: bool = True, title: str = "") -> bytes:
    if not boundaries and not stakes:
        raise ValueError("地図にのせる境界も杭もまだありません。先に境界を描くか、杭を記録してください")
    page = landscape(A3 if size == "A3" else A4)
    k = page[0] / landscape(A4)[0]  # A3 のときは字や線も大きく
    pw, ph = page
    margin = 10 * mm * k
    side_w = 84 * mm * k
    head_h = 16 * mm * k
    foot_h = 8 * mm * k
    fx, fy = margin, margin + foot_h
    fw, fh = pw - 2 * margin - side_w - 6 * mm * k, ph - 2 * margin - head_h - foot_h

    # 範囲：境界と杭が入るように、まわりに 25%（最低 120 m）ずつ足す
    pts = [c for f in boundaries for r in rings_of(f["geometry"]) for c in r] + [s["geometry"]["coordinates"] for s in stakes]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    lat0 = (min(ys) + max(ys)) / 2
    pad_x = max((max(xs) - min(xs)) * 0.25, 120 / (111320 * math.cos(math.radians(lat0))))
    pad_y = max((max(ys) - min(ys)) * 0.25, 120 / 110540)
    bbox = [min(xs) - pad_x, min(ys) - pad_y, max(xs) + pad_x, max(ys) + pad_y]
    max_z = 17 if base_layer in ("1961", "1974") else 18
    img, bbox, z = make_base(bbox, (fw, fh), base_layer, fetch_tile, max_z)
    if with_overlay:
        for o in overlays:
            paste_overlay(img, bbox, z, o, 0.6)

    # 地図の上の位置 → PDF の位置
    bx0, by0 = lonlat_to_px(bbox[0], bbox[3], z)
    bx1, by1 = lonlat_to_px(bbox[2], bbox[1], z)
    def to_pdf(lon: float, lat: float) -> tuple[float, float]:
        x, y = lonlat_to_px(lon, lat, z)
        return fx + (x - bx0) / (bx1 - bx0) * fw, fy + fh - (y - by0) / (by1 - by0) * fh

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=page)
    c.setTitle(title or "境界の確認図")
    c.setAuthor("ヤマシッペ")

    # 見出し
    today = datetime.now()
    c.setFillColor(INK)
    c.setFont(font, 17 * k)
    c.drawString(margin, ph - margin - 8 * mm * k, title or "山の境界の確認図")
    c.setFont(font, 9 * k)
    c.setFillColor(MUTED)
    c.drawRightString(pw - margin, ph - margin - 8 * mm * k, f"作成 {today:%Y年%m月%d日}　ヤマシッペ（試作版）")

    # 地図
    jpg = io.BytesIO()
    img.save(jpg, "JPEG", quality=88)
    jpg.seek(0)
    c.drawImage(ImageReader(jpg), fx, fy, fw, fh)
    c.saveState()
    p = c.beginPath()
    p.rect(fx, fy, fw, fh)
    c.clipPath(p, stroke=0, fill=0)
    # 境界
    for i, f in enumerate(boundaries, 1):
        for ring in rings_of(f["geometry"]):
            path = c.beginPath()
            for j, (lon, lat) in enumerate(ring):
                x, y = to_pdf(lon, lat)
                path.moveTo(x, y) if j == 0 else path.lineTo(x, y)
            path.close()
            c.setFillColor(Color(0.91, 0.2, 0.42, alpha=0.18))
            c.setStrokeColor(PINK)
            c.setLineWidth(2.2 * k)
            c.drawPath(path, stroke=1, fill=1)
        ring = rings_of(f["geometry"])[0] if rings_of(f["geometry"]) else []
        if ring:
            cx = sum(p[0] for p in ring[:-1]) / max(1, len(ring) - 1)
            cy = sum(p[1] for p in ring[:-1]) / max(1, len(ring) - 1)
            x, y = to_pdf(cx, cy)
            c.setFillColor(PINK)
            c.circle(x, y, 5 * k, stroke=0, fill=1)
            c.setFillColor(white)
            c.setFont(font, 7 * k)
            c.drawCentredString(x, y - 2.4 * k, str(i))
    # 杭（札が重なるときは、下にずらす）
    placed = []
    for s in sorted(stakes, key=lambda s: -s["geometry"]["coordinates"][1]):
        lon, lat = s["geometry"]["coordinates"]
        x, y = to_pdf(lon, lat)
        went = s["properties"].get("記録") != "行けない"
        c.setStrokeColor(white)
        c.setLineWidth(1.2 * k)
        c.setFillColor(GREEN if went else HexColor("#8A8A8A"))
        c.circle(x, y, 3.4 * k, stroke=1, fill=1)
        label = s["properties"].get("名前") or "杭"
        if s.get("_d") is not None:
            label += f"  {s['_d']:.1f}m"
        c.setFont(font, 7.5 * k)
        tw = c.stringWidth(label, font, 7.5 * k)
        lx, ly, lw, lh_ = x + 6 * k, y - 4 * k, tw + 4 * k, 8.5 * k
        while any(lx < px + pw_ and px < lx + lw and ly < py + ph_ and py < ly + lh_ for px, py, pw_, ph_ in placed):
            ly -= lh_ + 1 * k
        placed.append((lx, ly, lw, lh_))
        if abs(ly - (y - 4 * k)) > 0.5:  # ずらしたときは、杭と札を細い線で結ぶ
            c.setStrokeColor(white)
            c.setLineWidth(0.6 * k)
            c.line(x, y, lx, ly + lh_ / 2)
        c.setFillColor(Color(0, 0, 0, alpha=0.65))
        c.roundRect(lx, ly, lw, lh_, 1.5 * k, stroke=0, fill=1)
        c.setFillColor(white)
        c.drawString(lx + 2 * k, ly + 2.4 * k, label)
    c.restoreState()
    c.setStrokeColor(INK)
    c.setLineWidth(0.6 * k)
    c.rect(fx, fy, fw, fh, stroke=1, fill=0)

    # 縮尺と方位
    m_per_pt = (bbox[2] - bbox[0]) * 111320 * math.cos(math.radians((bbox[1] + bbox[3]) / 2)) / fw
    target = m_per_pt * fw * 0.22
    step = max(v for v in (10, 20, 50, 100, 200, 500, 1000) if v <= max(10, target))
    L = step / m_per_pt
    sx, sy = fx + 6 * mm * k, fy + 6 * mm * k
    c.setFillColor(Color(1, 1, 1, alpha=0.85))
    c.roundRect(sx - 3 * k, sy - 4 * k, L + 30 * k, 14 * k, 2 * k, stroke=0, fill=1)
    c.setFillColor(INK)
    c.rect(sx, sy, L / 2, 2.4 * k, stroke=0, fill=1)
    c.setFillColor(white)
    c.setStrokeColor(INK)
    c.rect(sx + L / 2, sy, L / 2, 2.4 * k, stroke=1, fill=1)
    c.setFillColor(INK)
    c.setFont(font, 7 * k)
    c.drawString(sx + L + 3 * k, sy, f"{step} m")
    nx, ny = fx + fw - 9 * mm * k, fy + fh - 13 * mm * k
    c.setFillColor(Color(1, 1, 1, alpha=0.85))
    c.roundRect(nx - 7 * k, ny - 3 * k, 14 * k, 21 * k, 3 * k, stroke=0, fill=1)
    c.setFillColor(INK)
    ar = c.beginPath()
    ar.moveTo(nx, ny + 9 * k); ar.lineTo(nx - 3.5 * k, ny - 1 * k); ar.lineTo(nx + 3.5 * k, ny - 1 * k); ar.close()
    c.drawPath(ar, stroke=0, fill=1)
    c.setFont(font, 7 * k)
    c.drawCentredString(nx, ny + 12.5 * k, "北")

    # 右の欄
    x = fx + fw + 6 * mm * k
    y = ph - margin - head_h - 2 * mm * k
    lh = 4.6 * mm * k
    def h2(text):
        nonlocal y
        c.setFillColor(INK)
        c.setFont(font, 10.5 * k)
        c.drawString(x, y, text)
        y -= 1.6 * mm * k
        c.setStrokeColor(HexColor("#C9C3B2"))
        c.setLineWidth(0.5 * k)
        c.line(x, y, x + side_w, y)
        y -= lh
    def line(text, color=INK, size=8.5):
        nonlocal y
        c.setFillColor(color)
        c.setFont(font, size * k)
        rest, first = text, True
        while rest:
            n = len(rest)
            while n > 1 and c.stringWidth(rest[:n], font, size * k) > side_w:
                n -= 1
            c.drawString(x if first else x + 2.5 * mm * k, y, rest[:n])
            rest, first = rest[n:], False
            y -= lh * size / 8.5

    h2("聞き取った境界")
    for i, f in enumerate(boundaries, 1):
        pr = f["properties"]
        area = pr.get("面積_m2")
        who = "・".join(v for v in (pr.get("所有者"), pr.get("地番")) if v) or "（名前・地番は未入力）"
        line(f"{i}. {who}")
        line(f"    面積 約 {area / 10000:.2f} ha（{pr.get('状態', '')}）" if area else f"    {pr.get('状態', '')}", MUTED, 8)
        if pr.get("出どころ"):
            line(f"    {pr['出どころ'][:34]}", MUTED, 7.5)
    y -= 2 * mm * k

    h2("境界の杭と、境界との ずれ")
    went = [s for s in stakes if s["properties"].get("記録") != "行けない"]
    not_went = [s for s in stakes if s["properties"].get("記録") == "行けない"]
    c.setFont(font, 7.5 * k)
    c.setFillColor(MUTED)
    cols = [x, x + 18 * mm * k, x + 50 * mm * k, x + 68 * mm * k]
    for cx, t in zip(cols, ("杭", "測り方", "GPS誤差", "ずれ")):
        c.drawString(cx, y, t)
    y -= lh * 0.95
    for s in stakes:
        pr = s["properties"]
        err = pr.get("誤差_m")
        row = (pr.get("名前", ""), KIND_TEXT.get(pr.get("記録"), pr.get("記録", ""))[:12],
               f"±{err:.1f} m" if err is not None else "—", f"{s['_d']:.1f} m" if s.get("_d") is not None else "—")
        c.setFont(font, 8 * k)
        c.setFillColor(INK)
        for cx, t in zip(cols, row):
            c.drawString(cx, y, t)
        y -= lh * 0.95
    ds = [s["_d"] for s in went if s.get("_d") is not None]
    if ds:
        y -= 1 * mm * k
        line(f"測った杭 {len(ds)} 本：ずれ 平均 {sum(ds) / len(ds):.1f} m・いちばん大きい {max(ds):.1f} m", INK, 8.5)
        errs = [s["properties"]["誤差_m"] for s in went if s["properties"].get("誤差_m") is not None]
        inside = sum(1 for s in went if s.get("_d") is not None and s["properties"].get("誤差_m") is not None
                     and s["_d"] <= s["properties"]["誤差_m"])
        if errs:
            line(f"GPSなどの誤差 平均 ±{sum(errs) / len(errs):.1f} m。誤差の範囲内の杭 {inside} / {len(errs)} 本", MUTED, 7.8)
    if not_went:
        line(f"行けなかった杭 {len(not_went)} 本は、ずれの平均に入れていません", MUTED, 7.8)
    y -= 2 * mm * k

    h2("図の見方")
    items = [(PINK, "ピンクの線：聞き取った境界"), (GREEN, "緑の●：境界の杭（横の数字は境界までのずれ）")]
    if with_overlay and overlays:
        items.append((HexColor("#9C8F6E"), "半透明の写真：位置を合わせて重ねた紙の写真"))
    for col, t in items:
        c.setFillColor(col)
        c.rect(x, y - 0.4 * k, 3 * mm * k, 2.4 * mm * k, stroke=0, fill=1)
        c.setFillColor(INK)
        c.setFont(font, 8 * k)
        c.drawString(x + 4.5 * mm * k, y, t)
        y -= lh
    y -= 1 * mm * k
    for t in ("・ずれ：杭から、いちばん近い境界の線までの距離。",
              "・スマホのGPSは、森の中では 5〜10 m 以上ずれることがあります。",
              "・この図は聞き取りと確認のための参考図です。境界を決めるものではありません。"):
        line(t, MUTED, 7.3)

    # 出典
    c.setFont(font, 7 * k)
    c.setFillColor(MUTED)
    base_name = {"photo": "全国最新写真（シームレス）", "pale": "淡色地図", "std": "標準地図",
                 "1961": "空中写真（1961〜1969年）", "1974": "空中写真（1974〜1978年）"}.get(base_layer, base_layer)
    c.drawString(margin, margin, f"背景：地理院タイル（{base_name}、国土地理院）を加工して作成。"
                                 f"境界・杭：ヤマシッペで記録（{today:%Y/%m/%d} 時点）。")
    c.showPage()
    c.save()
    return buf.getvalue()
