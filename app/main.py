"""ヤマシッペ 試作版のローカルサーバー。

起動:  uvicorn app.main:app --reload
画面:  http://127.0.0.1:8000
"""

import json
import math
import re
import unicodedata
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app import materials, ocr, oldphoto

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
STATIC = Path(__file__).resolve().parent / "static"
BOUNDARIES = DATA / "boundaries"
SAFE_NAME = re.compile(r"^[A-Za-z0-9_-]{1,80}$")  # ファイル名に使ってよい文字だけ
STATUSES = ["聞き取り中", "確認済み", "同意済み"]
# 画面を直したとき、ブラウザーが古い画面を出し続けないように（画面はブラウザーに保存させない）
NO_CACHE = {"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"}

app = FastAPI(title="ヤマシッペ 試作版")
oldphoto.PHOTOS.mkdir(parents=True, exist_ok=True)
app.mount("/data", StaticFiles(directory=DATA), name="data")
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/start")
def start():
    """起動したときに開く入り口。毎回ちがう住所（?t=時刻）に送るので、ブラウザーに残った古い画面は使われない。"""
    from fastapi.responses import RedirectResponse
    return RedirectResponse(f"/home?t={int(datetime.now().timestamp())}", status_code=302, headers=NO_CACHE)


@app.get("/home")
def home():
    """スタート画面（続きから・新しく始める・地図を見る）。"""
    return FileResponse(STATIC / "start.html", headers=NO_CACHE)


LAST_WORK = DATA / "last_work.json"


class LastWorkIn(BaseModel):
    photo_id: str


@app.post("/api/last_work")
def set_last_work(body: LastWorkIn):
    """最後に開いた写真を覚えておく（スタート画面の「続きから」に使う）。"""
    meta = _photo_call(oldphoto.load_meta, body.photo_id)
    LAST_WORK.write_text(json.dumps({"photo_id": body.photo_id, "name": meta.get("name", ""),
                                     "at": datetime.now().isoformat(timespec="seconds")}, ensure_ascii=False), encoding="utf-8")
    return {"ok": True}


@app.get("/api/last_work")
def get_last_work():
    """最後に開いた写真と、そのときの進み具合。写真が片付けられていたら、無しとする。"""
    try:
        w = json.loads(LAST_WORK.read_text(encoding="utf-8"))
        meta = oldphoto.load_meta(w["photo_id"])
    except (OSError, ValueError, KeyError, FileNotFoundError):
        return {"photo_id": None}
    g = meta.get("georef")
    c = meta.get("confirmed")
    step = (f"確定済み（{c['when']}）" if c else
            "地図に重ねてあります" if g else
            "目印を置いています" if meta.get("refs") else "写真を取り込みました")
    return {**w, "step": step, "image": meta.get("image"), "confirmed": bool(c)}


CONFIRMED = DATA / "confirmed"


@app.post("/api/oldphotos/{pid}/confirm")
def confirm_oldphoto(pid: str):
    """作業を確定して保存する。その時点の位置合わせ・この写真の境界・杭を data/confirmed/ に写して残す。
    もう一度押すと、新しい確定版が増える（前の確定版は消さない）。"""
    import shutil
    meta = _photo_call(oldphoto.load_meta, pid)
    if not meta.get("georef"):
        raise HTTPException(400, "まだ地図に重ねていません。手順3の「計算して地図に重ねる」をしてから確定してください")
    now = datetime.now()
    out = CONFIRMED / f"{pid}_{now:%Y%m%d-%H%M%S}"
    out.mkdir(parents=True, exist_ok=True)
    src = oldphoto.photo_dir(pid)
    for p in src.iterdir():   # 写真・重ねた画像・位置合わせの記録
        if p.is_file():
            shutil.copy2(p, out / p.name)
    # この写真の境界：赤い線から取り出したもの（いちばん新しいもの）と、写真を見て手で描いたもの（それぞれ新しいもの）
    feats, files = [], []
    for b in boundary_index():
        if not b["latest"]:
            continue
        path = BOUNDARIES / f"{b['name']}.geojson"
        fs = json.loads(path.read_text(encoding="utf-8")).get("features", [])
        if b["source"] == f"photo-{pid}":
            mine = fs
        elif b["source"].startswith("hand-"):
            mine = [f for f in fs if (f.get("properties") or {}).get("写真ID") == pid]
        else:
            continue
        if mine:
            feats += mine
            files.append(b["name"])
    (out / "boundaries.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": feats},
                                                       ensure_ascii=False, indent=1), encoding="utf-8")
    stakes = [s for s in load_stakes().get("features", []) if not s["properties"].get("取り消し")]
    (out / "stakes.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": stakes},
                                                   ensure_ascii=False, indent=1), encoding="utf-8")
    when = f"{now.month}/{now.day} {now:%H:%M}"
    info = {"when": when, "at": now.isoformat(timespec="seconds"), "folder": f"data/confirmed/{out.name}",
            "boundaries": len(feats), "boundary_files": files, "stakes": len(stakes)}
    (out / "confirmed.json").write_text(json.dumps(info, ensure_ascii=False, indent=1), encoding="utf-8")
    meta = oldphoto.load_meta(pid)
    meta["confirmed"] = info
    oldphoto.save_meta(pid, meta)
    return info


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html", headers=NO_CACHE)


@app.get("/api/layers")
def layers():
    """data/ にある航空写真（PNG＋JSON）、公図、等高線、読み取った境界（GeoJSON）の一覧を返す。"""
    aerial = []
    for meta_path in sorted((DATA / "aerial").glob("*.json")):
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["url"] = f"/data/aerial/{meta['image']}"
        meta["name"] = meta_path.stem
        aerial.append(meta)
    kozu = [
        {"name": p.stem, "url": f"/data/kozu/{p.name}"}
        for p in sorted((DATA / "kozu").glob("*.geojson"))
    ]
    boundaries = boundary_index()
    contours = [
        {"name": p.stem, "url": f"/data/contours/{p.name}", "title": layer_title(p.stem)}
        for p in sorted((DATA / "contours").glob("*.geojson"))
    ] if (DATA / "contours").exists() else []
    candidates = [
        {"name": p.stem, "url": f"/data/candidates/{p.name}", "title": layer_title(p.stem)}
        for p in sorted((DATA / "candidates").glob("*.geojson"))
    ] if (DATA / "candidates").exists() else []
    return {"aerial": aerial, "kozu": kozu, "contours": contours, "candidates": candidates,
            "boundaries": boundaries, "statuses": STATUSES}


def layer_title(stem: str) -> str:
    """「photo-<写真ID>」のような名前を、画面に出す分かりやすい名前（取り込んだ写真の名前）にする。"""
    if stem.startswith("photo-"):
        try:
            return f"写真「{oldphoto.load_meta(stem[6:]).get('name', stem[6:])}」の範囲"
        except (ValueError, FileNotFoundError):
            return f"写真 {stem[6:]} の範囲"
    return stem


def boundary_index() -> list[dict]:
    """読み取った境界のファイルの一覧。同じ用紙・同じ写真ごとに、いちばん新しいものに latest=True を付ける。"""
    if not BOUNDARIES.exists():
        return []
    items = []
    for p in sorted(BOUNDARIES.glob("*.geojson")):
        source, _, stamp = p.stem.rpartition("_")
        if not source:
            source, stamp = p.stem, ""
        try:
            feats = json.loads(p.read_text(encoding="utf-8")).get("features", [])
        except ValueError:
            feats = []
        count = len(feats)
        if source.startswith("hand-"):
            seen = feats[0]["properties"].get("見た写真") if feats else ""
            title = f"手で描いた境界（{seen}を見て）" if seen else "手で描いた境界"
        elif source.startswith("photo-"):
            pid = source[6:]
            try:
                title = f"古い写真「{oldphoto.load_meta(pid).get('name', pid)}」"
            except (ValueError, FileNotFoundError):
                title = f"古い写真 {pid}"
        else:
            title = f"用紙 {source}"
        when = f"{int(stamp[4:6])}/{int(stamp[6:8])} {stamp[9:11]}:{stamp[11:13]}" if len(stamp) == 15 else ""
        items.append({"name": p.stem, "url": f"/data/boundaries/{p.name}", "source": source, "stamp": stamp,
                      "title": title, "when": when, "count": count, "latest": False})
    newest = {}
    for it in items:
        if it["count"] and it["stamp"] >= newest.get(it["source"], ""):
            newest[it["source"]] = it["stamp"]
    for it in items:
        it["latest"] = bool(it["count"]) and newest.get(it["source"]) == it["stamp"]
    return items


@app.post("/api/boundaries/tidy")
def tidy_boundaries():
    """古い結果（同じ用紙・写真のもっと新しい結果があるもの）と、境界が0か所の結果をまとめて片付ける。"""
    moved = []
    for it in boundary_index():
        if not it["latest"]:
            oldphoto.archive_stem(it["name"])
            moved.append(it["name"])
    return {"ok": True, "moved": moved}


class HandBoundaryIn(BaseModel):
    coordinates: list[list[float]]  # 地図の上で順に打った点 [[経度, 緯度], ...]
    見た写真: str = ""                # 見ながら描いた山の景色の写真の名前
    写真ID: str = ""
    元: str = ""                     # 形を直すときは、直す前の境界のファイル名（名前・地番・状態を引き継ぐ）


@app.post("/api/boundaries/hand")
def add_hand_boundary(body: HandBoundaryIn):
    """地図の上で手で描いた境界を、聞き取った境界の1つとして保存する（data/boundaries/hand-<日時>_<日時>.geojson）。
    形を直したときは、同じ名前の新しい結果として保存し、前の形は「古い結果」として残る。"""
    old = {}
    if body.元:
        if not (SAFE_NAME.match(body.元) and body.元.startswith("hand-")):
            raise HTTPException(400, "直す前の境界の名前が正しくありません")
        prev = BOUNDARIES / f"{body.元}.geojson"
        if prev.exists():
            feats = json.loads(prev.read_text(encoding="utf-8")).get("features", [])
            old = feats[0]["properties"] if feats else {}
    pts = [p[:2] for p in body.coordinates if len(p) >= 2]
    if len(pts) < 3:
        raise HTTPException(400, "点を3つ以上打ってください")
    ring = pts + [pts[0]]
    lat0 = sum(p[1] for p in pts) / len(pts)
    kx, ky = 111320 * math.cos(math.radians(lat0)), 110540  # 数百m の範囲なので平らとみなす
    area = abs(sum((x0 * kx) * (y1 * ky) - (x1 * kx) * (y0 * ky) for (x0, y0), (x1, y1) in zip(ring, ring[1:]))) / 2
    stamp = f"{datetime.now():%Y%m%d-%H%M%S}"
    source = body.元.rpartition("_")[0] if body.元 else f"hand-{stamp}"
    name = f"{source}_{stamp}"
    feat = {"type": "Feature", "geometry": {"type": "Polygon", "coordinates": [ring]},
            "properties": {"番号": 1, "出どころ": "手描き", "見た写真": body.見た写真[:80], "写真ID": body.写真ID[:40],
                           "面積_m2": round(area), "所有者": old.get("所有者", ""), "地番": old.get("地番", ""),
                           "状態": old.get("状態", "聞き取り中")}}
    BOUNDARIES.mkdir(parents=True, exist_ok=True)
    (BOUNDARIES / f"{name}.geojson").write_text(
        json.dumps({"type": "FeatureCollection", "features": [feat]}, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"ok": True, "name": name, "面積_m2": round(area)}


class BoundaryInfo(BaseModel):
    所有者: str = ""
    地番: str = ""
    状態: str = "聞き取り中"


@app.put("/api/boundaries/{name}/{number}")
def update_boundary(name: str, number: int, info: BoundaryInfo):
    """境界の所有者・地番・状態を保存する（聞き取り結果を人が確定する）。"""
    if not SAFE_NAME.match(name):
        raise HTTPException(400, "ファイル名が正しくありません")
    if info.状態 not in STATUSES:
        raise HTTPException(400, f"状態は {', '.join(STATUSES)} のどれかにしてください")
    path = BOUNDARIES / f"{name}.geojson"
    if not path.exists():
        raise HTTPException(404, "境界のファイルが見つかりません")
    fc = json.loads(path.read_text(encoding="utf-8"))
    for f in fc.get("features", []):
        if f["properties"].get("番号") == number:
            # 全角の数字・記号は半角にそろえる（公図の地番と照らし合わせるため）
            chiban = unicodedata.normalize("NFKC", info.地番).replace(" ", "").replace("ー", "-").replace("－", "-")
            owner = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", info.所有者)).strip()
            f["properties"].update({"所有者": owner[:50], "地番": chiban[:50], "状態": info.状態})
            path.write_text(json.dumps(fc, ensure_ascii=False, indent=1), encoding="utf-8")
            if info.状態 != "聞き取り中":
                save_teacher(name, f)
            return {"ok": True, "properties": f["properties"]}
    raise HTTPException(404, f"境界 {number} が見つかりません")


TEACHER = DATA / "teacher"


def save_teacher(name: str, feat: dict) -> None:
    """確かめた境界を、境界の候補をかしこくするための「手本」として data/teacher/ にためる。
    名前と地番は個人情報なので入れない（形と状態と出どころだけ）。"""
    TEACHER.mkdir(parents=True, exist_ok=True)
    p = feat["properties"]
    row = {"time": datetime.now().isoformat(timespec="seconds"), "file": name, "番号": p.get("番号"),
           "状態": p.get("状態"), "面積_m2": p.get("面積_m2"), "geometry": feat["geometry"]}
    with (TEACHER / "boundaries.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


@app.post("/api/boundaries/{name}/archive")
def archive_boundary(name: str):
    """いらない読み取り結果を data/boundaries/_archive/ に移す（消さないので、戻せる）。"""
    if not SAFE_NAME.match(name):
        raise HTTPException(400, "ファイル名が正しくありません")
    path = BOUNDARIES / f"{name}.geojson"
    if not path.exists():
        raise HTTPException(404, "境界のファイルが見つかりません")
    return {"ok": True, "moved": oldphoto.archive_stem(name)}


# ---------- 境界の杭（描いた境界との「ずれ」を確かめる） ----------
STAKES = DATA / "stakes" / "stakes.geojson"
# この端末のGPS / 受信機などの数字 / 古い写真に書いた数字 / 杭まで行けない（地図で指す・写真に▲だけ）
STAKE_KINDS = ["GPS", "数字", "写真", "行けない"]


class StakeIn(BaseModel):
    名前: str = ""
    記録: str = "GPS"
    lon: float
    lat: float
    誤差_m: float | None = None     # GPS・受信機の誤差。行けないときは「だいたいの確かさ」
    ばらつき_m: float | None = None  # 何回か測ったときの、ばらつき
    回数: int = 0
    理由: str = ""                  # 行けなかった理由
    メモ: str = ""
    出どころ: str = ""               # 古い写真から読んだ杭は「photo:写真のID:番号」


def load_stakes() -> dict:
    if not STAKES.exists():
        return {"type": "FeatureCollection", "features": []}
    return json.loads(STAKES.read_text(encoding="utf-8"))


def save_stakes(fc: dict) -> None:
    STAKES.parent.mkdir(parents=True, exist_ok=True)
    tmp = STAKES.with_suffix(".tmp")
    tmp.write_text(json.dumps(fc, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STAKES)


def stake_feature(sid: int, s: StakeIn, created: str) -> dict:
    if s.記録 not in STAKE_KINDS:
        raise HTTPException(400, f"記録のしかたは {', '.join(STAKE_KINDS)} のどれかにしてください")
    if not (20 <= s.lat <= 47 and 120 <= s.lon <= 155):
        raise HTTPException(400, "場所が日本の外になっています。緯度・経度を確かめてください")
    clean = lambda t, n: re.sub(r"\s+", " ", unicodedata.normalize("NFKC", t)).strip()[:n]
    num = lambda v: None if v is None else round(max(0.0, min(v, 9999.0)), 2)
    props = {"番号": sid, "名前": clean(s.名前, 40) or f"杭{sid}", "記録": s.記録,
             "誤差_m": num(s.誤差_m), "ばらつき_m": num(s.ばらつき_m), "回数": max(0, min(s.回数, 999)),
             "理由": clean(s.理由, 100) if s.記録 == "行けない" else "", "メモ": clean(s.メモ, 200),
             "出どころ": s.出どころ[:60], "作成": created, "更新": datetime.now().isoformat(timespec="seconds")}
    return {"type": "Feature", "properties": props,
            "geometry": {"type": "Point", "coordinates": [round(s.lon, 8), round(s.lat, 8)]}}


@app.get("/api/stakes")
def list_stakes():
    """記録した杭（取り消したものは除く）。"""
    fc = load_stakes()
    return {"type": "FeatureCollection", "kinds": STAKE_KINDS,
            "features": [f for f in fc["features"] if not f["properties"].get("取り消し")]}


@app.post("/api/stakes")
def add_stake(s: StakeIn):
    fc = load_stakes()
    sid = max((f["properties"]["番号"] for f in fc["features"]), default=0) + 1
    feat = stake_feature(sid, s, datetime.now().isoformat(timespec="seconds"))
    fc["features"].append(feat)
    save_stakes(fc)
    return feat


@app.put("/api/stakes/{sid}")
def update_stake(sid: int, s: StakeIn):
    fc = load_stakes()
    for i, f in enumerate(fc["features"]):
        if f["properties"]["番号"] == sid and not f["properties"].get("取り消し"):
            if not s.出どころ:  # 地図の画面で直しても、どの写真から来た杭かは残す
                s.出どころ = f["properties"].get("出どころ", "")
            fc["features"][i] = stake_feature(sid, s, f["properties"].get("作成", ""))
            save_stakes(fc)
            return fc["features"][i]
    raise HTTPException(404, f"杭 {sid} が見つかりません")


@app.post("/api/stakes/{sid}/remove")
def remove_stake(sid: int):
    """杭の記録を取り消す（ファイルには「取り消し」の印を付けて残すので、戻せる）。"""
    fc = load_stakes()
    for f in fc["features"]:
        if f["properties"]["番号"] == sid:
            f["properties"]["取り消し"] = datetime.now().isoformat(timespec="seconds")
            save_stakes(fc)
            return {"ok": True}
    raise HTTPException(404, f"杭 {sid} が見つかりません")


def distance_to_lines(lon: float, lat: float, feats: list[dict]) -> float | None:
    """点から、境界の線（多角形のふち）までのいちばん近い距離（m）。数km の範囲なので平らとみなす。"""
    kx, ky = 111320 * math.cos(math.radians(lat)), 110540
    best = None
    for f in feats:
        g = f.get("geometry") or {}
        polys = g.get("coordinates", []) if g.get("type") == "MultiPolygon" else [g.get("coordinates", [])]
        for poly in polys:
            for ring in poly:
                for (x0, y0), (x1, y1) in zip(ring, ring[1:]):
                    ax, ay = (x0 - lon) * kx, (y0 - lat) * ky
                    dx, dy = (x1 - lon) * kx - ax, (y1 - lat) * ky - ay
                    L = dx * dx + dy * dy
                    t = max(0.0, min(1.0, -(ax * dx + ay * dy) / L)) if L else 0.0
                    d = math.hypot(ax + t * dx, ay + t * dy)
                    best = d if best is None or d < best else best
    return best


def meters_between(lon0: float, lat0: float, lon1: float, lat1: float) -> float:
    return math.hypot((lon1 - lon0) * 111320 * math.cos(math.radians(lat0)), (lat1 - lat0) * 110540)


# ---------- 古い写真に描いた杭（青い▲） ----------
class PhotoStake(BaseModel):
    n: int
    x: float
    y: float
    lat: str = ""
    lon: str = ""
    誤差_m: float | None = None   # 書いた数字の誤差（分かれば）
    理由: str = ""               # 数字が無い（行けなかった）とき
    確かさ_m: float = 10         # 数字が無いとき、▲の場所のだいたいの確かさ
    crop: str | None = None
    auto: bool = False


class PhotoStakesIn(BaseModel):
    stakes: list[PhotoStake]


@app.post("/api/oldphotos/{pid}/stakes/detect")
def detect_photo_stakes(pid: str):
    return {"stakes": _photo_call(oldphoto.detect_stakes, pid)}


@app.post("/api/oldphotos/{pid}/stakes/ocr")
def ocr_photo_stakes(pid: str):
    """▲の横に書いた緯度・経度を読む（候補として返すだけ。保存はしない）。"""
    return {"stakes": _photo_call(ocr.read_refs, pid, "stakes")}


@app.post("/api/oldphotos/{pid}/stakes/save")
def save_photo_stakes(pid: str, body: PhotoStakesIn):
    """写真の杭を、地図の画面と同じ「境界の杭」に保存し、この写真の赤い線とのずれを返す。
    数字が書いてある▲は「写真」、数字の無い▲は「行けない」（場所は▲の位置から出す）。"""
    meta = _photo_call(oldphoto.load_meta, pid)
    latest = [b for b in boundary_index() if b["source"] == f"photo-{pid}" and b["latest"]]
    lines = json.loads((BOUNDARIES / f"{latest[0]['name']}.geojson").read_text(encoding="utf-8"))["features"] if latest else []

    fc = load_stakes()
    by_src = {f["properties"].get("出どころ"): f for f in fc["features"] if not f["properties"].get("取り消し")}
    now = datetime.now().isoformat(timespec="seconds")
    results, keep = [], set()
    for st in body.stakes:
        src = f"photo:{pid}:{st.n}"
        on_photo = oldphoto.photo_to_lonlat(meta, st.x, st.y)
        if st.lat.strip() and st.lon.strip():
            lat = _photo_call(oldphoto.parse_coord, st.lat, "緯度")
            lon = _photo_call(oldphoto.parse_coord, st.lon, "経度")
            s = StakeIn(名前=f"写真の杭{st.n}", 記録="写真", lon=lon, lat=lat, 誤差_m=st.誤差_m, 回数=0, 出どころ=src,
                        メモ=f"古い写真「{meta.get('name', pid)}」の▲{st.n}")
        elif st.lat.strip() or st.lon.strip():
            raise HTTPException(400, f"杭 {st.n}：緯度と経度の両方を入れてください（行けなかった杭なら、両方とも空にします）")
        else:
            if on_photo is None:
                raise HTTPException(400, f"杭 {st.n} には数字が無いので、▲の場所から位置を出します。先に「3 位置合わせ」をしてください")
            s = StakeIn(名前=f"写真の杭{st.n}", 記録="行けない", lon=on_photo[0], lat=on_photo[1], 誤差_m=st.確かさ_m,
                        理由=st.理由 or "その他", 出どころ=src, メモ=f"古い写真「{meta.get('name', pid)}」の▲{st.n}（数字なし）")
        old = by_src.get(src)
        if old:
            s.名前 = old["properties"].get("名前") or s.名前  # 地図の画面で付けた名前は残す
            feat = stake_feature(old["properties"]["番号"], s, old["properties"].get("作成", now))
            fc["features"][fc["features"].index(old)] = feat
        else:
            sid = max((f["properties"]["番号"] for f in fc["features"]), default=0) + 1
            feat = stake_feature(sid, s, now)
            fc["features"].append(feat)
        keep.add(src)
        d = distance_to_lines(s.lon, s.lat, lines) if lines else None
        gap = meters_between(s.lon, s.lat, *on_photo) if on_photo and s.記録 == "写真" else None
        results.append({"n": st.n, "番号": feat["properties"]["番号"], "記録": s.記録, "誤差_m": feat["properties"]["誤差_m"],
                        "ずれ_m": None if d is None else round(d, 1), "写真との差_m": None if gap is None else round(gap, 1),
                        "lon": s.lon, "lat": s.lat})
    # 写真から消した▲は、境界の杭からも取り消す（印を付けて残す）
    for f in fc["features"]:
        src = f["properties"].get("出どころ", "")
        if src.startswith(f"photo:{pid}:") and src not in keep and not f["properties"].get("取り消し"):
            f["properties"]["取り消し"] = now
    save_stakes(fc)
    meta["stakes"] = [st.model_dump() for st in body.stakes]
    oldphoto.save_meta(pid, meta)
    return {"stakes": results, "has_lines": bool(lines)}


# ---------- スマホ（アンドロイド）用：圏外でも使う地図 ----------
# スマホはPCのこのサーバーにつなぎ、家で地図を保存してから山へ持っていく（PWA）。
TILES = DATA / "tiles"
TILE_LAYERS = {"photo": ("seamlessphoto", "jpg", "image/jpeg"), "pale": ("pale", "png", "image/png"),
               "std": ("std", "png", "image/png"),
               # 昔の航空写真（この地域にあるのは 1961〜69年 と 1974〜78年。細かさは 17 まで）
               "1961": ("ort_old10", "png", "image/png"), "1974": ("gazo1", "jpg", "image/jpeg")}
TILE_MAXZ = {"1961": 17, "1974": 17}


def fetch_tile(layer: str, z: int, x: int, y: int) -> Path | None:
    """タイルを data/tiles から出す。無ければ国土地理院から取って保存する。その場所に写真が無いときは None。
    写真が無い場所は「.none」の印を残し、次からは聞きにいかない。"""
    name, ext, _mime = TILE_LAYERS[layer]
    path = TILES / layer / str(z) / str(x) / f"{y}.{ext}"
    none = path.with_suffix(".none")
    if path.exists():
        return path
    if none.exists():
        return None
    r = materials.requests.get(f"https://cyberjapandata.gsi.go.jp/xyz/{name}/{z}/{x}/{y}.{ext}",
                               headers=materials.UA, timeout=15)
    path.parent.mkdir(parents=True, exist_ok=True)
    if r.status_code == 404:
        none.touch()
        return None
    r.raise_for_status()
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(r.content)
    tmp.replace(path)
    return path


@app.get("/m")
def mobile_page():
    return FileResponse(STATIC / "m.html", headers={"Cache-Control": "no-cache"})


@app.get("/sw.js")
def service_worker():
    """圏外でも動かすための仕組み（サービスワーカー）。ページ全体で使えるよう、いちばん上の場所から出す。"""
    return FileResponse(STATIC / "sw.js", media_type="text/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@app.get("/manifest.webmanifest")
def manifest():
    return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json")


@app.get("/tiles/{layer}/{z}/{x}/{y}")
def tile(layer: str, z: int, x: int, y: int):
    """国土地理院の地図タイルを中継し、data/tiles に取っておく（2回目からはPCの中から出す）。"""
    if layer not in TILE_LAYERS or not (2 <= z <= TILE_MAXZ.get(layer, 18)) or not (0 <= x < 2**z and 0 <= y < 2**z):
        raise HTTPException(404, "タイルがありません")
    try:
        path = fetch_tile(layer, z, x, y)
    except materials.requests.RequestException:
        raise HTTPException(502, "国土地理院につながりませんでした")
    if path is None:
        raise HTTPException(404, "この場所の写真はありません")
    return FileResponse(path, media_type=TILE_LAYERS[layer][2], headers={"Cache-Control": "public, max-age=2592000"})


def _feature_bbox(f: dict) -> tuple[float, float, float, float] | None:
    xs, ys = [], []
    def walk(c):
        if c and isinstance(c[0], (int, float)):
            xs.append(c[0]); ys.append(c[1])
        else:
            for cc in c:
                walk(cc)
    walk((f.get("geometry") or {}).get("coordinates") or [])
    return (min(xs), min(ys), max(xs), max(ys)) if xs else None


def _clip(features: list[dict], bb: list[float] | None, keep: tuple[str, ...] | None = None) -> list[dict]:
    """範囲（bbox）に重なる地物だけにする。keep があれば、その項目だけ残す（スマホに渡す量を減らす）。"""
    out = []
    for f in features:
        b = _feature_bbox(f)
        if b is None or (bb and (b[2] < bb[0] or b[0] > bb[2] or b[3] < bb[1] or b[1] > bb[3])):
            continue
        if keep is not None:
            f = {"type": "Feature", "geometry": f["geometry"],
                 "properties": {k: v for k, v in (f.get("properties") or {}).items() if k in keep}}
        out.append(f)
    return out


@app.get("/api/mobile/data")
def mobile_data(bbox: str = ""):
    """スマホに持っていくもの：聞き取った境界（いちばん新しいもの）、杭、等高線、公図。bbox=西,南,東,北 で範囲をしぼる。"""
    bb = None
    if bbox:
        try:
            bb = [float(v) for v in bbox.split(",")]
            assert len(bb) == 4
        except (ValueError, AssertionError):
            raise HTTPException(400, "範囲（bbox）が正しくありません")
    read = lambda p: json.loads(p.read_text(encoding="utf-8")).get("features", [])
    bnd = []
    for b in boundary_index():
        if b["latest"]:
            for f in read(BOUNDARIES / f"{b['name']}.geojson"):
                f["properties"]["出どころ"] = b["title"]
                bnd.append(f)
    # 重ねた紙の写真：境界のもとになった写真と、最後に開いた写真（位置合わせ済みのものだけ）
    pids = [f["properties"].get("写真ID") for f in bnd if f["properties"].get("写真ID")]
    try:
        pids.append(json.loads(LAST_WORK.read_text(encoding="utf-8"))["photo_id"])
    except (OSError, ValueError, KeyError):
        pass
    overlays = []
    for pid in dict.fromkeys(pids):
        try:
            meta = oldphoto.load_meta(pid)
        except (ValueError, FileNotFoundError):
            continue
        g = meta.get("georef")
        if not g:
            continue
        c = g["preview"]["coordinates"]
        if bb and (max(p[0] for p in c) < bb[0] or min(p[0] for p in c) > bb[2] or
                   max(p[1] for p in c) < bb[1] or min(p[1] for p in c) > bb[3]):
            continue
        overlays.append({"id": pid, "name": meta.get("name", ""), "url": f"/overlay/{pid}.png", "coordinates": c})
    cont = [f for p in sorted((DATA / "contours").glob("*.geojson")) for f in read(p)] if (DATA / "contours").exists() else []
    kozu = [f for p in sorted((DATA / "kozu").glob("*.geojson")) for f in read(p)] if (DATA / "kozu").exists() else []
    fc = lambda feats: {"type": "FeatureCollection", "features": feats}
    return {"bbox": bb, "time": datetime.now().isoformat(timespec="seconds"),
            "boundaries": fc(_clip(bnd, bb, ("番号", "所有者", "地番", "状態", "面積_m2", "出どころ"))),
            "stakes": fc(_clip(list_stakes()["features"], bb)),
            "contours": fc(_clip(cont, bb, ("標高", "種類"))),
            "kozu": fc(_clip(kozu, bb, ("地番", "大字名", "小字名"))),
            "overlays": overlays}


@app.get("/api/print.pdf")
def print_pdf(size: str = "A4", base: str = "photo", overlay: int = 1, title: str = ""):
    """印刷用の成果図（地図＋境界＋杭とずれ）を、PDF 1枚にする。data/prints/ にも残す。"""
    from fastapi.responses import Response
    from urllib.parse import quote
    from app import report
    if size not in ("A4", "A3") or base not in TILE_LAYERS:
        raise HTTPException(400, "用紙（A4/A3）か背景の指定が正しくありません")
    md = mobile_data()
    bnd = []
    for b in boundary_index():
        if b["latest"]:
            bnd += json.loads((BOUNDARIES / f"{b['name']}.geojson").read_text(encoding="utf-8")).get("features", [])
    for f in bnd:
        f["properties"].setdefault("出どころ", "")
    stakes = list_stakes()["features"]
    for s in stakes:
        s["_d"] = report.nearest_m(*s["geometry"]["coordinates"], bnd) if bnd else None
    overlays = [{**o, "path": str(oldphoto.photo_dir(o["id"]) / "aligned.png")} for o in md.get("overlays", [])]
    font = materials.load_script("make_sheet").register_font()
    try:
        pdf = report.build(bnd, stakes, overlays, fetch_tile, font, size=size, base_layer=base,
                           with_overlay=bool(overlay), title=title.strip()[:40])
    except ValueError as e:
        raise HTTPException(400, str(e))
    name = f"境界の確認図_{datetime.now():%Y%m%d-%H%M}_{size}.pdf"
    out = DATA / "prints"
    out.mkdir(parents=True, exist_ok=True)
    (out / name).write_bytes(pdf)
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f"attachment; filename=\"kakunin.pdf\"; filename*=UTF-8''{quote(name)}"})


@app.get("/overlay/{pid}.png")
def overlay_image(pid: str):
    """地図に重ねた紙・古い写真の画像（スマホで圏外でも見られるよう、いつも同じ住所で出す）。"""
    d = _photo_call(oldphoto.photo_dir, pid)
    f = d / "aligned.png"
    if not f.exists():
        raise HTTPException(404, "まだ地図に重ねていません")
    return FileResponse(f, media_type="image/png", headers={"Cache-Control": "no-cache"})


class RefsIn(BaseModel):
    refs: list[dict]


@app.post("/api/oldphotos/{pid}/refs")
def set_oldphoto_refs(pid: str, body: RefsIn):
    """スマホで置いた目印（●）と緯度・経度を、写真に付ける。PCの「古い写真」の画面で、そのまま位置合わせできる。"""
    meta = _photo_call(oldphoto.load_meta, pid)
    refs = []
    for i, r in enumerate(body.refs[:50], 1):
        try:
            x, y = float(r["x"]), float(r["y"])
        except (KeyError, TypeError, ValueError):
            raise HTTPException(400, f"目印 {i} の場所が正しくありません")
        if not (0 <= x <= meta["width"] and 0 <= y <= meta["height"]):
            raise HTTPException(400, f"目印 {i} が写真の外にあります")
        refs.append({"n": i, "x": round(x, 1), "y": round(y, 1), "lat": str(r.get("lat") or "")[:30],
                     "lon": str(r.get("lon") or "")[:30], "crop": None, "auto": False, "phone": True,
                     "how": str(r.get("how") or "")[:10], "誤差_m": r.get("誤差_m")})
    meta["refs"] = refs
    oldphoto.save_meta(pid, meta)
    return {"ok": True, "refs": refs}


# ---------- 山の景色の写真（スマホで撮って、境を描いたもの。地図には重ねず、記録として残す） ----------
FIELDPHOTOS = DATA / "fieldphotos"


class FieldPhotoIn(BaseModel):
    image: str                     # data:image/jpeg;base64,...
    名前: str = ""
    メモ: str = ""
    撮った時刻: str = ""
    lon: float | None = None       # 撮った場所（GPS）
    lat: float | None = None
    誤差_m: float | None = None
    points: list[dict] = []        # 写真に置いた目印 {n, x, y, lat, lon, how, 誤差_m}


@app.post("/api/fieldphotos")
def add_fieldphoto(body: FieldPhotoIn):
    import base64
    import uuid
    head, _, b64 = body.image.partition(",")
    if not head.startswith("data:image/jpeg") or not b64:
        raise HTTPException(400, "写真の形が正しくありません（JPEG）")
    try:
        data = base64.b64decode(b64, validate=True)
    except ValueError:
        raise HTTPException(400, "写真を読めませんでした")
    if len(data) > 20 * 1024 * 1024:
        raise HTTPException(400, "写真が大きすぎます（20MBまで）")
    fid = uuid.uuid4().hex[:12]
    FIELDPHOTOS.mkdir(parents=True, exist_ok=True)
    (FIELDPHOTOS / f"{fid}.jpg").write_bytes(data)
    clean = lambda t, n: re.sub(r"\s+", " ", unicodedata.normalize("NFKC", t)).strip()[:n]
    pts = []
    for i, p in enumerate(body.points[:50], 1):
        try:
            lat, lon = oldphoto.parse_coord(str(p.get("lat", "")), "緯度"), oldphoto.parse_coord(str(p.get("lon", "")), "経度")
        except (ValueError, TypeError):
            lat = lon = None  # 数字の入っていない目印は、写真の上の印だけ残す
        pts.append({"n": i, "x": p.get("x"), "y": p.get("y"), "lat": lat, "lon": lon,
                    "how": str(p.get("how") or "")[:10], "誤差_m": p.get("誤差_m")})
    meta = {"id": fid, "名前": clean(body.名前, 40) or "山の景色", "メモ": clean(body.メモ, 300),
            "撮った時刻": body.撮った時刻[:40], "lon": body.lon, "lat": body.lat, "誤差_m": body.誤差_m,
            "points": pts, "image": f"/data/fieldphotos/{fid}.jpg", "受け取り": datetime.now().isoformat(timespec="seconds")}
    (FIELDPHOTOS / f"{fid}.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    return meta


@app.post("/api/fieldphotos/{fid}/guess")
def guess_fieldphoto(fid: str):
    """山の景色の写真の赤い線から、地図の上のだいたいの形（あとで人が直す「あたり」）を出す。"""
    if not SAFE_NAME.match(fid) or not (FIELDPHOTOS / f"{fid}.json").exists():
        raise HTTPException(404, "写真が見つかりません")
    meta = json.loads((FIELDPHOTOS / f"{fid}.json").read_text(encoding="utf-8"))
    try:
        return oldphoto.guess_scene_outline(FIELDPHOTOS / f"{fid}.jpg", meta)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/fieldphotos")
def list_fieldphotos():
    if not FIELDPHOTOS.exists():
        return []
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(FIELDPHOTOS.glob("*.json"))]


@app.get("/api/lan")
def lan_address(request: Request):
    """スマホから、このPCにつなぐときの住所（同じWi-Fiの中だけで使える）。"""
    import socket
    ip = "127.0.0.1"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.168.0.1", 9))  # 実際には送らない。PCの家の中での住所を知るため
            ip = s.getsockname()[0]
    except OSError:
        pass
    port = request.url.port or 8000
    return {"ip": ip, "url": f"http://{ip}:{port}/m", "origin": f"http://{ip}:{port}"}


# ---------- 昔の航空写真の取り込み（app/oldphoto.py） ----------
@app.get("/georef")
def georef_page():
    return FileResponse(STATIC / "georef.html", headers=NO_CACHE)


def _photo_call(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:  # 手書きの読み取りの部品が無いとき
        raise HTTPException(501, str(e))
    except materials.requests.RequestException:
        raise HTTPException(502, "国土地理院などのサーバーにつながりませんでした。インターネットの接続を確かめて、少し待ってからもう一度押してください")


@app.post("/api/oldphotos")
async def upload_oldphoto(request: Request, filename: str = "photo.jpg"):
    """写真のファイルをそのまま送ってもらう（?filename=元の名前）。"""
    data = await request.body()
    if not data:
        raise HTTPException(400, "ファイルが空です")
    if len(data) > 60 * 1024 * 1024:
        raise HTTPException(400, "ファイルが大きすぎます（60MBまで）")
    return _photo_call(oldphoto.save_upload, data, filename)


@app.get("/api/oldphotos")
def list_oldphotos():
    return oldphoto.list_photos()


@app.get("/api/oldphotos/{pid}")
def get_oldphoto(pid: str):
    return _photo_call(oldphoto.load_meta, pid)


@app.post("/api/oldphotos/{pid}/archive")
def archive_oldphoto(pid: str):
    """取り込んだ写真を片付ける（消さずに data/_片付けた写真/ に移す）。写真から作った杭は、取り消しの印を付ける。"""
    moved = _photo_call(oldphoto.archive_photo, pid)
    fc = load_stakes()
    now = datetime.now().isoformat(timespec="seconds")
    n = 0
    for f in fc["features"]:
        if f["properties"].get("出どころ", "").startswith(f"photo:{pid}:") and not f["properties"].get("取り消し"):
            f["properties"]["取り消し"] = now
            n += 1
    if n:
        save_stakes(fc)
    return {"ok": True, "moved": moved, "stakes": n}


@app.post("/api/oldphotos/{pid}/detect")
def detect_oldphoto(pid: str):
    return {"refs": _photo_call(oldphoto.detect_refs, pid)}


class GeorefIn(BaseModel):
    refs: list[dict]
    method: str = "auto"
    datum: str = "jgd"  # jgd=今の地図（世界測地系） / tokyo=旧日本測地系
    scale: dict | None = None  # 紙の縮尺バー {"p1": [x, y], "p2": [x, y], "m": 30}
    north_up: bool = False      # 紙の上が北（地理院の閲覧サービスの印刷など）


@app.post("/api/oldphotos/{pid}/georef")
def georef_oldphoto(pid: str, body: GeorefIn):
    if body.method not in ("auto", "scale", "similarity", "affine", "projective"):
        raise HTTPException(400, "method は auto / scale / similarity / affine / projective のどれかです")
    if body.scale is not None:
        try:
            body.scale = {"p1": [float(v) for v in body.scale["p1"]][:2], "p2": [float(v) for v in body.scale["p2"]][:2],
                          "m": float(body.scale["m"])}
        except (KeyError, TypeError, ValueError):
            raise HTTPException(400, "縮尺バーの指定が正しくありません")
    return _photo_call(oldphoto.georeference, pid, body.refs, body.method, body.datum, body.scale, body.north_up)


class PhotoPointsIn(BaseModel):
    points: list[list[float]]  # 写真の上の点 [[x, y], ...]


@app.post("/api/oldphotos/{pid}/to_lonlat")
def photo_points_to_lonlat(pid: str, body: PhotoPointsIn):
    """写真の上の点を、位置合わせ（微調整も含む）で経度・緯度に直す。写真の上で手で描いた境界に使う。"""
    def run(pid: str) -> list:
        meta = oldphoto.load_meta(pid)
        if not meta.get("georef"):
            raise ValueError("先に「計算して地図に重ねる」で位置合わせをしてください")
        out = []
        for p in body.points[:2000]:
            ll = oldphoto.photo_to_lonlat(meta, float(p[0]), float(p[1]))
            out.append([round(ll[0], 7), round(ll[1], 7)])
        return out
    return {"coordinates": _photo_call(run, pid)}


class CropIn(BaseModel):
    quad: list[list[float]] | None = None  # 写真の上の四隅 [[x, y], ...]。None で取り消し


@app.put("/api/oldphotos/{pid}/crop")
def crop_oldphoto(pid: str, body: CropIn):
    """紙の写真の「使う範囲」（印刷された写真の四隅）を保存する。外側は地図に重ねず、線も取り出さない。"""
    return _photo_call(oldphoto.set_crop, pid, body.quad)


class OffsetIn(BaseModel):
    east_m: float = 0.0   # 東へ動かす量（m）。西はマイナス
    north_m: float = 0.0  # 北へ動かす量（m）。南はマイナス


@app.put("/api/oldphotos/{pid}/offset")
def offset_oldphoto(pid: str, body: OffsetIn):
    """重ねた写真の位置の微調整（平行移動）を保存する。線を取り出すときに使われる。"""
    return _photo_call(oldphoto.set_offset, pid, body.east_m, body.north_m)


class ExtractIn(BaseModel):
    pen_rgb: list[int] | None = None


@app.post("/api/oldphotos/{pid}/extract")
def extract_oldphoto(pid: str, body: ExtractIn):
    return _photo_call(oldphoto.extract, pid, body.pen_rgb)


# ---------- 地図の材料（等高線・公図・境界の候補）を補う（app/materials.py） ----------
@app.get("/api/oldphotos/{pid}/coverage")
def coverage_oldphoto(pid: str):
    """写真の範囲に等高線・公図があるか。公図が無ければ、何市か・どこから取ってくるか。"""
    return _photo_call(materials.coverage, pid)


@app.post("/api/oldphotos/{pid}/contours")
def contours_oldphoto(pid: str, interval: float = 5.0):
    if not 1 <= interval <= 50:
        raise HTTPException(400, "等高線の間隔は 1〜50 m にしてください")
    return _photo_call(materials.make_contours, pid, interval)


@app.post("/api/oldphotos/{pid}/kozu/{code}")
def kozu_oldphoto(pid: str, code: str):
    return _photo_call(materials.make_kozu, pid, code)


@app.post("/api/oldphotos/{pid}/candidates")
def candidates_oldphoto(pid: str, source: str = "now"):
    return _photo_call(materials.make_candidates, pid, source)


# ---------- 手書きの読み取り（app/ocr.py。PCの中だけで動く） ----------
@app.get("/api/ocr/status")
def ocr_status():
    return {"available": ocr.available(), "hint": "" if ocr.available() else ocr.INSTALL_HINT}


@app.post("/api/oldphotos/{pid}/ocr")
def ocr_oldphoto(pid: str):
    """基準点の横に書いた緯度・経度を読む（候補として返すだけ。保存はしない）。"""
    return {"refs": _photo_call(ocr.read_refs, pid)}


@app.post("/api/boundaries/{name}/{number}/ocr")
def ocr_boundary(name: str, number: int):
    """境界の書き込み（名前・地番）を読む（候補として返すだけ。保存はしない）。"""
    if not SAFE_NAME.match(name):
        raise HTTPException(400, "ファイル名が正しくありません")
    return _photo_call(ocr.read_memos, BOUNDARIES, name, number)
