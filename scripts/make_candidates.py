"""境界の候補（尾根・谷・林相の境目）を作って GeoJSON に保存する。

山の境界は、尾根や沢（谷）、林の種類や年齢が変わる所に引かれていることが多い。
その「境になりやすい所」を地形と航空写真から探して、聞き取りの手がかりとして地図に出す。
あくまで候補で、本当の境界かどうかは人が確かめる。

使い方の例:
    python scripts/make_candidates.py --bbox 140.652607,36.689789,140.695467,36.702151 --name sample
    python scripts/make_candidates.py --bbox ... --name sample --kinds ridge,valley      # 地形だけ

作るもの（--kinds で選ぶ。標準は全部）:
    ridge   尾根     標高タイルから。水が分かれる線
    valley  谷・沢   標高タイルから。水が集まる線
    stand   林相の境目  航空写真の色・きめが変わる所（スギとヒノキ、伐った跡、林の年齢の差など）
出力:
    data/candidates/<name>.geojson   線（属性: 種類, 長さ_m, 強さ）
出典: 国土地理院（標高タイル、全国最新写真（シームレス））
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import sys
import time
from io import BytesIO
from pathlib import Path

import numpy as np
import requests
from PIL import Image
from scipy import ndimage as ndi
from skimage import color, segmentation
from skimage.morphology import skeletonize

ROOT = Path(__file__).resolve().parent.parent
TILE = 256
BASE = "https://cyberjapandata.gsi.go.jp/xyz"
PHOTO_Z = 17
MAX_PHOTO_TILES = 400
KIND_NAMES = {"ridge": "尾根", "valley": "谷", "stand": "林相の境目"}
MIN_RELIEF_M = 20.0    # まわりの高低差がこれより小さい（平らな）所の尾根・谷は出さない
MIN_TERRAIN_M = 100    # これより短い尾根・谷は出さない
MIN_STAND_M = 80       # これより短い林相の境目は出さない
MIN_LOCAL_M = 6.0      # すぐ近く（約80m四方）の高低差がこれより小さい部分（田んぼの中など）は、線から切り落とす
STAND_SMOOTH_M = 10    # 林相の区画の形をならす幅（m）。階段のようなガタガタを取る


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"ys_{name}", Path(__file__).with_name(f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


fc_mod = _load("fetch_contours")
lonlat_to_px, px_to_lonlat = fc_mod.lonlat_to_px, fc_mod.px_to_lonlat


# ---------- 線をたどる（細くした画素の並びを、折れ線にする） ----------
NB = [(-1, -1), (-1, 0), (-1, 1), (0, -1), (0, 1), (1, -1), (1, 0), (1, 1)]


def trace_lines(skel: np.ndarray, min_px: int) -> list[list[tuple[int, int]]]:
    """1画素幅の線を、分かれ目ごとに切った折れ線（行, 列）のリストにする。"""
    sk = skel.astype(bool)
    h, w = sk.shape
    pad = np.pad(sk, 1)
    deg = sum(np.roll(np.roll(pad, -dy, 0), -dx, 1) for dy, dx in NB)[1:-1, 1:-1] * sk
    node = sk & (deg != 2)
    seen = np.zeros_like(sk)
    lines = []

    def nbrs(r, c):
        for dy, dx in NB:
            rr, cc = r + dy, c + dx
            if 0 <= rr < h and 0 <= cc < w and sk[rr, cc]:
                yield rr, cc

    def walk(start, nxt):
        path = [start, nxt]
        prev, cur = start, nxt
        while not node[cur] and len(path) < 100000:
            seen[cur] = True
            step = [p for p in nbrs(*cur) if p != prev and not (seen[p] and not node[p])]
            if not step:
                break
            prev, cur = cur, step[0]
            path.append(cur)
        return path

    for r, c in zip(*np.nonzero(node)):
        for nb in nbrs(r, c):
            if seen[nb] and not node[nb]:
                continue
            if node[nb] and (nb < (r, c)):  # 分かれ目どうしの短い線は一度だけ
                continue
            p = walk((r, c), nb)
            if len(p) >= min_px:
                lines.append(p)
    # 分かれ目のない輪
    for r, c in zip(*np.nonzero(sk & ~seen & ~node)):
        if seen[r, c]:
            continue
        nb = next(nbrs(r, c), None)
        if nb is None:
            continue
        seen[r, c] = True
        p = walk((r, c), nb)
        if len(p) >= min_px:
            lines.append(p)
    return lines


def split_where(path: list[tuple[int, int]], ok) -> list[list[tuple[int, int]]]:
    """線のうち ok(r, c) が成り立つ部分だけを、ひと続きごとに分けて返す。"""
    pieces, cur = [], []
    for r, c in path:
        if ok(r, c):
            cur.append((r, c))
        elif cur:
            pieces.append(cur); cur = []
    if cur:
        pieces.append(cur)
    return pieces


def smooth_labels(labels: np.ndarray, sigma: float) -> np.ndarray:
    """区画の形をならす。各画素を、まわり（ぼかした範囲）でいちばん多い区画にする。0（使わない所）はそのまま。"""
    best = np.full(labels.shape, -1.0)
    out = labels.copy()
    for lab_id in np.unique(labels):
        if lab_id == 0:
            continue
        score = ndi.gaussian_filter((labels == lab_id).astype(np.float32), sigma)
        better = score > best
        out[better] = lab_id
        best[better] = score[better]
    out[labels == 0] = 0
    return out


def simplify(path: list[tuple[int, int]], step: int) -> list[tuple[int, int]]:
    return path[::step] + ([path[-1]] if (len(path) - 1) % step else [])


def to_features(lines, kind: str, z: int, x0: float, y0: float, m_per_px: float, strength=None, step=3):
    feats = []
    for i, p in enumerate(lines):
        pts = simplify(p, step)
        coords = [[round(v, 7) for v in px_to_lonlat(x0 + c + 0.5, y0 + r + 0.5, z)] for r, c in pts]
        length = sum(math.dist(a, b) for a, b in zip(p, p[1:])) * m_per_px
        props = {"種類": KIND_NAMES[kind], "長さ_m": round(length)}
        if strength is not None:
            props["強さ"] = strength[i]
        feats.append({"type": "Feature", "properties": props, "geometry": {"type": "LineString", "coordinates": coords}})
    return feats


# ---------- 尾根・谷（標高から） ----------
D8 = [(-1, -1), (-1, 0), (-1, 1), (0, -1), (0, 1), (1, -1), (1, 0), (1, 1)]


def flow_accumulation(dem: np.ndarray) -> np.ndarray:
    """各マスに、上から何マス分の水が流れ込むか（いちばん急な下りへ流す、D8という方法）。"""
    h, w = dem.shape
    big = np.pad(dem, 1, constant_values=np.inf)
    best = np.zeros((h, w))
    target = np.full((h, w), -1, dtype=np.int64)
    idx = np.arange(h * w).reshape(h, w)
    for dy, dx in D8:
        nb = big[1 + dy:1 + dy + h, 1 + dx:1 + dx + w]
        drop = (dem - nb) / math.hypot(dy, dx)
        better = drop > best
        best[better] = drop[better]
        rr, cc = np.clip(np.arange(h)[:, None] + dy, 0, h - 1), np.clip(np.arange(w)[None, :] + dx, 0, w - 1)
        target[better] = idx[rr, cc][better]
    acc = np.ones(h * w)
    order = np.argsort(dem, axis=None)[::-1]  # 高い所から順に
    tgt = target.ravel()
    for i in order:
        t = tgt[i]
        if t >= 0:
            acc[t] += acc[i]
    return acc.reshape(h, w)


def terrain_lines(d: dict, kinds: set[str], min_area_m2: float, log=print) -> list[dict]:
    grid, z, x0, y0 = d["grid"], d["z"], d["x0"], d["y0"]
    lat = px_to_lonlat(x0 + grid.shape[1] / 2, y0 + grid.shape[0] / 2, z)[1]
    m_per_px = 2 * math.pi * 6378137 / (TILE * 2**z) * math.cos(math.radians(lat))
    valid = ~np.isnan(grid)
    dem = ndi.gaussian_filter(np.where(valid, grid, np.nanmean(grid)), 2.0)
    cells = max(20, min_area_m2 / m_per_px**2)
    # まわり約300m四方の高低差（m）。山なら大きく、田んぼや町はほぼ0
    win = max(3, int(300 / m_per_px))
    relief = ndi.maximum_filter(dem, size=win) - ndi.minimum_filter(dem, size=win)
    near = max(3, int(80 / m_per_px))
    local = ndi.maximum_filter(dem, size=near) - ndi.minimum_filter(dem, size=near)
    feats = []
    for kind in ("valley", "ridge"):
        if kind not in kinds:
            continue
        acc = flow_accumulation(dem if kind == "valley" else -dem)
        mask = (acc >= cells) & ndi.binary_erosion(valid, iterations=3)
        # 20mほどの間隔で並んだ線は、同じ尾根・谷なので1本にまとめる
        gap = max(1, int(round(10 / m_per_px)))
        skel = skeletonize(ndi.binary_closing(ndi.binary_dilation(mask, iterations=gap), iterations=gap))
        lines = trace_lines(skel, min_px=max(8, int(MIN_TERRAIN_M / m_per_px)))
        # 田んぼや町のような平らな所の「尾根・谷」は、わずかな凸凹なので除く（山の中だけ残す）
        lines = [p for p in lines if float(np.mean([relief[r, c] for r, c in p])) >= MIN_RELIEF_M]
        # 山すその田んぼに出た部分は切り落とす（まわり300mには山があっても、すぐ近くは平ら）
        lines = [q for p in lines for q in split_where(p, lambda r, c: local[r, c] >= MIN_LOCAL_M)
                 if len(q) >= max(8, int(MIN_TERRAIN_M / m_per_px))]
        strength = [round(float(np.log10(max(acc[r, c] for r, c in p) * m_per_px**2)), 1) for p in lines]
        f = to_features(lines, kind, z, x0, y0, m_per_px, strength)
        log(f"{KIND_NAMES[kind]}: {len(f)} 本")
        feats += f
    return feats


# ---------- 林相の境目（航空写真から） ----------
def fetch_photo(bbox, z: int = PHOTO_Z, session=None) -> dict:
    w, s, e, n = bbox
    px0, py0 = lonlat_to_px(w, n, z)
    px1, py1 = lonlat_to_px(e, s, z)
    tx0, ty0, tx1, ty1 = int(px0 // TILE), int(py0 // TILE), int(px1 // TILE), int(py1 // TILE)
    count = (tx1 - tx0 + 1) * (ty1 - ty0 + 1)
    if count > MAX_PHOTO_TILES:
        raise ValueError("範囲が広すぎます（航空写真のタイルが多すぎます）。狭めてください。")
    ses = session or requests.Session()
    ses.headers["User-Agent"] = "yamashirube-prototype/0.1 (local test)"
    img = np.zeros(((ty1 - ty0 + 1) * TILE, (tx1 - tx0 + 1) * TILE, 3), dtype=np.uint8)
    got = 0
    for ty in range(ty0, ty1 + 1):
        for tx in range(tx0, tx1 + 1):
            r = ses.get(f"{BASE}/seamlessphoto/{z}/{tx}/{ty}.jpg", timeout=20)
            time.sleep(0.05)
            if r.status_code == 200:
                img[(ty - ty0) * TILE:(ty - ty0 + 1) * TILE, (tx - tx0) * TILE:(tx - tx0 + 1) * TILE] = \
                    np.asarray(Image.open(BytesIO(r.content)).convert("RGB"))
                got += 1
    if not got:
        raise ValueError("航空写真を取得できませんでした。")
    # bbox に切り抜く
    c0, r0 = int(px0 - tx0 * TILE), int(py0 - ty0 * TILE)
    c1, r1 = int(px1 - tx0 * TILE) + 1, int(py1 - ty0 * TILE) + 1
    return {"rgb": img[r0:r1, c0:c1], "z": z, "x0": tx0 * TILE + c0, "y0": ty0 * TILE + r0}


def merge_regions(seg: np.ndarray, feat: np.ndarray, thresh: float) -> np.ndarray:
    """となり合う区画のうち、いちばん似ている組から順に1つにまとめる。
    まとめるたびに平均を計算し直すので、境目をまたいで全部がつながることはない。"""
    import heapq

    n = int(seg.max()) + 1
    flat = seg.ravel()
    counts = np.bincount(flat, minlength=n).astype(np.float64)
    sums = np.stack([np.bincount(flat, weights=feat[..., k].ravel(), minlength=n) for k in range(feat.shape[2])], axis=1)
    adj: dict[int, set[int]] = {i: set() for i in range(n)}
    for a, b in ((seg[:, :-1], seg[:, 1:]), (seg[:-1, :], seg[1:, :])):
        d = (a != b) & (a > 0) & (b > 0)
        for u, v in set(zip(a[d].tolist(), b[d].tolist())):
            adj[u].add(v); adj[v].add(u)
    alive = counts > 0
    alive[0] = False
    ver = np.zeros(n, dtype=np.int64)

    def dist(u, v):
        return float(np.linalg.norm(sums[u] / counts[u] - sums[v] / counts[v]))
    heap = [(dist(u, v), u, v, 0, 0) for u in adj for v in adj[u] if u < v]
    heapq.heapify(heap)
    parent = np.arange(n)
    while heap:
        dd, u, v, vu, vv = heapq.heappop(heap)
        if dd >= thresh:
            break
        if not (alive[u] and alive[v]) or ver[u] != vu or ver[v] != vv:
            continue
        # v を u にまとめる
        sums[u] += sums[v]; counts[u] += counts[v]
        alive[v] = False; parent[v] = u
        ver[u] += 1
        adj[u] |= adj[v]; adj[u].discard(u); adj[u].discard(v)
        for w in adj[v]:
            adj[w].discard(v)
            if w != u:
                adj[w].add(u)
        adj[v] = set()
        for w in adj[u]:
            if alive[w]:
                heapq.heappush(heap, (dist(u, w), min(u, w), max(u, w), ver[min(u, w)], ver[max(u, w)]))

    def root(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    roots = np.array([root(x) for x in range(n)])
    roots[0] = 0
    return roots[seg]


def stand_lines(p: dict, ignore: np.ndarray | None = None, min_area_m2: float = 2000, log=print) -> list[dict]:
    """色ときめ（木の粒のそろい方）が似た所をまとめて区画にし、区画の境目を線にする。"""
    rgb, z, x0, y0 = p["rgb"], p["z"], p["x0"], p["y0"]
    lat = px_to_lonlat(x0 + rgb.shape[1] / 2, y0 + rgb.shape[0] / 2, z)[1]
    m_per_px = 2 * math.pi * 6378137 / (TILE * 2**z) * math.cos(math.radians(lat))
    # 作業用に約2m/画素まで小さくする（速く、細かすぎる模様を無視）
    f = max(1, round(2.0 / m_per_px))
    small = rgb[::f, ::f].astype(np.float64) / 255
    m = m_per_px * f
    lab = color.rgb2lab(small)
    L = lab[..., 0]
    sig = max(1.0, 4 / m)
    tex = np.sqrt(np.maximum(ndi.gaussian_filter(L**2, sig) - ndi.gaussian_filter(L, sig) ** 2, 0))
    feat = np.dstack([ndi.gaussian_filter(lab[..., k], sig) for k in range(3)] + [tex * 1.5])
    if ignore is not None:
        ign = ignore[::f, ::f][:feat.shape[0], :feat.shape[1]]
    else:
        ign = np.zeros(feat.shape[:2], bool)
    n_seg = max(50, int(feat.shape[0] * feat.shape[1] * m * m / (25 * 25)))
    seg = segmentation.slic(feat, n_segments=n_seg, compactness=0.5, channel_axis=-1, start_label=1,
                            mask=~ign if ign.any() else None)
    if ign.any():
        seg[ign] = 0
    merged = merge_regions(seg, feat, thresh=9.0)
    if ign.any():
        merged[ign] = 0
    # 小さすぎる区画はとなりに混ぜる
    min_px = min_area_m2 / (m * m)
    ids, counts = np.unique(merged, return_counts=True)
    small_ids = set(ids[(counts < min_px) & (ids != 0)])
    if small_ids:
        mask_small = np.isin(merged, list(small_ids))
        _, (ri, ci) = ndi.distance_transform_edt(mask_small, return_indices=True)
        merged = merged[ri, ci]
    merged = smooth_labels(merged, STAND_SMOOTH_M / m)
    if ign.any():
        merged[ign] = 0
    edges =segmentation.find_boundaries(merged, mode="inner") & (merged != 0)
    edges &= ~ndi.binary_dilation(ign, iterations=3) if ign.any() else True
    edges[[0, -1], :] = False
    edges[:, [0, -1]] = False
    skel = skeletonize(edges)
    lines = trace_lines(skel, min_px=max(6, int(40 / m)))
    # 境目の両側の色の差（大きいほどはっきりした境目）
    strength = []
    for path in lines:
        r, c = path[len(path) // 2]
        win = merged[max(0, r - 3):r + 4, max(0, c - 3):c + 4]
        labs = [v for v in np.unique(win) if v]
        if len(labs) >= 2:
            a = feat[merged == labs[0]].mean(axis=0)
            b = feat[merged == labs[1]].mean(axis=0)
            strength.append(round(float(np.linalg.norm(a - b)), 1))
        else:
            strength.append(0.0)
    # 森の区画を見分ける（緑が強く、暗めで、きめが粗い）。田畑・町・道どうしの境目は出さない
    rgb_s = small
    exg = ndi.gaussian_filter(2 * rgb_s[..., 1] - rgb_s[..., 0] - rgb_s[..., 2], sig)
    gray = float(np.mean(np.std(rgb_s, axis=2))) < 0.03
    labels_m = np.unique(merged)
    is_forest = {}
    for lab_id in labels_m:
        if lab_id == 0:
            continue
        sel = merged == lab_id
        if gray:  # 白黒の古い写真は色が無いので、暗さときめで見る
            is_forest[lab_id] = bool(feat[..., 0][sel].mean() < 55 and tex[sel].mean() > 3.0)
        else:
            is_forest[lab_id] = bool(exg[sel].mean() > 0.03 and feat[..., 0][sel].mean() < 55 and tex[sel].mean() > 2.0)
    forest = np.isin(merged, [k for k, v in is_forest.items() if v])
    near_forest = ndi.binary_dilation(forest, iterations=3)

    def straight_seam(path) -> bool:
        """写真のつなぎ目（撮影日の違う写真の境）は、真っすぐ東西・南北に走ることが多い"""
        (r0, c0), (r1, c1) = path[0], path[-1]
        span = math.hypot(r1 - r0, c1 - c0)
        if span * m < 100:
            return False
        length = sum(math.dist(a, b) for a, b in zip(path, path[1:]))
        ang = abs(math.degrees(math.atan2(r1 - r0, c1 - c0))) % 90
        return span / max(length, 1) > 0.97 and min(ang, 90 - ang) < 3

    def in_forest(path) -> bool:
        return float(np.mean([near_forest[r, c] for r, c in path])) >= 0.6

    # はっきりした境目（両側の差が大きい）で、ある程度長く、森にかかるものだけ残す
    keep = [i for i, (p_, st) in enumerate(zip(lines, strength))
            if st >= 13.0 and len(p_) * m >= MIN_STAND_M and in_forest(p_) and not straight_seam(p_)]
    lines, strength = [lines[i] for i in keep], [strength[i] for i in keep]
    feats = to_features([[(r * f, c * f) for r, c in p] for p in lines], "stand", z, x0, y0, m_per_px, strength, step=2)
    log(f"林相の境目: {len(feats)} 本（区画 {len(np.unique(merged)) - (1 if 0 in merged else 0)}）")
    return feats


# ---------- まとめ ----------
def make_candidates(bbox, name: str, kinds=("ridge", "valley", "stand"), out: str | Path = "data/candidates",
                    min_area_m2: float = 20000, photo: dict | None = None, ignore=None, log=print) -> dict:
    """候補を作って保存する。photo を渡せば（古い写真など）その写真で林相の境目を探す。"""
    kinds = set(kinds)
    feats = []
    if kinds & {"ridge", "valley"}:
        d = fc_mod.load_dem(tuple(bbox), "auto", log)
        feats += terrain_lines(d, kinds, min_area_m2, log)
    if "stand" in kinds:
        p = photo or fetch_photo(bbox)
        feats += stand_lines(p, ignore, log=log)
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{name}.geojson"
    fc = {"type": "FeatureCollection", "name": name, "bbox": list(bbox),
          "attribution": "国土地理院（標高タイル、全国最新写真（シームレス））を元にヤマシルベが推定",
          "note": "境界の候補です。本当の境界かどうかは、聞き取りと現地で確かめてください。", "features": feats}
    path.write_text(json.dumps(fc, ensure_ascii=False), encoding="utf-8")
    counts = {v: sum(1 for f in feats if f["properties"]["種類"] == v) for v in KIND_NAMES.values()}
    log(f"保存しました: {path}")
    return {"name": name, "path": str(path), "counts": counts}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bbox", required=True, help="西経度,南緯度,東経度,北緯度")
    ap.add_argument("--name", default="sample")
    ap.add_argument("--kinds", default="ridge,valley,stand", help="ridge,valley,stand から選ぶ（カンマ区切り）")
    ap.add_argument("--min-area", type=float, default=20000, help="尾根・谷にする集水面積の下限（m²）。大きいほど太い尾根・谷だけ")
    ap.add_argument("--out", default="data/candidates")
    args = ap.parse_args()
    bbox = tuple(float(v) for v in args.bbox.split(","))
    kinds = [k.strip() for k in args.kinds.split(",") if k.strip()]
    bad = [k for k in kinds if k not in KIND_NAMES]
    if bad:
        ap.error(f"--kinds に使えないものがあります: {bad}")
    try:
        make_candidates(bbox, args.name, kinds, args.out, args.min_area)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
