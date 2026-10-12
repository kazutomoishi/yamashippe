"""ヤマシルベ 試作版のローカルサーバー。

起動:  uvicorn app.main:app --reload
画面:  http://127.0.0.1:8000
"""

import json
import re
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
STATIC = Path(__file__).resolve().parent / "static"
BOUNDARIES = DATA / "boundaries"
SAFE_NAME = re.compile(r"^[A-Za-z0-9_-]{1,80}$")  # ファイル名に使ってよい文字だけ
STATUSES = ["聞き取り中", "確認済み", "同意済み"]

app = FastAPI(title="ヤマシルベ 試作版")
app.mount("/data", StaticFiles(directory=DATA), name="data")
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/layers")
def layers():
    """data/ にある航空写真（PNG＋JSON）、公図、読み取った境界（GeoJSON）の一覧を返す。"""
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
    return {"aerial": aerial, "kozu": kozu, "boundaries": boundaries, "statuses": STATUSES}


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
            f["properties"].update(
                {"所有者": info.所有者.strip()[:50], "地番": info.地番.strip()[:50], "状態": info.状態}
            )
            path.write_text(json.dumps(fc, ensure_ascii=False, indent=1), encoding="utf-8")
            return {"ok": True, "properties": f["properties"]}
    raise HTTPException(404, f"境界 {number} が見つかりません")
