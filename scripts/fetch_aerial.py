"""国土地理院の航空写真タイルを取得し、1枚の画像につなげて保存する。

使い方の例:
    python scripts/fetch_aerial.py --bbox 140.30,36.70,140.32,36.715 --zoom 17 --layer now --name sample
    python scripts/fetch_aerial.py --bbox 140.30,36.70,140.32,36.715 --zoom 16 --layer 1974 --name sample --dry-run

--bbox は「西経度,南緯度,東経度,北緯度」（10進の度）。
出力:
    data/aerial/<name>_<layer>.png   つなげた画像（bboxで切り抜き済み）
    data/aerial/<name>_<layer>.json  画像の範囲・ズーム・出典などの情報

出典表示: 地理院タイルを使った成果物には「国土地理院」の出典表示が必要です。
https://maps.gsi.go.jp/development/ichiran.html
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from io import BytesIO
from pathlib import Path

import requests
from PIL import Image

TILE = 256
BASE = "https://cyberjapandata.gsi.go.jp/xyz"

# 地理院タイル一覧（2026年10月時点で確認）より
LAYERS = {
    "now": {"id": "seamlessphoto", "ext": "jpg", "zmin": 2, "zmax": 18, "label": "全国最新写真（シームレス）"},
    "1987": {"id": "gazo4", "ext": "jpg", "zmin": 10, "zmax": 17, "label": "1987年～1990年"},
    "1984": {"id": "gazo3", "ext": "jpg", "zmin": 10, "zmax": 17, "label": "1984年～1986年"},
    "1979": {"id": "gazo2", "ext": "jpg", "zmin": 10, "zmax": 17, "label": "1979年～1983年"},
    "1974": {"id": "gazo1", "ext": "jpg", "zmin": 10, "zmax": 17, "label": "1974年～1978年"},
    "1961": {"id": "ort_old10", "ext": "png", "zmin": 10, "zmax": 17, "label": "1961年～1969年"},
    "1945": {"id": "ort_USA10", "ext": "png", "zmin": 10, "zmax": 17, "label": "1945年～1950年"},
}

MAX_TILES = 400  # サーバーに負担をかけないための上限


def lonlat_to_pixel(lon: float, lat: float, z: int) -> tuple[float, float]:
    """緯度経度 → ズームzでの全体ピクセル座標（Webメルカトル）"""
    n = TILE * 2**z
    x = (lon + 180.0) / 360.0 * n
    s = math.radians(lat)
    y = (1.0 - math.log(math.tan(s) + 1.0 / math.cos(s)) / math.pi) / 2.0 * n
    return x, y


def pixel_to_lonlat(x: float, y: float, z: int) -> tuple[float, float]:
    n = TILE * 2**z
    lon = x / n * 360.0 - 180.0
    lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))
    return lon, lat


def parse_bbox(text: str) -> tuple[float, float, float, float]:
    w, s, e, n = (float(v) for v in text.split(","))
    if not (w < e and s < n):
        raise ValueError("bbox は 西,南,東,北 の順で、西<東・南<北 にしてください")
    if not (122 <= w <= 154 and 20 <= s <= 46):
        print("注意: 日本の範囲外のようです。経度と緯度の順番を確認してください。", file=sys.stderr)
    return w, s, e, n


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bbox", required=True, help="西経度,南緯度,東経度,北緯度")
    ap.add_argument("--zoom", type=int, default=17)
    ap.add_argument("--layer", choices=LAYERS.keys(), default="now")
    ap.add_argument("--name", default="sample")
    ap.add_argument("--out", default="data/aerial")
    ap.add_argument("--dry-run", action="store_true", help="必要なタイル数だけ表示して終了")
    args = ap.parse_args()

    layer = LAYERS[args.layer]
    z = args.zoom
    if not layer["zmin"] <= z <= layer["zmax"]:
        ap.error(f"{layer['label']} のズームは {layer['zmin']}〜{layer['zmax']} です")

    w, s, e, n = parse_bbox(args.bbox)
    px0, py0 = lonlat_to_pixel(w, n, z)  # 左上
    px1, py1 = lonlat_to_pixel(e, s, z)  # 右下
    tx0, ty0 = int(px0 // TILE), int(py0 // TILE)
    tx1, ty1 = int(px1 // TILE), int(py1 // TILE)
    count = (tx1 - tx0 + 1) * (ty1 - ty0 + 1)
    width, height = round(px1 - px0), round(py1 - py0)
    mpp = 156543.03392 * math.cos(math.radians((s + n) / 2)) / 2**z
    print(f"{layer['label']} z={z}: タイル {count} 枚、画像 {width}×{height}px、約 {mpp:.2f} m/px")
    if args.dry_run:
        return 0
    if count > MAX_TILES:
        print(f"タイルが {MAX_TILES} 枚を超えます。範囲を狭めるかズームを下げてください。", file=sys.stderr)
        return 1

    mosaic = Image.new("RGB", ((tx1 - tx0 + 1) * TILE, (ty1 - ty0 + 1) * TILE), (255, 255, 255))
    session = requests.Session()
    session.headers["User-Agent"] = "yamashirube-prototype/0.1 (local test)"
    missing = 0
    for ty in range(ty0, ty1 + 1):
        for tx in range(tx0, tx1 + 1):
            url = f"{BASE}/{layer['id']}/{z}/{tx}/{ty}.{layer['ext']}"
            r = session.get(url, timeout=20)
            if r.status_code == 200:
                tile = Image.open(BytesIO(r.content)).convert("RGB")
                mosaic.paste(tile, ((tx - tx0) * TILE, (ty - ty0) * TILE))
            else:
                missing += 1  # その年代の写真がない場所は404になる
            time.sleep(0.05)
    if missing == count:
        print("この範囲には、選んだ年代の写真がありません。", file=sys.stderr)
        return 1

    left, top = px0 - tx0 * TILE, py0 - ty0 * TILE
    image = mosaic.crop((round(left), round(top), round(left) + width, round(top) + height))

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    stem = f"{args.name}_{args.layer}"
    image.save(out / f"{stem}.png")
    meta = {
        "image": f"{stem}.png",
        "layer": layer["id"],
        "label": layer["label"],
        "zoom": z,
        "bbox": [w, s, e, n],
        # MapLibre の image ソース用: 左上, 右上, 右下, 左下
        "coordinates": [[w, n], [e, n], [e, s], [w, s]],
        "size": [width, height],
        "meters_per_pixel": round(mpp, 3),
        "missing_tiles": missing,
        "attribution": "国土地理院（地理院タイル）",
        "source": "https://maps.gsi.go.jp/development/ichiran.html",
    }
    (out / f"{stem}.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"保存しました: {out / (stem + '.png')}（写真のないタイル {missing} 枚）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
