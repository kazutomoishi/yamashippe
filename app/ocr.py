"""手書きの読み取り（PCの中だけで動く。外には送らない）。

使う部品: RapidOCR（rapidocr_onnxruntime）。初回だけ読み込みに数秒かかる。
  read_refs()   基準点の横に書いた緯度・経度を読む
  read_memos()  境界の書き込み（名前・地番）を読む
読み取った結果は「候補」として欄に入れるだけで、確定するのは人。
"""

from __future__ import annotations

import json
import re
import statistics
import threading
import unicodedata
from pathlib import Path

import cv2
import numpy as np

from app import oldphoto

_engine = None
_lock = threading.Lock()
INSTALL_HINT = "手書きの読み取りの部品が入っていません。ターミナルで pip install rapidocr_onnxruntime を打ってから、サーバーを起動し直してください。"


def engine():
    global _engine
    with _lock:
        if _engine is None:
            try:
                from rapidocr_onnxruntime import RapidOCR
            except ImportError as e:
                raise RuntimeError(INSTALL_HINT) from e
            _engine = RapidOCR()
        return _engine


def available() -> bool:
    try:
        import rapidocr_onnxruntime  # noqa: F401
        return True
    except ImportError:
        return False


def _ink_only(bgr: np.ndarray, kind: str) -> np.ndarray | None:
    """ペンの色だけを黒、ほかを白にした画像（写真の地面や木を消して、字だけにする）。"""
    m = oldphoto.blue_mask(bgr) if kind == "blue" else oldphoto.pen_mask(bgr, None)
    if cv2.countNonZero(m) < 20:
        return None
    m = cv2.dilate(m, np.ones((2, 2), np.uint8))
    out = np.full_like(bgr, 255)
    out[m > 0] = 0
    return out


def _prep(bgr: np.ndarray) -> np.ndarray:
    """小さい字は大きくし、まわりに余白をつける（読み取りやすくなる）。"""
    h, w = bgr.shape[:2]
    if h < 64:
        f = 64 / h
        bgr = cv2.resize(bgr, (int(w * f), 64), interpolation=cv2.INTER_CUBIC)
    return cv2.copyMakeBorder(bgr, 16, 16, 16, 16, cv2.BORDER_CONSTANT, value=(255, 255, 255))


def read_lines(bgr: np.ndarray, kind: str) -> list[tuple[str, float]]:
    """画像の中の文字を、行ごとに（文字, 確からしさ）で返す。字だけにした画像と元の画像の、よい方を使う。"""
    best: list[tuple[str, float]] = []
    best_score = -1.0
    for img in (_ink_only(bgr, kind), bgr):
        if img is None:
            continue
        res, _ = engine()(_prep(img))
        lines = []
        for box, text, score in res or []:
            ys = [p[1] for p in box]
            lines.append((min(ys), unicodedata.normalize("NFKC", str(text)).strip(), float(score)))
        lines.sort()
        lines = [(t, s) for _y, t, s in lines if t]
        score = sum(s * len(t) for t, s in lines)
        if score > best_score:
            best, best_score = lines, score
    return best


# ---------- 緯度・経度 ----------
NUM = re.compile(r"\d+(?:[.,·・]\d+)?")


def _as_coord(token: str, kind: str) -> float | None:
    """「36.6996」「366996」（点が読めなかった）などを、緯度・経度の数値にする。"""
    t = token.replace(",", ".").replace("·", ".").replace("・", ".")
    lo, hi, int_digits = (20, 46, 2) if kind == "lat" else (122, 154, 3)
    try:
        v = float(t)
    except ValueError:
        return None
    if lo <= v <= hi:
        return v
    digits = t.replace(".", "")
    if len(digits) > int_digits + 1 and digits.isdigit():  # 小数点が抜けた
        v = float(digits[:int_digits] + "." + digits[int_digits:])
        if lo <= v <= hi:
            return v
    return None


def parse_latlon(lines: list[tuple[str, float]]) -> dict:
    """読み取った行から、緯度と経度らしい数を探す。度分秒（36°41′45″）も試す。"""
    text = " ".join(t for t, _ in lines)
    out: dict = {"raw": text, "lat": None, "lon": None, "score": round(min([s for _, s in lines] or [0]), 2)}
    # 度分秒
    dms = re.findall(r"(\d{2,3})\s*[°度o]\s*(\d{1,2})\s*['′分]\s*(\d{1,2}(?:\.\d+)?)?", text)
    for d, m, s in dms:
        v = int(d) + int(m) / 60 + (float(s) / 3600 if s else 0)
        if 20 <= v <= 46 and out["lat"] is None:
            out["lat"] = round(v, 6)
        elif 122 <= v <= 154 and out["lon"] is None:
            out["lon"] = round(v, 6)
    for tok in NUM.findall(text):
        if out["lat"] is None and (v := _as_coord(tok, "lat")) is not None:
            out["lat"] = v
        elif out["lon"] is None and (v := _as_coord(tok, "lon")) is not None:
            out["lon"] = v
    return out


def read_refs(pid: str, key: str = "refs") -> list[dict]:
    """基準点（key="stakes" なら杭の▲）の横の書き込みを読む。ほかの点から大きく離れた値は、読み違いとして外す。"""
    meta = oldphoto.load_meta(pid)
    d = oldphoto.photo_dir(pid)
    results = []
    for r in meta.get(key, []):
        crop = r.get("crop")
        if not crop:
            results.append({"n": r["n"], "lat": None, "lon": None, "raw": "", "note": "書き込みが見つかりません"})
            continue
        path = d / Path(crop).name
        img = cv2.imdecode(np.fromfile(str(path), dtype=np.uint8), cv2.IMREAD_COLOR)
        res = parse_latlon(read_lines(img, "blue"))
        results.append({"n": r["n"], **res})
    # 同じ写真の中の点は近いはず。中央から 0.2度（約20km）以上離れたら読み違い
    for key in ("lat", "lon"):
        vals = [x[key] for x in results if x.get(key) is not None]
        if len(vals) >= 3:
            med = statistics.median(vals)
            for x in results:
                if x.get(key) is not None and abs(x[key] - med) > 0.2:
                    x[key] = None
                    x["note"] = "ほかの点から離れすぎているため、読み違いとして外しました"
    for x in results:
        for key in ("lat", "lon"):
            if x.get(key) is not None:
                x[key] = f"{x[key]:.6f}".rstrip("0").rstrip(".")
    return results


# ---------- 名前・地番 ----------
CHIBAN = re.compile(r"\d{1,5}(?:\s*[-‐ー－の]\s*\d{1,4})*")


def split_memo(text: str) -> dict:
    """「石平三郎 2005」のような書き込みを、名前と地番に分ける。"""
    t = unicodedata.normalize("NFKC", text)
    chiban = [m.group(0).replace(" ", "").replace("ー", "-").replace("‐", "-").replace("－", "-")
              for m in CHIBAN.finditer(t)]
    name = CHIBAN.sub(" ", t)
    name = re.sub(r"[\s,、。・:：()（）\[\]番地]+", " ", name).strip()
    return {"owner": name, "chiban": "、".join(chiban)}


def read_memos(boundaries_dir: Path, name: str, number: int) -> dict:
    fc = json.loads((boundaries_dir / f"{name}.geojson").read_text(encoding="utf-8"))
    for f in fc.get("features", []):
        if f["properties"].get("番号") == number:
            memos = f["properties"].get("メモ画像") or []
            break
    else:
        raise FileNotFoundError(f"境界 {number} が見つかりません")
    if isinstance(memos, str):
        memos = json.loads(memos or "[]")
    texts = []
    for m in memos:
        p = boundaries_dir / Path(m).name
        if not p.exists():
            continue
        img = cv2.imdecode(np.fromfile(str(p), dtype=np.uint8), cv2.IMREAD_COLOR)
        lines = read_lines(img, "red")
        texts += [t for t, s in lines if s >= 0.5]
    joined = " ".join(texts)
    return {"raw": joined, **split_memo(joined), "count": len(memos)}
