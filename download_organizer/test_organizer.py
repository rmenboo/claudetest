"""organizer.py の動作確認。 実行: python -m unittest"""
import io
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

import organizer as org


class Test(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)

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
                         ["PDF", "Excel・CSV", "CAD・図面", "GIS・測量", "その他", "その他"])

    def test_skip(self):
        self.put("a.crdownload", "~$b.docx", ".x", "desktop.ini", "既存/c.pdf")
        self.assertEqual(self.plan(), {})

    def test_archive(self):
        self.put_zip("pdf.zip", "a.pdf", "b.pdf", "c.pdf", "d.txt", "__MACOSX/z", ".DS_Store")
        self.put_zip("mix.zip", "a.pdf", "b.xlsx")
        self.put_zip("exe.zip", "setup.exe")
        self.put_zip("empty.zip")
        self.put("broken.zip", "old.lzh")
        with tarfile.open(self.d / "t.tar.gz", "w:gz") as t:
            t.addfile(tarfile.TarInfo("x.csv"), io.BytesIO())
        p = self.plan()
        got = {k: v.category.split("/")[1] for k, v in p.items()}
        self.assertEqual(got, {"pdf.zip": "PDF", "mix.zip": "混在", "exe.zip": "プログラム",
                               "empty.zip": "中身未確認", "broken.zip": "中身未確認",
                               "old.lzh": "中身未確認", "t.tar.gz": "Excel・CSV"})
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
        self.put("PDF/a.pdf", "a.pdf", "GIS・測量/k.shp", "k.shp", "k.dbf", "k.shp.xml")
        org.run_plan(self.d, org.make_plan(self.d))
        self.assertEqual(set(self.files()), {
            "PDF/a.pdf", "PDF/a (2).pdf", "GIS・測量/k.shp",
            "GIS・測量/k (2).shp", "GIS・測量/k (2).dbf", "GIS・測量/k (2).shp.xml"})
        self.assertEqual(self.files()["PDF/a.pdf"], b"PDF/a.pdf")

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
        self.put("PDF/b.pdf")                                # 案の作成後に同名が現れた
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
