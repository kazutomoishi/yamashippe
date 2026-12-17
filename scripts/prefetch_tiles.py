"""国土地理院の航空写真（今・昔）を、市の範囲ぶん先に data/tiles に保存しておく。

アプリ（PCの地図・スマホ）は data/tiles にあるタイルをそのまま使う。無いタイルは、表示したときに取りにいく。
先に保存しておくと、インターネットが無くてもPCで見られ、スマホへの保存も速くなる。

使い方の例:
    # 高萩市と北茨城市（data/raw の公図の範囲）を、今・1961〜69年・1974〜78年で
    python scripts/prefetch_tiles.py --code 08214 08215

    # 範囲を指定して、今の写真だけを細かさ 18 まで
    python scripts/prefetch_tiles.py --bbox 140.66,36.69,140.68,36.70 --layers photo --zmax 18

途中で止めても（Ctrl+C）、もう一度打てば続きから取る（保存済みのタイルは取り直さない）。
国土地理院に負担をかけないよう、同時には4つまで、少し間をあけて取る。
出典: 国土地理院（地理院タイル）
"""

from __future__ import annotations

import argparse
import math
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.main import TILE_LAYERS, TILE_MAXZ, TILES, fetch_tile  # noqa: E402

DEFAULT_LAYERS = ["photo", "1961", "1974"]


def tiles_in(bbox: tuple[float, float, float, float], z: int):
    w, s, e, n = bbox
    def tx(lon): return int((lon + 180) / 360 * 2**z)
    def ty(lat):
        r = math.radians(lat)
        return int((1 - math.log(math.tan(r) + 1 / math.cos(r)) / math.pi) / 2 * 2**z)
    for x in range(tx(w), tx(e) + 1):
        for y in range(ty(n), ty(s) + 1):
            yield z, x, y


def code_bbox(code: str) -> tuple[float, float, float, float]:
    """data/raw/<市のコード>.fgb（公図）の範囲を、その市の範囲として使う。"""
    import fiona
    p = ROOT / "data" / "raw" / f"{code}.fgb"
    if not p.exists():
        raise FileNotFoundError(f"{p} がありません。先に公図を変換してください")
    with fiona.open(p) as layer:
        return tuple(layer.bounds)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--code", nargs="*", default=[], help="市区町村コード（例 08214 08215）")
    ap.add_argument("--bbox", help="西経度,南緯度,東経度,北緯度")
    ap.add_argument("--layers", nargs="*", default=DEFAULT_LAYERS, choices=list(TILE_LAYERS))
    ap.add_argument("--zmin", type=int, default=10)
    ap.add_argument("--zmax", type=int, default=17, help="細かさ（17 で 1ピクセル約1m、18 で約0.5m）")
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    boxes = [code_bbox(c) for c in args.code]
    if args.bbox:
        boxes.append(tuple(float(v) for v in args.bbox.split(",")))
    if not boxes:
        ap.error("--code か --bbox を指定してください")

    jobs = []
    seen = set()
    for layer in args.layers:
        for bb in boxes:
            for z in range(args.zmin, min(args.zmax, TILE_MAXZ.get(layer, 18)) + 1):
                for t in tiles_in(bb, z):
                    if (layer, *t) not in seen:
                        seen.add((layer, *t)); jobs.append((layer, *t))
    ext = {k: v[1] for k, v in TILE_LAYERS.items()}
    todo = [j for j in jobs if not (TILES / j[0] / str(j[1]) / str(j[2]) / f"{j[3]}.{ext[j[0]]}").exists()
            and not (TILES / j[0] / str(j[1]) / str(j[2]) / f"{j[3]}.none").exists()]
    print(f"タイル {len(jobs)} 枚のうち、まだ無いもの {len(todo)} 枚を取ります（{', '.join(args.layers)}、細かさ {args.zmin}〜{args.zmax}）")

    done = got = none = fail = 0
    t0 = time.time()

    def one(job):
        layer, z, x, y = job
        for wait in (0, 2, 10):  # つながらないときは、少し待って2回まで取り直す
            time.sleep(wait or 0.1)
            try:
                return "got" if fetch_tile(layer, z, x, y) else "none"
            except Exception:
                continue
        return "fail"

    try:
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            for r in ex.map(one, todo):
                done += 1
                got += r == "got"; none += r == "none"; fail += r == "fail"
                if done % 200 == 0 or done == len(todo):
                    rate = done / max(time.time() - t0, 1)
                    print(f"  {done}/{len(todo)} 枚（保存 {got}、写真なし {none}、失敗 {fail}）あと約 {int((len(todo) - done) / rate / 60)} 分", flush=True)
    except KeyboardInterrupt:
        print("止めました。もう一度打てば続きから取ります。")
        return 1
    print(f"おわり：保存 {got} 枚、写真なし {none} 枚、失敗 {fail} 枚" + ("（失敗した分は、もう一度打つと取り直します）" if fail else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
