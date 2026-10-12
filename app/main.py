"""ヤマシルベ 試作版のローカルサーバー。

起動:  uvicorn app.main:app --reload
画面:  http://127.0.0.1:8000
"""

import json
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
STATIC = Path(__file__).resolve().parent / "static"

app = FastAPI(title="ヤマシルベ 試作版")
app.mount("/data", StaticFiles(directory=DATA), name="data")
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/layers")
def layers():
    """data/ にある航空写真（PNG＋JSON）と公図（GeoJSON）の一覧を返す。"""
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
    return {"aerial": aerial, "kozu": kozu}
