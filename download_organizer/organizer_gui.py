"""ダウンロードフォルダ整理ツール(画面)

使い方: python organizer_gui.py
"""
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import organizer  # 処理部分(同じフォルダに置く)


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
