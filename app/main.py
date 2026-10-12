"""ヤマシルベ 試作版のローカルサーバー。

起動:  uvicorn app.main:app --reload
画面:  http://127.0.0.1:8000
"""

import json
import re
import unicodedata
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app import oldphoto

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
    boundaries = [
        {"name": p.stem, "url": f"/data/boundaries/{p.name}"}
        for p in sorted(BOUNDARIES.glob("*.geojson"))
    ] if BOUNDARIES.exists() else []
    contours = [
        {"name": p.stem, "url": f"/data/contours/{p.name}"}
        for p in sorted((DATA / "contours").glob("*.geojson"))
    ] if (DATA / "contours").exists() else []
    return {"aerial": aerial, "kozu": kozu, "contours": contours, "boundaries": boundaries, "statuses": STATUSES}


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
            return {"ok": True, "properties": f["properties"]}
    raise HTTPException(404, f"境界 {number} が見つかりません")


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


@app.post("/api/oldphotos/{pid}/georef")
def georef_oldphoto(pid: str, body: GeorefIn):
    if body.method not in ("auto", "affine", "projective"):
        raise HTTPException(400, "method は auto / affine / projective のどれかです")
    return _photo_call(oldphoto.georeference, pid, body.refs, body.method)


class ExtractIn(BaseModel):
    pen_rgb: list[int] | None = None


@app.post("/api/oldphotos/{pid}/extract")
def extract_oldphoto(pid: str, body: ExtractIn):
    return _photo_call(oldphoto.extract, pid, body.pen_rgb)
