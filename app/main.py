"""ヤマシルベ 試作版のローカルサーバー。

起動:  uvicorn app.main:app --reload
画面:  http://127.0.0.1:8000
"""

import json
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

app = FastAPI(title="ヤマシルベ 試作版")
oldphoto.PHOTOS.mkdir(parents=True, exist_ok=True)
app.mount("/data", StaticFiles(directory=DATA), name="data")
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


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
        {"name": p.stem, "url": f"/data/contours/{p.name}"}
        for p in sorted((DATA / "contours").glob("*.geojson"))
    ] if (DATA / "contours").exists() else []
    candidates = [
        {"name": p.stem, "url": f"/data/candidates/{p.name}"}
        for p in sorted((DATA / "candidates").glob("*.geojson"))
    ] if (DATA / "candidates").exists() else []
    return {"aerial": aerial, "kozu": kozu, "contours": contours, "candidates": candidates,
            "boundaries": boundaries, "statuses": STATUSES}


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
            count = len(json.loads(p.read_text(encoding="utf-8")).get("features", []))
        except ValueError:
            count = 0
        if source.startswith("photo-"):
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


# ---------- 昔の航空写真の取り込み（app/oldphoto.py） ----------
@app.get("/georef")
def georef_page():
    return FileResponse(STATIC / "georef.html")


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


@app.post("/api/oldphotos/{pid}/detect")
def detect_oldphoto(pid: str):
    return {"refs": _photo_call(oldphoto.detect_refs, pid)}


class GeorefIn(BaseModel):
    refs: list[dict]
    method: str = "auto"
    datum: str = "jgd"  # jgd=今の地図（世界測地系） / tokyo=旧日本測地系


@app.post("/api/oldphotos/{pid}/georef")
def georef_oldphoto(pid: str, body: GeorefIn):
    if body.method not in ("auto", "affine", "projective"):
        raise HTTPException(400, "method は auto / affine / projective のどれかです")
    return _photo_call(oldphoto.georeference, pid, body.refs, body.method, body.datum)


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
