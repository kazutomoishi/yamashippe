"""地図の材料（等高線・公図・境界の候補）が、写真の範囲にそろっているかを調べ、足りなければ作る。

  coverage()     写真の範囲に、等高線と公図があるか。公図が無ければ何市か（国土地理院の住所検索）
  make_contours() 等高線をその場で作る（scripts/fetch_contours.py と同じ処理）
  make_kozu()     data/raw に置いた法務省の zip（または変換済みの GeoJSON）を変換し、写真の範囲だけ切り出す
"""

from __future__ import annotations

import importlib.util
import json
import math
import re
import subprocess
import sys
import urllib.parse
from pathlib import Path

import requests

from app import oldphoto

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
RAW = DATA / "raw"
KOZU = DATA / "kozu"
CONTOURS = DATA / "contours"
UA = {"User-Agent": "yamashippe-prototype/0.1 (local test)"}
REVERSE = "https://mreversegeocoder.gsi.go.jp/reverse-geocoder/LonLatToAddress"
MUNI_JS = "https://maps.gsi.go.jp/js/muni.js"
G_SEARCH = "https://www.geospatial.jp/ckan/dataset?q="
CODE = re.compile(r"^\d{5}$")


def load_script(name: str):
    """scripts/ の中のスクリプトを、部品として読み込む。"""
    path = ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"ys_{name}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------- 範囲 ----------
def photo_bbox(pid: str, pad: float = 0.05) -> list[float]:
    """位置合わせした写真の範囲（西,南,東,北）。微調整も含む。少し広めにとる。"""
    g = oldphoto.load_meta(pid).get("georef")
    if not g:
        raise ValueError("先に位置合わせをしてください")
    coords = g["preview"]["coordinates"]
    xs, ys = [c[0] for c in coords], [c[1] for c in coords]
    w, e, s, n = min(xs), max(xs), min(ys), max(ys)
    dx, dy = (e - w) * pad, (n - s) * pad
    return [round(w - dx, 6), round(s - dy, 6), round(e + dx, 6), round(n + dy, 6)]


_bbox_cache: dict[str, tuple[float, list[float] | None]] = {}


def file_bbox(path: Path) -> list[float] | None:
    """GeoJSON の範囲。ファイルが変わらなければ、前に調べた値を使う。"""
    key, mtime = str(path), path.stat().st_mtime
    hit = _bbox_cache.get(key)
    if hit and hit[0] == mtime:
        return hit[1]
    fc = json.loads(path.read_text(encoding="utf-8"))
    bb = fc.get("bbox")
    if not bb:
        xs, ys = [], []

        def walk(c):
            if isinstance(c[0], (int, float)):
                # 任意座標の公図（日本の外の値）は数えない
                if 120 < c[0] < 155 and 20 < c[1] < 47:
                    xs.append(c[0]); ys.append(c[1])
            else:
                for cc in c:
                    walk(cc)
        for f in fc.get("features", []):
            if f.get("geometry"):
                walk(f["geometry"]["coordinates"])
        bb = [min(xs), min(ys), max(xs), max(ys)] if xs else None
    _bbox_cache[key] = (mtime, bb)
    return bb


_codes_cache: dict[str, tuple[float, set[str]]] = {}


def file_codes(path: Path) -> set[str]:
    """公図の GeoJSON に入っている市区町村コード。"""
    key, mtime = str(path), path.stat().st_mtime
    hit = _codes_cache.get(key)
    if hit and hit[0] == mtime:
        return hit[1]
    fc = json.loads(path.read_text(encoding="utf-8"))
    codes = {str(f["properties"]["市区町村コード"]).zfill(5) for f in fc.get("features", [])
             if (f.get("properties") or {}).get("市区町村コード")}
    _codes_cache[key] = (mtime, codes)
    return codes


def kozu_codes_near(target: list[float], files: list[Path]) -> set[str]:
    """写真の範囲に重なる公図ファイルに入っている市区町村コードを全部。"""
    tw, ts, te, tn = target
    codes: set[str] = set()
    for p in files:
        bb = file_bbox(p)
        if bb and bb[0] < te and bb[2] > tw and bb[1] < tn and bb[3] > ts:
            codes |= file_codes(p)
    return codes


def covered_share(target: list[float], files: list[Path]) -> tuple[float, str | None]:
    """写真の範囲のうち、いちばんよく重なるファイルが何割を覆っているか。"""
    tw, ts, te, tn = target
    area = (te - tw) * (tn - ts) or 1
    best, name = 0.0, None
    for p in files:
        bb = file_bbox(p)
        if not bb:
            continue
        w, s, e, n = max(tw, bb[0]), max(ts, bb[1]), min(te, bb[2]), min(tn, bb[3])
        share = max(0.0, e - w) * max(0.0, n - s) / area
        if share > best:
            best, name = share, p.stem
    return best, name


# ---------- 何市か ----------
_muni_names: dict[str, str] | None = None


def muni_names() -> dict[str, str]:
    """市区町村コード → 「茨城県 高萩市」。国土地理院の一覧を一度だけ取って data/raw に保存する。"""
    global _muni_names
    if _muni_names is not None:
        return _muni_names
    cache = RAW / "_muni_names.json"
    if cache.exists():
        _muni_names = json.loads(cache.read_text(encoding="utf-8"))
        return _muni_names
    names: dict[str, str] = {}
    try:
        r = requests.get(MUNI_JS, headers=UA, timeout=20)
        r.encoding = "utf-8"
        for m in re.finditer(r"MUNI_ARRAY\[\"(\d+)\"\]\s*=\s*'([^']*)'", r.text):
            parts = m.group(2).split(",")
            if len(parts) >= 4:
                names[m.group(1).zfill(5)] = f"{parts[1]} {parts[3]}"
        if names:
            RAW.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(names, ensure_ascii=False), encoding="utf-8")
    except requests.RequestException:
        pass
    _muni_names = names
    return names


def lookup_muni(lon: float, lat: float) -> dict | None:
    try:
        r = requests.get(REVERSE, params={"lat": f"{lat:.6f}", "lon": f"{lon:.6f}"}, headers=UA, timeout=15)
        res = r.json().get("results") if r.ok else None
    except (requests.RequestException, ValueError):
        return None
    if not res or not res.get("muniCd"):
        return None
    code = str(res["muniCd"]).zfill(5)
    return {"code": code, "name": muni_names().get(code, f"市区町村コード {code}"), "oaza": res.get("lv01Nm", "")}


def munis_for(bbox: list[float]) -> list[dict]:
    """写真の真ん中と四隅が、どの市区町村か。またがっていれば全部。"""
    w, s, e, n = bbox
    pts = [((w + e) / 2, (s + n) / 2), (w, n), (e, n), (e, s), (w, s)]
    out: dict[str, dict] = {}
    for lon, lat in pts:
        m = lookup_muni(lon, lat)
        if m and m["code"] not in out:
            out[m["code"]] = m
    return list(out.values())


def find_zip(code: str) -> Path | None:
    """data/raw に置いた、その市の法務省の zip（いちばん新しいもの）。"""
    zips = sorted(RAW.glob(f"{code}-*.zip"), key=lambda p: p.stat().st_mtime) if RAW.exists() else []
    return zips[-1] if zips else None


def find_geojson(code: str) -> Path | None:
    """data/raw に置いた、その市の変換済みの公図（「08214_高萩市_公共座標9系_筆R_2026.geojson」の形）。"""
    files = sorted(RAW.glob(f"{code}_*.geojson"), key=lambda p: p.stat().st_mtime) if RAW.exists() else []
    return files[-1] if files else None


def find_source(code: str) -> Path | None:
    """その市の公図のもと（zip、変換済みの GeoJSON、すでに作った .fgb のどれか）。"""
    fgb = RAW / f"{code}.fgb"
    return find_zip(code) or find_geojson(code) or (fgb if fgb.exists() else None)


# 変換済みの GeoJSON と、python -m mojxml の出力とで、項目の名前がちがうものをそろえる
RENAME = {"ID": "筆ID", "市区町村C": "市区町村コード"}
FIELDS = ["筆ID", "地図名", "市区町村コード", "市区町村名", "座標系", "測地系判別", "大字コード", "丁目コード", "小字コード",
          "予備コード", "大字名", "丁目名", "小字名", "予備名", "地番", "筆界未定構成筆", "精度区分", "座標値種別"]


def geojson_to_fgb(src: Path, dst: Path, log=print) -> int:
    """変換済みの公図 GeoJSON（緯度・経度）を、日立市と同じ形の .fgb にする（範囲で速く取り出せる）。"""
    import fiona
    fc = json.loads(src.read_text(encoding="utf-8"))
    crs = ((fc.get("crs") or {}).get("properties") or {}).get("name", "CRS84")
    if not ("CRS84" in crs or "4326" in crs or "6668" in crs):
        raise ValueError(f"{src.name} は緯度・経度ではない座標（{crs}）で書かれています。緯度・経度の版をダウンロードしてください")
    schema = {"geometry": "Unknown", "properties": {k: "str" for k in FIELDS}}
    tmp = dst.with_suffix(".tmp.fgb")
    n = 0
    with fiona.open(tmp, "w", driver="FlatGeobuf", crs="EPSG:4326", schema=schema) as out:
        for f in fc.get("features", []):
            if not f.get("geometry"):
                continue
            props = {RENAME.get(k, k): v for k, v in (f.get("properties") or {}).items()}
            out.write({"type": "Feature", "geometry": f["geometry"],
                       "properties": {k: None if props.get(k) is None else str(props[k]) for k in FIELDS}})
            n += 1
    tmp.replace(dst)
    log(f"{src.name} を {dst.name} に変換しました（{n} 筆）")
    return n


_OAZA_CACHE: dict[str, tuple[float, set[str]]] = {}


def oaza_names(code: str) -> set[str] | None:
    """その市の公図（.fgb）にある、位置の分かる筆の大字名の一覧。.fgb がまだ無ければ None。"""
    fgb = RAW / f"{code}.fgb"
    if not fgb.exists():
        return None
    mt = fgb.stat().st_mtime
    hit = _OAZA_CACHE.get(code)
    if hit and hit[0] == mt:
        return hit[1]
    import fiona
    names: set[str] = set()
    with fiona.open(fgb) as src:
        for f in src:
            n = (f["properties"] or {}).get("大字名")
            if n:
                names.add(str(n))
    _OAZA_CACHE[code] = (mt, names)
    return names


def oaza_missing(code: str, oaza: str) -> bool:
    """住所検索で出た大字（例「大字◯◯」「◯◯」）の筆が、位置の分かる公図に1筆も無いか。"""
    if not oaza:
        return False
    names = oaza_names(code)
    if names is None:
        return False  # まだ変換していないので分からない
    key = oaza.replace("大字", "").strip()
    return not any(key and key in n for n in names)


def muni_advice(m: dict, pid: str) -> dict:
    z = find_source(m["code"])
    city = m["name"].split(" ")[-1]
    return {
        **m,
        "oaza_missing": oaza_missing(m["code"], m.get("oaza", "")),
        "zip": z.name if z else None,
        "search_url": G_SEARCH + urllib.parse.quote(f"登記所備付地図データ {city}"),
        "search_words": f"登記所備付地図データ {city}",
        "file_pattern": f"{m['code']}-xxxx-xxxx.zip",
        "move_cmd": f'Move-Item "$HOME\\Downloads\\{m["code"]}-*.zip" data\\raw\\',
    }


# ---------- まとめて調べる ----------
def coverage(pid: str) -> dict:
    bbox = photo_bbox(pid)
    c_share, c_name = covered_share(bbox, sorted(CONTOURS.glob("*.geojson")) if CONTOURS.exists() else [])
    kozu_files = sorted(KOZU.glob("*.geojson")) if KOZU.exists() else []
    k_share, k_name = covered_share(bbox, kozu_files)
    out = {
        "bbox": bbox,
        "contours": {"ok": c_share >= 0.9, "share": round(c_share, 2), "file": c_name},
        "kozu": {"ok": k_share >= 0.9, "share": round(k_share, 2), "file": k_name, "have": []},
        "munis": [],
    }
    # 写真が2つの市にかかっていると、片方の市の公図だけでも範囲は埋まって見える。市ごとに確かめる
    munis = munis_for(bbox)
    have = kozu_codes_near(bbox, kozu_files)
    missing = [m for m in munis if m["code"] not in have]
    out["kozu"]["have"] = [m["name"].split(" ")[-1] for m in munis if m["code"] in have]
    if missing:
        out["kozu"]["ok"] = False
    if not out["kozu"]["ok"]:
        out["munis"] = [muni_advice(m, pid) for m in (missing or munis)]
        if not munis:
            out["muni_error"] = "国土地理院の住所検索につながりませんでした。インターネットにつながっているか確かめてください。"
    return out


def make_contours(pid: str, interval: float = 5.0) -> dict:
    fc = load_script("fetch_contours")
    logs: list[str] = []
    res = fc.make_contours(tuple(photo_bbox(pid, pad=0.1)), f"photo-{pid}", interval=interval,
                           index=interval * 5, out=CONTOURS, log=logs.append)
    return {**res, "url": f"/data/contours/photo-{pid}.geojson", "log": logs}


def make_kozu(pid: str, code: str) -> dict:
    """data/raw の zip を市全体のデータに変換し（初回だけ。数分かかる）、写真の範囲を切り出す。"""
    if not CODE.match(code):
        raise ValueError("市区町村コードが正しくありません")
    z = find_source(code)
    if not z:
        raise FileNotFoundError(f"data/raw に {code}-…zip がありません。ダウンロードして data/raw に移してください")
    fgb = RAW / f"{code}.fgb"
    logs: list[str] = []
    if z.suffix == ".geojson" and (not fgb.exists() or fgb.stat().st_mtime < z.stat().st_mtime):
        geojson_to_fgb(z, fgb, log=logs.append)
    elif z.suffix == ".zip" and (not fgb.exists() or fgb.stat().st_mtime < z.stat().st_mtime):
        logs.append(f"{z.name} を変換しています（市全体なので数分かかります）")
        p = subprocess.run([sys.executable, "-m", "mojxml", str(fgb), str(z)],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        if p.returncode != 0 or not fgb.exists():
            raise ValueError("公図の変換に失敗しました: " + (p.stderr or p.stdout)[-400:])
    ck = load_script("clip_kozu")
    # 写真が2つの市にかかるときに上書きし合わないよう、市ごとに別のファイルにする
    res = ck.clip(fgb, photo_bbox(pid, pad=0.1), name=f"photo-{pid}-{code}", out=KOZU, log=logs.append)
    return {**res, "url": f"/data/kozu/photo-{pid}-{code}.geojson", "log": logs}


# ---------- 境界の候補 ----------
CANDIDATES = DATA / "candidates"


def _old_photo_input(pid: str) -> tuple[dict, "np.ndarray"]:
    """位置合わせした古い写真（aligned.png）を、候補づくりに渡せる形にする。ペンの書き込みは除く。"""
    import cv2
    import numpy as np

    g = oldphoto.load_meta(pid)["georef"]
    data = np.fromfile(str(oldphoto.photo_dir(pid) / "aligned.png"), dtype=np.uint8)
    bgra = cv2.imdecode(data, cv2.IMREAD_UNCHANGED)
    h, w = bgra.shape[:2]
    (lw, ln), (le, _), (_, ls) = g["preview"]["coordinates"][0], g["preview"]["coordinates"][1], g["preview"]["coordinates"][2]
    x0m, y1m = oldphoto.lonlat_to_merc(lw, ln)
    x1m, y0m = oldphoto.lonlat_to_merc(le, ls)
    scale = (x1m - x0m) / w  # 1画素あたりのメルカトルm
    world = 2 * math.pi * oldphoto.R_EARTH
    z = math.log2(world / (256 * scale))
    x0 = (x0m + world / 2) / scale
    y0 = (world / 2 - y1m) / scale
    bgr = bgra[..., :3]
    ignore = (bgra[..., 3] < 128) | (oldphoto.pen_mask(bgr, None) > 0) | (oldphoto.blue_mask(bgr) > 0)
    ignore = cv2.dilate(ignore.astype(np.uint8), np.ones((9, 9), np.uint8)) > 0
    return {"rgb": cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB), "z": z, "x0": x0, "y0": y0}, ignore


def make_candidates(pid: str, source: str = "now") -> dict:
    """写真の範囲に、尾根・谷・林相の境目の候補を作る。source=now は今の航空写真、old は取り込んだ古い写真で林相を見る。"""
    if source not in ("now", "old"):
        raise ValueError("source は now（今の航空写真）か old（古い写真）です")
    mc = load_script("make_candidates")
    logs: list[str] = []
    photo, ignore = _old_photo_input(pid) if source == "old" else (None, None)
    res = mc.make_candidates(photo_bbox(pid, pad=0.1), f"photo-{pid}", out=CANDIDATES, photo=photo, ignore=ignore,
                             log=logs.append)
    return {**res, "url": f"/data/candidates/photo-{pid}.geojson", "source": source, "log": logs}
