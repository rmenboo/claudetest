"""手書き図面 → CAD(DXF) 変換ツール(Tkinter GUI)。

d2c_core.py と同じフォルダに置いて、このファイルを実行する:
    python d2c_gui.py

画面: 左=設定、右=プレビュー(マウスホイールで拡大縮小、ドラッグで移動)
"""
import math
import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

import cv2
import numpy as np
from PIL import Image, ImageTk

import d2c_core as core

PREVIEW_MAX = 4000  # プレビュー画像の長辺(px)。大きいほど細部が見えるが重くなる

# 図面の種類ごとの推奨設定(間引き px, 水平垂直補正 度)
PRESETS = {
    "構造図・断面図(直線を水平・垂直に補正)": (2.0, 3.0),
    "平面図・路線図(曲線を保つ)": (1.0, 0.0),
}
NEED_RECALC = "設定が変わりました。「変換実行」を押してください。"


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("手書き図面 → CAD(DXF) 変換ツール")
        self.rgb = None          # 読み込んだ画像(RGB)
        self.result = None       # 最新の変換結果。設定を変えると None に戻す
        self.calib_pts = []      # 2点指定の点(元画像の px 座標)
        self.calib_mode = False
        self.tasks = queue.Queue()  # 別スレッドの処理結果を受け取る

        w, h = 1300, 820
        x = int((root.winfo_screenwidth() - w) / 2)
        y = int((root.winfo_screenheight() - h) / 2)
        root.geometry(f"{w}x{h}+{max(0, x)}+{max(0, y)}")
        root.minsize(1000, 650)

        self.make_vars()
        main = ttk.Frame(root, padding=8)
        main.grid(row=0, column=0, sticky="nsew")
        root.columnconfigure(0, weight=1)
        root.rowconfigure(0, weight=1)
        main.columnconfigure(1, weight=1)
        main.rowconfigure(0, weight=1)
        self.build_settings(main)
        self.build_preview(main)
        self.update_scale_label()
        self.root.after(100, self.poll_tasks)

    # ---------------- 設定値 ----------------
    def make_vars(self):
        d = core.Params()
        V = tk.StringVar
        self.v = {
            "file": V(), "page": V(value="1"), "pdf_dpi": V(value=str(d.pdf_dpi)),
            "preset": V(value=list(PRESETS)[0]),
            "color_mode": V(value="blueprint"), "invert": tk.BooleanVar(value=False),
            "threshold": V(value="0"), "close_gap": V(value="0"), "min_area": V(value=str(d.min_area)),
            "hole_area": V(value=str(d.hole_area)),
            "bg_kernel": V(value=str(d.bg_kernel)),
            "ocr_enabled": tk.BooleanVar(value=True), "ocr_min_conf": V(value=str(int(d.ocr_min_conf))),
            "ocr_erase": tk.BooleanVar(value=True), "tesseract_cmd": V(),
            "epsilon": V(value="2.0"), "min_length": V(value=str(d.min_length)),
            "snap_deg": V(value="3.0"), "thick_px": V(value=str(d.thick_px)),
            # 縮尺(変えても再変換は不要。DXF保存時に使う)
            "scale_mode": V(value="dpi"), "dpi": V(value="300"), "scale": V(value="100"),
            "calib_mm_per_px": V(value=""), "unit": V(value="mm"),
            "underlay": tk.BooleanVar(value=True), "view": V(value="result"),
        }
        recalc_keys = ["page", "pdf_dpi", "color_mode", "invert", "threshold", "close_gap", "min_area", "hole_area",
                       "bg_kernel", "ocr_enabled", "ocr_min_conf", "ocr_erase", "tesseract_cmd",
                       "epsilon", "min_length", "snap_deg", "thick_px"]
        for k in recalc_keys:
            self.v[k].trace_add("write", self.clear_result)
        for k in ["scale_mode", "dpi", "scale", "calib_mm_per_px", "unit"]:
            self.v[k].trace_add("write", lambda *a: self.update_scale_label())
        self.v["preset"].trace_add("write", self.apply_preset)
        self.v["view"].trace_add("write", lambda *a: self.show_view(keep_view=True))

    def apply_preset(self, *_):
        eps, snap = PRESETS[self.v["preset"].get()]
        self.v["epsilon"].set(str(eps))
        self.v["snap_deg"].set(str(snap))

    def get_params(self) -> core.Params:
        """画面の入力値から Params を作る。数値でない入力はエラーにする。"""
        def num(key, label, typ=float, lo=None):
            try:
                val = typ(self.v[key].get())
            except ValueError:
                raise ValueError(f"「{label}」には数値を入れてください。")
            if lo is not None and val < lo:
                raise ValueError(f"「{label}」は {lo} 以上にしてください。")
            return val
        return core.Params(
            pdf_dpi=num("pdf_dpi", "PDF読込解像度", int, 72),
            page=num("page", "ページ", int, 1) - 1,
            color_mode=self.v["color_mode"].get(), invert=self.v["invert"].get(),
            threshold=num("threshold", "しきい値", int, 0), close_gap=num("close_gap", "かすれ補修", int, 0),
            min_area=num("min_area", "ゴミ除去", int, 0),
            hole_area=num("hole_area", "穴埋め", int, 0), bg_kernel=num("bg_kernel", "背景補正の窓", int, 9),
            ocr_enabled=self.v["ocr_enabled"].get(), ocr_min_conf=num("ocr_min_conf", "信頼度", float, 0),
            ocr_erase=self.v["ocr_erase"].get(), tesseract_cmd=self.v["tesseract_cmd"].get().strip(),
            epsilon=num("epsilon", "間引き", float, 0.1), min_length=num("min_length", "短い線の除去", float, 0),
            snap_deg=num("snap_deg", "水平・垂直補正", float, 0), thick_px=num("thick_px", "太線判定", float, 0),
            unit=self.v["unit"].get(), include_underlay=self.v["underlay"].get(),
        )

    def mm_per_px(self):
        """現在の縮尺設定から 1px あたりの実寸(mm)を返す。決まらなければ None。"""
        try:
            if self.v["scale_mode"].get() == "dpi":
                return core.mm_per_px_from_scale(float(self.v["dpi"].get()), float(self.v["scale"].get()))
            return float(self.v["calib_mm_per_px"].get())
        except (ValueError, ZeroDivisionError):
            return None

    # ---------------- 左: 設定 ----------------
    def build_settings(self, parent):
        outer = ttk.Frame(parent)
        outer.grid(row=0, column=0, sticky="ns", padx=(0, 8))
        # 設定項目が多いので縦スクロールできるようにする
        cv = tk.Canvas(outer, width=430, highlightthickness=0)
        sb = ttk.Scrollbar(outer, orient="vertical", command=cv.yview)
        pane = ttk.Frame(cv)
        pane.bind("<Configure>", lambda e: cv.configure(scrollregion=cv.bbox("all"),
                                                        width=pane.winfo_reqwidth()))
        # マウスが設定欄の上にあるときはホイールで設定欄をスクロール
        def wheel(e):
            cv.yview_scroll(-1 if (getattr(e, "delta", 0) > 0 or e.num == 4) else 1, "units")
        cv.bind("<Enter>", lambda e: (cv.bind_all("<MouseWheel>", wheel), cv.bind_all("<Button-4>", wheel),
                                      cv.bind_all("<Button-5>", wheel)))
        cv.bind("<Leave>", lambda e: (cv.unbind_all("<MouseWheel>"), cv.unbind_all("<Button-4>"),
                                      cv.unbind_all("<Button-5>")))
        cv.create_window((0, 0), window=pane, anchor="nw")
        cv.configure(yscrollcommand=sb.set)
        cv.grid(row=0, column=0, sticky="ns")
        sb.grid(row=0, column=1, sticky="ns")
        outer.rowconfigure(0, weight=1)
        self.settings_canvas = cv

        def spin(parent, key, frm, to, inc, width=7):
            return ttk.Spinbox(parent, textvariable=self.v[key], from_=frm, to=to, increment=inc, width=width)

        def row(g, r, label, widget, note=""):
            ttk.Label(g, text=label).grid(row=r, column=0, sticky="w", pady=1)
            widget.grid(row=r, column=1, sticky="w", pady=1)
            if note:
                ttk.Label(g, text=note, foreground="gray").grid(row=r, column=2, sticky="w", padx=(4, 0))

        # --- 1. 入力 ---
        g = ttk.LabelFrame(pane, text="1. 図面画像", padding=8)
        g.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        ttk.Entry(g, textvariable=self.v["file"], width=34).grid(row=0, column=0, columnspan=2, sticky="ew")
        ttk.Button(g, text="開く...", command=self.choose_file).grid(row=0, column=2, padx=(4, 0))
        f2 = ttk.Frame(g)
        f2.grid(row=1, column=0, columnspan=3, sticky="w", pady=(4, 0))
        ttk.Label(f2, text="ページ").pack(side="left")
        spin(f2, "page", 1, 999, 1, 4).pack(side="left", padx=(2, 10))
        ttk.Label(f2, text="PDF読込").pack(side="left")
        spin(f2, "pdf_dpi", 100, 600, 50, 5).pack(side="left", padx=2)
        ttk.Label(f2, text="dpi").pack(side="left")
        ttk.Button(g, text="再読込", command=self.load_file).grid(row=2, column=2, sticky="e", pady=(4, 0))
        ttk.Label(g, text="PNG / JPG / TIFF / PDF", foreground="gray").grid(row=2, column=0, sticky="w")

        # --- 2. 図面の種類 ---
        g = ttk.LabelFrame(pane, text="2. 図面の種類", padding=8)
        g.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        ttk.Combobox(g, textvariable=self.v["preset"], values=list(PRESETS), state="readonly",
                     width=40).grid(row=0, column=0, sticky="ew")

        # --- 3. 前処理 ---
        g = ttk.LabelFrame(pane, text="3. 前処理(汚れ・青焼き対策)", padding=8)
        g.grid(row=2, column=0, sticky="ew", pady=(0, 6))
        fr = ttk.Frame(g)
        fr.grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Radiobutton(fr, text="青焼き", variable=self.v["color_mode"], value="blueprint").pack(side="left")
        ttk.Radiobutton(fr, text="白黒・通常", variable=self.v["color_mode"], value="gray").pack(side="left", padx=6)
        ttk.Checkbutton(fr, text="白黒反転", variable=self.v["invert"]).pack(side="left")
        row(g, 1, "しきい値", spin(g, "threshold", 0, 255, 5), "0=自動。大→薄い線も拾う")
        row(g, 2, "かすれ補修(px)", spin(g, "close_gap", 0, 10, 1), "途切れた線をつなぐ")
        row(g, 3, "ゴミ除去(px²)", spin(g, "min_area", 0, 2000, 10), "小さな点・シミ")
        row(g, 4, "穴埋め(px²)", spin(g, "hole_area", 0, 2000, 10), "線の中のかすれ")
        row(g, 5, "背景補正の窓(px)", spin(g, "bg_kernel", 9, 401, 10), "シミより大きく")

        # --- 4. 文字認識 ---
        g = ttk.LabelFrame(pane, text="4. 文字認識(OCR)", padding=8)
        g.grid(row=3, column=0, sticky="ew", pady=(0, 6))
        ttk.Checkbutton(g, text="文字を読み取る", variable=self.v["ocr_enabled"]).grid(row=0, column=0, sticky="w")
        ttk.Checkbutton(g, text="文字部分は線にしない", variable=self.v["ocr_erase"]).grid(
            row=0, column=1, columnspan=2, sticky="w")
        row(g, 1, "信頼度の基準", spin(g, "ocr_min_conf", 0, 100, 5), "未満は「要確認」画層")
        ttk.Label(g, text="tesseract.exe の場所(空=自動)").grid(row=2, column=0, columnspan=3, sticky="w")
        ttk.Entry(g, textvariable=self.v["tesseract_cmd"], width=30).grid(row=3, column=0, columnspan=2, sticky="ew")
        ttk.Button(g, text="参照...", command=self.choose_tesseract).grid(row=3, column=2, padx=(4, 0))

        # --- 5. 線 ---
        g = ttk.LabelFrame(pane, text="5. 線のベクター化", padding=8)
        g.grid(row=4, column=0, sticky="ew", pady=(0, 6))
        row(g, 0, "間引き(px)", spin(g, "epsilon", 0.5, 10, 0.5), "大→頂点が減る")
        row(g, 1, "短い線の除去(px)", spin(g, "min_length", 0, 200, 5), "ヒゲ状の線")
        row(g, 2, "水平・垂直補正(度)", spin(g, "snap_deg", 0, 10, 0.5), "0=しない")
        row(g, 3, "太線判定(px)", spin(g, "thick_px", 0, 50, 0.5), "以上を「線_太」")

        # --- 6. 縮尺 ---
        g = ttk.LabelFrame(pane, text="6. 縮尺(DXFの実寸)", padding=8)
        g.grid(row=5, column=0, sticky="ew", pady=(0, 6))
        fr = ttk.Frame(g)
        fr.grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Radiobutton(fr, text="解像度", variable=self.v["scale_mode"], value="dpi").pack(side="left")
        ttk.Entry(fr, textvariable=self.v["dpi"], width=5).pack(side="left")
        ttk.Label(fr, text="dpi   縮尺 1/").pack(side="left")
        ttk.Entry(fr, textvariable=self.v["scale"], width=6).pack(side="left")
        fr = ttk.Frame(g)
        fr.grid(row=1, column=0, columnspan=3, sticky="w", pady=(4, 0))
        ttk.Radiobutton(fr, text="2点指定", variable=self.v["scale_mode"], value="calib").pack(side="left")
        ttk.Button(fr, text="図上で2点をクリック", command=self.start_calibration).pack(side="left", padx=4)
        ttk.Label(g, text="※紙の伸縮があるので、寸法の分かる2点で合わせる方が正確",
                  foreground="gray").grid(row=2, column=0, columnspan=3, sticky="w")
        fr = ttk.Frame(g)
        fr.grid(row=3, column=0, columnspan=3, sticky="w", pady=(4, 0))
        ttk.Label(fr, text="作図単位").pack(side="left")
        ttk.Combobox(fr, textvariable=self.v["unit"], values=["mm", "m"], state="readonly",
                     width=4).pack(side="left", padx=4)
        ttk.Checkbutton(fr, text="下図(元画像)を貼る", variable=self.v["underlay"]).pack(side="left", padx=6)
        self.scale_label = ttk.Label(g, text="", foreground="#0050a0")
        self.scale_label.grid(row=4, column=0, columnspan=3, sticky="w", pady=(4, 0))

        # --- 実行ボタン・ログ(スクロールさせず常に表示) ---
        fr = ttk.Frame(outer)
        fr.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 4))
        self.btn_run = ttk.Button(fr, text="変換実行", command=self.run_convert)
        self.btn_run.pack(side="left", fill="x", expand=True, padx=(0, 4))
        self.btn_save = ttk.Button(fr, text="DXF保存...", command=self.save_dxf, state="disabled")
        self.btn_save.pack(side="left", fill="x", expand=True)

        self.log = tk.Text(outer, height=7, width=46, wrap="word", font=("", 9))
        self.log.grid(row=2, column=0, columnspan=2, sticky="ew")

    # ---------------- 右: プレビュー ----------------
    def build_preview(self, parent):
        pane = ttk.Frame(parent)
        pane.grid(row=0, column=1, sticky="nsew")
        pane.columnconfigure(0, weight=1)
        pane.rowconfigure(1, weight=1)

        bar = ttk.Frame(pane)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        for text, val in [("元画像", "src"), ("二値化", "binary"), ("変換結果", "result")]:
            ttk.Radiobutton(bar, text=text, variable=self.v["view"], value=val).pack(side="left", padx=(0, 8))
        ttk.Button(bar, text="全体表示", command=self.fit_view).pack(side="left", padx=8)
        self.status = ttk.Label(bar, text="図面画像を開いてください。", foreground="#a04000")
        self.status.pack(side="left", padx=8)

        self.canvas = tk.Canvas(pane, background="#808080", highlightthickness=0, cursor="fleur")
        self.canvas.grid(row=1, column=0, sticky="nsew")
        ttk.Label(pane, text="ホイール: 拡大縮小 / ドラッグ: 移動 / 変換結果の色: 赤=太線 青=細線 "
                             "緑枠=文字 橙枠=要確認の文字", foreground="gray").grid(row=2, column=0, sticky="w")

        self.view_img = None   # 表示中の画像(縮小済み RGB)
        self.view_f = 1.0      # 表示画像 px / 元画像 px
        self.zoom = 1.0        # 画面 px / 表示画像 px
        self.ox = self.oy = 0.0  # 画面左上に来る表示画像の座標
        self.tkimg = None
        self.canvas.bind("<Configure>", lambda e: self.redraw())
        self.canvas.bind("<ButtonPress-1>", self.on_press)
        self.canvas.bind("<B1-Motion>", self.on_drag)
        self.canvas.bind("<MouseWheel>", self.on_wheel)          # Windows / Mac
        self.canvas.bind("<Button-4>", lambda e: self.zoom_at(e.x, e.y, 1.25))  # Linux
        self.canvas.bind("<Button-5>", lambda e: self.zoom_at(e.x, e.y, 0.8))

    # ---------------- ファイル ----------------
    def choose_file(self):
        path = filedialog.askopenfilename(
            title="図面画像を選択",
            filetypes=[("図面画像・PDF", "*.png *.jpg *.jpeg *.tif *.tiff *.bmp *.pdf"), ("すべて", "*.*")])
        if path:
            self.v["file"].set(path)
            self.load_file()

    def choose_tesseract(self):
        path = filedialog.askopenfilename(title="tesseract.exe を選択",
                                          filetypes=[("実行ファイル", "*.exe"), ("すべて", "*.*")])
        if path:
            self.v["tesseract_cmd"].set(path)

    def load_file(self):
        path = self.v["file"].get().strip()
        if not path or not Path(path).exists():
            messagebox.showerror("エラー", "ファイルが見つかりません。")
            return
        try:
            p = self.get_params()
        except ValueError as e:
            messagebox.showerror("入力エラー", str(e))
            return

        def work():
            return core.load_image(path, p.pdf_dpi, p.page)

        def done(out):
            self.rgb, dpi = out
            self.clear_result()
            self.calib_pts = []
            if dpi:
                self.v["dpi"].set(str(int(dpi)))
            H, W = self.rgb.shape[:2]
            self.write_log(f"読込: {Path(path).name}  {W}×{H} px"
                           + (f"  解像度 {int(dpi)} dpi" if dpi else "  (解像度の記録なし→手入力してください)"))
            self.v["view"].set("src")
            self.show_view()
        self.run_task("読込中…", work, done)

    # ---------------- 変換・保存 ----------------
    def clear_result(self, *_):
        self.result = None
        self.btn_save.configure(state="disabled")
        if self.rgb is not None:
            self.status.configure(text=NEED_RECALC)

    def run_convert(self):
        if self.rgb is None:
            messagebox.showinfo("案内", "先に図面画像を開いてください。")
            return
        try:
            p = self.get_params()
        except ValueError as e:
            messagebox.showerror("入力エラー", str(e))
            return
        rgb = self.rgb

        def work():
            return core.convert(rgb, p, progress=lambda m: self.tasks.put(("status", m)))

        def done(res):
            self.result = res
            self.result_params = p
            self.btn_save.configure(state="normal")
            self.write_log("\n".join(res.log))
            self.status.configure(text="変換しました。結果を確認して「DXF保存」へ。")
            self.v["view"].set("result")
            self.show_view(keep_view=True)
        self.run_task("変換中…", work, done)

    def save_dxf(self):
        if self.result is None:
            return
        mmpp = self.mm_per_px()
        if not mmpp or mmpp <= 0:
            messagebox.showerror("縮尺エラー", "縮尺が決まっていません。「6. 縮尺」を設定してください。")
            return
        src = Path(self.v["file"].get())
        out = filedialog.asksaveasfilename(title="DXFの保存先", defaultextension=".dxf",
                                           initialfile=src.stem + ".dxf", filetypes=[("DXF", "*.dxf")])
        if not out:
            return
        p = self.result_params
        p.mm_per_px = mmpp
        p.unit = self.v["unit"].get()
        p.include_underlay = self.v["underlay"].get()
        try:
            underlay = None
            if p.include_underlay:
                # 下図は背景補正済みのグレー画像を PNG で DXF の隣に保存して参照する
                underlay = Path(out).with_name(Path(out).stem + "_下図.png")
                core.save_png(self.result.norm, underlay)
            core.write_dxf(self.result, out, p, underlay)
        except Exception as e:
            messagebox.showerror("保存エラー", f"DXFを保存できませんでした。\n{e}")
            return
        msg = f"保存しました: {out}"
        if underlay:
            msg += f"\n下図: {underlay.name}(DXFと同じフォルダに置いたまま使ってください)"
        self.write_log(msg)
        messagebox.showinfo("保存完了", msg)

    # ---------------- 別スレッドで重い処理 ----------------
    def run_task(self, label, work, done):
        """重い処理を別スレッドで実行し、終わったら done(結果) を画面側で呼ぶ。"""
        self.btn_run.configure(state="disabled")
        self.status.configure(text=label)
        self.root.configure(cursor="watch")

        def target():
            try:
                self.tasks.put(("done", done, work()))
            except Exception as e:
                self.tasks.put(("error", e))
        threading.Thread(target=target, daemon=True).start()

    def poll_tasks(self):
        # Tkinter は別スレッドから画面を触れないため、結果はキュー経由で受け取る
        try:
            while True:
                msg = self.tasks.get_nowait()
                if msg[0] == "status":
                    self.status.configure(text=msg[1])
                    continue
                self.btn_run.configure(state="normal")
                self.root.configure(cursor="")
                if msg[0] == "done":
                    msg[1](msg[2])
                else:
                    self.status.configure(text="エラーが発生しました。")
                    messagebox.showerror("エラー", str(msg[1]))
        except queue.Empty:
            pass
        self.root.after(100, self.poll_tasks)

    def write_log(self, text):
        self.log.insert("end", text + "\n")
        self.log.see("end")

    # ---------------- 縮尺 ----------------
    def update_scale_label(self):
        mmpp = self.mm_per_px()
        if mmpp:
            self.scale_label.configure(text=f"1px = {mmpp:.4f} mm(実寸)")
        else:
            self.scale_label.configure(text="縮尺が未設定です")

    def start_calibration(self):
        if self.rgb is None:
            messagebox.showinfo("案内", "先に図面画像を開いてください。")
            return
        self.calib_mode = True
        self.calib_pts = []
        self.canvas.configure(cursor="crosshair")
        self.status.configure(text="寸法の分かる2点の1点目をクリック(ホイールで拡大できます)")
        self.redraw()

    def add_calib_point(self, cx, cy):
        x, y = self.canvas_to_src(cx, cy)
        self.calib_pts.append((x, y))
        self.redraw()
        if len(self.calib_pts) == 1:
            self.status.configure(text="2点目をクリック")
            return
        self.calib_mode = False
        self.canvas.configure(cursor="fleur")
        (x0, y0), (x1, y1) = self.calib_pts
        dist_px = math.hypot(x1 - x0, y1 - y0)
        if dist_px < 1:
            self.status.configure(text="2点が近すぎます。もう一度指定してください。")
            return
        real = simpledialog.askfloat("2点間の実寸", f"2点間の距離は {dist_px:.1f} px です。\n"
                                     "実寸(mm)を入力してください:", parent=self.root, minvalue=0.001)
        if real:
            self.v["calib_mm_per_px"].set(f"{real / dist_px:.6f}")
            self.v["scale_mode"].set("calib")
            self.write_log(f"2点指定: {dist_px:.1f} px = {real} mm → 1px = {real / dist_px:.4f} mm")
            self.status.configure(text="縮尺を設定しました。")
        else:
            self.status.configure(text="2点指定を取り消しました。")

    # ---------------- 表示(拡大縮小・移動) ----------------
    def show_view(self, keep_view=False):
        if self.rgb is None:
            return
        view = self.v["view"].get()
        H, W = self.rgb.shape[:2]
        f = min(1.0, PREVIEW_MAX / max(H, W))
        if view == "result" and self.result is not None:
            img, f = core.render_preview(self.result, self.result_params, PREVIEW_MAX)
        elif view == "binary" and self.result is not None:
            b = cv2.resize(self.result.binary, (int(W * f), int(H * f)), interpolation=cv2.INTER_AREA)
            img = cv2.cvtColor(255 - b, cv2.COLOR_GRAY2RGB)
        else:
            img = cv2.resize(self.rgb, (int(W * f), int(H * f)), interpolation=cv2.INTER_AREA)
            if view != "src":
                self.status.configure(text="「変換実行」後に表示できます。元画像を表示しています。")
        self.view_img = img
        if not keep_view or abs(f - self.view_f) > 1e-9:
            self.view_f = f
            self.fit_view()
        else:
            self.redraw()

    def fit_view(self):
        if self.view_img is None:
            return
        cw, ch = max(1, self.canvas.winfo_width()), max(1, self.canvas.winfo_height())
        h, w = self.view_img.shape[:2]
        self.zoom = min(cw / w, ch / h)
        self.ox = -(cw / self.zoom - w) / 2
        self.oy = -(ch / self.zoom - h) / 2
        self.redraw()

    def redraw(self):
        self.canvas.delete("all")
        if self.view_img is None:
            return
        cw, ch = self.canvas.winfo_width(), self.canvas.winfo_height()
        h, w = self.view_img.shape[:2]
        # 画面に見えている範囲だけを切り出して拡大縮小する(大きな画像でも軽く動かすため)
        x0, y0 = max(0, int(self.ox)), max(0, int(self.oy))
        x1 = min(w, int(math.ceil(self.ox + cw / self.zoom)) + 1)
        y1 = min(h, int(math.ceil(self.oy + ch / self.zoom)) + 1)
        if x1 > x0 and y1 > y0:
            crop = self.view_img[y0:y1, x0:x1]
            dw, dh = max(1, int((x1 - x0) * self.zoom)), max(1, int((y1 - y0) * self.zoom))
            interp = cv2.INTER_AREA if self.zoom < 1 else cv2.INTER_NEAREST
            disp = cv2.resize(crop, (dw, dh), interpolation=interp)
            self.tkimg = ImageTk.PhotoImage(Image.fromarray(disp))
            self.canvas.create_image((x0 - self.ox) * self.zoom, (y0 - self.oy) * self.zoom,
                                     image=self.tkimg, anchor="nw")
        # 2点指定の点
        for i, (sx, sy) in enumerate(self.calib_pts):
            cx, cy = self.src_to_canvas(sx, sy)
            self.canvas.create_line(cx - 10, cy, cx + 10, cy, fill="magenta", width=2)
            self.canvas.create_line(cx, cy - 10, cx, cy + 10, fill="magenta", width=2)
            self.canvas.create_text(cx + 12, cy - 12, text=str(i + 1), fill="magenta", font=("", 12, "bold"))
        if len(self.calib_pts) == 2:
            a, b = (self.src_to_canvas(*p) for p in self.calib_pts)
            self.canvas.create_line(*a, *b, fill="magenta", dash=(4, 2))

    def canvas_to_src(self, cx, cy):
        return ((cx / self.zoom + self.ox) / self.view_f, (cy / self.zoom + self.oy) / self.view_f)

    def src_to_canvas(self, sx, sy):
        return ((sx * self.view_f - self.ox) * self.zoom, (sy * self.view_f - self.oy) * self.zoom)

    def zoom_at(self, cx, cy, factor):
        if self.view_img is None:
            return
        new = min(max(self.zoom * factor, 0.02), 16.0)
        # カーソル位置を中心に拡大縮小する
        self.ox += cx / self.zoom - cx / new
        self.oy += cy / self.zoom - cy / new
        self.zoom = new
        self.redraw()

    def on_wheel(self, e):
        self.zoom_at(e.x, e.y, 1.25 if e.delta > 0 else 0.8)

    def on_press(self, e):
        if self.calib_mode:
            self.add_calib_point(e.x, e.y)
            return
        self.drag_start = (e.x, e.y, self.ox, self.oy)

    def on_drag(self, e):
        if self.calib_mode or not hasattr(self, "drag_start"):
            return
        x, y, ox, oy = self.drag_start
        self.ox = ox - (e.x - x) / self.zoom
        self.oy = oy - (e.y - y) / self.zoom
        self.redraw()


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
