"""変換済みの公図データ（mojxml2ogr の出力）から、指定した範囲の筆だけを取り出して GeoJSON にする。

使い方の例:
    # 1) 法務省の zip を、市全体のデータに変換（data/raw の中に作る）
    mojxml2ogr data/raw/hitachi.fgb data/raw/08202-0501-2026.zip

    # 2) 航空写真と同じ範囲だけを切り出して、画面で使える場所に保存
    python scripts/clip_kozu.py data/raw/hitachi.fgb --bbox 140.652607,36.689789,140.695467,36.702151 --name sample

    # 大字名で取り出すこともできる（任意座標系のデータを調べるとき）
    python scripts/clip_kozu.py data/raw/hitachi_all.fgb --oaza 十王町山部 --name yamabe_all

出力: data/kozu/<name>.geojson
出典: 法務省 登記所備付地図データ（G空間情報センター）
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

import fiona
from fiona.model import to_dict


def parse_bbox(text: str) -> tuple[float, float, float, float]:
    w, s, e, n = (float(v) for v in text.split(","))
    if not (w < e and s < n):
        raise ValueError("bbox は 西,南,東,北 の順で指定してください")
    return w, s, e, n


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("src", help="mojxml2ogr で作ったファイル（.fgb / .gpkg / .geojson）")
    ap.add_argument("--bbox", help="西経度,南緯度,東経度,北緯度")
    ap.add_argument("--oaza", help="大字名（例: 十王町山部）。部分一致")
    ap.add_argument("--name", default="sample")
    ap.add_argument("--out", default="data/kozu")
    args = ap.parse_args()

    if not args.bbox and not args.oaza:
        ap.error("--bbox か --oaza のどちらかを指定してください")

    src = Path(args.src)
    if not src.exists():
        ap.error(f"{src} が見つかりません")

    features = []
    crs_count: Counter[str] = Counter()
    oaza_count: Counter[str] = Counter()
    with fiona.open(src) as layer:
        bbox = parse_bbox(args.bbox) if args.bbox else None
        rows = layer.filter(bbox=bbox) if bbox else layer
        for feat in rows:
            props = dict(feat["properties"])
            if args.oaza and args.oaza not in (props.get("大字名") or ""):
                continue
            features.append({"type": "Feature", "properties": props, "geometry": to_dict(feat["geometry"])})
            crs_count[props.get("座標系") or "不明"] += 1
            oaza_count[props.get("大字名") or "不明"] += 1

    if not features:
        print("条件に合う筆が見つかりませんでした。", file=sys.stderr)
        print("・範囲の山林が任意座標系の公図だと、通常の変換では除かれています（-a オプションで含められます）。", file=sys.stderr)
        print("・--bbox の範囲と、変換した市町村が合っているか確かめてください。", file=sys.stderr)
        return 1

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{args.name}.geojson"
    fc = {
        "type": "FeatureCollection",
        "name": args.name,
        "attribution": "法務省 登記所備付地図データ（G空間情報センター）",
        "features": features,
    }
    path.write_text(json.dumps(fc, ensure_ascii=False), encoding="utf-8")

    print(f"保存しました: {path}（{len(features)} 筆）")
    print("座標系の内訳:", ", ".join(f"{k} {v}筆" for k, v in crs_count.most_common()))
    print("大字の内訳:", ", ".join(f"{k} {v}筆" for k, v in oaza_count.most_common(5)))
    if any("任意" in k for k in crs_count):
        print("注意: 任意座標系の筆は位置を持たないため、地図の正しい場所には重なりません。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
