"""ダウンロードフォルダ整理ツール(処理部分)

使い方(コマンドライン):
  python organizer.py フォルダ          … 整理案を表示するだけ(ファイルは動かさない)
  python organizer.py フォルダ --run    … 実際に移動する
  python organizer.py フォルダ --undo   … 直前の整理を元に戻す
"""
import argparse
import hashlib
import json
import os
import re
import sys
import tarfile
import time
import unicodedata
import zipfile
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

# ===== 分け方の初期設定 =====
# 画面の「分類の設定」で変更した内容は settings.json に保存され、そちらが優先される。
DEFAULT_CATEGORIES = {        # "フォルダ名": "拡張子を空白区切り"
    "PDF": "pdf",
    "Word・文書": "doc docx docm dotx rtf odt txt md jtd jtdc xdw xbd",
    "Excel・CSV": "xls xlsx xlsm xlsb xltx xltm ods csv tsv",
    "PowerPoint": "ppt pptx pptm ppsx potx odp",
    "CAD": "dwg dxf dwf dwt jww jwc sfc sfz p21 p2z bfo",
    "GIS・測量": "shp shx dbf prj cpg sbn sbx qpj shp.xml geojson gpkg kml kmz "
                 "gml tif tiff tfw las laz sim simz",
    "画像": "jpg jpeg png gif bmp webp heic svg ico",
    "動画・音声": "mp4 mov avi wmv mkv webm mp3 wav m4a flac",
    "プログラム": "exe msi msix dll bat cmd ps1 vbs py js jar bas cls frm",
    "Web・データ": "html htm mht mhtml json xml yaml yml sql db sqlite",
}
# PDFの種類分け。"フォルダ名": "手がかりの言葉を空白区切り"
DEFAULT_PDF_WORDS = {
    "基準類": "設計基準 基準書 技術書 指針 示方書 手引き 仕様書 ガイドライン 運用と解説 "
              "標準設計 農林水産省 国土交通省",
    "カタログ": "カタログ catalog 製品 型番 品番 型式 価格 お問い合わせ ラインナップ 特長",
    "技術資料": "技術資料 試験結果 施工要領 論文 報告書 研究 実験 考察",
}
DEFAULT_INSTALLER_DAYS = 90   # この日数を過ぎたインストーラを削除候補にする(0なら期限なし)

PDF_REVIEW = "要確認"         # 種類を決めきれないPDFの行き先(PDFフォルダの中)
PDF_PAGES = 3                 # 先頭から何ページ読むか
# 言葉が見つかった場所ごとの点数。題名に近い場所ほど高くする
POINT_NAME, POINT_PAGE1, POINT_REST = 3, 2, 1
PDF_MIN_POINT = 3             # 1位がこの点数以上で、
PDF_MIN_GAP = 2               # 2位とこれだけ差があれば自動で決める

TRASH = "_削除候補"
DUPLICATE = f"{TRASH}/ダブり"
OLD_INSTALLER = f"{TRASH}/古いインストーラ"
INSTALLER_EXTS = {"exe", "msi", "msix"}
# シェープファイル等の付属ファイルは、別の図形でも中身が同じになることがある
# (例: 座標系のprj)。消すと図形が開けなくなるため、ダブり判定から外す。
NO_DUPLICATE_EXTS = {"shp", "shx", "dbf", "prj", "cpg", "sbn", "sbx", "qpj", "shp.xml", "tfw"}

OTHER = "その他"
ARCHIVE = "圧縮ファイル"
MIXED = f"{ARCHIVE}/混在"          # 中身が複数種類の圧縮ファイルの行き先
UNKNOWN = f"{ARCHIVE}/中身未確認"  # 中身を確認できない圧縮ファイルの行き先
MAJORITY = 0.7               # 中身の7割以上が同じ種類なら、その種類とみなす

ARCHIVE_EXTS = {"zip", "7z", "rar", "lzh", "cab", "gz", "bz2", "xz",
                "tar", "tgz", "tbz2", "txz", "tar.gz", "tar.bz2", "tar.xz"}
TAR_EXTS = {"tar", "tgz", "tbz2", "txz", "tar.gz", "tar.bz2", "tar.xz"}
SKIP_EXTS = {"crdownload", "part", "partial", "download", "tmp"}  # ダウンロード途中
SKIP_NAMES = {"desktop.ini", "thumbs.db"}
RUNNABLE_EXTS = {"exe", "msi", "bat", "cmd", "ps1", "vbs", "js", "scr"}
# 拡張子が2つつながったもの(1つの拡張子として扱う)
DOUBLE_EXTS = ("tar.gz", "tar.bz2", "tar.xz", "shp.xml")

LOG_DIR = "_整理履歴"

SETTINGS_FILE = Path(__file__).with_name("settings.json")


@dataclass
class Item:
    """ファイル1つ分の整理案"""
    src: Path                 # 今の場所
    dst: Path                 # 移動先
    category: str             # 分類=フォルダ名(例: "PDF")
    note: str = ""            # 圧縮ファイルの中身の要約や注意
    contents: list[str] = field(default_factory=list)  # 圧縮ファイルの中身、PDFの判定理由


@dataclass
class Settings:
    """分け方の設定"""
    folders: dict[str, list[str]]       # フォルダ名 → 拡張子
    pdf_words: dict[str, list[str]]     # PDFの種類 → 手がかりの言葉(空ならPDFを細分しない)
    installer_days: int                 # インストーラの期限(日)。0なら期限なし


def split_name(name: str) -> tuple[str, str]:
    """ファイル名を(本体, 拡張子)に分ける。拡張子は小文字・ピリオドなし。"""
    for ext in DOUBLE_EXTS:
        if name.lower().endswith("." + ext):
            return name[:-len(ext) - 1], ext
    p = Path(name)
    return p.stem, p.suffix[1:].lower()


# ===== 分類の設定 =====
def check_folder(folder: str, used: set[str]) -> None:
    """フォルダ名として使えるか確認する。使えなければ ValueError を出す。"""
    if (re.search(r'[\\/:*?"<>|\x00-\x1f]', folder) or folder.endswith(".")
            or folder.startswith(".") or folder in (LOG_DIR, TRASH)
            or re.fullmatch(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?", folder)):
        raise ValueError(f"フォルダ名に使えません: {folder}")
    if folder.lower() in used:
        raise ValueError(f"フォルダ名が重複しています: {folder}")
    used.add(folder.lower())


def parse_rows(rows, clean, check=lambda folder, word: None) -> dict[str, list[str]]:
    """(フォルダ名, 言葉の文字列)の並びを {フォルダ名: [言葉]} にする。

    clean: 言葉1つの書き方をそろえる関数 / check: 言葉1つを確認する関数
    同じ言葉が2つのフォルダにあるなど、間違いがあれば ValueError を出す。
    """
    result: dict[str, list[str]] = {}
    owner: dict[str, str] = {}      # 言葉 → 登録済みのフォルダ名(重複の確認用)
    used: set[str] = set()
    for folder, text in rows:
        folder = folder.strip()
        if not folder and not text.strip():
            continue                # 空の行は無視
        if not folder:
            raise ValueError(f"フォルダ名が空です(内容: {text})")
        check_folder(folder, used)
        result[folder] = []
        # 全角の英数字・記号は半角にそろえてから、空白や読点で区切る
        for word in re.split(r"[\s,、;]+", unicodedata.normalize("NFKC", text).lower()):
            word = clean(word)
            if not word or owner.get(word) == folder:
                continue
            check(folder, word)
            if word in owner:
                raise ValueError(f"「{word}」が「{owner[word]}」と「{folder}」の両方にあります")
            owner[word] = folder
            result[folder].append(word)
    return result


def parse_folders(rows) -> dict[str, list[str]]:
    """拡張子の表。「pdf」「.PDF」「pdf, docx」など、どの書き方でも受け付ける。"""
    def check(folder, ext):
        if ext in ARCHIVE_EXTS:
            raise ValueError(f"{ext} は圧縮ファイルなので、中身で自動的に分類します。"
                             f"「{folder}」から外してください")
        if ext in SKIP_EXTS:
            raise ValueError(f"{ext} はダウンロード途中のファイルなので、登録できません")
        if "." in ext and ext not in DOUBLE_EXTS:
            raise ValueError(f"拡張子に「.」は使えません: {ext}")
    return parse_rows(rows, lambda w: w.lstrip("*").lstrip("."), check)


def parse_pdf_words(rows) -> dict[str, list[str]]:
    """PDFの種類と、手がかりの言葉の表"""
    result = parse_rows(rows, lambda w: w)
    if PDF_REVIEW in result:
        raise ValueError(f"「{PDF_REVIEW}」は決めきれないPDFの行き先なので、登録できません")
    return result


def parse_days(text) -> int:
    text = unicodedata.normalize("NFKC", str(text)).strip()
    if not re.fullmatch(r"[0-9]{1,5}", text):
        raise ValueError(f"インストーラの期限は0以上の整数(日)で入力してください: {text}")
    return int(text)


def default_settings() -> Settings:
    return Settings(parse_folders(DEFAULT_CATEGORIES.items()),
                    parse_pdf_words(DEFAULT_PDF_WORDS.items()), DEFAULT_INSTALLER_DAYS)


def load_settings() -> Settings:
    """settings.jsonを読む。なければ初期設定を返す。"""
    settings = default_settings()
    if not SETTINGS_FILE.exists():
        return settings
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8-sig"))
        if not isinstance(data.get("folders"), dict):
            data = {"folders": data}        # 前の版の形式(拡張子の表だけ)
        settings.folders = parse_folders((k, " ".join(v)) for k, v in data["folders"].items())
        if "pdf_words" in data:
            settings.pdf_words = parse_pdf_words(
                (k, " ".join(v)) for k, v in data["pdf_words"].items())
        if "installer_days" in data:
            settings.installer_days = parse_days(data["installer_days"])
        return settings
    except (ValueError, AttributeError, TypeError) as e:
        raise ValueError(f"{SETTINGS_FILE.name} の内容に誤りがあります。{e}") from None


def save_settings(settings: Settings) -> None:
    SETTINGS_FILE.write_text(json.dumps(asdict(settings), ensure_ascii=False, indent=2),
                             encoding="utf-8")


def category_of(name: str, ext_map: dict[str, str]) -> str:
    """拡張子から行き先のフォルダ名を決める。"""
    ext = split_name(name)[1]
    if ext in ARCHIVE_EXTS:
        return ARCHIVE
    return ext_map.get(ext, OTHER)


# ===== 圧縮ファイルの中身の確認(展開はせず、一覧だけを読む) =====
def list_archive(path: Path) -> tuple[list[str], bool]:
    """(中のファイル名一覧, パスワード付きか)を返す。読めないときは例外を出す。"""
    ext = split_name(path.name)[1]
    if ext == "zip":
        with zipfile.ZipFile(path) as z:
            infos = [i for i in z.infolist() if not i.is_dir()]
            return [zip_name(i) for i in infos], any(i.flag_bits & 0x1 for i in infos)
    if ext in TAR_EXTS:
        with tarfile.open(path) as t:
            return [m.name for m in t if not m.isdir()], False
    if ext in {"gz", "bz2", "xz"}:
        return [split_name(path.name)[0]], False   # 1ファイルだけを圧縮した形式
    if ext == "7z":
        try:
            import py7zr
        except ImportError:
            raise RuntimeError("7zを読むには pip install py7zr が必要") from None
        with py7zr.SevenZipFile(path) as z:
            return [f.filename for f in z.list() if not f.is_directory], z.needs_password()
    if ext == "rar":
        try:
            import rarfile
        except ImportError:
            raise RuntimeError("rarを読むには pip install rarfile が必要") from None
        with rarfile.RarFile(path) as r:
            return [i.filename for i in r.infolist() if not i.is_dir()], r.needs_password()
    raise RuntimeError(f"{ext}形式は中身の確認に未対応")


def zip_name(info: zipfile.ZipInfo) -> str:
    """Windowsで作ったzipの日本語ファイル名の文字化けを直す。"""
    if info.flag_bits & 0x800:      # UTF-8と明記されている
        return info.filename
    try:
        return info.orig_filename.encode("cp437").decode("cp932")
    except UnicodeError:
        return info.filename


def classify_archive(path: Path, ext_map: dict[str, str]) -> tuple[str, str, list[str]]:
    """圧縮ファイルの(行き先のフォルダ, 中身の要約, 中身の一覧)を返す。"""
    try:
        names, locked = list_archive(path)
    except Exception as e:   # 壊れ方は様々なので、まとめて「未確認」として扱う
        reason = str(e) if isinstance(e, RuntimeError) else "壊れているか、パスワード等で読めない"
        return UNKNOWN, reason, []

    # Macが自動で入れる管理用ファイルなどは数えない
    names = [n for n in names if "__MACOSX/" not in n
             and Path(n).name.lower() not in SKIP_NAMES | {".ds_store"}]
    if not names:
        # 7z/rarはファイル名ごと暗号化されていることがある
        return UNKNOWN, "パスワード付きで一覧を読めない" if locked else "中身が空", []

    counts = Counter(category_of(n, ext_map) for n in names)
    top, n_top = counts.most_common(1)[0]
    if n_top / len(names) < MAJORITY:
        dest = MIXED
    elif top == ARCHIVE:            # 圧縮ファイルの中がまた圧縮ファイル(その中までは見ない)
        dest = UNKNOWN
    else:
        dest = top

    note = "、".join(f"{c} {n}件" for c, n in counts.most_common())
    if locked:
        note += " / パスワード付き"
    if any(split_name(n)[1] in RUNNABLE_EXTS for n in names):
        note += " / 実行ファイルあり"
    return dest, note, names


# ===== PDFの種類分け =====
def read_pdf(path: Path) -> list[str]:
    """先頭の数ページの文字をページごとに返す。読めないときは例外を出す。"""
    try:
        import pypdfium2
    except ImportError:
        raise RuntimeError("PDFの中を読むには pip install pypdfium2 が必要") from None
    pdf = pypdfium2.PdfDocument(path)
    try:
        return [pdf[i].get_textpage().get_text_range()
                for i in range(min(len(pdf), PDF_PAGES))]
    finally:
        pdf.close()     # 開いたままだと、Windowsでは移動できない


def squeeze(text: str) -> str:
    """「設 計 基 準」や全角英字も見つけられるよう、空白を除いて半角・小文字にそろえる。"""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)).lower()


def classify_pdf(path: Path, words: dict[str, list[str]]) -> tuple[str, str, list[str]]:
    """PDFの(種類, 要約, 判定理由)を返す。決めきれなければ「要確認」とする。"""
    problem = ""
    try:
        pages = read_pdf(path)
        if not "".join(pages).strip():
            problem = "文字情報なし(スキャンPDFなど)"
    except RuntimeError as e:       # pypdfium2の読み取りエラーもRuntimeErrorの仲間
        pages = []
        problem = str(e) if "pip install" in str(e) else "PDFを開けない(破損・パスワード等)"
    except Exception:
        pages, problem = [], "PDFを開けない(破損・パスワード等)"

    # (調べる文字, 点数)を点数の高い順に並べ、言葉ごとに最初に見つかった場所の点を付ける。
    # 出現回数では数えない(同じ言葉を繰り返す長い文書が有利になるため)
    places = [(squeeze(split_name(path.name)[0]), POINT_NAME)]
    places += [(squeeze(t), POINT_REST if i else POINT_PAGE1) for i, t in enumerate(pages)]
    scores, details = {}, []
    for kind, kind_words in words.items():
        hits = [(w, next((pt for text, pt in places if w in text), 0)) for w in kind_words]
        hits = [(w, pt) for w, pt in hits if pt]
        scores[kind] = sum(pt for _, pt in hits)
        details.append(f"{kind}: {scores[kind]}点  " + " ".join(f"{w}({pt})" for w, pt in hits))
    ranking = sorted(scores.items(), key=lambda x: -x[1])
    top, point = ranking[0]
    second = ranking[1][1] if len(ranking) > 1 else 0
    decided = point >= PDF_MIN_POINT and point - second >= PDF_MIN_GAP

    note = "、".join(f"{k} {n}点" for k, n in ranking if n) or "手がかりの言葉なし"
    if problem:
        note = f"{problem} / {note}"     # 理由を先に書く(列の幅で切れても読めるように)
    if pages:
        details += ["", "--- 1ページ目の冒頭 ---", pages[0].replace("\r", "").strip()[:300]]
    return top if decided else PDF_REVIEW, note, details


# ===== 削除候補の検出 =====
def file_hash(path: Path) -> str:
    """中身から計算する照合用の値。中身が同じなら必ず同じ値になる。"""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(1024 * 1024):     # 大きなファイルでもメモリを使いすぎない
            h.update(block)
    return h.hexdigest()


def find_duplicates(files: list[Path], filed: list[Path]) -> dict[Path, Path]:
    """中身が完全に同じファイルを探し、{ダブりのファイル: 残すファイル}を返す。

    files: これから整理するファイル / filed: 整理済みのファイル(こちらを優先して残す)
    """
    groups: dict[tuple, list[Path]] = {}
    for p in filed + files:
        ext = split_name(p.name)[1]
        size = p.stat().st_size
        if size and ext not in NO_DUPLICATE_EXTS:
            groups.setdefault((size, ext), []).append(p)

    todo = set(files)
    result = {}
    for group in groups.values():
        # 大きさが同じものだけ中身を読む(全ファイルを読むと時間がかかるため)
        if len(group) < 2 or not todo.intersection(group):
            continue
        same: dict[str, list[Path]] = {}
        for p in group:
            try:
                same.setdefault(file_hash(p), []).append(p)
            except OSError:
                continue        # 読めないファイルはダブりとみなさない
        for paths in same.values():
            # 残す順: 整理済み → 「(1)」「コピー」が付かない名前 → 古いもの
            paths.sort(key=lambda p: (p in todo, is_copy_name(p.name),
                                      p.stat().st_mtime, p.name))
            result.update({p: paths[0] for p in paths[1:] if p in todo})
    return result


def is_copy_name(name: str) -> bool:
    return bool(re.search(r"\(\d+\)$|コピー|copy", split_name(name)[0], re.I))


def product_version(name: str) -> tuple[tuple[str, str], tuple[int, ...]] | None:
    """インストーラ名を(製品名と拡張子, 版)に分ける。「1.2」の形の版がなければNone。

    例: python-3.11.4-amd64.exe → (("python-#-amd64", "exe"), (3, 11, 4))
    """
    stem, ext = split_name(name)
    stem = re.sub(r"\s*\(\d+\)$", "", stem).lower()
    m = re.search(r"\d+(?:\.\d+)+", stem)
    if not m:
        return None
    version = [int(x) for x in m.group().split(".")]
    while version and version[-1] == 0:     # 3.12 と 3.12.0 は同じ版とみなす
        version.pop()
    return (stem[:m.start()] + "#" + stem[m.end():], ext), tuple(version)


def find_old_installers(files: list[Path], days: int, now: float) -> dict[Path, str]:
    """古いインストーラを探し、{ファイル: 理由}を返す。"""
    newest: dict[tuple, tuple] = {}     # 製品名 → (一番新しい版, ファイル名)
    for p in files:
        if pv := product_version(p.name):
            newest[pv[0]] = max(newest.get(pv[0], ((), "")), (pv[1], p.name))
    result = {}
    for p in files:
        reasons = []
        pv = product_version(p.name)
        if pv and pv[1] < newest[pv[0]][0]:
            reasons.append(f"新しい版あり({newest[pv[0]][1]})")
        age = int((now - p.stat().st_mtime) / 86400)    # 更新日時からの日数
        if days and age > days:
            reasons.append(f"{age}日前のファイル")
        if reasons:
            result[p] = "、".join(reasons)
    return result


# ===== 整理案の作成 =====
def should_skip(p: Path) -> bool:
    """整理の対象外にするもの(フォルダ、隠しファイル、ダウンロード途中など)"""
    return (p.is_symlink() or not p.is_file()
            or p.name.startswith((".", "~$"))
            or p.name.lower() in SKIP_NAMES
            or split_name(p.name)[1] in SKIP_EXTS)


def make_plan(folder: Path, progress=lambda done, total: None) -> list[Item]:
    """整理案を作る。この時点ではファイルを一切動かさない。

    対象は直下のファイル。既存のサブフォルダには触らないが、例外として、整理済みの
    インストーラ(「プログラム」フォルダの直下)は古くなっていないか毎回調べ直す。
    progress: 進み具合を受け取る関数(画面表示用)
    """
    settings = load_settings()
    ext_map = {ext: cat for cat, exts in settings.folders.items() for ext in exts}
    files = [p for p in sorted(folder.iterdir()) if not should_skip(p)]

    # 整理済みのファイル(このツールの分類フォルダの中だけを見る)
    filed = [p for name in {*settings.folders, OTHER, ARCHIVE}
             for p in sorted((folder / name).rglob("*")) if not should_skip(p)]
    duplicates = find_duplicates(files, filed)

    installer_dirs = {folder / category_of(f"x.{ext}", ext_map) for ext in INSTALLER_EXTS}
    installers = [p for p in files + filed if split_name(p.name)[1] in INSTALLER_EXTS
                  and p.parent in installer_dirs | {folder}]
    old = find_old_installers(installers, settings.installer_days, time.time())

    targets = files + [p for p in installers if p in old and p.parent != folder]
    items = []
    for i, p in enumerate(targets):
        progress(i, len(targets))
        cat, note, contents = category_of(p.name, ext_map), "", []
        if p in duplicates:
            keep = duplicates[p].relative_to(folder).as_posix()
            cat, note = DUPLICATE, f"「{keep}」と同じ内容"
        elif p in old:
            cat, note = OLD_INSTALLER, old[p]
        elif cat == ARCHIVE:
            cat, note, contents = classify_archive(p, ext_map)
        elif split_name(p.name)[1] == "pdf" and cat != OTHER and settings.pdf_words:
            kind, note, contents = classify_pdf(p, settings.pdf_words)
            cat = f"{cat}/{kind}"
        items.append(Item(p, folder / cat / p.name, cat, note, contents))
    avoid_overwrite(items)
    return items


def avoid_overwrite(items: list[Item]) -> None:
    """移動先に同名があれば「名前 (2).拡張子」にする。

    シェープファイル(shp/shx/dbf…)は本体の名前がそろっていないと開けないため、
    同じ移動先で本体の名前が同じものには、同じ番号を付ける。
    """
    groups: dict[tuple, list[Item]] = {}
    for it in items:
        groups.setdefault((it.src.parent, it.dst.parent, split_name(it.src.name)[0].lower()), []).append(it)

    used: set[str] = set()
    for group in groups.values():
        n = 1
        while True:
            targets = [it.dst if n == 1 else it.dst.with_name(numbered(it.src.name, n))
                       for it in group]
            if not any(t.exists() or str(t).lower() in used for t in targets):
                break
            n += 1
        for it, t in zip(group, targets):
            it.dst = t
            used.add(str(t).lower())        # Windowsは大文字・小文字を区別しない
            if n > 1:
                it.note = " / ".join(filter(None, [it.note, "同名があるため番号を付加"]))


def numbered(name: str, n: int) -> str:
    stem = split_name(name)[0]
    return f"{stem} ({n}){name[len(stem):]}"


# ===== 実行と取り消し =====
def move(src: Path, dst: Path) -> None:
    """上書きせずに移動する。"""
    if dst.exists():
        raise FileExistsError(f"移動先に同名のファイルがあります: {dst.name}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    os.rename(src, dst)


def run_plan(folder: Path, items: list[Item]) -> tuple[int, list[str]]:
    """整理案どおりに移動し、(移動した件数, 失敗の一覧)を返す。"""
    if not items:
        return 0, []
    log_dir = folder / LOG_DIR
    log_dir.mkdir(exist_ok=True)
    log = log_dir / f"{datetime.now():%Y%m%d_%H%M%S_%f}.jsonl"
    done, errors = 0, []
    with open(log, "w", encoding="utf-8") as f:
        for it in items:
            try:
                move(it.src, it.dst)
            except OSError as e:            # 開いているファイルなどは飛ばして続ける
                errors.append(f"{it.src.name}: {e.strerror or e}")
                continue
            # 途中で止まっても戻せるよう、1件ごとに記録する
            rec = {"src": it.src.relative_to(folder).as_posix(),
                   "dst": it.dst.relative_to(folder).as_posix()}
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
            done += 1
    if done == 0:
        log.unlink()
    return done, errors


def last_log(folder: Path) -> Path | None:
    """まだ取り消していない、一番新しい記録"""
    logs = sorted((folder / LOG_DIR).glob("*.jsonl"))
    return logs[-1] if logs else None


def undo_last(folder: Path) -> tuple[int, list[str]]:
    """直前の整理を元に戻し、(戻した件数, 戻せなかった一覧)を返す。"""
    log = last_log(folder)
    if log is None:
        return 0, ["取り消せる記録がありません"]
    records = [json.loads(s) for s in log.read_text(encoding="utf-8").splitlines()]
    done, errors, remain = 0, [], []
    for r in reversed(records):
        src, dst = folder / r["src"], folder / r["dst"]
        if not dst.exists():
            errors.append(f"{dst.name}: 整理後に移動・削除されています")
            continue                        # もう戻しようがないので記録から外す
        try:
            move(dst, src)
            done += 1
        except OSError as e:
            errors.append(f"{dst.name}: {e.strerror or e}")
            remain.insert(0, r)
    # 空になった分類フォルダを片付ける(中身が残っていればrmdirは失敗するので安全)
    for d in {folder / r["dst"] for r in records}:
        for parent in (d.parent, d.parent.parent):
            if parent != folder:
                try:
                    parent.rmdir()
                except OSError:
                    pass
    if remain:      # 戻せなかった分は記録に残し、もう一度取り消せるようにする
        log.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in remain),
                       encoding="utf-8")
    else:
        log.rename(log.with_suffix(".undone"))
    return done, errors


def default_folder() -> Path:
    return Path.home() / "Downloads"


def main() -> int:
    ap = argparse.ArgumentParser(description="ダウンロードフォルダを種類ごとに整理する")
    ap.add_argument("folder", nargs="?", type=Path, default=default_folder())
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--run", action="store_true", help="実際に移動する")
    mode.add_argument("--undo", action="store_true", help="直前の整理を元に戻す")
    a = ap.parse_args()
    if not a.folder.is_dir():
        print(f"フォルダが見つかりません: {a.folder}")
        return 1
    if a.undo:
        n, errors = undo_last(a.folder)
        print(f"{n}件を元に戻しました")
    else:
        try:
            items = make_plan(a.folder)
        except ValueError as e:     # 設定ファイルの誤り
            print(e)
            return 1
        for it in items:
            note = f"  [{it.note}]" if it.note else ""
            print(f"{it.src.relative_to(a.folder).as_posix()} → {it.dst.relative_to(a.folder).as_posix()}{note}")
        if not a.run:
            print(f"対象 {len(items)}件(まだ移動していません。移動するには --run)")
            return 0
        n, errors = run_plan(a.folder, items)
        print(f"{n}件を移動しました")
    for e in errors:
        print("  失敗:", e)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
