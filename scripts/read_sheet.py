"""描き込んだ用紙（スキャン・写真・PDF）から、手書きの境界線を取り出して地図データにする。

使い方の例:
    python scripts/read_sheet.py data/scans/scan01.pdf
    python scripts/read_sheet.py data/scans/photo.jpg --sheet 5ace7239892e   # QRが読めないとき

処理の流れ:
    1. 画像を読み込む（PDF・JPEG・PNG）
    2. 四隅の印（ArUcoマーカー）を見つけ、紙の傾き・歪みを直す
    3. QRコードから用紙IDを読み、data/sheets/<ID>.json から用紙の範囲を取り出す
    4. 赤・ピンク・オレンジのペンの線を色で取り出す
    5. 閉じた線を「境界」、それ以外の小さな書き込みを「メモ（名前や地番）」として分ける
    6. 境界を緯度経度の多角形にして保存する

出力（data/boundaries/ の中）:
    <用紙ID>_<日時>.geojson      境界の多角形（緯度経度）
    <用紙ID>_<日時>_check.png    取り出した結果を写真に重ねた確認用の画像
    <用紙ID>_<日時>_memo_N.png   境界の近くにあった書き込みの切り抜き（名前・地番の確認用）
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

TILE = 256
ARUCO_DICT = cv2.aruco.DICT_4X4_50
WORK_PX_PER_MM = 6.0  # 処理用に紙を並べ直すときの細かさ（約150dpi）


# ---------- 座標 ----------
def px_to_lonlat(x: float, y: float, z: int) -> tuple[float, float]:
    n = TILE * 2**z
    return x / n * 360.0 - 180.0, math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))


# ---------- 読み込み ----------
def load_image(path: Path) -> np.ndarray:
    if path.suffix.lower() == ".pdf":
        import pypdfium2 as pdfium

        page = pdfium.PdfDocument(str(path))[0]
        pil = page.render(scale=300 / 72).to_pil().convert("RGB")
        return cv2.cvtColor(np.array(pil), cv2.COLOR_RGB2BGR)
    data = np.fromfile(str(path), dtype=np.uint8)  # 日本語のパスでも読めるように
    img = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if img is None:
        raise SystemExit(f"画像を読み込めませんでした: {path}")
    return img


def find_markers(gray: np.ndarray) -> dict[int, np.ndarray]:
    dic = cv2.aruco.getPredefinedDictionary(ARUCO_DICT)
    corners, ids, _ = cv2.aruco.ArucoDetector(dic, cv2.aruco.DetectorParameters()).detectMarkers(gray)
    found = {}
    if ids is not None:
        for c, i in zip(corners, ids.ravel()):
            if int(i) in (0, 1, 2, 3):
                found[int(i)] = c.reshape(4, 2)  # 左上・右上・右下・左下の順
    return found


def read_qr(page_bgr: np.ndarray, sheet: dict | None, px_per_mm: float) -> str | None:
    """紙を並べ直した画像からQRコードを読む。小さいときは拡大して試す。"""
    det = cv2.QRCodeDetector()
    # 右上のQRのあたり（用紙のレイアウトから）
    x0, y0, x1, y1 = (int(v * px_per_mm) for v in (340, 5, 395, 32))
    crop = page_bgr[max(0, y0):y1, max(0, x0):x1]
    for img in (page_bgr, crop):
        for f in (1, 2, 3, 4):
            target = img if f == 1 else cv2.resize(img, None, fx=f, fy=f, interpolation=cv2.INTER_CUBIC)
            text = det.detectAndDecode(target)[0]
            if text.startswith(("YAMASHIPPE:", "YAMASHIRUBE:")):  # 旧名で印刷した用紙も読む
                return text.split(":", 1)[1]
    return None


# ---------- 線の取り出し ----------
def ink_mask(bgr: np.ndarray) -> np.ndarray:
    """赤・ピンク・オレンジのペンの部分を取り出す（写真は色を抜いて印刷しているので、鮮やかな色だけを拾う）。"""
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    h, s, v = cv2.split(hsv)
    warm = (h <= 32) | (h >= 145)  # 赤〜オレンジ〜山吹、ピンク〜赤紫
    mask = (warm & (s >= 110) & (v >= 90)).astype(np.uint8) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))
    return mask


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("image", help="スキャンした用紙（.pdf / .jpg / .png）")
    ap.add_argument("--sheet", help="用紙ID（QRコードが読めないとき）")
    ap.add_argument("--sheets", default="data/sheets")
    ap.add_argument("--out", default="data/boundaries")
    ap.add_argument("--gap-mm", type=float, default=3.0, help="線の途切れをつなぐ幅（mm）")
    args = ap.parse_args()

    src = load_image(Path(args.image))
    markers = find_markers(cv2.cvtColor(src, cv2.COLOR_BGR2GRAY))
    if len(markers) < 4:
        missing = [n for i, n in enumerate(["左上", "右上", "右下", "左下"]) if i not in markers]
        print(f"四隅の印が見つかりません: {', '.join(missing)}。用紙全体が写るように撮り直してください。", file=sys.stderr)
        return 1

    sheets_dir = Path(args.sheets)
    # 用紙のレイアウト（マーカー位置）はどの用紙も同じなので、先に紙を並べ直す
    layout_json = next(iter(sorted(sheets_dir.glob("*.json"))), None)
    if layout_json is None and not args.sheet:
        print(f"{sheets_dir} に用紙の情報（.json）がありません。", file=sys.stderr)
        return 1
    layout = json.loads((sheets_dir / f"{args.sheet}.json" if args.sheet else layout_json).read_text(encoding="utf-8"))
    msize = layout["markers"]["size_mm"]
    img_pts, mm_pts = [], []
    for mid, c in markers.items():
        mx, my = layout["markers"]["top_left_mm"][str(mid)]
        for (dx, dy), p in zip([(0, 0), (msize, 0), (msize, msize), (0, msize)], c):
            img_pts.append(p)
            mm_pts.append((mx + dx, my + dy))
    H_mm, _ = cv2.findHomography(np.float32(img_pts), np.float32(mm_pts))
    k = WORK_PX_PER_MM
    S = np.array([[k, 0, 0], [0, k, 0], [0, 0, 1]], dtype=np.float64)
    pw_mm, ph_mm = layout["paper"]["width_mm"], layout["paper"]["height_mm"]
    page = cv2.warpPerspective(src, S @ H_mm, (int(pw_mm * k), int(ph_mm * k)), flags=cv2.INTER_LINEAR, borderValue=(255, 255, 255))

    sheet_id = args.sheet or read_qr(page, layout, k)
    if not sheet_id:
        print("QRコードが読めませんでした。--sheet で用紙IDを指定してください（用紙の上部に印刷されています）。", file=sys.stderr)
        return 1
    sheet_path = sheets_dir / f"{sheet_id}.json"
    if not sheet_path.exists():
        print(f"用紙 {sheet_id} の情報が {sheets_dir} にありません。", file=sys.stderr)
        return 1
    sheet = json.loads(sheet_path.read_text(encoding="utf-8"))
    print(f"用紙ID: {sheet_id}（四隅の印 4/4）")

    # 写真の枠の中だけを対象にする
    rx, ry, rw, rh = sheet["photo"]["rect_mm"]
    x0, y0, x1, y1 = (int(round(v * k)) for v in (rx, ry, rx + rw, ry + rh))
    photo = page[y0:y1, x0:x1]
    mask = ink_mask(photo)

    # 線の途切れをつないでから、閉じた線（中に穴がある形）を探す
    gap = max(1, int(args.gap_mm * k))
    closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (gap, gap)))
    contours, hier = cv2.findContours(closed, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_NONE)
    min_hole = (8 * k) ** 2  # 8mm角より小さい穴は文字の中のすき間とみなす

    g = sheet["georef"]
    z, (ox, oy), ppm = g["zoom"], g["origin_px"], g["px_per_mm"]

    def to_lonlat(px: float, py: float) -> list[float]:
        x_mm, y_mm = rx + px / k, ry + py / k
        lon, lat = px_to_lonlat(ox + (x_mm - rx) * ppm, oy + (y_mm - ry) * ppm, z)
        return [round(lon, 7), round(lat, 7)]

    boundaries, used = [], np.zeros_like(mask)
    if hier is not None:
        for i, (nxt, prv, child, parent) in enumerate(hier[0]):
            if parent != -1 or child == -1:
                continue
            # いちばん大きな穴（＝囲まれた範囲）
            holes = []
            j = child
            while j != -1:
                holes.append(j)
                j = hier[0][j][0]
            hole = max(holes, key=lambda j: cv2.contourArea(contours[j]))
            if cv2.contourArea(contours[hole]) < min_hole:
                continue
            # 線の中心を境界とみなす: 穴を線の太さの半分だけ広げる
            filled = np.zeros_like(mask)
            cv2.drawContours(filled, contours, hole, 255, -1)
            line_w = cv2.countNonZero(cv2.bitwise_and(mask, cv2.drawContours(np.zeros_like(mask), contours, i, 255, -1))) / max(1.0, cv2.arcLength(contours[hole], True))
            r = max(1, int(round(line_w / 2)))
            filled = cv2.dilate(filled, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1)))
            cs, _ = cv2.findContours(filled, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
            poly = cv2.approxPolyDP(max(cs, key=cv2.contourArea), 0.6 * k, True).reshape(-1, 2)
            cv2.drawContours(used, contours, i, 255, -1)
            b, gr, rd = cv2.mean(photo, mask=cv2.drawContours(np.zeros_like(mask), contours, i, 255, -1) & mask)[:3]
            boundaries.append({"poly": poly, "color": "#%02x%02x%02x" % (int(rd), int(gr), int(b))})

    # 境界以外の書き込み（名前・地番など）をまとめる
    used = cv2.dilate(used, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (int(3 * k), int(3 * k))))  # 境界の線の縁は除く
    rest = cv2.bitwise_and(mask, cv2.bitwise_not(used))
    memo_mask = cv2.dilate(rest, cv2.getStructuringElement(cv2.MORPH_RECT, (int(4 * k), int(2 * k))))
    memo_cs, _ = cv2.findContours(memo_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    memos = []
    for c in memo_cs:
        x, y, w, h = cv2.boundingRect(c)
        ink = cv2.countNonZero(rest[y:y + h, x:x + w])
        if w > 4 * k and h > 3 * k and ink > (2 * k) ** 2:  # 小さな点や線の切れ端は除く
            memos.append((x, y, w, h))

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    stem = f"{sheet_id}_{stamp}"

    # 書き込みは、いちばん近い境界に結びつける
    features = []
    for n, bd in enumerate(boundaries, 1):
        poly = bd["poly"]
        ring = [to_lonlat(float(x), float(y)) for x, y in poly]
        ring.append(ring[0])
        cx, cy = poly[:, 0].mean(), poly[:, 1].mean()
        area_m2 = cv2.contourArea(poly.astype(np.float32)) / (k * k) * (sheet["scale"] / 1000) ** 2
        features.append({
            "type": "Feature",
            "properties": {"番号": n, "用紙ID": sheet_id, "ペンの色": bd["color"], "面積_m2": round(area_m2),
                           "状態": "聞き取り中", "メモ画像": [], "_c": (cx, cy)},
            "geometry": {"type": "Polygon", "coordinates": [ring]},
        })
    for m, (mx, my, mw, mh) in enumerate(memos, 1):
        name = f"{stem}_memo_{m}.png"
        pad = int(2 * k)
        crop = photo[max(0, my - pad):my + mh + pad, max(0, mx - pad):mx + mw + pad]
        cv2.imencode(".png", crop)[1].tofile(str(out / name))
        if features:
            mxc, myc = mx + mw / 2, my + mh / 2
            near = min(features, key=lambda f: math.dist(f["properties"]["_c"], (mxc, myc)))
            near["properties"]["メモ画像"].append(name)
    for f in features:
        f["properties"].pop("_c")

    fc = {"type": "FeatureCollection", "name": stem, "sheet_id": sheet_id, "source_image": str(args.image), "features": features}
    (out / f"{stem}.geojson").write_text(json.dumps(fc, ensure_ascii=False, indent=1), encoding="utf-8")

    # 確認用の画像
    check = photo.copy()
    for n, bd in enumerate(boundaries, 1):
        cv2.polylines(check, [bd["poly"].astype(np.int32)], True, (255, 0, 0), 3)
        x, y = bd["poly"].mean(axis=0).astype(int)
        cv2.putText(check, str(n), (int(x), int(y)), cv2.FONT_HERSHEY_SIMPLEX, 1.4, (255, 0, 0), 3)
    for mx, my, mw, mh in memos:
        cv2.rectangle(check, (mx, my), (mx + mw, my + mh), (0, 160, 0), 2)
    cv2.imencode(".png", check)[1].tofile(str(out / f"{stem}_check.png"))

    print(f"境界 {len(features)} か所、書き込み {len(memos)} か所を見つけました。")
    for f in features:
        p = f["properties"]
        print(f"  {p['番号']}: 面積 約 {p['面積_m2']:,} m²（約 {p['面積_m2'] / 10000:.2f} ha）、近くの書き込み {len(p['メモ画像'])} 件")
    print(f"保存しました: {out / (stem + '.geojson')}")
    print(f"確認用の画像: {out / (stem + '_check.png')}")
    if not features:
        print("境界が見つかりませんでした。線が閉じているか、赤・ピンク・オレンジのペンか、確かめてください。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
