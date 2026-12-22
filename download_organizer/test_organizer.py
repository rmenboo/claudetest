"""organizer.py の動作確認。 実行: python -m unittest"""
import io
import json
import os
import tarfile
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import organizer as org


class Test(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name) / "dl"
        self.d.mkdir()
        # 自分の settings.json に影響されず、書き換えもしないようにする
        p = mock.patch.object(org, "SETTINGS_FILE", Path(tmp.name) / "settings.json")
        p.start()
        self.addCleanup(p.stop)
        # PDFの中の文字は、テストごとに self.pdf_text で与える(既定は文字なし)
        self.pdf_text = {}
        p = mock.patch.object(org, "read_pdf", lambda path: self.pdf_text.get(path.name, [""]))
        p.start()
        self.addCleanup(p.stop)

    def put(self, *names):
        for n in names:
            p = self.d / n
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(n, encoding="utf-8")

    def put_zip(self, name, *members):
        with zipfile.ZipFile(self.d / name, "w") as z:
            for m in members:
                z.writestr(m, "x")

    def plan(self):
        return {i.src.name: i for i in org.make_plan(self.d)}

    def files(self):
        return {p.relative_to(self.d).as_posix(): p.read_bytes()
                for p in self.d.rglob("*") if p.is_file() and org.LOG_DIR not in p.parts}

    def test_category(self):
        self.put("a.PDF", "b.xlsx", "c.dwg", "d.shp", "拡張子なし", "e.xyz")
        self.assertEqual([i.category for i in self.plan().values()],
                         ["PDF/要確認", "Excel・CSV", "CAD", "GIS・測量", "その他", "その他"])

    def test_skip(self):
        self.put("a.crdownload", "~$b.docx", ".x", "desktop.ini", "既存/c.pdf")
        self.assertEqual(self.plan(), {})

    def test_archive(self):
        self.put_zip("pdf.zip", "a.pdf", "b.pdf", "c.pdf", "d.txt", "__MACOSX/z", ".DS_Store")
        self.put_zip("mix.zip", "a.pdf", "b.xlsx")
        self.put_zip("cad.zip", "図/a.dwg", "図/b.JWW")
        self.put_zip("nest.zip", "a.zip")
        self.put_zip("exe.zip", "setup.exe")
        self.put_zip("empty.zip")
        self.put("broken.zip", "old.lzh")
        with tarfile.open(self.d / "t.tar.gz", "w:gz") as t:
            t.addfile(tarfile.TarInfo("x.csv"), io.BytesIO())
        p = self.plan()
        got = {k: v.category for k, v in p.items()}
        self.assertEqual(got, {"pdf.zip": "PDF", "mix.zip": org.MIXED, "cad.zip": "CAD",
                               "nest.zip": org.UNKNOWN, "exe.zip": "プログラム",
                               "empty.zip": org.UNKNOWN, "broken.zip": org.UNKNOWN,
                               "old.lzh": org.UNKNOWN, "t.tar.gz": "Excel・CSV"})
        self.assertIn("実行ファイルあり", p["exe.zip"].note)

    def test_zip_japanese_and_password(self):
        # Windows形式(cp932)のファイル名と、パスワード付きの印を再現する
        self.put_zip("w.zip", "AAAA.pdf")
        p = self.d / "w.zip"
        b = p.read_bytes().replace(b"AAAA", "図表".encode("cp932"))
        i = b.index(b"PK\x01\x02") + 8
        p.write_bytes(b[:i] + bytes([b[i] | 1]) + b[i + 1:])
        it = self.plan()["w.zip"]
        self.assertEqual(it.contents, ["図表.pdf"])
        self.assertIn("パスワード付き", it.note)

    def test_same_name_not_overwritten(self):
        self.put("CAD/a.dwg", "a.dwg", "GIS・測量/k.shp", "k.shp", "k.dbf", "k.shp.xml")
        org.run_plan(self.d, org.make_plan(self.d))
        self.assertEqual(set(self.files()), {
            "CAD/a.dwg", "CAD/a (2).dwg", "GIS・測量/k.shp",
            "GIS・測量/k (2).shp", "GIS・測量/k (2).dbf", "GIS・測量/k (2).shp.xml"})
        self.assertEqual(self.files()["CAD/a.dwg"], b"CAD/a.dwg")

    def test_settings(self):
        """設定の変更が、通常のファイルと圧縮ファイルの両方に効くこと"""
        st = org.default_settings()
        st.folders = org.parse_folders([("図面", ".DWG、ｓｆｃ"), ("書類", "pdf, *.docx"), ("", "")])
        org.save_settings(st)
        self.assertEqual(org.load_settings(), st)
        self.assertEqual(st.folders, {"図面": ["dwg", "sfc"], "書類": ["pdf", "docx"]})
        self.put("a.dwg", "b.docx", "c.xlsx")
        self.put_zip("z.zip", "x.sfc")
        self.assertEqual([i.category for i in self.plan().values()],
                         ["図面", "書類", "その他", "図面"])

    def test_settings_errors(self):
        for rows in ([("A", "pdf"), ("B", "PDF")], [("A", "zip")], [("A/B", "pdf")],
                     [("", "pdf")], [("a", "x"), ("A", "y")], [("A", "tmp")], [("CON", "x")],
                     [(org.TRASH, "x")]):
            with self.subTest(rows), self.assertRaises(ValueError):
                org.parse_folders(rows)
        for text in ("{壊れ", "[]", '{"A": 1}',
                     '{"folders": {}, "installer_days": -1}'):
            org.SETTINGS_FILE.write_text(text, encoding="utf-8")
            with self.subTest(text), self.assertRaises(ValueError):
                org.make_plan(self.d)

    def test_old_settings_file(self):
        """前の版で保存した settings.json も読めること"""
        org.SETTINGS_FILE.write_text(json.dumps({"図面": ["dwg"]}), encoding="utf-8")
        st = org.load_settings()
        self.assertEqual((st.folders, st.installer_days), ({"図面": ["dwg"]}, 90))
        self.assertIn("基準類", st.pdf_words)

    def write(self, name, text, days_old=0):
        p = self.d / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        t = time.time() - days_old * 86400 - 60
        os.utime(p, (t, t))

    def trash(self):
        return {i.src.relative_to(self.d).as_posix(): i.category
                for i in org.make_plan(self.d) if i.category.startswith(org.TRASH)}

    def test_duplicates(self):
        self.write("a (1).docx", "same", 5)     # 古くても「(1)」付きの方を候補にする
        self.write("a.docx", "same")
        self.write("別名.docx", "same", 9)      # 名前が違っても見つける(一番古いので残す)
        self.write("b.docx", "diff")            # 大きさは同じだが中身が違う
        self.write("Excel・CSV/x.xlsx", "filed")
        self.write("y.xlsx", "filed", 99)       # 整理済みのものと同じ
        self.write("自分のフォルダ/z.txt", "mine")
        self.write("z.txt", "mine")             # 分類フォルダ以外とは比べない
        self.write("e1.txt", ""); self.write("e2.txt", "")      # 空のファイルは対象外
        self.assertEqual(self.trash(), {k: org.DUPLICATE for k in
                                        ("a (1).docx", "a.docx", "y.xlsx")})
        org.run_plan(self.d, org.make_plan(self.d))
        self.assertTrue((self.d / "Excel・CSV/x.xlsx").exists())

    def test_shapefile_parts_are_not_duplicates(self):
        for n in ("a.shp", "b.shp"):
            self.write(n, n)
        for n in ("a.prj", "b.prj"):            # 座標系が同じならprjは同じ中身になる
            self.write(n, "JGD2011")
        self.assertEqual(self.trash(), {})

    def test_old_installers(self):
        self.write("soft-1.9.0-x64.exe", "1")
        self.write("soft-1.10-x64.exe", "2")    # 1.10 は 1.9 より新しい
        self.write("soft-1.2-x86.exe", "3")     # 32bit版は別物として扱う
        self.write("tool.msi", "4", 91)
        self.write("new.msi", "5", 89)
        self.write("old.docx", "6", 999)        # インストーラ以外に期限はない
        self.assertEqual(set(self.trash()), {"soft-1.9.0-x64.exe", "tool.msi"})

    def test_filed_installers_are_rechecked(self):
        self.write("プログラム/s-1.0.exe", "1")
        self.write("プログラム/t.msi", "2", 200)
        self.write("プログラム/保存/u.msi", "3", 200)   # サブフォルダに入れたものは残す
        self.write("t.msi", "4", 200)                   # 整理済みのものと同名
        self.write("s-2.0.exe", "5")
        before = self.files()
        self.assertEqual(set(self.trash()), {"プログラム/s-1.0.exe", "プログラム/t.msi", "t.msi"})
        self.assertEqual(org.run_plan(self.d, org.make_plan(self.d)), (4, []))
        self.assertEqual(len(self.files()), len(before))
        self.assertEqual(org.undo_last(self.d), (4, []))
        self.assertEqual(self.files(), before)

    def test_installer_days_zero(self):
        st = org.default_settings()
        st.installer_days = 0
        org.save_settings(st)
        self.write("t.msi", "x", 999)
        self.assertEqual(self.trash(), {})

    def test_pdf(self):
        self.pdf_text = {
            "scan001.pdf": ["土地改良事業計画 設 計 基 準\n農林水産省", "本基準書は"],
            "k.pdf": ["総合カタログ\n製品の特長"],
            "r.pdf": ["技術資料", "試験結果"],
            "both.pdf": ["製品カタログ 技術資料 試験結果"],     # 差が小さい
            "none.pdf": ["あいうえお"],
        }
        self.put(*self.pdf_text, "○○設計指針.pdf")              # 最後は名前だけで判断
        got = {k: v.category for k, v in self.plan().items()}
        self.assertEqual(got, {
            "scan001.pdf": "PDF/基準類", "k.pdf": "PDF/カタログ", "r.pdf": "PDF/技術資料",
            "both.pdf": "PDF/要確認", "none.pdf": "PDF/要確認", "○○設計指針.pdf": "PDF/基準類"})

    def test_run_and_undo(self):
        self.put("a.pdf", "b.docx")
        self.put_zip("z.zip", "a.pdf")
        before = self.files()
        self.assertEqual(org.run_plan(self.d, org.make_plan(self.d)), (3, []))
        self.assertEqual(org.make_plan(self.d), [])          # 2回目は対象なし
        self.assertEqual(org.undo_last(self.d), (3, []))
        self.assertEqual(self.files(), before)
        self.assertEqual({p.name for p in self.d.iterdir() if p.is_dir()}, {org.LOG_DIR})

    def test_changed_after_preview(self):
        self.put("a.pdf", "b.pdf")
        items = org.make_plan(self.d)
        (self.d / "a.pdf").unlink()
        self.put("PDF/要確認/b.pdf")                                # 案の作成後に同名が現れた
        n, errors = org.run_plan(self.d, items)
        self.assertEqual((n, len(errors)), (0, 2))
        self.assertTrue((self.d / "b.pdf").exists())

    def test_undo_conflict_can_retry(self):
        self.put("a.pdf")
        org.run_plan(self.d, org.make_plan(self.d))
        self.put("a.pdf")                                    # 元の場所に同名が再び現れた
        self.assertEqual(org.undo_last(self.d)[0], 0)
        (self.d / "a.pdf").unlink()
        self.assertEqual(org.undo_last(self.d), (1, []))


if __name__ == "__main__":
    unittest.main()
