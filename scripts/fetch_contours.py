"""国土地理院の標高タイルから、指定した範囲の等高線を作って GeoJSON に保存する。

使い方の例:
    python scripts/fetch_contours.py --bbox 140.652607,36.689789,140.695467,36.702151 --name sample
    python scripts/fetch_contours.py --bbox ... --name sample --interval 2 --index 10   # 2m間隔、10mごとに太線

標高データ（--dem で選ぶ）:
    auto（標準） 範囲の全部に 5mメッシュがあれば 5m、1か所でも欠けていれば全部 10m。
                 5mと10mが混ざると、つなぎ目で等高線が段になるため。
    5m           5mメッシュ（dem5a → dem5b → dem5c の順）を使い、無い所だけ 10m で補う（混ざる）。
    10m          全部 10mメッシュ（dem_png）。
出力:
    data/contours/<name>.geojson   等高線（属性: 標高, 種類=主曲線/計曲線）
出典: 国土地理院（標高タイル）
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from io import BytesIO
from pathlib import Path

import numpy as np
import requests
from PIL import Image
from skimage import measure
from scipy.ndimage import gaussian_filter, zoom as nd_zoom

TILE = 256
BASE = "https://cyberjapandata.gsi.go.jp/xyz"
FINE = ["dem5a_png", "dem5b_png", "dem5c_png"]  # ズーム15
COARSE = "dem_png"  # 10m、ズーム14
MAX_TILES = 300


def lonlat_to_px(lon: float, lat: float, z: int) -> tuple[float, float]:
    n = TILE * 2**z
    s = math.radians(lat)
    return (lon + 180.0) / 360.0 * n, (1.0 - math.log(math.tan(s) + 1.0 / math.cos(s)) / math.pi) / 2.0 * n


def px_to_lonlat(x: float, y: float, z: int) -> tuple[float, float]:
    n = TILE * 2**z
    return x / n * 360.0 - 180.0, math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))


def decode(png_bytes: bytes) -> np.ndarray:
    """標高PNGを標高（m）に。無効値は NaN。"""
    rgb = np.asarray(Image.open(BytesIO(png_bytes)).convert("RGB"), dtype=np.int64)
    x = rgb[..., 0] * 65536 + rgb[..., 1] * 256 + rgb[..., 2]
    h = np.where(x < 2**23, x, x - 2**24).astype(np.float64) * 0.01
    h[x == 2**23] = np.nan
    return h


class Fetcher:
    def __init__(self) -> None:
        self.s = requests.Session()
        self.s.headers["User-Agent"] = "yamashirube-prototype/0.1 (local test)"
        self.cache: dict[tuple, np.ndarray | None] = {}
        self.used: dict[str, int] = {}

    def get(self, layer: str, z: int, x: int, y: int) -> np.ndarray | None:
        key = (layer, z, x, y)
        if key not in self.cache:
            r = self.s.get(f"{BASE}/{layer}/{z}/{x}/{y}.png", timeout=20)
            time.sleep(0.05)
            self.cache[key] = decode(r.content) if r.status_code == 200 else None
        return self.cache[key]

    def tile15(self, x: int, y: int, use_fine: bool = True) -> np.ndarray:
        """ズーム15のタイル1枚分の標高。5mが無ければ10mを拡大して使う。"""
        out = np.full((TILE, TILE), np.nan)
        for layer in (FINE if use_fine else []):
            h = self.get(layer, 15, x, y)
            if h is not None:
                hole = np.isnan(out)
                out[hole] = h[hole]
                if not np.isnan(out).any():
                    self.used[layer] = self.used.get(layer, 0) + 1
                    return out
        parent = self.get(COARSE, 14, x // 2, y // 2)
        if parent is not None:
            q = parent[(y % 2) * 128:(y % 2) * 128 + 128, (x % 2) * 128:(x % 2) * 128 + 128]
            coarse = nd_zoom(q, 2, order=1)
            hole = np.isnan(out)
            out[hole] = coarse[hole]
            self.used[COARSE] = self.used.get(COARSE, 0) + 1
        return out


def load_dem(bbox: tuple[float, float, float, float], dem: str = "auto", log=print) -> dict:
    """範囲の標高をズーム15の格子（1マス 約4m）で取ってくる。境界の候補（尾根・谷）でも使う。"""
    w, s, e, n = bbox
    z = 15
    px0, py0 = lonlat_to_px(w, n, z)
    px1, py1 = lonlat_to_px(e, s, z)
    tx0, ty0, tx1, ty1 = int(px0 // TILE), int(py0 // TILE), int(px1 // TILE), int(py1 // TILE)
    count = (tx1 - tx0 + 1) * (ty1 - ty0 + 1)
    log(f"標高タイル {count} 枚（ズーム15）を取得します")
    if count > MAX_TILES:
        raise ValueError("範囲が広すぎます。狭めてください。")

    f = Fetcher()

    def build(use_fine: bool) -> np.ndarray:
        f.used.clear()
        g = np.full(((ty1 - ty0 + 1) * TILE, (tx1 - tx0 + 1) * TILE), np.nan)
        for ty in range(ty0, ty1 + 1):
            for tx in range(tx0, tx1 + 1):
                g[(ty - ty0) * TILE:(ty - ty0 + 1) * TILE, (tx - tx0) * TILE:(tx - tx0 + 1) * TILE] = f.tile15(tx, ty, use_fine)
        return g

    grid = build(dem != "10m")
    if dem == "auto" and COARSE in f.used:
        log("5mメッシュが無い所があるため、つなぎ目が出ないよう全部 10m で作り直します")
        grid = build(False)
    if np.isnan(grid).all():
        raise ValueError("この範囲の標高データが取得できませんでした。")
    return {"grid": grid, "z": z, "x0": tx0 * TILE, "y0": ty0 * TILE, "used": dict(f.used)}


def make_contours(bbox, name: str, interval: float = 5.0, index: float = 25.0, smooth: float = 1.2,
                  dem: str = "auto", out: str | Path = "data/contours", log=print) -> dict:
    """等高線を作って data/contours/<name>.geojson に保存する。画面のボタンからも呼ばれる。"""
    d = load_dem(bbox, dem, log)
    grid, z, x0, y0 = d["grid"], d["z"], d["x0"], d["y0"]

    # 欠けた所を周りの平均で埋め、少しならす
    valid = ~np.isnan(grid)
    filled = np.where(valid, grid, np.nanmean(grid))
    sm = gaussian_filter(filled, smooth)
    lo, hi = float(np.nanmin(grid)), float(np.nanmax(grid))
    levels = np.arange(math.ceil(lo / interval) * interval, hi, interval)

    features = []
    for lv in levels:
        kind = "計曲線" if abs(lv / index - round(lv / index)) < 1e-6 else "主曲線"
        for line in measure.find_contours(sm, lv, mask=valid):
            if len(line) < 4:
                continue
            coords = []
            for r, c in line[:: 2 if len(line) > 40 else 1]:
                lon, lat = px_to_lonlat(x0 + c + 0.5, y0 + r + 0.5, z)
                coords.append([round(lon, 7), round(lat, 7)])
            features.append({"type": "Feature", "properties": {"標高": round(float(lv), 1), "種類": kind},
                             "geometry": {"type": "LineString", "coordinates": coords}})

    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{name}.geojson"
    fc = {"type": "FeatureCollection", "name": name, "attribution": "国土地理院（標高タイル）",
          "bbox": list(bbox), "interval_m": interval, "index_m": index, "features": features}
    path.write_text(json.dumps(fc, ensure_ascii=False), encoding="utf-8")
    used = "、".join(f"{k} {v}枚" for k, v in d["used"].items())
    log(f"標高 {lo:.0f}〜{hi:.0f} m、等高線 {len(features)} 本（{interval:g}m間隔、{index:g}mごとに太線）")
    log(f"使った標高データ: {used}")
    log(f"保存しました: {path}")
    return {"name": name, "path": str(path), "count": len(features), "min_m": round(lo), "max_m": round(hi),
            "dem": "5m" if any(k in d["used"] for k in FINE) and COARSE not in d["used"] else
                   "10m" if COARSE in d["used"] and not any(k in d["used"] for k in FINE) else "5m+10m"}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bbox", required=True, help="西経度,南緯度,東経度,北緯度")
    ap.add_argument("--name", default="sample")
    ap.add_argument("--interval", type=float, default=5.0, help="主曲線の間隔（m）")
    ap.add_argument("--index", type=float, default=25.0, help="計曲線（太い線）の間隔（m）")
    ap.add_argument("--smooth", type=float, default=1.2, help="ならし具合（大きいほど線がなめらか）")
    ap.add_argument("--dem", choices=["auto", "5m", "10m"], default="auto",
                    help="標高データ: auto=全部5mがあれば5m、無ければ全部10m（標準） / 5m=5mと10mを混ぜる / 10m")
    ap.add_argument("--out", default="data/contours")
    args = ap.parse_args()
    bbox = tuple(float(v) for v in args.bbox.split(","))
    try:
        make_contours(bbox, args.name, args.interval, args.index, args.smooth, args.dem, args.out)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
