"""昔の航空写真（位置の印のない写真）を取り込む処理。

写真の上に、位置の分かる場所へ青いペンで「●」を描き、その横に緯度・経度を書いてもらう。
境界は赤いペンで描いてもらう。

  1. 取り込み     save_upload()   写真（JPEG/PNG/PDF）を data/oldphotos/<ID>/ に保存
  2. 基準点を探す detect_refs()   青い「●」と、その近くの青い書き込み（緯度・経度）を見つける
  3. 位置合わせ   georeference()  基準点の画像上の位置と緯度経度から、写真→地図の変換を求める
  4. 線の取り出し extract()       赤い線を取り出し、緯度経度の多角形にして data/boundaries/ に保存

用紙（make_sheet.py / read_sheet.py）の流れとは別に動く。
"""

from __future__ import annotations

import json
import math
import re
import shutil
import unicodedata
import uuid
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
PHOTOS = ROOT / "data" / "oldphotos"
BOUNDARIES = ROOT / "data" / "boundaries"
SAFE_ID = re.compile(r"^[a-f0-9]{12}$")
MAX_SIDE = 6000
R_EARTH = 6378137.0


# ---------- 座標 ----------
def lonlat_to_merc(lon: float, lat: float) -> tuple[float, float]:
    x = math.radians(lon) * R_EARTH
    y = math.log(math.tan(math.pi / 4 + math.radians(lat) / 2)) * R_EARTH
    return x, y


def merc_to_lonlat(x: float, y: float) -> tuple[float, float]:
    return math.degrees(x / R_EARTH), math.degrees(2 * math.atan(math.exp(y / R_EARTH)) - math.pi / 2)


def tokyo_to_jgd(lat: float, lon: float) -> tuple[float, float]:
    """旧日本測地系（2002年3月まで日本の地図で使われた）の緯度経度を、今の世界測地系に直す。
    簡易な近似式で、誤差は数m程度。茨城あたりでは、北へ約350m・西へ約300m動く。"""
    lat2 = lat - 0.00010695 * lat + 0.000017464 * lon + 0.0046017
    lon2 = lon - 0.000046038 * lat - 0.000083043 * lon + 0.010040
    return lat2, lon2


def parse_coord(text: str, kind: str) -> float:
    """手書きを打ち込んだ緯度・経度の文字を数値にする。10進（36.6960）と度分秒（36°41′45.6″）に対応。"""
    t = unicodedata.normalize("NFKC", str(text)).strip()
    t = t.replace("度", "°").replace("分", "'").replace("秒", '"').replace("′", "'").replace("″", '"')
    t = re.sub(r"^[NnEe北東]\s*", "", t)
    nums = [float(v) for v in re.findall(r"\d+(?:\.\d+)?", t)]
    if not nums:
        raise ValueError(f"{kind}が読めません: {text!r}")
    if len(nums) == 1:
        v = nums[0]
    else:  # 度 分 秒
        v = nums[0] + nums[1] / 60 + (nums[2] / 3600 if len(nums) > 2 else 0)
    lo, hi = (20, 46) if kind == "緯度" else (122, 154)
    if not lo <= v <= hi:
        raise ValueError(f"{kind} {v} は日本の範囲（{lo}〜{hi}）の外です")
    return v


# ---------- 保存と読み込み ----------
def photo_dir(pid: str) -> Path:
    if not SAFE_ID.match(pid):
        raise ValueError("写真IDが正しくありません")
    d = PHOTOS / pid
    if not d.exists():
        raise FileNotFoundError("写真が見つかりません")
    return d


def load_meta(pid: str) -> dict:
    return json.loads((photo_dir(pid) / "meta.json").read_text(encoding="utf-8"))


def save_meta(pid: str, meta: dict) -> None:
    (photo_dir(pid) / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")


def load_original(pid: str) -> np.ndarray:
    data = np.fromfile(str(photo_dir(pid) / "original.png"), dtype=np.uint8)
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


def save_upload(data: bytes, filename: str) -> dict:
    if filename.lower().endswith(".pdf"):
        import pypdfium2 as pdfium

        try:
            pil = pdfium.PdfDocument(data)[0].render(scale=300 / 72).to_pil().convert("RGB")
        except Exception as e:  # 壊れたPDFなど
            raise ValueError("PDFを開けませんでした。別の形式（JPEG・PNG）で保存し直して試してください") from e
        img = cv2.cvtColor(np.array(pil), cv2.COLOR_RGB2BGR)
    else:
        img = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("画像として読み込めませんでした（JPEG・PNG・PDFに対応）")
    h, w = img.shape[:2]
    if max(h, w) > MAX_SIDE:
        f = MAX_SIDE / max(h, w)
        img = cv2.resize(img, (round(w * f), round(h * f)), interpolation=cv2.INTER_AREA)
    pid = uuid.uuid4().hex[:12]
    d = PHOTOS / pid
    d.mkdir(parents=True, exist_ok=True)
    cv2.imencode(".png", img)[1].tofile(str(d / "original.png"))
    meta = {
        "id": pid, "name": Path(filename).name[:80], "created": datetime.now().isoformat(timespec="seconds"),
        "width": img.shape[1], "height": img.shape[0], "image": f"/data/oldphotos/{pid}/original.png",
        "refs": [], "georef": None,
    }
    save_meta(pid, meta)
    return meta


def archive_stem(stem: str) -> list[str]:
    """境界のファイル（と書き込みの切り抜き・確認画像）を data/boundaries/_archive/ に移す。消さないので戻せる。"""
    dest = BOUNDARIES / "_archive"
    dest.mkdir(parents=True, exist_ok=True)
    moved = []
    for f in [BOUNDARIES / f"{stem}.geojson", *BOUNDARIES.glob(f"{stem}_memo_*.png"), *BOUNDARIES.glob(f"{stem}_check.png")]:
        if f.exists():
            shutil.move(str(f), str(dest / f.name))
            moved.append(f.name)
    return moved


def archive_photo(pid: str) -> list[str]:
    """取り込んだ写真と、その写真から作ったもの（境界・等高線・公図の切り出し・境界の候補）を
    data/_片付けた写真/<日時>_<写真ID>/ に移す。消さないので、フォルダーを元の場所に戻せば元どおり。"""
    src = photo_dir(pid)
    data = PHOTOS.parent
    dest = data / "_片付けた写真" / f"{datetime.now():%Y%m%d-%H%M%S}_{pid}"
    dest.mkdir(parents=True, exist_ok=True)
    moved = []
    targets = [(src, "oldphotos")]
    for sub, pattern in [("boundaries", f"photo-{pid}_*"), ("contours", f"photo-{pid}.geojson"),
                         ("kozu", f"photo-{pid}*.geojson"), ("candidates", f"photo-{pid}*.geojson")]:
        if (data / sub).exists():
            targets += [(p, sub) for p in (data / sub).glob(pattern)]
    for p, sub in targets:
        if p.exists():
            (dest / sub).mkdir(exist_ok=True)
            shutil.move(str(p), str(dest / sub / p.name))
            moved.append(f"{sub}/{p.name}")
    return moved


def list_photos() -> list[dict]:
    if not PHOTOS.exists():
        return []
    out = []
    for m in sorted(PHOTOS.glob("*/meta.json")):
        meta = json.loads(m.read_text(encoding="utf-8"))
        out.append({k: meta.get(k) for k in ("id", "name", "created", "width", "height", "image")})
    return out


# ---------- 色でペンの線を取り出す ----------
def blue_mask(bgr: np.ndarray) -> np.ndarray:
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    h, s, v = cv2.split(hsv)
    m = ((h >= 95) & (h <= 135) & (s >= 90) & (v >= 50)).astype(np.uint8) * 255
    return cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))


def check_pen_color(pen_rgb: list[int]) -> None:
    """拾った色が灰色・白・黒に近いと、地面や木まで線として拾ってしまうので断る。"""
    if len(pen_rgb) != 3 or not all(0 <= int(c) <= 255 for c in pen_rgb):
        raise ValueError("ペンの色が正しくありません")
    _h, s, v = cv2.cvtColor(np.uint8([[pen_rgb[::-1]]]), cv2.COLOR_BGR2HSV)[0, 0].astype(int)
    if s < 70 or v < 50:
        raise ValueError("拾った色が灰色や黒に近く、写真の地面と見分けられません。"
                         "線の太い所を拡大してクリックし直すか、「標準に戻す」を押してください。")


def pen_mask(bgr: np.ndarray, pen_rgb: list[int] | None) -> np.ndarray:
    """境界のペン。色の指定がなければ赤〜オレンジ〜ピンク。指定があれば、その色に近いものだけ。"""
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    h, s, v = cv2.split(hsv)
    if pen_rgb:
        check_pen_color(pen_rgb)
        ph, ps, pv = cv2.cvtColor(np.uint8([[pen_rgb[::-1]]]), cv2.COLOR_BGR2HSV)[0, 0].astype(int)
        dh = np.minimum(np.abs(h.astype(int) - ph), 180 - np.abs(h.astype(int) - ph))
        m = (dh <= 10) & (s >= max(60, ps - 70)) & (v >= max(40, pv - 90))
    else:
        m = ((h <= 30) | (h >= 145)) & (s >= 120) & (v >= 90)
    m = m.astype(np.uint8) * 255
    return cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))


def _is_triangle(c: np.ndarray) -> bool:
    """杭の印（塗りつぶした▲）か。角が3つに見えるものを三角とみなす。"""
    per = cv2.arcLength(c, True) or 1
    circ = 4 * math.pi * cv2.contourArea(c) / per**2  # 円は 0.85 くらい、三角は 0.6 くらい
    return circ < 0.75 and len(cv2.approxPolyDP(c, 0.05 * per, True)) == 3


def _text_boxes(others: np.ndarray, side: int) -> tuple[list[tuple[int, int, int, int]], int]:
    """書き込み（数字）は、近い青い線をまとめて1つのかたまりにする。"""
    k = max(3, int(0.012 * side))
    groups = cv2.dilate(others, cv2.getStructuringElement(cv2.MORPH_RECT, (k * 2, k)))
    gcs, _ = cv2.findContours(groups, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    return [cv2.boundingRect(c) for c in gcs if cv2.contourArea(c) > (0.01 * side) ** 2], k


def _crop_near(img: np.ndarray, boxes: list, cx: float, cy: float, side: int, k: int, path: Path) -> bool:
    """印のいちばん近くの書き込みを切り出して保存する。近くに無ければ False。"""
    if not boxes:
        return False
    def dist(b):
        bx, by, bw, bh = b
        return math.hypot(max(bx - cx, 0, cx - (bx + bw)), max(by - cy, 0, cy - (by + bh)))
    bx, by, bw, bh = min(boxes, key=dist)
    if dist((bx, by, bw, bh)) >= 0.12 * side:
        return False
    x0, y0 = max(0, bx - k), max(0, by - k)
    cv2.imencode(".png", img[y0:by + bh + k, x0:bx + bw + k])[1].tofile(str(path))
    return True


# ---------- 2. 基準点を探す ----------
def detect_refs(pid: str) -> list[dict]:
    img = load_original(pid)
    h, w = img.shape[:2]
    side = max(h, w)
    mask = blue_mask(img)
    cs, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    dots, others = [], np.zeros_like(mask)
    for c in cs:
        a = cv2.contourArea(c)
        x, y, bw, bh = cv2.boundingRect(c)
        d = max(bw, bh)
        per = cv2.arcLength(c, True) or 1
        circ = 4 * math.pi * a / per**2
        hull = cv2.contourArea(cv2.convexHull(c)) or 1
        inside = cv2.drawContours(np.zeros_like(mask), [c], -1, 255, -1)
        fill = cv2.countNonZero(mask & inside) / max(1.0, cv2.countNonZero(inside))  # 「0」「6」のような穴のある字は除く
        if 0.006 * side <= d <= 0.05 * side and fill > 0.9 and _is_triangle(c):
            continue  # 杭の▲（7 で使う）。基準点にも書き込みにも入れない
        if (0.006 * side <= d <= 0.04 * side and circ > 0.6 and a / hull > 0.88
                and 0.6 < bw / max(bh, 1) < 1.6 and fill > 0.93):
            mm = cv2.moments(c)
            dots.append((mm["m10"] / mm["m00"], mm["m01"] / mm["m00"], d))
        else:
            cv2.drawContours(others, [c], -1, 255, -1)

    # 同じ人が描いた「●」は大きさがそろう。数字の一部のような小さいものは除く
    if dots:
        biggest = max(t[2] for t in dots)
        dots = [t for t in dots if t[2] >= 0.7 * biggest]
    # 字の並びの中にあるもの（すぐ隣に別の青い線があるもの）は除く
    if dots:
        dist = cv2.distanceTransform(cv2.bitwise_not(others), cv2.DIST_L2, 3)
        keep = []
        for cx, cy, dd in dots:
            x0, x1 = int(max(0, cx - dd)), int(min(w, cx + dd + 1))
            y0, y1 = int(max(0, cy - dd)), int(min(h, cy + dd + 1))
            ring = dist[y0:y1, x0:x1]
            yy, xx = np.mgrid[y0:y1, x0:x1]
            near = (np.hypot(xx - cx, yy - cy) <= dd * 0.5 + 1)
            gap = float(ring[near].min()) if near.any() else 0
            if gap >= 0.12 * dd:
                keep.append((cx, cy, dd))
        dots = keep

    boxes, k = _text_boxes(others, side)

    d = photo_dir(pid)
    for old in d.glob("ref_*.png"):
        old.unlink()
    refs = []
    for n, (cx, cy, dd) in enumerate(sorted(dots, key=lambda t: (t[1], t[0])), 1):
        crop_name = f"ref_{n}.png" if _crop_near(img, boxes, cx, cy, side, k, d / f"ref_{n}.png") else None
        refs.append({"n": n, "x": round(cx, 1), "y": round(cy, 1), "lat": "", "lon": "",
                     "crop": f"/data/oldphotos/{pid}/{crop_name}" if crop_name else None, "auto": True})
    meta = load_meta(pid)
    meta["refs"] = refs
    save_meta(pid, meta)
    return refs


# ---------- 7. 境界の杭（青い▲）を探す ----------
def detect_stakes(pid: str) -> list[dict]:
    """杭の場所に描いた、塗りつぶした青い▲と、その横の緯度・経度の書き込みを探す。"""
    img = load_original(pid)
    h, w = img.shape[:2]
    side = max(h, w)
    mask = blue_mask(img)
    cs, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    tris, others = [], np.zeros_like(mask)
    for c in cs:
        x, y, bw, bh = cv2.boundingRect(c)
        d = max(bw, bh)
        inside = cv2.drawContours(np.zeros_like(mask), [c], -1, 255, -1)
        fill = cv2.countNonZero(mask & inside) / max(1.0, cv2.countNonZero(inside))
        a = cv2.contourArea(c)
        hull = cv2.contourArea(cv2.convexHull(c)) or 1
        if 0.006 * side <= d <= 0.05 * side and fill > 0.9 and a / hull > 0.85 and _is_triangle(c):
            mm = cv2.moments(c)
            tris.append((mm["m10"] / mm["m00"], mm["m01"] / mm["m00"]))
        else:
            cv2.drawContours(others, [c], -1, 255, -1)
    boxes, k = _text_boxes(others, side)

    d = photo_dir(pid)
    for old in d.glob("stake_*.png"):
        old.unlink()
    stakes = []
    for n, (cx, cy) in enumerate(sorted(tris, key=lambda t: (t[1], t[0])), 1):
        crop_name = f"stake_{n}.png" if _crop_near(img, boxes, cx, cy, side, k, d / f"stake_{n}.png") else None
        stakes.append({"n": n, "x": round(cx, 1), "y": round(cy, 1), "lat": "", "lon": "",
                       "crop": f"/data/oldphotos/{pid}/{crop_name}" if crop_name else None, "auto": True})
    meta = load_meta(pid)
    meta["stakes"] = stakes
    save_meta(pid, meta)
    return stakes


def photo_to_lonlat(meta: dict, x: float, y: float) -> tuple[float, float] | None:
    """写真の上の場所を、位置合わせ（微調整も含む）で緯度・経度に直す。位置合わせ前なら None。"""
    g = meta.get("georef")
    if not g:
        return None
    mx, my = apply_h(effective_matrix(g), np.float64([[x, y]]))[0]
    return merc_to_lonlat(mx, my)


# ---------- 3. 位置合わせ ----------
def spread_ratio(img_pts: np.ndarray) -> float:
    """点の散らばり具合。0 に近いほど一直線（または一か所）に並んでいる。1 なら縦横に同じくらい散らばっている。"""
    if len(img_pts) < 2:
        return 0.0
    s = np.linalg.svd(img_pts - img_pts.mean(axis=0), compute_uv=False)
    return float(s[1] / s[0]) if s[0] > 0 else 0.0


LINE_RATIO = 0.25  # これより小さいと「一直線に近い」とみなす


def fit_similarity(img_pts: np.ndarray, merc_pts: np.ndarray) -> np.ndarray:
    """縦横同じ割合でのばして回すだけ（相似変換）。写真は下向きが +y、地図は上向きが +y なので、上下を返して合わせる。
    点が一直線に並んでいても、向きと大きさは決まる。"""
    z = img_pts[:, 0] - 1j * img_pts[:, 1]
    w = merc_pts[:, 0] + 1j * merc_pts[:, 1]
    zc, wc = z - z.mean(), w - w.mean()
    den = np.vdot(zc, zc).real
    if den <= 0:
        raise ValueError("基準点が同じ場所に重なっています。離れた場所に点を足してください")
    a = np.vdot(zc, wc) / den  # sum(conj(zc) * wc) / sum(|zc|^2)
    b = w.mean() - a * z.mean()
    # w = a * (x - i y) + b を行列に直す
    return np.float64([[a.real, a.imag, b.real], [a.imag, -a.real, b.imag], [0, 0, 1]])


def rectify_matrix(quad: list | None) -> np.ndarray:
    """紙の写真の四隅（左上・右上・右下・左下）を、まっすぐな長方形に直す変換。四隅が無ければ何もしない。
    斜めから撮った紙でも、印刷された写真は長方形なので、これで撮った角度のゆがみが取れる。"""
    if not quad or len(quad) != 4:
        return np.eye(3)
    q = np.float32(quad)
    w = (np.linalg.norm(q[1] - q[0]) + np.linalg.norm(q[2] - q[3])) / 2
    h = (np.linalg.norm(q[3] - q[0]) + np.linalg.norm(q[2] - q[1])) / 2
    dst = np.float32([[0, 0], [w, 0], [w, h], [0, h]])
    return cv2.getPerspectiveTransform(q, dst).astype(np.float64)


def fit_scale(img_pts: np.ndarray, merc_pts: np.ndarray, scale: dict, north_up: bool, quad: list | None) -> np.ndarray:
    """紙の縮尺バーで大きさを決める。北が上なら向きも決まるので、基準点は1つでよい。
    四隅が決めてあれば、先に紙をまっすぐな長方形に直してから測る（斜めから撮った分のゆがみを取る）。"""
    R = rectify_matrix(quad)
    p = apply_h(R, img_pts)
    b = apply_h(R, np.float64([scale["p1"], scale["p2"]]))
    px = float(np.linalg.norm(b[1] - b[0]))
    m = float(scale["m"])
    if px < 3 or not (0 < m < 100000):
        raise ValueError("縮尺バーの両端と長さ（m）を確かめてください")
    lat0 = merc_to_lonlat(*merc_pts.mean(axis=0))[1]
    s = m / px / math.cos(math.radians(lat0))  # 直した紙の1ピクセルあたりのメルカトルm
    if north_up:
        a = complex(s, 0)
    else:
        if len(p) < 2:
            raise ValueError("北が上でないときは、向きを決めるために基準点が2つ以上必要です")
        z = p[:, 0] - 1j * p[:, 1]
        w = merc_pts[:, 0] + 1j * merc_pts[:, 1]
        a = np.vdot(z - z.mean(), w - w.mean())
        if abs(a) == 0:
            raise ValueError("基準点が同じ場所に重なっています。離れた場所に点を足してください")
        a = a / abs(a) * s
    z = p[:, 0] - 1j * p[:, 1]
    w = merc_pts[:, 0] + 1j * merc_pts[:, 1]
    t = w.mean() - a * z.mean()
    S = np.float64([[a.real, a.imag, t.real], [a.imag, -a.real, t.imag], [0, 0, 1]])
    return S @ R


def fit_transform(img_pts: np.ndarray, merc_pts: np.ndarray, method: str) -> tuple[np.ndarray, str]:
    n = len(img_pts)
    if method == "similarity" or (method == "auto" and (n < 3 or spread_ratio(img_pts) < LINE_RATIO)):
        if n < 2:
            raise ValueError("基準点が2つ以上必要です")
        return fit_similarity(img_pts, merc_pts), "similarity"
    if n < 3:
        raise ValueError("基準点が3つ以上必要です")
    if method == "auto":
        method = "projective" if n >= 5 else "affine"
    if method == "projective":
        if n < 4:
            raise ValueError("射影変換には基準点が4つ以上必要です")
        H, _ = cv2.findHomography(img_pts, merc_pts, 0)
        if H is None:
            raise ValueError("位置合わせを計算できませんでした（点が一直線に並んでいないか確かめてください）")
        return H, method
    A = np.hstack([img_pts, np.ones((n, 1))])
    sol, *_ = np.linalg.lstsq(A, merc_pts, rcond=None)
    if np.linalg.matrix_rank(A) < 3:
        raise ValueError("基準点が一直線に並んでいます。離れた場所に点を足してください")
    H = np.vstack([sol.T, [0, 0, 1]])
    return H, "affine"


def apply_h(H: np.ndarray, pts: np.ndarray) -> np.ndarray:
    p = np.hstack([pts, np.ones((len(pts), 1))]) @ H.T
    return p[:, :2] / p[:, 2:3]


def effective_matrix(g: dict) -> np.ndarray:
    """位置合わせの変換に、手で動かした分（微調整）を足したもの。"""
    H = np.float64(g["matrix"])
    east, north = g.get("offset_m") or (0.0, 0.0)
    k = g.get("k") or 1.0
    T = np.float64([[1, 0, east / k], [0, 1, north / k], [0, 0, 1]])
    return T @ H


def _shifted_coords(g: dict) -> list[list[float]]:
    east, north = g.get("offset_m") or (0.0, 0.0)
    k = g.get("k") or 1.0
    out = []
    for lon, lat in g["preview"]["base_coordinates"]:
        x, y = lonlat_to_merc(lon, lat)
        out.append(list(merc_to_lonlat(x + east / k, y + north / k)))
    return out


MAX_OFFSET_M = 3000


def set_offset(pid: str, east_m: float, north_m: float) -> dict:
    """重ねた写真を、東西・南北に平行移動して合わせる（微調整）。単位は地上のm。"""
    meta = load_meta(pid)
    g = meta.get("georef")
    if not g:
        raise ValueError("先に位置合わせをしてください")
    if not (math.isfinite(east_m) and math.isfinite(north_m)) or math.hypot(east_m, north_m) > MAX_OFFSET_M:
        raise ValueError(f"動かす量は {MAX_OFFSET_M} m までです。大きくずれているときは、基準点の数字か「測地系」を見直してください")
    g["offset_m"] = [round(float(east_m), 2), round(float(north_m), 2)]
    g["preview"]["coordinates"] = _shifted_coords(g)
    save_meta(pid, meta)
    return g


def georeference(pid: str, refs: list[dict], method: str = "auto", datum: str = "jgd",
                 scale: dict | None = None, north_up: bool = False) -> dict:
    if datum not in ("jgd", "tokyo"):
        raise ValueError("測地系は jgd（今の地図）か tokyo（旧日本測地系）です")
    meta = load_meta(pid)
    used, img_pts, merc_pts = [], [], []
    for r in refs:
        if str(r.get("lat", "")).strip() == "" or str(r.get("lon", "")).strip() == "":
            continue
        lat, lon = parse_coord(r["lat"], "緯度"), parse_coord(r["lon"], "経度")
        row = {**r, "lat": f"{lat:.6f}", "lon": f"{lon:.6f}"}
        # 地図をクリックして決めた点は、今の地図の座標なので直さない
        if datum == "tokyo" and not r.get("from_map"):
            lat, lon = tokyo_to_jgd(lat, lon)
            row["lat_jgd"], row["lon_jgd"] = f"{lat:.6f}", f"{lon:.6f}"
        img_pts.append([float(r["x"]), float(r["y"])])
        merc_pts.append(lonlat_to_merc(lon, lat))
        used.append(row)
    img_pts, merc_pts = np.float64(img_pts), np.float64(merc_pts)
    if not len(img_pts):
        raise ValueError("緯度経度が入った基準点がありません")
    meta["scale_bar"] = scale
    meta["north_up"] = bool(north_up)
    use_scale = scale is not None and (method == "scale" or (method == "auto" and (
        len(img_pts) < 5 or spread_ratio(img_pts) < LINE_RATIO)))
    if use_scale:
        H = fit_scale(img_pts, merc_pts, scale, north_up, meta.get("crop_quad"))
        method = "scale_north" if north_up else "scale"
    else:
        H, method = fit_transform(img_pts, merc_pts, method)

    lat0 = merc_to_lonlat(*merc_pts.mean(axis=0))[1]
    k = math.cos(math.radians(lat0))  # メルカトルのmを、地上のmに直す係数
    res = np.linalg.norm(apply_h(H, img_pts) - merc_pts, axis=1) * k
    for u, e in zip(used, res):
        u["residual_m"] = round(float(e), 1)
    rms = float(np.sqrt(np.mean(res**2))) if len(res) else 0.0
    exact = ((method == "similarity" and len(res) == 2) or (method == "affine" and len(res) == 3)
             or (method == "projective" and len(res) == 4))
    lined = len(res) >= 2 and spread_ratio(img_pts) < LINE_RATIO
    if use_scale:
        note = ("紙の縮尺バーで大きさを決め、" + ("紙の上を北として" if north_up else "基準点から向きを決めて") +
                ("、四隅で紙のゆがみを直して" if meta.get("crop_quad") else "") + "重ねました。"
                "地図に重ねた写真の林の境目や道が合っているかを目で確かめてください。")
        if len(res) == 1:
            note += "基準点が1つなので、ずれは0 mになります（打ち間違いは確かめられません）。"
    elif lined:
        note = ("基準点が一直線（または一か所）に近いので、ゆがめずに「縦横同じ割合でのばして回すだけ」で重ねました。"
                "このときの「ずれ」は小さく出やすいので、地図に重ねた写真の林の境目や道が合っているかを目で確かめてください。"
                "線から離れた場所に点を足すと、正確になります。")
        if method != "similarity":
            note = ("基準点が一直線（または一か所）に近いため、写真が大きくねじれているかもしれません。"
                    "「くわしい設定」の重ね方を「自動」にするか、線から離れた場所に点を足してください。")
    elif exact:
        note = ("今の点数では、計算がちょうど点を通るため、ずれで打ち間違いを確かめられません。"
                "地図に重ねた写真の道や川が合っているかを目で確かめるか、基準点を足してください。")
    elif rms > 10:
        note = "平均のずれが大きめです。ずれの大きい点から、数字の打ち間違いや●の位置を見直してください。"
        worst = max(used, key=lambda u: u["residual_m"])
        worst["suspect"] = True
    else:
        note = ""
    n = len(used)
    if n < 5:
        tip = f"いまの基準点は {n} 点です。あと {5 - n} 点以上、写真の四隅と真ん中あたりに足すと、写真のゆがみも直せて、打ち間違いにも気づけます。"
        note = f"{note}\n{tip}" if note else tip

    # 確認用：写真を地図の向きに並べ直した画像
    url, coords, gsd = render_aligned(pid, meta, H)

    meta["refs"] = refs
    meta["georef"] = {
        "method": method, "datum": datum, "matrix": H.tolist(), "k": k, "offset_m": [0.0, 0.0],
        "rms_m": round(rms, 1), "points": used, "note": note,
        "preview": {"url": url, "coordinates": coords, "base_coordinates": coords},
        "ground_m_per_px": round(gsd * k, 2),
    }
    save_meta(pid, meta)
    return meta["georef"]


# ---------- 使う範囲（紙の写真の、印刷された写真の四隅） ----------
def crop_mask(meta: dict, shape: tuple) -> np.ndarray | None:
    """使う範囲が決めてあれば、その内側が 255 のマスク。決めていなければ None。"""
    q = meta.get("crop_quad")
    if not q or len(q) < 3:
        return None
    m = np.zeros(shape[:2], np.uint8)
    cv2.fillPoly(m, [np.int32(np.round(q))], 255)
    return m


def render_aligned(pid: str, meta: dict, H: np.ndarray) -> tuple[str, list, float]:
    """写真を地図の向きに並べ直した画像（aligned.png）を作る。使う範囲の外は透明にする。
    返り値：画像のURL、四隅の緯度経度（北西・北東・南東・南西）、写真1ピクセルあたりのメルカトルm。"""
    img = load_original(pid)
    h, w = img.shape[:2]
    full = apply_h(H, np.float64([[0, 0], [w, 0], [w, h], [0, h]]))
    gsd = math.dist(full[0], full[1]) / w
    rgba = cv2.cvtColor(img, cv2.COLOR_BGR2BGRA)
    m = crop_mask(meta, img.shape)
    if m is not None:
        rgba[:, :, 3] = m
        corners = apply_h(H, np.float64(meta["crop_quad"]))
    else:
        corners = full
    (x0, y0), (x1, y1) = corners.min(axis=0), corners.max(axis=0)
    scale = max(gsd, (x1 - x0) / 4096, (y1 - y0) / 4096)
    ow, oh = int((x1 - x0) / scale) + 1, int((y1 - y0) / scale) + 1
    to_out = np.float64([[1 / scale, 0, -x0 / scale], [0, -1 / scale, y1 / scale], [0, 0, 1]])
    warped = cv2.warpPerspective(rgba, to_out @ H, (ow, oh), flags=cv2.INTER_LINEAR, borderValue=(0, 0, 0, 0))
    cv2.imencode(".png", warped)[1].tofile(str(photo_dir(pid) / "aligned.png"))
    w_, n_ = merc_to_lonlat(x0, y1)
    e_, s_ = merc_to_lonlat(x1, y0)
    url = f"/data/oldphotos/{pid}/aligned.png?v={int(datetime.now().timestamp() * 1000)}"
    return url, [[w_, n_], [e_, n_], [e_, s_], [w_, s_]], gsd


def set_crop(pid: str, quad: list | None) -> dict:
    """使う範囲を保存する（None なら取り消し）。位置合わせ済みなら、重ねた画像を作り直す（微調整はそのまま）。"""
    meta = load_meta(pid)
    if quad is not None:
        if len(quad) != 4:
            raise ValueError("使う範囲は、四隅の4点で決めてください")
        q = np.float64(quad)
        w, h = meta.get("width") or 1e9, meta.get("height") or 1e9
        if not np.isfinite(q).all():
            raise ValueError("四隅の位置が正しくありません")
        q[:, 0] = q[:, 0].clip(0, w)
        q[:, 1] = q[:, 1].clip(0, h)
        # クリックした順がばらばらでも、ねじれない四角形になるように、中心のまわりの角度で並べる
        c = q.mean(axis=0)
        q = q[np.argsort(np.arctan2(q[:, 1] - c[1], q[:, 0] - c[0]))]
        if cv2.contourArea(np.float32(q)) < 0.01 * w * h:
            raise ValueError("使う範囲が小さすぎます。印刷された写真の四隅を押してください")
        meta["crop_quad"] = [[round(float(x), 1), round(float(y), 1)] for x, y in q]
    else:
        meta.pop("crop_quad", None)
    g = meta.get("georef")
    if g:
        url, coords, _ = render_aligned(pid, meta, np.float64(g["matrix"]))
        g["preview"]["url"] = url
        g["preview"]["base_coordinates"] = coords
        g["preview"]["coordinates"] = _shifted_coords(g)
    save_meta(pid, meta)
    return meta


# ---------- 4. 赤い線を取り出す ----------
def _carry_over(feat: dict, old_feats: list[dict]) -> None:
    """取り出し直したとき、前の結果で入力した名前・地番・状態を、同じ場所の境界に引き継ぐ。"""
    ring = np.float64(feat["geometry"]["coordinates"][0])
    cx, cy = ring[:-1].mean(axis=0)
    for o in old_feats:
        p = o.get("properties", {})
        if not (p.get("所有者") or p.get("地番") or p.get("状態") not in (None, "聞き取り中")):
            continue
        try:
            oring = np.float32(o["geometry"]["coordinates"][0])
        except (KeyError, IndexError, ValueError):
            continue
        if cv2.pointPolygonTest(oring.reshape(-1, 1, 2), (float(cx), float(cy)), False) >= 0:
            for key in ("所有者", "地番", "状態"):
                if p.get(key):
                    feat["properties"][key] = p[key]
            return


def extract(pid: str, pen_rgb: list[int] | None = None) -> dict:
    meta = load_meta(pid)
    if not meta.get("georef"):
        raise ValueError("先に位置合わせをしてください")
    H = effective_matrix(meta["georef"])
    img = load_original(pid)
    side = max(img.shape[:2])
    mask = pen_mask(img, pen_rgb)
    cm = crop_mask(meta, img.shape)
    if cm is not None:  # 使う範囲の外（紙の余白に書いた字など）は境界にしない
        mask[cm == 0] = 0
    # 基準点の青は除く（紫っぽいペンが混ざらないように）
    mask[blue_mask(img) > 0] = 0

    gap = max(3, int(0.006 * side))
    closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (gap, gap)))
    cs, hier = cv2.findContours(closed, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_NONE)
    min_hole = (0.025 * side) ** 2
    polys, used = [], np.zeros_like(mask)
    if hier is not None:
        for i, (_n, _p, child, parent) in enumerate(hier[0]):
            if parent != -1 or child == -1:
                continue
            holes, j = [], child
            while j != -1:
                holes.append(j)
                j = hier[0][j][0]
            hole = max(holes, key=lambda j: cv2.contourArea(cs[j]))
            if cv2.contourArea(cs[hole]) < min_hole:
                continue
            # 写真の縁取りの線（印刷やスキャンの枠）は境界ではないので除く
            hx, hy, hw, hh = cv2.boundingRect(cs[hole])
            ih, iw = mask.shape
            edge = 0.03 * side
            near_edges = sum([hx < edge, hy < edge, hx + hw > iw - edge, hy + hh > ih - edge])
            if near_edges >= 3 or hw * hh > 0.6 * iw * ih:
                continue
            outer = cv2.drawContours(np.zeros_like(mask), cs, i, 255, -1)
            line_w = cv2.countNonZero(mask & outer) / max(1.0, cv2.arcLength(cs[hole], True))
            r = max(1, int(round(line_w / 2)))
            filled = cv2.dilate(cv2.drawContours(np.zeros_like(mask), cs, hole, 255, -1),
                                cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1)))
            fcs, _ = cv2.findContours(filled, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
            poly = cv2.approxPolyDP(max(fcs, key=cv2.contourArea), 0.0015 * side, True).reshape(-1, 2)
            used |= outer
            b, g, rr = cv2.mean(img, mask=mask & outer)[:3]
            polys.append((poly, "#%02x%02x%02x" % (int(rr), int(g), int(b))))

    # 線以外の赤い書き込み（名前・地番）
    used = cv2.dilate(used, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (gap * 2, gap * 2)))
    rest = mask & cv2.bitwise_not(used)
    kk = max(3, int(0.012 * side))
    grp = cv2.dilate(rest, cv2.getStructuringElement(cv2.MORPH_RECT, (kk * 2, kk)))
    gcs, _ = cv2.findContours(grp, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    memos = []
    for c in gcs:
        x, y, w, h = cv2.boundingRect(c)
        if w > 0.012 * side and h > 0.008 * side and cv2.countNonZero(rest[y:y + h, x:x + w]) > (0.004 * side) ** 2:
            memos.append((x, y, w, h))

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    stem = f"photo-{pid}_{stamp}"
    BOUNDARIES.mkdir(parents=True, exist_ok=True)
    # 同じ写真から前に取り出した結果は、重ならないよう片付ける（_archive に移すだけ。入力した名前も残る）
    archived, old_feats = [], []
    for old in sorted(BOUNDARIES.glob(f"photo-{pid}_*.geojson")):
        try:
            old_feats += json.loads(old.read_text(encoding="utf-8")).get("features", [])
        except ValueError:
            pass
        archive_stem(old.stem)
        archived.append(old.stem)
    features = []
    for n, (poly, color) in enumerate(polys, 1):
        merc = apply_h(H, poly.astype(np.float64))
        lat_c = merc_to_lonlat(*merc.mean(axis=0))[1]
        x, y = merc[:, 0], merc[:, 1]
        area = abs(0.5 * np.sum(x * np.roll(y, -1) - np.roll(x, -1) * y)) * math.cos(math.radians(lat_c)) ** 2
        ring = [[round(v, 7) for v in merc_to_lonlat(px, py)] for px, py in merc]
        ring.append(ring[0])
        features.append({"type": "Feature", "properties": {
            "番号": n, "用紙ID": f"写真 {meta['name']}", "写真ID": pid, "ペンの色": color, "面積_m2": round(float(area)),
            "状態": "聞き取り中", "メモ画像": [], "_c": tuple(poly.mean(axis=0))},
            "geometry": {"type": "Polygon", "coordinates": [ring]}})
    for m, (x, y, w, h) in enumerate(memos, 1):
        pad = kk
        crop = img[max(0, y - pad):y + h + pad, max(0, x - pad):x + w + pad]
        name = f"{stem}_memo_{m}.png"
        cv2.imencode(".png", crop)[1].tofile(str(BOUNDARIES / name))
        if features:
            near = min(features, key=lambda f: math.dist(f["properties"]["_c"], (x + w / 2, y + h / 2)))
            near["properties"]["メモ画像"].append(name)
    for f in features:
        f["properties"].pop("_c")
        _carry_over(f, old_feats)
    fc = {"type": "FeatureCollection", "name": stem, "photo_id": pid, "rms_m": meta["georef"]["rms_m"],
          "datum": meta["georef"].get("datum", "jgd"), "offset_m": meta["georef"].get("offset_m", [0, 0]), "features": features}
    (BOUNDARIES / f"{stem}.geojson").write_text(json.dumps(fc, ensure_ascii=False, indent=1), encoding="utf-8")

    # 確認用（写真の上に、取り出した線）
    check = img.copy()
    for n, (poly, _c) in enumerate(polys, 1):
        cv2.polylines(check, [poly.astype(np.int32)], True, (255, 0, 0), max(2, side // 600))
    for r in meta.get("refs", []):
        cv2.circle(check, (int(r["x"]), int(r["y"])), max(6, side // 200), (0, 200, 0), max(2, side // 600))
    cv2.imencode(".png", check)[1].tofile(str(photo_dir(pid) / "check.png"))

    return {"name": stem, "count": len(features), "memos": len(memos), "archived": archived,
            "areas_m2": [f["properties"]["面積_m2"] for f in features],
            "check": f"/data/oldphotos/{pid}/check.png?v={stamp}",
            "polygons_px": [p.tolist() for p, _ in polys]}


# ---------- 山の景色の写真（横から撮ったもの）に描いた赤い線から、地図の上の「あたり」を出す ----------
SCENE_FOV_DEG = 66      # スマホのカメラの、長い辺の見える角度（だいたい）
SCENE_EYE_M = 1.5       # カメラの高さ（地面は平らで、カメラは水平に構えたとみなす）
SCENE_FAR_M = 40        # 地平線より上・遠すぎる所は、ここまでとする


def guess_scene_outline(image_path: Path, meta: dict) -> dict:
    """山の景色の写真の赤い線を、撮った場所・目印の緯度経度から、地図の上のだいたいの形にする。
    方角は「撮った場所 → 緯度経度のある目印」から、遠さは写真の上下の位置から決める。
    数十m ずれることがあるので、あとで人が点を動かして直す前提の「あたり」。"""
    if meta.get("lat") is None or meta.get("lon") is None:
        raise ValueError("撮った場所（GPS）が無いので、あたりを付けられません")
    img = cv2.imdecode(np.fromfile(str(image_path), dtype=np.uint8), cv2.IMREAD_COLOR)
    H, W = img.shape[:2]
    lat0, lon0 = float(meta["lat"]), float(meta["lon"])
    kx, ky = 111320 * math.cos(math.radians(lat0)), 110540
    f = (max(W, H) / 2) / math.tan(math.radians(SCENE_FOV_DEG / 2))

    # 方角：撮った場所からいちばん遠い（=方角の確かな）目印を使う
    marks = []
    for p in meta.get("points", []):
        if p.get("lat") in (None, "") or p.get("lon") in (None, ""):
            continue
        dx, dy = (float(p["lon"]) - lon0) * kx, (float(p["lat"]) - lat0) * ky
        marks.append((math.hypot(dx, dy), math.atan2(dx, dy), p))
    if not marks:
        raise ValueError("緯度・経度のある目印が無いので、どちらを向いて撮ったか分かりません")
    dist, bearing, mark = max(marks, key=lambda m: m[0])
    if dist < 5:
        raise ValueError(f"目印が撮った場所から近すぎて（{dist:.0f} m）、方角が分かりません")
    heading = bearing - math.atan((float(mark["x"]) - W / 2) / f)

    # 遠さ：目印がその遠さになるように、カメラの高さを合わせる（合わせすぎないよう 1〜10m に収める）
    eye = SCENE_EYE_M
    if float(mark["y"]) > H / 2 + 20:
        eye = min(10.0, max(1.0, dist * (float(mark["y"]) - H / 2) / f))
    far = max(SCENE_FAR_M, dist * 1.5)

    def ground(y: float) -> float:
        return far if y <= H / 2 else min(far, eye * f / (y - H / 2))

    # 赤い線（スマホのペンの色）だけを取り出す。手袋などの赤い「かたまり」は、線の太さで外す
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    red = (((hsv[..., 0] < 6) | (hsv[..., 0] > 174)) & (hsv[..., 1] > 170) & (hsv[..., 2] > 150)).astype(np.uint8) * 255
    red = cv2.morphologyEx(red, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    n, lab, st, _ = cv2.connectedComponentsWithStats(red)
    pts = []
    for i in range(1, n):
        if st[i][4] < 300:
            continue
        cs, _ = cv2.findContours((lab == i).astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
        c = max(cs, key=len)
        if st[i][4] / (cv2.arcLength(c, True) / 2) > 25:   # 線にしては太すぎる
            continue
        pts += [tuple(q[0]) for q in c[::10]]
    if len(pts) < 3:
        raise ValueError("写真の中に赤い線が見つかりません")

    xy = []
    for x, y in pts:
        d = ground(float(y))
        a = heading + math.atan((x - W / 2) / f)
        xy.append((d * math.sin(a), d * math.cos(a)))
    hull = cv2.convexHull(np.array(xy, dtype=np.float32))
    hull = cv2.approxPolyDP(hull, 1.5, True)[:, 0, :]
    # 直すときにつかめるよう、長い辺には 8m ごとに点を足す
    dense = []
    for (x0, y0), (x1, y1) in zip(hull, np.roll(hull, -1, axis=0)):
        k = max(1, int(math.hypot(x1 - x0, y1 - y0) // 8))
        dense += [(x0 + (x1 - x0) * j / k, y0 + (y1 - y0) * j / k) for j in range(k)]
    coords = [[round(lon0 + float(x) / kx, 7), round(lat0 + float(y) / ky, 7)] for x, y in dense]
    return {"coordinates": coords, "目印": mark["n"], "目印までの距離_m": round(dist, 1),
            "方角_度": round(math.degrees(heading) % 360), "カメラの高さ_m": round(eye, 1), "撮った場所の誤差_m": meta.get("誤差_m")}
