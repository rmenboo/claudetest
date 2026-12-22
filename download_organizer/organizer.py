"""ダウンロードフォルダ整理ツール(処理部分)

使い方(コマンドライン):
  python organizer.py フォルダ          … 整理案を表示するだけ(ファイルは動かさない)
  python organizer.py フォルダ --run    … 実際に移動する
  python organizer.py フォルダ --undo   … 直前の整理を元に戻す
"""
import argparse
import json
import os
import sys
import tarfile
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

# ===== 設定(分け方を変えたいときはここを編集) =====
CATEGORIES = {
    "PDF": "pdf",
    "Word・文書": "doc docx docm dotx rtf odt txt md jtd jtdc xdw xbd",
    "Excel・CSV": "xls xlsx xlsm xlsb xltx xltm ods csv tsv",
    "PowerPoint": "ppt pptx pptm ppsx potx odp",
    "CAD・図面": "dwg dxf dwf dwt jww jwc sfc sfz p21 p2z bfo",
    "GIS・測量": "shp shx dbf prj cpg sbn sbx qpj shp.xml geojson gpkg kml kmz "
                 "gml tif tiff tfw las laz sim simz",
    "画像": "jpg jpeg png gif bmp webp heic svg ico",
    "動画・音声": "mp4 mov avi wmv mkv webm mp3 wav m4a flac",
    "プログラム": "exe msi msix dll bat cmd ps1 vbs py js jar bas cls frm",
    "Web・データ": "html htm mht mhtml json xml yaml yml sql db sqlite",
}
OTHER = "その他"
ARCHIVE = "圧縮ファイル"
MIXED = "混在"               # 圧縮ファイルの中身が複数種類のとき
UNKNOWN = "中身未確認"       # 圧縮ファイルの中身を読めなかったとき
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

EXT_TO_CATEGORY = {ext: cat for cat, exts in CATEGORIES.items() for ext in exts.split()}


@dataclass
class Item:
    """ファイル1つ分の整理案"""
    src: Path                 # 今の場所
    dst: Path                 # 移動先
    category: str             # 分類(例: "PDF"、"圧縮ファイル/PDF")
    note: str = ""            # 圧縮ファイルの中身の要約や注意
    contents: list[str] = field(default_factory=list)  # 圧縮ファイルの中身の一覧


def split_name(name: str) -> tuple[str, str]:
    """ファイル名を(本体, 拡張子)に分ける。拡張子は小文字・ピリオドなし。"""
    for ext in DOUBLE_EXTS:
        if name.lower().endswith("." + ext):
            return name[:-len(ext) - 1], ext
    p = Path(name)
    return p.stem, p.suffix[1:].lower()


def category_of(name: str) -> str:
    """拡張子から種類を決める。"""
    ext = split_name(name)[1]
    if ext in ARCHIVE_EXTS:
        return ARCHIVE
    return EXT_TO_CATEGORY.get(ext, OTHER)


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


def classify_archive(path: Path) -> tuple[str, str, list[str]]:
    """圧縮ファイルの(中身の種類, 要約, 中身の一覧)を返す。"""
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

    counts = Counter(category_of(n) for n in names)
    top, n_top = counts.most_common(1)[0]
    kind = top if n_top / len(names) >= MAJORITY else MIXED

    note = "、".join(f"{c} {n}件" for c, n in counts.most_common())
    if locked:
        note += " / パスワード付き"
    if any(split_name(n)[1] in RUNNABLE_EXTS for n in names):
        note += " / 実行ファイルあり"
    return kind, note, names


# ===== 整理案の作成 =====
def should_skip(p: Path) -> bool:
    """整理の対象外にするもの(フォルダ、隠しファイル、ダウンロード途中など)"""
    return (p.is_symlink() or not p.is_file()
            or p.name.startswith((".", "~$"))
            or p.name.lower() in SKIP_NAMES
            or split_name(p.name)[1] in SKIP_EXTS)


def make_plan(folder: Path) -> list[Item]:
    """整理案を作る。この時点ではファイルを一切動かさない。"""
    items = []
    for p in sorted(folder.iterdir()):      # 直下のみ。既存のサブフォルダには触らない
        if should_skip(p):
            continue
        cat, note, contents = category_of(p.name), "", []
        if cat == ARCHIVE:
            kind, note, contents = classify_archive(p)
            cat = f"{ARCHIVE}/{kind}"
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
        groups.setdefault((it.dst.parent, split_name(it.src.name)[0].lower()), []).append(it)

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
        items = make_plan(a.folder)
        for it in items:
            note = f"  [{it.note}]" if it.note else ""
            print(f"{it.src.name} → {it.dst.relative_to(a.folder).as_posix()}{note}")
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
