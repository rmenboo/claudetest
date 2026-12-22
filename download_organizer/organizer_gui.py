"""ダウンロードフォルダ整理ツール(画面)

使い方: python organizer_gui.py
"""
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import organizer  # 処理部分(同じフォルダに置く)


class SettingsWindow:
    """拡張子とフォルダの対応を編集する画面"""

    def __init__(self, parent, on_saved):
        self.on_saved = on_saved
        self.rows = []      # (行の枠, フォルダ名の入力欄, 拡張子の入力欄)
        self.win = win = tk.Toplevel(parent)
        win.title("分類の設定")
        win.geometry(f"820x520+{parent.winfo_rootx() + 60}+{parent.winfo_rooty() + 40}")
        win.transient(parent)

        ttk.Label(win, padding=10, text=(
            "拡張子は空白かカンマで区切って入力します(例: pdf docx)。\n"
            "zipなどの圧縮ファイルは、中身の拡張子をこの表に当てはめて分類します。\n"
            f"表にない拡張子は「{organizer.OTHER}」フォルダに入ります。")).pack(anchor="w")

        # 下のボタンを先に配置し、ウィンドウを縮めても隠れないようにする
        buttons = ttk.Frame(win, padding=10)
        buttons.pack(side="bottom", fill="x")
        ttk.Button(buttons, text="行を追加", command=self.add_new).pack(side="left")
        ttk.Button(buttons, text="初期設定に戻す", command=self.reset).pack(side="left", padx=5)
        ttk.Button(buttons, text="キャンセル", command=win.destroy).pack(side="right")
        ttk.Button(buttons, text="保存", command=self.save).pack(side="right", padx=5)

        # Tkinterの枠は単独ではスクロールできないので、Canvasの上に載せる
        self.canvas = tk.Canvas(win, highlightthickness=0)
        bar = ttk.Scrollbar(win, command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        self.canvas.pack(fill="both", expand=True, padx=(10, 0))
        self.body = ttk.Frame(self.canvas)
        body_id = self.canvas.create_window(0, 0, anchor="nw", window=self.body)
        self.body.bind("<Configure>", lambda e: self.canvas.configure(
            scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(
            body_id, width=e.width))
        head = ttk.Frame(self.body)
        head.pack(fill="x")
        ttk.Label(head, text="フォルダ名", width=22).pack(side="left")
        ttk.Label(head, text="拡張子").pack(side="left")

        try:
            self.fill(organizer.load_settings())
        except ValueError as e:
            messagebox.showerror("設定のエラー", f"{e}\n初期設定を表示します。", parent=win)
            self.fill(self.defaults())
        win.grab_set()      # 設定中は元の画面を操作できないようにする

    @staticmethod
    def defaults():
        return organizer.parse_settings(organizer.DEFAULT_CATEGORIES.items())

    def fill(self, settings):
        for frame, *_ in self.rows:
            frame.destroy()
        self.rows = []
        for folder, exts in settings.items():
            self.add_row(folder, " ".join(exts))

    def add_row(self, folder="", exts=""):
        frame = ttk.Frame(self.body)
        frame.pack(fill="x", pady=2)
        name, ext = ttk.Entry(frame, width=20), ttk.Entry(frame)
        name.insert(0, folder)
        ext.insert(0, exts)
        name.pack(side="left", padx=(0, 5))
        row = (frame, name, ext)
        ttk.Button(frame, text="削除", width=5,
                   command=lambda: self.delete_row(row)).pack(side="right", padx=5)
        ext.pack(side="left", fill="x", expand=True)
        self.rows.append(row)
        return name

    def add_new(self):
        name = self.add_row()
        self.win.update_idletasks()
        self.canvas.yview_moveto(1)     # 追加した行が見える位置まで動かす
        name.focus_set()

    def delete_row(self, row):
        self.rows.remove(row)
        row[0].destroy()

    def reset(self):
        self.fill(self.defaults())      # 「保存」を押すまでは確定しない

    def save(self):
        try:
            organizer.save_settings(organizer.parse_settings(
                (name.get(), ext.get()) for _, name, ext in self.rows))
        except (ValueError, OSError) as e:
            messagebox.showerror("保存できません", str(e), parent=self.win)
            return
        self.win.destroy()
        self.on_saved()


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.items: list[organizer.Item] = []   # 現在表示中の整理案
        root.title("ダウンロードフォルダ整理")
        w, h = 1100, 640
        x, y = (root.winfo_screenwidth() - w) // 2, (root.winfo_screenheight() - h) // 2
        root.geometry(f"{w}x{h}+{max(x, 0)}+{max(y, 0)}")

        main = ttk.Frame(root, padding=10)
        main.pack(fill="both", expand=True)
        main.columnconfigure(1, weight=1)
        main.rowconfigure(0, weight=1)
        self.build_left(main)
        self.build_right(main)

        # フォルダを変えたら古い整理案を消す(別フォルダの案を実行しないため)
        self.folder_var.trace_add("write", self.clear)
        self.clear()

    def build_left(self, parent):
        pane = ttk.Frame(parent)
        pane.grid(row=0, column=0, sticky="ns", padx=(0, 10))

        g1 = ttk.LabelFrame(pane, text="整理するフォルダ", padding=10)
        g1.pack(fill="x")
        self.folder_var = tk.StringVar(value=str(organizer.default_folder()))
        ttk.Entry(g1, textvariable=self.folder_var, width=36).pack(fill="x")
        ttk.Button(g1, text="参照...", command=self.choose).pack(anchor="e", pady=(5, 0))

        g2 = ttk.LabelFrame(pane, text="操作", padding=10)
        g2.pack(fill="x", pady=10)
        ttk.Button(g2, text="① 整理案を表示(移動しない)", command=self.preview).pack(fill="x")
        self.run_btn = ttk.Button(g2, text="② この案で移動する", command=self.run)
        self.run_btn.pack(fill="x", pady=5)
        self.undo_btn = ttk.Button(g2, text="直前の整理を元に戻す", command=self.undo)
        self.undo_btn.pack(fill="x")
        ttk.Button(g2, text="分類の設定(拡張子とフォルダ)...",
                   command=self.open_settings).pack(fill="x", pady=(15, 0))

        g3 = ttk.LabelFrame(pane, text="圧縮ファイルの中身(選択した行)", padding=10)
        g3.pack(fill="both", expand=True)
        self.contents = tk.Text(g3, width=38, height=10, wrap="none", state="disabled")
        self.contents.pack(fill="both", expand=True)

    def build_right(self, parent):
        pane = ttk.LabelFrame(parent, text="整理案", padding=10)
        pane.grid(row=0, column=1, sticky="nsew")
        pane.columnconfigure(0, weight=1)
        pane.rowconfigure(1, weight=1)
        self.status = ttk.Label(pane)
        self.status.grid(row=0, column=0, sticky="w", pady=(0, 5))
        self.tree = ttk.Treeview(pane, columns=("new", "note"))
        for col, text, width in (("#0", "分類 / ファイル", 290),
                                 ("new", "移動後の名前", 170), ("note", "中身・備考", 230)):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width)
        bar = ttk.Scrollbar(pane, command=self.tree.yview)
        self.tree.configure(yscrollcommand=bar.set)
        self.tree.grid(row=1, column=0, sticky="nsew")
        bar.grid(row=1, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", self.show_contents)

    # ----- 表示の更新 -----
    def folder(self) -> Path:
        return Path(self.folder_var.get().strip().strip('"'))

    def set_contents(self, text: str):
        self.contents.config(state="normal")
        self.contents.delete("1.0", "end")
        self.contents.insert("1.0", text)
        self.contents.config(state="disabled")

    def clear(self, *_):
        self.items = []
        self.tree.delete(*self.tree.get_children())
        self.set_contents("")
        self.status.config(text="①を押すと整理案を表示します", foreground="gray")
        self.run_btn.config(state="disabled")
        has_log = bool(self.folder_var.get().strip()) and organizer.last_log(self.folder())
        self.undo_btn.config(state="normal" if has_log else "disabled")

    def show_contents(self, _event=None):
        sel = self.tree.selection()
        if sel and sel[0].isdigit():    # 分類の行は番号ではないので対象外
            self.set_contents("\n".join(self.items[int(sel[0])].contents))
        else:
            self.set_contents("")

    # ----- ボタンの処理 -----
    def open_settings(self):
        # 保存したら古い整理案を消す(古い分類のまま移動しないため)
        SettingsWindow(self.root, on_saved=self.clear)

    def choose(self):
        d = filedialog.askdirectory(initialdir=self.folder_var.get())
        if d:
            self.folder_var.set(d)

    def preview(self):
        self.clear()
        if not self.folder_var.get().strip() or not self.folder().is_dir():
            messagebox.showerror("エラー", "フォルダが見つかりません。")
            return
        try:
            self.items = organizer.make_plan(self.folder())
        except ValueError as e:     # 設定ファイルの誤り
            messagebox.showerror("設定のエラー", str(e))
            return
        except OSError as e:
            messagebox.showerror("エラー", f"フォルダを読めません。\n{e}")
            return
        order = sorted(range(len(self.items)), key=lambda i: self.items[i].category)
        for i in order:
            it = self.items[i]
            parent = "cat:" + it.category
            if not self.tree.exists(parent):
                n = sum(x.category == it.category for x in self.items)
                self.tree.insert("", "end", iid=parent, open=True,
                                 text=f"{it.category}({n}件)")
            new = it.dst.name if it.dst.name != it.src.name else ""
            self.tree.insert(parent, "end", iid=str(i), text=it.src.name,
                             values=(new, it.note))
        if self.items:
            self.status.config(text=f"対象 {len(self.items)}件(まだ移動していません)",
                               foreground="blue")
            self.run_btn.config(state="normal")
        else:
            self.status.config(text="整理するファイルはありません", foreground="green")

    def run(self):
        if not messagebox.askyesno("確認", f"{len(self.items)}件を移動します。よろしいですか?"):
            return
        self.finish(organizer.run_plan, "移動しました", self.folder(), self.items)

    def undo(self):
        if not messagebox.askyesno("確認", "直前の整理を元に戻します。よろしいですか?"):
            return
        self.finish(organizer.undo_last, "元に戻しました", self.folder())

    def finish(self, func, done_text, *args):
        """処理を実行し、結果と失敗を表示する。"""
        try:
            n, errors = func(*args)
        except (OSError, ValueError) as e:
            self.clear()
            messagebox.showerror("エラー", str(e))
            return
        self.clear()
        self.status.config(text=f"{n}件を{done_text}" + (f"(失敗 {len(errors)}件)" if errors else ""),
                           foreground="red" if errors else "green")
        if errors:
            more = f"\n…ほか{len(errors) - 15}件" if len(errors) > 15 else ""
            messagebox.showwarning("一部失敗", "\n".join(errors[:15]) + more)


if __name__ == "__main__":
    root = tk.Tk()
    App(root)
    root.mainloop()
