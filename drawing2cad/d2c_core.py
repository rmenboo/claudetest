"""手書き図面画像 → DXF 変換の計算部分(GUIなしでも動く)。

処理の流れ:
    1. 読込      : 画像(PNG/JPG/TIFF/BMP) または PDF(指定解像度で画像化)
    2. 前処理    : 背景ムラ・シミの除去 → 二値化 → ゴミ除去
    3. 文字認識  : Tesseract OCR で文字を読み、文字部分は線の対象から外す
    4. 線のベクター化 : 細線化 → 線をたどってポリライン化 → 間引き → 水平・垂直補正
    5. DXF出力   : 線(太線/細線で画層分け)・文字・下図画像

コマンドラインからも実行できる:
    python d2c_core.py 入力.tif 出力.dxf --dpi 300 --scale 100
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

Image.MAX_IMAGE_PIXELS = None  # A1・A0 の高解像度スキャンでも読み込めるように上限を外す

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"}

# 画層名と色(AutoCADの色番号)
LAYER_UNDERLAY = "下図"
LAYER_THICK = "線_太"
LAYER_THIN = "線_細"
LAYER_TEXT = "文字"
LAYER_TEXT_CHECK = "文字_要確認"
LAYERS = {
    LAYER_UNDERLAY: 8,     # 灰
    LAYER_THICK: 7,        # 白/黒
    LAYER_THIN: 4,         # 水色
    LAYER_TEXT: 2,         # 黄
    LAYER_TEXT_CHECK: 1,   # 赤(OCRの信頼度が低い文字)
}


# ======================================================================
# 設定値
# ======================================================================
@dataclass
class Params:
    """変換の設定。px は入力画像のピクセル単位。"""

    # --- 読込 ---
    pdf_dpi: int = 300            # PDFを画像化するときの解像度(dpi)
    page: int = 0                 # PDF・マルチページTIFFのページ番号(0始まり)

    # --- 前処理 ---
    color_mode: str = "gray"      # "gray": 通常 / "blueprint": 青焼き(赤チャンネルを使う)
    invert: bool = False          # 白い線・暗い地(白焼き青地など)の場合は True
    bg_kernel: int = 61           # 背景推定の窓の大きさ(px)。線の太さより十分大きく
    threshold: int = 0            # 二値化のしきい値(0=自動:大津の方法)。大きいほど薄い線も拾う
    close_gap: int = 0            # かすれ補修(px)。0=しない。2〜3で途切れた線をつなぐ
    min_area: int = 30            # これより小さい点・シミは除去(px²)
    hole_area: int = 80           # 線の中のこれより小さい穴(かすれ)は埋める(px²)

    # --- 文字認識(OCR) ---
    ocr_enabled: bool = True
    ocr_lang: str = "jpn+eng"
    ocr_min_conf: float = 60.0    # これ未満の信頼度の文字は「文字_要確認」画層へ
    ocr_erase: bool = True        # 文字と判定した部分は線として出力しない
    tesseract_cmd: str = ""       # tesseract.exe の場所(空=自動)

    # --- 線のベクター化 ---
    epsilon: float = 1.5          # 間引きの許容誤差(px)。大きいほど頂点が減り直線的になる
    min_length: float = 10.0      # これより短いヒゲ状の線は除去(px)
    snap_deg: float = 3.0         # 水平・垂直からこの角度(度)以内なら水平・垂直にそろえる。0=しない
    thick_px: float = 5.0         # 線幅がこれ以上なら「線_太」画層(px)。0=区別しない

    # --- 縮尺・出力 ---
    mm_per_px: float = 25.4 / 300 * 100  # 1px が実寸何mmか(既定: 300dpi・縮尺1/100)
    unit: str = "mm"              # DXFの作図単位 "mm" または "m"
    dxf_version: str = "R2010"
    include_underlay: bool = True  # 元画像を下図として貼り付ける


@dataclass
class PolylineItem:
    pts: np.ndarray               # (n, 2) 画像座標 [x, y](px)
    closed: bool = False
    width: float = 0.0            # 線幅の推定値(px)


@dataclass
class TextItem:
    text: str
    x: int                        # 文字の外接矩形(画像座標 px)
    y: int
    w: int
    h: int
    conf: float                   # OCRの信頼度(0〜100)


@dataclass
class Result:
    shape: tuple[int, int]        # (高さ, 幅) px
    norm: np.ndarray              # 背景補正後のグレー画像
    binary: np.ndarray            # 二値画像(線=255)
    polylines: list[PolylineItem] = field(default_factory=list)
    texts: list[TextItem] = field(default_factory=list)
    log: list[str] = field(default_factory=list)


def mm_per_px_from_scale(dpi: float, scale_denominator: float) -> float:
    """スキャン解像度と図面縮尺(1/S の S)から 1px あたりの実寸(mm)を求める。"""
    return 25.4 / dpi * scale_denominator


# ======================================================================
# 1. 読込
# ======================================================================
def load_image(path: str | Path, pdf_dpi: int = 300, page: int = 0) -> tuple[np.ndarray, float | None]:
    """画像またはPDFを読み込み、(RGB画像, 解像度dpi) を返す。dpiが分からなければ None。

    cv2.imread は日本語を含むパスを開けないため、PIL / PyMuPDF で読む。
    """
    p = Path(path)
    if p.suffix.lower() == ".pdf":
        import pymupdf as fitz  # PDFの読込(PyMuPDF)

        with fitz.open(p) as doc:
            if page >= doc.page_count:
                raise ValueError(f"PDFは {doc.page_count} ページしかありません。")
            pix = doc[page].get_pixmap(dpi=pdf_dpi, colorspace=fitz.csRGB, alpha=False)
            buf = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.stride)
            img = buf[:, : pix.width * 3].reshape(pix.height, pix.width, 3).copy()
        return img, float(pdf_dpi)

    if p.suffix.lower() not in IMAGE_EXTS:
        raise ValueError(f"対応していないファイル形式です: {p.suffix}")
    with Image.open(p) as im:
        if page:
            im.seek(page)
        dpi = im.info.get("dpi")
        img = np.array(im.convert("RGB"))
    dpi_val = round(float(dpi[0])) if dpi and dpi[0] and float(dpi[0]) > 1 else None
    return img, dpi_val


# ======================================================================
# 2. 前処理
# ======================================================================
def preprocess(rgb: np.ndarray, p: Params) -> tuple[np.ndarray, np.ndarray]:
    """背景補正したグレー画像と、二値画像(線=255, 背景=0)を返す。"""
    if p.color_mode == "blueprint":
        # 青焼きは「青い線・黄ばんだ紙」。赤チャンネルでは青い線が暗く、黄色い紙が明るくなり差が最大になる
        gray = rgb[:, :, 0].copy()
    else:
        gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    if p.invert:
        gray = 255 - gray

    # --- 背景の推定: 縮小画像で「最大値フィルタ→最小値フィルタ」(クロージング)をかけて線を消す ---
    # 縮小してから処理するのは、A1判などの大きな画像でも数秒で終わらせるため
    f = 4
    small = cv2.resize(gray, (max(1, gray.shape[1] // f), max(1, gray.shape[0] // f)),
                       interpolation=cv2.INTER_AREA)
    k = max(3, (p.bg_kernel // f) | 1)
    bg_small = cv2.morphologyEx(small, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (k, k)))
    bg_small = cv2.GaussianBlur(bg_small, (0, 0), k / 3)
    bg = cv2.resize(bg_small, (gray.shape[1], gray.shape[0]), interpolation=cv2.INTER_LINEAR)

    # 背景で割ると、紙の黄ばみ・影・シミが白(255)にそろう
    norm = np.clip(gray.astype(np.float32) / np.maximum(bg, 1).astype(np.float32) * 255.0, 0, 255).astype(np.uint8)

    # --- 二値化 ---
    if p.threshold > 0:
        t = p.threshold
    else:
        t, _ = cv2.threshold(norm, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    binary = np.where(norm < t, 255, 0).astype(np.uint8)

    # --- かすれ補修(途切れた線をつなぐ) ---
    if p.close_gap > 0:
        kk = p.close_gap * 2 + 1
        binary = cv2.morphologyEx(binary, cv2.MORPH_CLOSE,
                                  cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (kk, kk)))

    # --- 小さな点・シミの除去、線の中の小さな穴(かすれ)埋め ---
    # 穴が残ると細線化したときに線上に小さな輪ができてしまう
    binary = remove_small_components(binary, p.min_area)
    binary = 255 - remove_small_components(255 - binary, p.hole_area)
    return norm, binary


def remove_small_components(binary: np.ndarray, min_area: int) -> np.ndarray:
    if min_area <= 0:
        return binary
    n, labels, stats, _ = cv2.connectedComponentsWithStats(binary, connectivity=8)
    keep = stats[:, cv2.CC_STAT_AREA] >= min_area
    keep[0] = False  # 0番は背景
    return np.where(keep[labels], 255, 0).astype(np.uint8)


# ======================================================================
# 3. 文字認識(OCR)
# ======================================================================
_JUNK_CHARS = set("|-_—―ー一/\\.,'`~:;!()[]{}<>=+*\"“”‘’・ 　lI1")


def run_ocr(norm: np.ndarray, p: Params) -> list[TextItem]:
    """Tesseract で文字を読み、行単位にまとめて返す。"""
    import pytesseract

    if p.tesseract_cmd:
        pytesseract.pytesseract.tesseract_cmd = p.tesseract_cmd
    # --psm 11: 図面のように文字が散らばっている画像向けのモード
    data = pytesseract.image_to_data(norm, lang=p.ocr_lang, config="--psm 11",
                                     output_type=pytesseract.Output.DICT)

    # 単語 → 行 にまとめる(Tesseractは日本語を1文字ずつ返すことが多いため)
    lines: dict[tuple[int, int, int], list[int]] = {}
    for i, word in enumerate(data["text"]):
        if not word or not word.strip() or float(data["conf"][i]) < 0:
            continue
        key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
        lines.setdefault(key, []).append(i)

    items = []
    for idx in lines.values():
        idx.sort(key=lambda i: data["left"][i])
        text = ""
        for i in idx:
            w = data["text"][i].strip()
            # 英数字どうしは空白で区切り、日本語は詰めてつなぐ
            if text and text[-1].isascii() and w[0].isascii():
                text += " "
            text += w
        x0 = min(data["left"][i] for i in idx)
        y0 = min(data["top"][i] for i in idx)
        x1 = max(data["left"][i] + data["width"][i] for i in idx)
        y1 = max(data["top"][i] + data["height"][i] for i in idx)
        conf = float(np.mean([float(data["conf"][i]) for i in idx]))
        # 線の一部を文字と誤認した「ゴミ」を捨てる
        if all(c in _JUNK_CHARS for c in text):
            continue
        if (y1 - y0) < 6 or (x1 - x0) / max(1, y1 - y0) > 40:
            continue
        if conf < 30:  # 信頼度が極端に低いものは、線や汚れを誤読したものがほとんど
            continue
        items.append(TextItem(text, x0, y0, x1 - x0, y1 - y0, conf))
    return items


def erase_text(binary: np.ndarray, texts: list[TextItem], margin: int = 3) -> np.ndarray:
    """文字の矩形内に「すっぽり収まる」まとまりだけを消す。

    矩形内の画素を全部消すと、文字の近くを通る線まで切れてしまうため、
    まとまり(連結成分)単位で判定している。
    """
    if not texts:
        return binary
    n, labels, stats, _ = cv2.connectedComponentsWithStats(binary, connectivity=8)
    x0 = stats[:, cv2.CC_STAT_LEFT]
    y0 = stats[:, cv2.CC_STAT_TOP]
    x1 = x0 + stats[:, cv2.CC_STAT_WIDTH]
    y1 = y0 + stats[:, cv2.CC_STAT_HEIGHT]
    erase = np.zeros(n, bool)
    for t in texts:
        inside = ((x0 >= t.x - margin) & (y0 >= t.y - margin)
                  & (x1 <= t.x + t.w + margin) & (y1 <= t.y + t.h + margin))
        erase |= inside
    erase[0] = False
    out = binary.copy()
    out[erase[labels]] = 0
    return out


# ======================================================================
# 4. 線のベクター化
# ======================================================================
_OFFS = [(-1, -1), (-1, 0), (-1, 1), (0, -1), (0, 1), (1, -1), (1, 0), (1, 1)]


def _skeleton_graph(sk: np.ndarray):
    """細線画像の各画素について、隣の画素番号(8方向、無ければ-1)を求める。"""
    H, W = sk.shape
    ys, xs = np.nonzero(sk)
    lin = ys.astype(np.int64) * W + xs  # 行優先なので昇順に並んでいる
    N = len(lin)
    nbr = np.full((N, 8), -1, np.int64)
    if N == 0:
        return ys, xs, nbr
    for k, (dy, dx) in enumerate(_OFFS):
        ny, nx = ys + dy, xs + dx
        ok = (ny >= 0) & (ny < H) & (nx >= 0) & (nx < W)
        q = ny.astype(np.int64) * W + nx
        idx = np.clip(np.searchsorted(lin, q), 0, N - 1)
        hit = ok & (lin[idx] == q)
        nbr[hit, k] = idx[hit]
    # 斜めのつながりは、縦横の画素を経由してもつながる場合は除く
    # (階段状の角が「分岐点」と誤判定されるのを防ぐ)
    k_of = {o: k for k, o in enumerate(_OFFS)}
    for k, (dy, dx) in enumerate(_OFFS):
        if dy != 0 and dx != 0:
            via = (nbr[:, k_of[(dy, 0)]] >= 0) | (nbr[:, k_of[(0, dx)]] >= 0)
            nbr[via, k] = -1
    return ys, xs, nbr


def trace_skeleton(binary: np.ndarray) -> list[tuple[list[int], bool, tuple, tuple]]:
    """細線化して線をたどり、(画素番号の列, 閉じているか, 始点キー, 終点キー) のリストを返す。

    端点・分岐点を「節点」とし、節点から節点までを1本の線とする。
    隣り合う分岐点の画素は1つの分岐点にまとめる(キーが同じになる)。
    """
    from skimage.morphology import skeletonize

    sk = skeletonize(binary > 0)
    ys, xs, nbr = _skeleton_graph(sk)
    N = len(ys)
    nb = [[j for j in row if j >= 0] for row in nbr.tolist()]
    deg = np.array([len(r) for r in nb], dtype=np.int64)
    is_node = deg != 2

    # --- 隣り合う分岐点(次数3以上)をグループにまとめる ---
    cluster = np.full(N, -1, np.int64)
    cid = 0
    for i in np.nonzero(deg >= 3)[0]:
        if cluster[i] >= 0:
            continue
        stack = [i]
        cluster[i] = cid
        while stack:
            a = stack.pop()
            for b in nb[a]:
                if deg[b] >= 3 and cluster[b] < 0:
                    cluster[b] = cid
                    stack.append(b)
        cid += 1

    def key(i):  # 節点の識別キー(分岐点グループ or 端点の画素)
        return ("c", int(cluster[i])) if cluster[i] >= 0 else ("p", int(i))

    paths = []
    visited = np.zeros(N, bool)
    for n in np.nonzero(is_node)[0]:
        for m in nb[n]:
            if is_node[m]:
                # 節点どうしが直接隣接。同じ分岐点グループ内なら線にしない
                if n < m and key(n) != key(m):
                    paths.append(([n, m], False, key(n), key(m)))
                continue
            if visited[m]:
                continue
            path = [n, m]
            visited[m] = True
            prev, cur = n, m
            while True:
                nxt = nb[cur][0] if nb[cur][0] != prev else nb[cur][1]
                path.append(nxt)
                if is_node[nxt] or visited[nxt]:
                    break
                visited[nxt] = True
                prev, cur = cur, nxt
            paths.append((path, False, key(path[0]), key(path[-1])))

    # --- 分岐の無い輪(円など)---
    for s in np.nonzero(~is_node & ~visited)[0]:
        if visited[s]:
            continue
        path = [s]
        visited[s] = True
        prev, cur = -1, s
        while True:
            cand = [j for j in nb[cur] if j != prev and not visited[j]]
            if not cand:
                break
            prev, cur = cur, cand[0]
            visited[cur] = True
            path.append(cur)
        path.append(s)
        paths.append((path, True, None, None))

    # 画素番号 → 座標へ。分岐点グループの端はグループの重心に置く
    cl_xy = {}
    if cid:
        idx = np.nonzero(cluster >= 0)[0]
        for c in range(cid):
            sel = idx[cluster[idx] == c]
            cl_xy[c] = (float(xs[sel].mean()), float(ys[sel].mean()))
    out = []
    for path, closed, k0, k1 in paths:
        pts = np.stack([xs[path], ys[path]], axis=1).astype(np.float64)
        if k0 and k0[0] == "c":
            pts[0] = cl_xy[k0[1]]
        if k1 and k1[0] == "c":
            pts[-1] = cl_xy[k1[1]]
        out.append((pts, closed, k0, k1, deg[path[0]], deg[path[-1]]))
    return out


def _path_length(pts: np.ndarray) -> float:
    return float(np.sum(np.hypot(*np.diff(pts, axis=0).T))) if len(pts) > 1 else 0.0


def vectorize(binary: np.ndarray, p: Params) -> list[PolylineItem]:
    """二値画像を線(ポリライン)の集まりに変換する。"""
    traced = trace_skeleton(binary)
    dist = cv2.distanceTransform(binary, cv2.DIST_L2, 3)  # 線の中心から縁までの距離 → 線幅の推定に使う

    # --- ヒゲ(片方が行き止まりの短い線)や小さな輪を除去 ---
    raw = []
    for pts, closed, k0, k1, d0, d1 in traced:
        if _path_length(pts) < p.min_length and (closed or d0 <= 1 or d1 <= 1):
            continue
        raw.append((pts, closed, k0, k1))

    # --- 同じ2点を結ぶ短い線が複数ある場合(かすれで線が2股に割れた所)は1本だけ残す ---
    raw = _drop_split_branches(raw, p.min_length * 3)

    # --- ヒゲを除いた結果、2本だけが接する点になったら1本につなぐ ---
    chains = _join_chains(raw)

    items: list[PolylineItem] = []
    ends: dict[tuple, list[tuple[int, int]]] = {}  # 節点キー → [(線番号, 0=始点/-1=終点)]
    for pts, closed, k0, k1 in chains:
        iy = np.clip(pts[:, 1].round().astype(int), 0, binary.shape[0] - 1)
        ix = np.clip(pts[:, 0].round().astype(int), 0, binary.shape[1] - 1)
        width = float(np.median(dist[iy, ix])) * 2.0

        # 頂点の間引き(Douglas-Peucker法)
        if closed:
            body = pts[:-1] if np.allclose(pts[0], pts[-1]) else pts
            ap = cv2.approxPolyDP(body.astype(np.float32).reshape(-1, 1, 2), p.epsilon, True)
        else:
            ap = cv2.approxPolyDP(pts.astype(np.float32).reshape(-1, 1, 2), p.epsilon, False)
        sp = ap.reshape(-1, 2).astype(np.float64)
        if not closed:
            sp[0], sp[-1] = pts[0], pts[-1]  # 端点は他の線とつながる位置なので動かさない
        if len(sp) < 2 or (closed and len(sp) < 3):
            continue
        n = len(items)
        items.append(PolylineItem(sp, closed, width))
        if not closed:
            ends.setdefault(k0, []).append((n, 0))
            ends.setdefault(k1, []).append((n, -1))

    if p.snap_deg > 0:
        _snap_hv(items, ends, p.snap_deg)
    return items


def _drop_split_branches(raw: list, max_len: float) -> list:
    groups: dict[frozenset, list[int]] = {}
    for i, (pts, closed, k0, k1) in enumerate(raw):
        if not closed and k0 != k1:
            groups.setdefault(frozenset((k0, k1)), []).append(i)
    drop = set()
    for idx in groups.values():
        if len(idx) < 2:
            continue
        lens = {i: _path_length(raw[i][0]) for i in idx}
        if max(lens.values()) <= max_len:
            keep = min(idx, key=lens.get)
            drop.update(i for i in idx if i != keep)
    return [r for i, r in enumerate(raw) if i not in drop]


def _join_chains(raw: list) -> list:
    """端点を共有する線が「ちょうど2本」の点で、線どうしをつないで長いポリラインにする。"""
    at: dict[tuple, list[tuple[int, int]]] = {}
    for i, (pts, closed, k0, k1) in enumerate(raw):
        if not closed:
            at.setdefault(k0, []).append((i, 0))
            at.setdefault(k1, []).append((i, 1))

    def partner(key, i, e):
        lst = at.get(key, [])
        if len(lst) != 2:
            return None
        j, ej = lst[0] if lst[1] == (i, e) else lst[1]
        return None if j == i else (j, ej)

    used = [False] * len(raw)
    out = []
    for i, (pts, closed, k0, k1) in enumerate(raw):
        if used[i]:
            continue
        used[i] = True
        if closed:
            out.append((pts, True, None, None))
            continue
        seq = [pts]
        # 終点側へ延ばす
        ci, ce, key = i, 1, k1
        while (pt := partner(key, ci, ce)) and not used[pt[0]]:
            j, ej = pt
            used[j] = True
            q = raw[j][0] if ej == 0 else raw[j][0][::-1]
            seq.append(q[1:])
            ci, ce = j, 1 - ej
            key = raw[j][3] if ej == 0 else raw[j][2]
        end_key = key
        # 始点側へ延ばす
        ci, ce, key = i, 0, k0
        while (pt := partner(key, ci, ce)) and not used[pt[0]]:
            j, ej = pt
            used[j] = True
            q = raw[j][0] if ej == 1 else raw[j][0][::-1]
            seq.insert(0, q[:-1])
            ci, ce = j, 1 - ej
            key = raw[j][2] if ej == 1 else raw[j][3]
        start_key = key
        merged = np.concatenate(seq, axis=0)
        closed_loop = start_key == end_key and len(at.get(start_key, [])) == 2
        out.append((merged, closed_loop, start_key, end_key))
    return out


def _snap_hv(items: list[PolylineItem], ends: dict, tol_deg: float) -> None:
    """ほぼ水平・垂直な区間を水平・垂直にそろえる(構造図向け)。

    そろえた後、同じ節点につながる線の端点を1点に合わせ直して、つながりを保つ。
    """
    fixed = []  # 各線の各頂点について (x固定, y固定)
    for it in items:
        pts = it.pts
        fx = np.zeros(len(pts), bool)
        fy = np.zeros(len(pts), bool)
        nseg = len(pts) if it.closed else len(pts) - 1
        for i in range(nseg):
            j = (i + 1) % len(pts)
            dx, dy = pts[j] - pts[i]
            ang = math.degrees(math.atan2(abs(dy), abs(dx)))
            if ang <= tol_deg:          # ほぼ水平 → y をそろえる
                y = pts[j, 1] if fy[j] else (pts[i, 1] if fy[i] else (pts[i, 1] + pts[j, 1]) / 2)
                pts[i, 1] = pts[j, 1] = y
                fy[i] = fy[j] = True
            elif ang >= 90 - tol_deg:   # ほぼ垂直 → x をそろえる
                x = pts[j, 0] if fx[j] else (pts[i, 0] if fx[i] else (pts[i, 0] + pts[j, 0]) / 2)
                pts[i, 0] = pts[j, 0] = x
                fx[i] = fx[j] = True
        fixed.append((fx, fy))

    # 節点ごとに端点を1点にまとめる(水平・垂直にそろえた座標を優先)
    for lst in ends.values():
        if len(lst) < 2:
            continue
        xs_f = [items[n].pts[e, 0] for n, e in lst if fixed[n][0][e]]
        ys_f = [items[n].pts[e, 1] for n, e in lst if fixed[n][1][e]]
        x = np.mean(xs_f) if xs_f else np.mean([items[n].pts[e, 0] for n, e in lst])
        y = np.mean(ys_f) if ys_f else np.mean([items[n].pts[e, 1] for n, e in lst])
        for n, e in lst:
            items[n].pts[e] = (x, y)


# ======================================================================
# まとめて実行
# ======================================================================
def convert(rgb: np.ndarray, p: Params, progress=None) -> Result:
    """前処理 → OCR → ベクター化 を順に実行する。progress(文字列) で進み具合を通知。"""
    def say(msg):
        if progress:
            progress(msg)

    say("前処理中…")
    norm, binary = preprocess(rgb, p)
    res = Result(shape=binary.shape, norm=norm, binary=binary)

    if p.ocr_enabled:
        say("文字認識中…(大きな図面は時間がかかります)")
        try:
            res.texts = run_ocr(norm, p)
            n_low = sum(t.conf < p.ocr_min_conf for t in res.texts)
            res.log.append(f"文字: {len(res.texts)} 件(うち要確認 {n_low} 件)")
            if p.ocr_erase:
                binary = erase_text(binary, res.texts)
                res.binary = binary
        except Exception as e:  # Tesseract未インストールなど。線の変換は続ける
            res.log.append(f"文字認識をスキップしました: {e}")

    say("線のベクター化中…")
    res.polylines = vectorize(binary, p)
    widths = [pl.width for pl in res.polylines]
    n_thick = sum(w >= p.thick_px for w in widths) if p.thick_px > 0 else 0
    res.log.append(f"線: {len(res.polylines)} 本(太線 {n_thick} / 細線 {len(widths) - n_thick})")
    if widths:
        res.log.append(f"線幅の目安: 中央値 {np.median(widths):.1f} px、"
                       f"上位10% {np.percentile(widths, 90):.1f} px(太線判定の参考に)")
    say("完了")
    return res


# ======================================================================
# 5. DXF出力
# ======================================================================
def write_dxf(res: Result, out_path: str | Path, p: Params, underlay_path: str | Path | None = None) -> None:
    """変換結果を DXF に保存する。座標は画像の左下を原点(0,0)とする。"""
    import ezdxf
    from ezdxf import units

    s = p.mm_per_px / (1000.0 if p.unit == "m" else 1.0)  # 1px あたりの作図単位
    H, W = res.shape

    def tr(x, y):  # 画像座標(下向きy) → CAD座標(上向きY)
        return (x * s, (H - y) * s)

    doc = ezdxf.new(p.dxf_version, setup=True)
    doc.units = units.M if p.unit == "m" else units.MM
    for name, color in LAYERS.items():
        doc.layers.add(name, color=color)
    if "JP" not in doc.styles:
        doc.styles.add("JP", font="msgothic.ttc")  # 日本語が表示できる字体(MSゴシック)
    msp = doc.modelspace()

    # --- 下図(元画像) ---
    if underlay_path and p.include_underlay and p.dxf_version != "R12":
        img_def = doc.add_image_def(filename=str(Path(underlay_path).resolve()), size_in_pixel=(W, H))
        msp.add_image(img_def, insert=(0, 0), size_in_units=(W * s, H * s),
                      dxfattribs={"layer": LAYER_UNDERLAY})

    # --- 線 ---
    for pl in res.polylines:
        layer = LAYER_THICK if (p.thick_px > 0 and pl.width >= p.thick_px) else LAYER_THIN
        pts = [tr(x, y) for x, y in pl.pts]
        if len(pts) == 2 and not pl.closed:
            msp.add_line(pts[0], pts[1], dxfattribs={"layer": layer})
        elif p.dxf_version == "R12":
            msp.add_polyline2d(pts, close=pl.closed, dxfattribs={"layer": layer})
        else:
            msp.add_lwpolyline(pts, close=pl.closed, dxfattribs={"layer": layer})

    # --- 文字 ---
    for t in res.texts:
        layer = LAYER_TEXT if t.conf >= p.ocr_min_conf else LAYER_TEXT_CHECK
        msp.add_text(t.text, height=t.h * s * 0.8,
                     dxfattribs={"layer": layer, "style": "JP", "insert": tr(t.x, t.y + t.h)})

    doc.saveas(str(out_path))


def save_png(img: np.ndarray, path: str | Path) -> None:
    """日本語を含むパスにも PNG を保存できるようにする(cv2.imwrite は日本語パス不可)。"""
    ok, buf = cv2.imencode(".png", img)
    if not ok:
        raise IOError("PNGの作成に失敗しました。")
    buf.tofile(str(path))


# ======================================================================
# プレビュー画像
# ======================================================================
def render_preview(res: Result, p: Params, max_side: int = 4000, show_text: bool = True) -> tuple[np.ndarray, float]:
    """背景補正画像の上に変換結果を重ねた RGB 画像と、縮小倍率を返す。"""
    H, W = res.shape
    f = min(1.0, max_side / max(H, W))
    base = cv2.resize(res.norm, (max(1, int(W * f)), max(1, int(H * f))), interpolation=cv2.INTER_AREA)
    base = (base.astype(np.float32) * 0.35 + 255 * 0.65).astype(np.uint8)  # 下図は薄く
    img = cv2.cvtColor(base, cv2.COLOR_GRAY2RGB)
    for pl in res.polylines:
        pts = (pl.pts * f).round().astype(np.int32).reshape(-1, 1, 2)
        color = (220, 0, 0) if (p.thick_px > 0 and pl.width >= p.thick_px) else (0, 90, 220)
        cv2.polylines(img, [pts], pl.closed, color, 1, cv2.LINE_AA)
    if show_text:
        for t in res.texts:
            p0 = (int(t.x * f), int(t.y * f))
            p1 = (int((t.x + t.w) * f), int((t.y + t.h) * f))
            cv2.rectangle(img, p0, p1, (0, 160, 0) if t.conf >= p.ocr_min_conf else (230, 120, 0), 1)
    return img, f


# ======================================================================
# コマンドライン実行
# ======================================================================
def main(argv=None):
    import argparse

    ap = argparse.ArgumentParser(description="手書き図面画像を DXF に変換する")
    ap.add_argument("input", help="画像(PNG/JPG/TIFF) または PDF")
    ap.add_argument("output", help="出力する DXF")
    ap.add_argument("--dpi", type=float, help="スキャン解像度(画像に記録があれば省略可)")
    ap.add_argument("--scale", type=float, default=100, help="図面縮尺 1/S の S(既定 100)")
    ap.add_argument("--blueprint", action="store_true", help="青焼き図面")
    ap.add_argument("--invert", action="store_true", help="白線・暗い地の図面")
    ap.add_argument("--no-ocr", action="store_true", help="文字認識をしない")
    ap.add_argument("--no-snap", action="store_true", help="水平・垂直補正をしない(平面図・曲線の多い図)")
    ap.add_argument("--unit", choices=["mm", "m"], default="mm")
    a = ap.parse_args(argv)

    p = Params(color_mode="blueprint" if a.blueprint else "gray", invert=a.invert,
               ocr_enabled=not a.no_ocr, snap_deg=0 if a.no_snap else 3.0, unit=a.unit)
    rgb, dpi = load_image(a.input, p.pdf_dpi)
    dpi = a.dpi or dpi
    if not dpi:
        ap.error("画像に解像度の記録がありません。--dpi を指定してください。")
    p.mm_per_px = mm_per_px_from_scale(dpi, a.scale)
    res = convert(rgb, p, progress=print)
    out = Path(a.output)
    underlay = out.with_name(out.stem + "_下図.png")
    save_png(res.norm, underlay)
    write_dxf(res, out, p, underlay)
    print("\n".join(res.log))
    print(f"保存しました: {out}")


if __name__ == "__main__":
    main()
