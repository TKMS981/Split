"""Split のメインウィンドウ。"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import List, Optional, Tuple

import customtkinter as ctk
from PIL import ImageTk

try:  # ドラッグ＆ドロップは任意機能。無くてもアプリは起動する。
    from tkinterdnd2 import DND_FILES, TkinterDnD

    DND_AVAILABLE = True
except Exception:  # pragma: no cover - 環境依存
    DND_FILES = None
    TkinterDnD = None
    DND_AVAILABLE = False

from ..analysis import MediaAnalyzer, nearest_keyframe
from ..clips import Clip, ClipList
from ..config import (APP_NAME, APP_VERSION, AUDIO_BOTH, AUDIO_MODES, COLORS,
                      GIF_MAX_SECONDS, KEYFRAME_SNAP_TOLERANCE,
                      MIN_CLIP_DURATION, ON_CLIP_TEXT, ON_IN_TEXT, ON_OUT_TEXT,
                      OPEN_FILETYPES, OUTPUT_CONTAINERS, PRESET_GIF,
                      PRESET_ORIGINAL, SAME_AS_SOURCE, SUPPORTED_EXTENSIONS,
                      THEME_SYSTEM, THEMES, VIDEO_PRESETS, load_settings,
                      save_settings)
from ..exporter import Exporter, plan_exports
from ..ffmpeg_tools import (ExportSettings, FFmpegNotFound, find_ffmpeg,
                            popen_hidden, require_ffmpeg)
from ..player import PlaybackEngine
from ..timecode import format_duration, format_timecode, parse_timecode
from ..video_source import VideoOpenError
from .theme import (UI_FAMILY, color, current_mode, font, setup_appearance,
                    setup_ttk_styles)
from .timeline import Timeline

MODE_SINGLE = "単一"
MODE_BATCH = "複数一括"


# tkinterdnd2 の DnDWrapper を混ぜたルートウィンドウ。
# ライブラリが無い環境では素の CTk を使う。
if DND_AVAILABLE:
    class _RootWindow(ctk.CTk, TkinterDnD.DnDWrapper):
        pass
else:
    class _RootWindow(ctk.CTk):
        pass


class SplitApp(_RootWindow):
    """動画を読み込み、区間を指定して切り出すメインウィンドウ。"""

    # 描画ループと状態更新ループを分ける。
    # 1 本のループに相乗りさせると、ラベル更新やタイムライン再描画のぶん
    # 周期が伸びてフレームを取りこぼす (60fps 動画が 30fps しか出なくなる)。
    FRAME_POLL_MS = 3    # 届いたフレームを描くだけの軽いループ (約330Hz)
    STATE_POLL_MS = 40   # タイムコード・解析・書き出しの更新 (25Hz)

    def __init__(self) -> None:
        super().__init__()

        # tkdnd の Tcl パッケージを読み込む (失敗しても起動は続行)
        self.dnd_ready = False
        if DND_AVAILABLE:
            try:
                self.TkdndVersion = TkinterDnD._require(self)
                self.dnd_ready = True
            except Exception:
                self.dnd_ready = False

        self.settings = load_settings()
        setup_appearance(self.settings.get("theme", THEME_SYSTEM))

        self.engine = PlaybackEngine()
        self.clips = ClipList()
        self.analyzer = MediaAnalyzer()
        self.exporter: Optional[Exporter] = None
        self.keyframes: List[float] = []
        self._thumbnail_count = 0
        self._applied_mode = ""
        self._tick = 0

        self.source_path: Optional[str] = None
        self.info = None
        self.in_point: Optional[float] = None
        self.out_point: Optional[float] = None

        self._photo = None
        self._photo_size = None
        self._image_item = None
        self._canvas_center = (0, 0)
        self._shown_frames = 0
        self._fps_window = time.perf_counter()
        self._resume_after_scrub = False
        self._selected_index: Optional[int] = None
        self._resize_job: Optional[str] = None
        self._status_job: Optional[str] = None
        self._frame_job: Optional[str] = None
        self._state_job: Optional[str] = None
        self._closing = False

        self.title(APP_NAME)
        self.geometry(self.settings.get("geometry") or self._default_geometry())
        self.minsize(1000, 700)
        self.configure(fg_color=COLORS["bg"])

        # --- 変数 ---
        self.mode_var = tk.StringVar(value=self.settings.get("mode", MODE_SINGLE))
        self.in_var = tk.StringVar(value="00:00:00.000")
        self.out_var = tk.StringVar(value="00:00:00.000")
        self.length_var = tk.StringVar(value="00:00.000")
        self.position_var = tk.StringVar(value="00:00:00.000")
        self.duration_var = tk.StringVar(value="/ 00:00:00.000")
        self.media_info_var = tk.StringVar(value="")
        self.output_dir_var = tk.StringVar(value=self.settings.get("output_dir", ""))
        self.container_var = tk.StringVar(
            value=self.settings.get("container", SAME_AS_SOURCE))
        self.copy_var = tk.BooleanVar(value=self.settings.get("stream_copy", True))
        self.status_var = tk.StringVar(value="動画を開いてください。")
        self.progress_var = tk.StringVar(value="待機中")
        self.muted_var = tk.BooleanVar(value=self.settings.get("muted", False))
        self.volume_var = tk.DoubleVar(value=float(self.settings.get("volume", 1.0)))
        self.snap_var = tk.BooleanVar(value=self.settings.get("snap_keyframes", True))
        self.audio_mode_var = tk.StringVar(
            value=self.settings.get("audio_mode", AUDIO_BOTH))
        self.preset_var = tk.StringVar(
            value=self.settings.get("video_preset", PRESET_ORIGINAL))
        self.theme_var = tk.StringVar(value=self.settings.get("theme", THEME_SYSTEM))
        self.analysis_var = tk.StringVar(value="")
        self.fps_var = tk.StringVar(value="")
        self.show_fps_var = tk.BooleanVar(value=self.settings.get("show_fps", False))

        setup_ttk_styles(self)
        self._build_menu()
        self._build_layout()
        self._bind_keys()

        self._setup_dnd()

        self.engine.set_muted(bool(self.muted_var.get()))
        self.engine.set_volume(float(self.volume_var.get()))

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._applied_mode = current_mode()
        self._on_export_option_change()
        self.status_var.set("動画を開いてください。")
        self._update_ui_state()
        self._check_ffmpeg()
        self._frame_job = self.after(self.FRAME_POLL_MS, self._frame_loop)
        self._state_job = self.after(self.STATE_POLL_MS, self._state_loop)

    def _default_geometry(self) -> str:
        """画面に収まる初期ウィンドウサイズを決める。"""
        width = min(1200, max(1000, self.winfo_screenwidth() - 160))
        height = min(920, max(700, self.winfo_screenheight() - 160))
        return "{}x{}".format(int(width), int(height))

    # ==================================================================
    # 画面構築
    # ==================================================================
    def _build_menu(self) -> None:
        menubar = tk.Menu(self)

        file_menu = tk.Menu(menubar, tearoff=0)
        file_menu.add_command(label="動画を開く…", accelerator="Ctrl+O",
                              command=self.open_video)
        file_menu.add_command(label="保存先を選択…", command=self.choose_output_dir)
        file_menu.add_separator()
        file_menu.add_command(label="書き出し", accelerator="Ctrl+E",
                              command=self.start_export)
        if sys.platform != "darwin":
            file_menu.add_separator()
            file_menu.add_command(label="終了", command=self._on_close)
        menubar.add_cascade(label="ファイル", menu=file_menu)

        view_menu = tk.Menu(menubar, tearoff=0)
        for theme in THEMES:
            view_menu.add_radiobutton(
                label="テーマ: {}".format(theme), value=theme,
                variable=self.theme_var, command=self._on_theme_change)
        view_menu.add_separator()
        view_menu.add_checkbutton(label="キーフレームに吸着", variable=self.snap_var,
                                  command=self._on_snap_toggle)
        view_menu.add_checkbutton(label="FPS を表示", variable=self.show_fps_var,
                                  command=self._on_fps_toggle)
        menubar.add_cascade(label="表示", menu=view_menu)

        help_menu = tk.Menu(menubar, tearoff=0)
        help_menu.add_command(label="キーボードショートカット", command=self.show_shortcuts)
        help_menu.add_command(label="{} について".format(APP_NAME), command=self.show_about)
        menubar.add_cascade(label="ヘルプ", menu=help_menu)

        try:
            self.configure(menu=menubar)
        except tk.TclError:
            pass

    def _build_layout(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        # プレビュー(row1)とクリップ一覧(row4)で余白を 3:1 に分け合う。
        # row4 の weight は単一モードで 0 に戻す (_on_mode_change 参照)。
        self.grid_rowconfigure(1, weight=3, minsize=160)

        self._build_header(0)
        self._build_preview(1)
        self._build_transport(2)
        self._build_marks(3)
        self._build_clip_panel(4)
        self._build_export_panel(5)
        self._build_statusbar(6)

    # ------------------------------------------------------------------
    def _build_header(self, row: int) -> None:
        bar = ctk.CTkFrame(self, fg_color=COLORS["panel"], corner_radius=0, height=58)
        bar.grid(row=row, column=0, sticky="ew")
        bar.grid_columnconfigure(2, weight=1)
        bar.grid_propagate(False)

        ctk.CTkLabel(bar, text=APP_NAME, font=font(22, "bold"),
                     text_color=COLORS["accent"]).grid(
            row=0, column=0, padx=(18, 6), pady=14, sticky="w")
        ctk.CTkLabel(bar, text="v" + APP_VERSION, font=font(10),
                     text_color=COLORS["text_dim"]).grid(
            row=0, column=1, padx=(0, 16), pady=(20, 10), sticky="sw")

        self.file_label = ctk.CTkLabel(
            bar, text="動画が選択されていません", font=font(12),
            text_color=COLORS["text_dim"], anchor="w")
        self.file_label.grid(row=0, column=2, sticky="ew", padx=6)

        ctk.CTkLabel(bar, text="テーマ", font=font(11),
                     text_color=COLORS["text_dim"]).grid(
            row=0, column=3, padx=(0, 6), sticky="e")
        ctk.CTkOptionMenu(
            bar, variable=self.theme_var, values=list(THEMES), width=96, height=30,
            font=font(12), command=self._on_theme_change,
            fg_color=COLORS["panel_alt"], button_color=COLORS["border"],
            button_hover_color=COLORS["accent"]).grid(row=0, column=4, padx=(0, 14))

        ctk.CTkButton(bar, text="動画を開く", width=124, height=34,
                      font=font(13, "bold"), command=self.open_video,
                      fg_color=COLORS["accent"], hover_color=COLORS["accent_hover"]
                      ).grid(row=0, column=5, padx=(0, 18), pady=12)

    def _build_preview(self, row: int) -> None:
        wrap = ctk.CTkFrame(self, fg_color=COLORS["bg"], corner_radius=0)
        wrap.grid(row=row, column=0, sticky="nsew")
        wrap.grid_columnconfigure(0, weight=1)
        wrap.grid_rowconfigure(0, weight=1)

        self.canvas = tk.Canvas(wrap, bg=color("preview_bg"), highlightthickness=0, bd=0)
        self.canvas.grid(row=0, column=0, sticky="nsew", padx=14, pady=(10, 4))
        self.canvas.bind("<Configure>", self._on_canvas_resize)
        self.canvas.bind("<Button-1>", lambda _e: self.toggle_play())

    def _build_transport(self, row: int) -> None:
        frame = ctk.CTkFrame(self, fg_color=COLORS["panel"], corner_radius=0)
        frame.grid(row=row, column=0, sticky="ew")
        frame.grid_columnconfigure(0, weight=1)

        self.timeline = Timeline(
            frame, on_seek=self._on_timeline_seek, on_scrub=self._on_scrub,
            on_clip_select=self._select_clip_index)
        self.timeline.grid(row=0, column=0, sticky="ew", padx=14, pady=(6, 0))

        controls = ctk.CTkFrame(frame, fg_color="transparent")
        controls.grid(row=1, column=0, sticky="ew", padx=14, pady=(2, 8))
        controls.grid_columnconfigure(0, weight=1, uniform="tp")
        controls.grid_columnconfigure(2, weight=1, uniform="tp")

        # 左: タイムコード
        tc = ctk.CTkFrame(controls, fg_color="transparent")
        tc.grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(tc, textvariable=self.position_var, font=font(20, "bold", mono=True),
                     text_color=COLORS["text"]).pack(side="left")
        ctk.CTkLabel(tc, textvariable=self.duration_var, font=font(12, mono=True),
                     text_color=COLORS["text_dim"]).pack(side="left", padx=(8, 0), pady=(6, 0))

        # 中央: 再生コントロール
        center = ctk.CTkFrame(controls, fg_color="transparent")
        center.grid(row=0, column=1)
        self._nav_buttons: List[ctk.CTkButton] = []

        def nav(text, command, width=42, tooltip=""):
            btn = ctk.CTkButton(
                center, text=text, width=width, height=32, font=font(13),
                fg_color=COLORS["panel_alt"], hover_color=COLORS["border"],
                text_color=COLORS["text"], command=command)
            btn.pack(side="left", padx=3)
            self._nav_buttons.append(btn)
            return btn

        nav("|◀", lambda: self.engine.seek(0))
        nav("-5s", lambda: self.engine.skip(-5))
        nav("◀|", lambda: self.engine.step(-1))
        self.play_button = ctk.CTkButton(
            center, text="▶  再生", width=110, height=34, font=font(14, "bold"),
            fg_color=COLORS["accent"], hover_color=COLORS["accent_hover"],
            command=self.toggle_play)
        self.play_button.pack(side="left", padx=8)
        self._nav_buttons.append(self.play_button)
        nav("|▶", lambda: self.engine.step(1))
        nav("+5s", lambda: self.engine.skip(5))
        nav("▶|", lambda: self.engine.seek(max(0.0, self.engine.duration - 0.05)))

        # 右: 音声コントロール (メディア情報はステータスバーへ)
        audio_box = ctk.CTkFrame(controls, fg_color="transparent")
        audio_box.grid(row=0, column=2, sticky="e")

        self.mute_button = ctk.CTkButton(
            audio_box, text="🔊", width=40, height=32, font=font(14),
            fg_color=COLORS["panel_alt"], hover_color=COLORS["border"],
            text_color=COLORS["text"], command=self.toggle_mute)
        self.mute_button.pack(side="left")

        self.volume_slider = ctk.CTkSlider(
            audio_box, from_=0.0, to=1.0, number_of_steps=20, width=96, height=16,
            variable=self.volume_var, command=self._on_volume_change,
            fg_color=COLORS["track"], progress_color=COLORS["accent"],
            button_color=COLORS["accent"], button_hover_color=COLORS["accent_hover"])
        self.volume_slider.pack(side="left", padx=(8, 0))

    def _build_marks(self, row: int) -> None:
        frame = ctk.CTkFrame(self, fg_color=COLORS["panel_alt"], corner_radius=0)
        frame.grid(row=row, column=0, sticky="ew")
        frame.grid_columnconfigure(6, weight=1)

        # モード切り替え
        ctk.CTkLabel(frame, text="モード", font=font(11),
                     text_color=COLORS["text_dim"]).grid(
            row=0, column=0, padx=(18, 8), pady=(8, 0), sticky="w")
        self.mode_button = ctk.CTkSegmentedButton(
            frame, values=[MODE_SINGLE, MODE_BATCH], variable=self.mode_var, width=124,
            font=font(12, "bold"), command=self._on_mode_change,
            selected_color=COLORS["accent"], selected_hover_color=COLORS["accent_hover"])
        self.mode_button.grid(row=1, column=0, padx=(18, 12), pady=(2, 10), sticky="w")

        # In 点
        ctk.CTkLabel(frame, text="In 点", font=font(11), text_color=COLORS["in"]).grid(
            row=0, column=1, padx=(0, 6), pady=(8, 0), sticky="w")
        in_row = ctk.CTkFrame(frame, fg_color="transparent")
        in_row.grid(row=1, column=1, padx=(0, 10), pady=(2, 10), sticky="w")
        self.in_entry = ctk.CTkEntry(in_row, textvariable=self.in_var, width=96,
                                     height=32, font=font(13, mono=True), justify="center")
        self.in_entry.pack(side="left")
        self.in_entry.bind("<Return>", lambda _e: self._apply_in_entry())
        self.in_entry.bind("<FocusOut>", lambda _e: self._apply_in_entry())
        self.set_in_button = ctk.CTkButton(
            in_row, text="セット", width=50, height=32, font=font(12),
            fg_color=COLORS["in"], hover_color="#35b47b", text_color=ON_IN_TEXT,
            command=self.set_in_point)
        self.set_in_button.pack(side="left", padx=4)
        ctk.CTkButton(in_row, text="⇥", width=28, height=32, font=font(12),
                      fg_color=COLORS["panel"], hover_color=COLORS["border"],
                      command=lambda: self._goto(self.in_point)).pack(side="left")

        # Out 点
        ctk.CTkLabel(frame, text="Out 点", font=font(11), text_color=COLORS["out"]).grid(
            row=0, column=2, padx=(0, 6), pady=(8, 0), sticky="w")
        out_row = ctk.CTkFrame(frame, fg_color="transparent")
        out_row.grid(row=1, column=2, padx=(0, 10), pady=(2, 10), sticky="w")
        self.out_entry = ctk.CTkEntry(out_row, textvariable=self.out_var, width=96,
                                      height=32, font=font(13, mono=True), justify="center")
        self.out_entry.pack(side="left")
        self.out_entry.bind("<Return>", lambda _e: self._apply_out_entry())
        self.out_entry.bind("<FocusOut>", lambda _e: self._apply_out_entry())
        self.set_out_button = ctk.CTkButton(
            out_row, text="セット", width=50, height=32, font=font(12),
            fg_color=COLORS["out"], hover_color="#e05a5a", text_color=ON_OUT_TEXT,
            command=self.set_out_point)
        self.set_out_button.pack(side="left", padx=4)
        ctk.CTkButton(out_row, text="⇥", width=28, height=32, font=font(12),
                      fg_color=COLORS["panel"], hover_color=COLORS["border"],
                      command=lambda: self._goto(self.out_point)).pack(side="left")

        # 長さ
        ctk.CTkLabel(frame, text="長さ", font=font(11),
                     text_color=COLORS["text_dim"]).grid(
            row=0, column=3, padx=(0, 6), pady=(8, 0), sticky="w")
        self.length_label = ctk.CTkLabel(
            frame, textvariable=self.length_var, font=font(15, "bold", mono=True),
            text_color=COLORS["text"])
        self.length_label.grid(row=1, column=3, padx=(0, 12), pady=(2, 10), sticky="w")

        # キーフレームスナップ
        ctk.CTkLabel(frame, text="精度", font=font(11),
                     text_color=COLORS["text_dim"]).grid(
            row=0, column=4, padx=(0, 6), pady=(8, 0), sticky="w")
        self.snap_check = ctk.CTkCheckBox(
            frame, text="キーフレームに吸着", variable=self.snap_var,
            font=font(12), checkbox_width=18, checkbox_height=18,
            fg_color=COLORS["accent"], hover_color=COLORS["accent_hover"],
            command=self._on_snap_toggle)
        self.snap_check.grid(row=1, column=4, padx=(0, 10), pady=(2, 10), sticky="w")

        # 追加 / クリア
        action = ctk.CTkFrame(frame, fg_color="transparent")
        action.grid(row=1, column=5, pady=(2, 10), sticky="w")
        self.add_clip_button = ctk.CTkButton(
            action, text="＋ 追加", width=92, height=32, font=font(12, "bold"),
            fg_color=COLORS["clip"], hover_color=COLORS["clip"], text_color=ON_CLIP_TEXT,
            command=self.add_clip)
        self.add_clip_button.pack(side="left")
        ctk.CTkButton(action, text="リセット", width=84, height=32, font=font(12),
                      fg_color=COLORS["panel"], hover_color=COLORS["border"],
                      command=self.reset_in_out).pack(side="left", padx=6)

    def _build_clip_panel(self, row: int) -> None:
        self.clip_panel = ctk.CTkFrame(self, fg_color=COLORS["panel"], corner_radius=0)
        self.clip_panel.grid(row=row, column=0, sticky="nsew")
        self.clip_panel.grid_columnconfigure(0, weight=1)
        self.clip_panel.grid_rowconfigure(1, weight=1)

        head = ctk.CTkFrame(self.clip_panel, fg_color="transparent")
        head.grid(row=0, column=0, columnspan=2, sticky="ew", padx=14, pady=(8, 2))
        head.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(head, text="切り出しリスト", font=font(13, "bold"),
                     text_color=COLORS["text"]).grid(row=0, column=0, sticky="w")
        self.clip_summary = ctk.CTkLabel(head, text="0 件", font=font(11, mono=True),
                                         text_color=COLORS["text_dim"])
        self.clip_summary.grid(row=0, column=1, sticky="w", padx=10)

        table_wrap = tk.Frame(self.clip_panel, bg=color("panel"), bd=0,
                              highlightthickness=0)
        self.table_wrap = table_wrap
        table_wrap.grid(row=1, column=0, sticky="nsew", padx=(14, 6), pady=(0, 12))
        table_wrap.grid_rowconfigure(0, weight=1)
        table_wrap.grid_columnconfigure(0, weight=1)

        columns = ("no", "in", "out", "dur", "name")
        self.tree = ttk.Treeview(
            table_wrap, columns=columns, show="headings", style="Split.Treeview",
            selectmode="browse", height=4)
        headings = (("no", "#", 46), ("in", "In 点", 130), ("out", "Out 点", 130),
                    ("dur", "長さ", 110), ("name", "出力名 (空欄=自動)", 320))
        for key, title, width in headings:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, anchor="center" if key != "name" else "w",
                             stretch=(key == "name"))
        self.tree.grid(row=0, column=0, sticky="nsew")
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        self.tree.bind("<Double-1>", self._on_tree_double_click)

        scroll = ttk.Scrollbar(table_wrap, orient="vertical", command=self.tree.yview,
                               style="Split.Vertical.TScrollbar")
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scroll.set)

        side = ctk.CTkFrame(self.clip_panel, fg_color="transparent")
        side.grid(row=1, column=1, sticky="n", padx=(0, 14), pady=(0, 10))

        def side_button(text, command, position, color=None, hover=None):
            btn = ctk.CTkButton(
                side, text=text, width=108, height=28, font=font(11),
                fg_color=color or COLORS["panel_alt"],
                hover_color=hover or COLORS["border"], text_color=COLORS["text"],
                command=command)
            btn.grid(row=position[0], column=position[1], padx=2, pady=2)
            return btn

        side_button("現在値で更新", self.update_selected_clip, (0, 0))
        side_button("名前を変更", self.rename_selected_clip, (1, 0))
        side_button("▲ 上へ", lambda: self.move_selected_clip(-1), (2, 0))
        side_button("▼ 下へ", lambda: self.move_selected_clip(1), (3, 0))
        side_button("時間順に整列", self.sort_clips, (0, 1))
        side_button("削除", self.remove_selected_clip, (1, 1),
                    COLORS["danger"], COLORS["danger_hover"])
        side_button("全て消去", self.clear_clips, (2, 1))

    def _build_export_panel(self, row: int) -> None:
        frame = ctk.CTkFrame(self, fg_color=COLORS["panel_alt"], corner_radius=0)
        frame.grid(row=row, column=0, sticky="ew")
        frame.grid_columnconfigure(1, weight=1)

        # --- 保存先 ---
        ctk.CTkLabel(frame, text="保存先", font=font(11),
                     text_color=COLORS["text_dim"]).grid(
            row=0, column=0, padx=(18, 8), pady=(10, 4), sticky="w")
        self.output_entry = ctk.CTkEntry(
            frame, textvariable=self.output_dir_var, height=32, font=font(12),
            placeholder_text="書き出し先フォルダ")
        self.output_entry.grid(row=0, column=1, sticky="ew", pady=(10, 4))
        ctk.CTkButton(frame, text="参照…", width=70, height=32, font=font(12),
                      fg_color=COLORS["panel"], hover_color=COLORS["border"],
                      command=self.choose_output_dir).grid(
            row=0, column=2, padx=6, pady=(10, 4))
        ctk.CTkButton(frame, text="開く", width=56, height=32, font=font(12),
                      fg_color=COLORS["panel"], hover_color=COLORS["border"],
                      command=self.reveal_output_dir).grid(
            row=0, column=3, padx=(0, 18), pady=(10, 4))

        # --- 出力オプション ---
        options = ctk.CTkFrame(frame, fg_color="transparent")
        options.grid(row=1, column=0, columnspan=4, sticky="ew", padx=18, pady=(2, 4))
        options.grid_columnconfigure(7, weight=1)

        def option_label(text, column):
            ctk.CTkLabel(options, text=text, font=font(11),
                         text_color=COLORS["text_dim"]).grid(
                row=0, column=column, padx=(0, 5))

        option_label("形式", 0)
        self.container_menu = ctk.CTkOptionMenu(
            options, variable=self.container_var, values=list(OUTPUT_CONTAINERS),
            width=104, height=30, font=font(12), command=self._on_export_option_change,
            fg_color=COLORS["panel"], button_color=COLORS["border"],
            button_hover_color=COLORS["accent"])
        self.container_menu.grid(row=0, column=1, padx=(0, 14))

        option_label("音声", 2)
        self.audio_menu = ctk.CTkOptionMenu(
            options, variable=self.audio_mode_var, values=list(AUDIO_MODES),
            width=168, height=30, font=font(12), command=self._on_export_option_change,
            fg_color=COLORS["panel"], button_color=COLORS["border"],
            button_hover_color=COLORS["accent"])
        self.audio_menu.grid(row=0, column=3, padx=(0, 14))

        option_label("画質", 4)
        self.preset_menu = ctk.CTkOptionMenu(
            options, variable=self.preset_var, values=list(VIDEO_PRESETS),
            width=126, height=30, font=font(12), command=self._on_export_option_change,
            fg_color=COLORS["panel"], button_color=COLORS["border"],
            button_hover_color=COLORS["accent"])
        self.preset_menu.grid(row=0, column=5, padx=(0, 16))

        self.copy_check = ctk.CTkCheckBox(
            options, text="高速無劣化カット", variable=self.copy_var,
            font=font(12), checkbox_width=18, checkbox_height=18,
            fg_color=COLORS["accent"], hover_color=COLORS["accent_hover"],
            command=self._on_export_option_change)
        self.copy_check.grid(row=0, column=6, sticky="w")

        # --- 進捗と実行ボタン ---
        bottom = ctk.CTkFrame(frame, fg_color="transparent")
        bottom.grid(row=2, column=0, columnspan=4, sticky="ew", padx=18, pady=(0, 10))
        bottom.grid_columnconfigure(0, weight=1)

        self.progress = ctk.CTkProgressBar(
            bottom, height=8, corner_radius=0,
            fg_color=COLORS["panel"], progress_color=COLORS["accent"])
        self.progress.grid(row=0, column=0, sticky="ew", pady=(0, 2))
        self.progress.set(0)
        ctk.CTkLabel(bottom, textvariable=self.progress_var, font=font(11, mono=True),
                     text_color=COLORS["text_dim"], width=180, anchor="e").grid(
            row=0, column=1, padx=(12, 12))

        self.export_button = ctk.CTkButton(
            bottom, text="書き出し", width=140, height=36, font=font(14, "bold"),
            fg_color=COLORS["accent"], hover_color=COLORS["accent_hover"],
            command=self.start_export)
        self.export_button.grid(row=0, column=2)
        self.cancel_button = ctk.CTkButton(
            bottom, text="中止", width=72, height=36, font=font(13),
            fg_color=COLORS["danger"], hover_color=COLORS["danger_hover"],
            command=self.cancel_export, state="disabled")
        self.cancel_button.grid(row=0, column=3, padx=(8, 0))

    def _build_statusbar(self, row: int) -> None:
        bar = ctk.CTkFrame(self, fg_color=COLORS["panel"], corner_radius=0, height=28)
        bar.grid(row=row, column=0, sticky="ew")
        bar.grid_columnconfigure(0, weight=1)
        bar.grid_propagate(False)
        self.status_label = ctk.CTkLabel(
            bar, textvariable=self.status_var, font=font(11),
            text_color=COLORS["text_dim"], anchor="w")
        self.status_label.grid(row=0, column=0, sticky="ew", padx=16)
        self.fps_switch = ctk.CTkSwitch(
            bar, text="FPS表示", variable=self.show_fps_var,
            font=font(10), command=self._on_fps_toggle,
            switch_width=30, switch_height=14, width=84,
            progress_color=COLORS["accent"], text_color=COLORS["text_dim"])
        self.fps_switch.grid(row=0, column=1, sticky="e", padx=(0, 8))
        ctk.CTkLabel(bar, textvariable=self.fps_var, font=font(10, mono=True),
                     text_color=COLORS["accent"], anchor="e", width=78).grid(
            row=0, column=2, sticky="e", padx=(0, 10))
        ctk.CTkLabel(bar, textvariable=self.analysis_var, font=font(10, mono=True),
                     text_color=COLORS["text_dim"], anchor="e").grid(
            row=0, column=3, sticky="e", padx=(0, 14))
        ctk.CTkLabel(bar, textvariable=self.media_info_var, font=font(10, mono=True),
                     text_color=COLORS["text_dim"], anchor="e").grid(
            row=0, column=3, sticky="e", padx=(0, 14))
        self.ffmpeg_label = ctk.CTkLabel(bar, text="", font=font(10, mono=True),
                                         text_color=COLORS["text_dim"], anchor="e")
        self.ffmpeg_label.grid(row=0, column=5, sticky="e", padx=(0, 16))

    # ==================================================================
    # キーボード
    # ==================================================================
    def _bind_keys(self) -> None:
        bindings = {
            "<space>": lambda e: self._guard(self.toggle_play),
            "<i>": lambda e: self._guard(self.set_in_point),
            "<o>": lambda e: self._guard(self.set_out_point),
            "<a>": lambda e: self._guard(self.add_clip),
            "<m>": lambda e: self._guard(self.toggle_mute),
            "<Left>": lambda e: self._guard(lambda: self.engine.step(-1)),
            "<Right>": lambda e: self._guard(lambda: self.engine.step(1)),
            "<Shift-Left>": lambda e: self._guard(lambda: self.engine.skip(-5)),
            "<Shift-Right>": lambda e: self._guard(lambda: self.engine.skip(5)),
            "<Home>": lambda e: self._guard(lambda: self.engine.seek(0)),
            "<End>": lambda e: self._guard(
                lambda: self.engine.seek(max(0.0, self.engine.duration - 0.05))),
            "<Delete>": lambda e: self._guard(self.remove_selected_clip),
            "<BackSpace>": lambda e: self._guard(self.remove_selected_clip),
            "<Escape>": lambda e: self._guard(self.cancel_export),
            "<Control-o>": lambda e: self._guard(self.open_video),
            "<Command-o>": lambda e: self._guard(self.open_video),
            "<Control-e>": lambda e: self._guard(self.start_export),
            "<Command-e>": lambda e: self._guard(self.start_export),
        }
        for sequence, handler in bindings.items():
            try:
                self.bind_all(sequence, handler)
            except tk.TclError:
                pass

    def _guard(self, action):
        """入力欄にフォーカスがあるときはショートカットを無効化する。"""
        widget = self.focus_get()
        if isinstance(widget, (tk.Entry, ttk.Entry)):
            return None
        action()
        return "break"

    # ==================================================================
    # ドラッグ＆ドロップ
    # ==================================================================
    def _setup_dnd(self) -> None:
        """ウィンドウ全体とプレビューを動画ファイルのドロップ先にする。"""
        if not self.dnd_ready:
            return
        for widget in (self, self.canvas):
            try:
                widget.drop_target_register(DND_FILES)
                widget.dnd_bind("<<DropEnter>>", self._on_drop_enter)
                widget.dnd_bind("<<DropLeave>>", self._on_drop_leave)
                widget.dnd_bind("<<Drop>>", self._on_drop)
            except Exception:
                self.dnd_ready = False
                return

    def _on_drop_enter(self, event=None):
        self.canvas.configure(highlightthickness=2,
                              highlightbackground=color("accent"),
                              highlightcolor=color("accent"))
        if not self.engine.is_loaded:
            self._draw_placeholder(dropping=True)
        return event.action if event is not None else None

    def _on_drop_leave(self, event=None):
        self.canvas.configure(highlightthickness=0)
        if not self.engine.is_loaded:
            self._draw_placeholder()
        return event.action if event is not None else None

    def _on_drop(self, event=None):
        """ドロップされたファイルのうち、対応形式の最初の 1 件を読み込む。"""
        self._on_drop_leave()
        if event is None:
            return None
        try:
            paths = [str(p) for p in self.tk.splitlist(event.data)]
        except tk.TclError:
            paths = [event.data]

        videos = [p for p in paths
                  if os.path.splitext(p)[1].lower() in SUPPORTED_EXTENSIONS
                  and os.path.isfile(p)]
        if not videos:
            self._set_status(
                "対応していないファイルです（MP4 / MOV / AVI / MKV / WebM）。", error=True)
            return event.action

        self.load_video(videos[0])
        if len(videos) > 1:
            # load_video がステータスを更新した後に上書きする
            self._set_status("{} 件ドロップされました。{} を読み込みました。".format(
                len(videos), os.path.basename(videos[0])))
        return event.action

    # ==================================================================
    # テーマ
    # ==================================================================
    def _on_theme_change(self, _value=None) -> None:
        self._apply_theme(self.theme_var.get())
        self._set_status("テーマを {} に変更しました。".format(self.theme_var.get()))

    def _apply_theme(self, theme: str) -> None:
        """外観モードを切り替え、自前描画の部分も追従させる。"""
        setup_appearance(theme)
        self._refresh_custom_colors()
        # "System" は CustomTkinter 側の解決が 1 テンポ遅れることがあるため、
        # 少し待ってからもう一度反映する (_check_appearance_drift でも拾う)
        self.after(120, self._refresh_custom_colors)

    def _refresh_custom_colors(self) -> None:
        """CTk が自動更新しない部分 (tk.Canvas / ttk) の色を貼り直す。"""
        self._applied_mode = current_mode()
        setup_ttk_styles(self)          # Treeview は ttk なので再設定が要る
        self.timeline.apply_theme()
        self.canvas.configure(bg=color("preview_bg"))
        self.table_wrap.configure(bg=color("panel"))
        if self.engine.is_loaded:
            # 背景色が変わったのでフレームを描き直す
            self.engine.seek(self.engine.position)
        else:
            self._draw_placeholder()

    def _check_appearance_drift(self) -> None:
        """System モードで OS 側のテーマが変わったときに追従する。"""
        if current_mode() != self._applied_mode:
            self._refresh_custom_colors()

    # ==================================================================
    # キーフレームスナップ
    # ==================================================================
    def _on_snap_toggle(self) -> None:
        if self.snap_var.get():
            if self.keyframes:
                self._set_status(
                    "キーフレーム吸着: ON（{} 個検出済み。無劣化カットのズレを防ぎます）"
                    .format(len(self.keyframes)))
            else:
                self._set_status("キーフレーム吸着: ON（キーフレームを解析中です）")
        else:
            self._set_status("キーフレーム吸着: OFF")

    def _snap(self, seconds: float) -> float:
        """吸着が有効なら最も近いキーフレームへ寄せた値を返す。"""
        if not self.snap_var.get() or not self.keyframes:
            return seconds
        snapped = nearest_keyframe(self.keyframes, seconds, KEYFRAME_SNAP_TOLERANCE)
        return seconds if snapped is None else snapped

    def _snap_note(self, original: float, snapped: float) -> str:
        if abs(snapped - original) < 0.0005:
            return ""
        return "（キーフレームへ {:+.3f} 秒 吸着）".format(snapped - original)

    # ==================================================================
    # 書き出しオプション
    # ==================================================================
    def export_settings(self) -> ExportSettings:
        return ExportSettings(
            stream_copy=bool(self.copy_var.get()),
            container=self.container_var.get(),
            audio_mode=self.audio_mode_var.get(),
            video_preset=self.preset_var.get(),
        )

    def _on_export_option_change(self, _value=None) -> None:
        """選択内容に応じて、使えなくなる項目を無効化する。"""
        settings = self.export_settings()
        forced = settings.requires_reencode

        self.copy_check.configure(state="disabled" if forced else "normal")
        # GIF / 音声のみは拡張子が決まるのでコンテナ選択を無効化
        self.container_menu.configure(
            state="disabled" if (settings.is_gif or settings.audio_only) else "normal")

        message = "書き出し設定: {}".format(settings.describe())
        if forced and self.copy_var.get():
            message += "（この設定では再エンコードが必要です）"
        self._set_status(message)

    # ==================================================================
    # 音声
    # ==================================================================
    def toggle_mute(self) -> None:
        self.muted_var.set(not self.muted_var.get())
        self._apply_audio_settings()
        self._set_status("音声をミュートしました。" if self.muted_var.get()
                         else "音声のミュートを解除しました。")

    def _on_volume_change(self, _value=None) -> None:
        if self.muted_var.get() and float(self.volume_var.get()) > 0:
            self.muted_var.set(False)
        self._apply_audio_settings()

    def _apply_audio_settings(self) -> None:
        muted = bool(self.muted_var.get())
        self.engine.set_muted(muted)
        self.engine.set_volume(float(self.volume_var.get()))
        self.mute_button.configure(text="🔇" if muted else "🔊")

    # ==================================================================
    # 動画の読み込み
    # ==================================================================
    def open_video(self) -> None:
        initial = self.settings.get("last_dir") or os.path.expanduser("~")
        path = filedialog.askopenfilename(
            title="動画を開く", initialdir=initial, filetypes=OPEN_FILETYPES)
        if path:
            self.load_video(path)

    def load_video(self, path: str) -> None:
        if self.exporter is not None and self.exporter.is_alive():
            self._set_status("書き出し中は別の動画を読み込めません。", error=True)
            return
        self._set_status("読み込み中… {}".format(os.path.basename(path)))
        self.update_idletasks()
        try:
            info = self.engine.load(path)
        except (VideoOpenError, FFmpegNotFound, Exception) as exc:
            messagebox.showerror(APP_NAME, "動画を読み込めませんでした。\n\n{}".format(exc))
            self._set_status("読み込みに失敗しました。", error=True)
            return

        self.source_path = path
        self.info = info
        self.settings["last_dir"] = os.path.dirname(path)

        duration = self.engine.duration
        self.in_point = 0.0
        self.out_point = duration
        self.clips.clear()
        self._selected_index = None
        self._refresh_clip_table()

        # キーフレームとサムネイルをバックグラウンドで集める
        self.keyframes = []
        self.timeline.clear_media()
        self.analysis_var.set("解析中…")
        self.analyzer.start(path, duration, self.engine.size)

        self.title("{} — {}".format(APP_NAME, os.path.basename(path)))
        self.file_label.configure(text=os.path.basename(path), text_color=COLORS["text"])
        self.duration_var.set("/ " + format_timecode(duration))
        self.timeline.set_duration(duration)

        self._apply_audio_settings()

        width, height = self.engine.size
        parts = ["{}x{}".format(width, height), "{:.2f} fps".format(self.engine.fps)]
        if info is not None:
            if info.video_codec:
                parts.append(info.video_codec)
            if info.size_mb:
                parts.append("{:.1f} MB".format(info.size_mb))
        parts.append("♪ {}".format(self.engine.audio_status))
        self.media_info_var.set("  ".join(parts))

        if not self.output_dir_var.get().strip():
            self.output_dir_var.set(os.path.dirname(path))

        self._sync_canvas_size()
        self.engine.seek(0.0)
        self._sync_in_out()
        self._update_ui_state()
        self._set_status("読み込みました。I キーで In 点、O キーで Out 点を指定できます。")

    # ==================================================================
    # 再生コントロール
    # ==================================================================
    def toggle_play(self) -> None:
        if not self.engine.is_loaded:
            return
        self.engine.toggle()
        self._update_play_button()

    def _update_play_button(self) -> None:
        playing = self.engine.is_playing
        self.play_button.configure(text="⏸  一時停止" if playing else "▶  再生")

    def _on_timeline_seek(self, seconds: float) -> None:
        self.engine.seek(seconds)
        self.position_var.set(format_timecode(seconds))

    def _on_scrub(self, active: bool) -> None:
        if active:
            self._resume_after_scrub = self.engine.is_playing
            self.engine.pause()
        elif self._resume_after_scrub:
            self.engine.play()
            self._resume_after_scrub = False
        self._update_play_button()

    def _goto(self, seconds: Optional[float]) -> None:
        if seconds is not None and self.engine.is_loaded:
            self.engine.pause()
            self.engine.seek(seconds)
            self._update_play_button()

    # ==================================================================
    # In / Out
    # ==================================================================
    def _range(self) -> Tuple[Optional[float], Optional[float]]:
        """In/Out を小さい順に並べて返す。"""
        if self.in_point is None or self.out_point is None:
            return self.in_point, self.out_point
        return min(self.in_point, self.out_point), max(self.in_point, self.out_point)

    def set_in_point(self) -> None:
        if not self.engine.is_loaded:
            return
        raw = self.engine.position
        self.in_point = self._snap(raw)
        self._sync_in_out()
        self._set_status("In 点を {} に設定しました。{}".format(
            format_timecode(self.in_point), self._snap_note(raw, self.in_point)))

    def set_out_point(self) -> None:
        if not self.engine.is_loaded:
            return
        raw = self.engine.position
        self.out_point = self._snap(raw)
        self._sync_in_out()
        self._set_status("Out 点を {} に設定しました。{}".format(
            format_timecode(self.out_point), self._snap_note(raw, self.out_point)))

    def reset_in_out(self) -> None:
        if not self.engine.is_loaded:
            return
        self.in_point = 0.0
        self.out_point = self.engine.duration
        self._sync_in_out()
        self._set_status("In/Out を動画全体に戻しました。")

    def _sync_in_out(self) -> None:
        """In/Out の表示・タイムライン・長さラベルを更新する。"""
        low, high = self._range()
        self.in_var.set(format_timecode(self.in_point or 0.0))
        self.out_var.set(format_timecode(self.out_point or 0.0))
        self.timeline.set_in_out(low, high)
        length = (high - low) if (low is not None and high is not None) else 0.0
        self.length_var.set(format_duration(length))
        self.length_label.configure(
            text_color=COLORS["text"] if length >= MIN_CLIP_DURATION else COLORS["out"])

    def _apply_in_entry(self) -> None:
        value = parse_timecode(self.in_var.get())
        if value is None:
            self._set_status("In 点の書式が不正です (hh:mm:ss.ms)。", error=True)
        else:
            clamped = max(0.0, min(value, self.engine.duration))
            self.in_point = self._snap(clamped)
            note = self._snap_note(clamped, self.in_point)
            if note:
                self._set_status("In 点 {}{}".format(
                    format_timecode(self.in_point), note))
        self._sync_in_out()

    def _apply_out_entry(self) -> None:
        value = parse_timecode(self.out_var.get())
        if value is None:
            self._set_status("Out 点の書式が不正です (hh:mm:ss.ms)。", error=True)
        else:
            clamped = max(0.0, min(value, self.engine.duration))
            self.out_point = self._snap(clamped)
            note = self._snap_note(clamped, self.out_point)
            if note:
                self._set_status("Out 点 {}{}".format(
                    format_timecode(self.out_point), note))
        self._sync_in_out()

    def current_clip(self) -> Optional[Clip]:
        low, high = self._range()
        if low is None or high is None:
            return None
        return Clip(low, high)

    # ==================================================================
    # クリップリスト
    # ==================================================================
    def add_clip(self) -> None:
        if self.mode_var.get() != MODE_BATCH:
            self.mode_var.set(MODE_BATCH)
            self._on_mode_change(MODE_BATCH)
        clip = self.current_clip()
        if clip is None:
            self._set_status("先に動画を読み込んでください。", error=True)
            return
        error = clip.validate(self.engine.duration)
        if error:
            self._set_status(error, error=True)
            return
        index = self.clips.add(clip)
        self._refresh_clip_table(select=index)
        self._set_status("リストに追加しました ({} 件)。".format(len(self.clips)))

    def update_selected_clip(self) -> None:
        index = self._selected_index
        clip = self.current_clip()
        if index is None or clip is None:
            self._set_status("更新する項目を選択してください。", error=True)
            return
        error = clip.validate(self.engine.duration)
        if error:
            self._set_status(error, error=True)
            return
        clip.name = self.clips[index].name
        self.clips.replace(index, clip)
        self._refresh_clip_table(select=index)
        self._set_status("選択中の項目を現在の In/Out で更新しました。")

    def rename_selected_clip(self) -> None:
        index = self._selected_index
        if index is None:
            self._set_status("名前を変更する項目を選択してください。", error=True)
            return
        current = self.clips[index]
        name = simpledialog.askstring(
            APP_NAME, "出力ファイル名 (拡張子なし・空欄で自動):",
            initialvalue=current.name, parent=self)
        if name is None:
            return
        current.name = name.strip()
        self._refresh_clip_table(select=index)

    def move_selected_clip(self, delta: int) -> None:
        if self._selected_index is None:
            return
        new_index = self.clips.move(self._selected_index, delta)
        self._refresh_clip_table(select=new_index)

    def remove_selected_clip(self) -> None:
        if self._selected_index is None:
            return
        self.clips.remove(self._selected_index)
        new_index = min(self._selected_index, len(self.clips) - 1)
        self._selected_index = new_index if new_index >= 0 else None
        self._refresh_clip_table(select=self._selected_index)
        self._set_status("項目を削除しました。")

    def clear_clips(self) -> None:
        if not len(self.clips):
            return
        if not messagebox.askyesno(APP_NAME, "リストを全て消去しますか？"):
            return
        self.clips.clear()
        self._selected_index = None
        self._refresh_clip_table()

    def sort_clips(self) -> None:
        self.clips.sort_by_time()
        self._refresh_clip_table()

    def _refresh_clip_table(self, select: Optional[int] = None) -> None:
        self.tree.delete(*self.tree.get_children())
        for index, clip in enumerate(self.clips, start=1):
            self.tree.insert(
                "", "end", iid=str(index - 1),
                values=(index, clip.start_tc, clip.end_tc, clip.duration_tc,
                        clip.name or "(自動)"))
        self.timeline.set_clips([(c.start, c.end) for c in self.clips])
        self.clip_summary.configure(text="{} 件 ／ 合計 {}".format(
            len(self.clips), format_duration(self.clips.total_duration)))

        if select is not None and 0 <= select < len(self.clips):
            iid = str(select)
            self.tree.selection_set(iid)
            self.tree.see(iid)
            self._selected_index = select
        elif not len(self.clips):
            self._selected_index = None
        self._update_ui_state()

    def _on_tree_select(self, _event=None) -> None:
        selection = self.tree.selection()
        self._selected_index = int(selection[0]) if selection else None

    def _on_tree_double_click(self, _event=None) -> None:
        if self._selected_index is None:
            return
        clip = self.clips[self._selected_index]
        self.in_point, self.out_point = clip.start, clip.end
        self._sync_in_out()
        self._goto(clip.start)
        self._set_status("選択したクリップを In/Out に読み込みました。")

    def _select_clip_index(self, index: int) -> None:
        if 0 <= index < len(self.clips):
            self.tree.selection_set(str(index))
            self.tree.see(str(index))
            self._selected_index = index
            self._on_tree_double_click()

    # ==================================================================
    # 書き出し
    # ==================================================================
    def choose_output_dir(self) -> None:
        initial = self.output_dir_var.get() or self.settings.get("last_dir") \
            or os.path.expanduser("~")
        path = filedialog.askdirectory(title="保存先フォルダを選択", initialdir=initial)
        if path:
            self.output_dir_var.set(path)

    def reveal_output_dir(self) -> None:
        path = self.output_dir_var.get().strip()
        if not path or not os.path.isdir(path):
            self._set_status("保存先フォルダが存在しません。", error=True)
            return
        try:
            if sys.platform == "darwin":
                popen_hidden(["open", path])
            elif sys.platform == "win32":
                os.startfile(path)  # type: ignore[attr-defined]
            else:
                popen_hidden(["xdg-open", path])
        except OSError as exc:
            self._set_status("フォルダを開けませんでした: {}".format(exc), error=True)

    def _collect_clips(self) -> Optional[List[Clip]]:
        """現在のモードに応じて書き出すクリップ一覧を返す。"""
        if self.mode_var.get() == MODE_SINGLE:
            clip = self.current_clip()
            if clip is None:
                self._set_status("In/Out を指定してください。", error=True)
                return None
            error = clip.validate(self.engine.duration)
            if error:
                messagebox.showwarning(APP_NAME, error)
                return None
            return [clip]

        if not len(self.clips):
            messagebox.showwarning(
                APP_NAME, "リストが空です。In/Out を指定して「＋ リストに追加」を押してください。")
            return None
        for index, clip in enumerate(self.clips, start=1):
            error = clip.validate(self.engine.duration)
            if error:
                messagebox.showwarning(APP_NAME, "{} 番目のクリップ: {}".format(index, error))
                return None
        return self.clips.items

    def start_export(self) -> None:
        if self.exporter is not None and self.exporter.is_alive():
            return
        if not self.source_path:
            self._set_status("先に動画を読み込んでください。", error=True)
            return
        try:
            require_ffmpeg()
        except FFmpegNotFound as exc:
            messagebox.showerror(APP_NAME, str(exc))
            return

        clips = self._collect_clips()
        if not clips:
            return

        output_dir = self.output_dir_var.get().strip() or os.path.dirname(self.source_path)
        try:
            os.makedirs(output_dir, exist_ok=True)
        except OSError as exc:
            messagebox.showerror(APP_NAME, "保存先フォルダを作成できません。\n{}".format(exc))
            return
        self.output_dir_var.set(output_dir)

        settings = self.export_settings()

        # GIF は長いと極端に重く・大きくなるので確認する
        if settings.is_gif:
            longest = max(clip.duration for clip in clips)
            if longest > GIF_MAX_SECONDS:
                if not messagebox.askyesno(APP_NAME, (
                        "GIF に {:.1f} 秒のクリップが含まれています。\n"
                        "長い GIF はファイルサイズが非常に大きくなり、書き出しにも"
                        "時間がかかります。\n\n続行しますか？").format(longest)):
                    return

        items = plan_exports(self.source_path, clips, output_dir, settings)
        self.engine.pause()
        self._update_play_button()

        self.exporter = Exporter(self.source_path, items, settings)
        self.exporter.start()
        self.progress.set(0)
        self.progress_var.set("0 / {} 準備中…".format(len(items)))
        self._set_status("書き出しを開始しました（{} 件・{}）。".format(
            len(items), settings.describe()))
        self._update_ui_state()

    def cancel_export(self) -> None:
        if self.exporter is not None and self.exporter.is_alive():
            self.exporter.cancel()
            self.progress_var.set("中止しています…")
            self._set_status("書き出しを中止しています…")

    def _poll_exporter(self) -> None:
        exporter = self.exporter
        if exporter is None:
            return
        while True:
            event = exporter.poll_event()
            if event is None:
                break
            kind, payload = event
            if kind == "progress":
                self.progress.set(payload["overall"])
                self.progress_var.set("{} / {}  {:.0f}%".format(
                    payload["index"] + 1, payload["total"], payload["clip"] * 100))
            elif kind == "item":
                status = payload["status"]
                if status == "start":
                    self._set_status("書き出し中: {} ({}/{})".format(
                        payload["filename"], payload["index"] + 1, payload["total"]))
                elif status == "retry":
                    self._set_status(
                        "{}: ストリームコピーに失敗したため再エンコードで再試行します…".format(
                            payload["filename"]))
                elif status == "error":
                    self._set_status("失敗: {}".format(payload["filename"]), error=True)
            elif kind == "done":
                self._finish_export(payload["summary"])

    def _finish_export(self, summary) -> None:
        self.exporter = None
        self._update_ui_state()

        if summary.cancelled:
            self.progress.set(0)
            self.progress_var.set("中止しました")
            self._set_status("書き出しを中止しました。")
            return

        self.progress.set(1.0 if summary.succeeded else 0.0)
        count = len(summary.succeeded)
        self.progress_var.set("完了 {} 件".format(count))

        lines = ["{} 件のファイルを書き出しました。".format(count)]
        if summary.reencoded:
            lines.append("")
            lines.append("※ 次のファイルはストリームコピーできず再エンコードしました:")
            lines.extend("  ・" + name for name in summary.reencoded[:5])
        if summary.failed:
            lines.append("")
            lines.append("失敗 {} 件:".format(len(summary.failed)))
            for name, message in summary.failed[:5]:
                lines.append("  ・{}: {}".format(name, message.splitlines()[0] if message else ""))

        if summary.failed:
            messagebox.showerror(APP_NAME, "\n".join(lines))
            self._set_status("書き出しが一部失敗しました。", error=True)
            return

        self._set_status("書き出し完了: {} 件".format(count))
        if count and messagebox.askyesno(
                APP_NAME, "\n".join(lines) + "\n\n保存先フォルダを開きますか？"):
            self.reveal_output_dir()

    # ==================================================================
    # 描画ループ
    # ==================================================================
    def _frame_loop(self) -> None:
        """描画専用ループ。

        ここでやるのは「キューに届いたフレームを Tk へ転送する」ことだけ。
        リサイズも色変換も再生スレッド側で終わっているので、1 回あたり
        1ms 程度で済み、60fps の動画でも取りこぼさない。
        """
        if self._closing:
            return
        frame = self.engine.poll_frame()
        if frame is not None:
            self._show_frame(frame[1])
            self._shown_frames += 1
        self._frame_job = self.after(self.FRAME_POLL_MS, self._frame_loop)

    def _state_loop(self) -> None:
        """描画以外の更新をまとめて行うループ (25Hz)。

        タイムコードのラベル更新や再生ヘッドの移動は Tk の再描画を伴うため、
        フレーム描画とは別の遅い周期で回す。
        """
        if self._closing:
            return
        while True:
            event = self.engine.poll_event()
            if event is None:
                break
            if event[0] == "eof":
                self._update_play_button()
                self._set_status("再生が終端に到達しました。")
            elif event[0] == "catchup":
                self._set_status(
                    "映像が {:.0f}ms 遅れたため音声位置へ同期し直しました。"
                    .format(float(event[1]) * 1000))

        if self.engine.is_loaded:
            position = self.engine.position
            self.position_var.set(format_timecode(position))
            if not self.timeline.scrubbing:
                self.timeline.set_position(position)

        self._poll_analyzer()
        self._poll_exporter()
        self._update_fps_readout()

        self._tick += 1
        if self._tick % 12 == 0:      # 約 0.5 秒ごと
            self._check_appearance_drift()

        self._state_job = self.after(self.STATE_POLL_MS, self._state_loop)

    def _on_fps_toggle(self) -> None:
        """FPS 表示スイッチの切り替え。"""
        if self.show_fps_var.get():
            self._set_status("FPS 表示: ON")
        else:
            self.fps_var.set("")
            self._set_status("FPS 表示: OFF")

    def _update_fps_readout(self) -> None:
        """実際に画面へ出ているフレームレートを 1 秒ごとに更新する。"""
        now = time.perf_counter()
        if not self.show_fps_var.get():
            # OFF のときは計測だけ止めて表示も消す
            if self.fps_var.get():
                self.fps_var.set("")
            self._fps_window = now
            self._shown_frames = 0
            return

        if not self.engine.is_playing:
            if self.fps_var.get():
                self.fps_var.set("")
            self._fps_window = now
            self._shown_frames = 0
            return

        elapsed = now - self._fps_window
        if elapsed >= 1.0:
            fps = self._shown_frames / elapsed
            self.fps_var.set("{:.1f} FPS".format(fps))
            self._fps_window = now
            self._shown_frames = 0

    def _poll_analyzer(self) -> None:
        """解析スレッドからの結果をタイムラインへ反映する。"""
        while True:
            event = self.analyzer.poll_event()
            if event is None:
                return
            kind, payload = event
            if kind == "keyframes":
                self.keyframes = list(payload)
                self.timeline.set_keyframes(self.keyframes)
            elif kind == "thumbnails":
                self.timeline.set_thumbnails(payload)
                self._thumbnail_count = len(payload)
            elif kind == "done":
                pass
            self._update_analysis_label(done=(kind == "done"))

    def _update_analysis_label(self, done: bool = False) -> None:
        parts = []
        if self.keyframes:
            parts.append("KF {}".format(len(self.keyframes)))
        count = getattr(self, "_thumbnail_count", 0)
        if count:
            parts.append("サムネ {}".format(count))
        if not parts:
            self.analysis_var.set("解析中…")
        else:
            self.analysis_var.set(" ".join(parts) + ("" if done else " …"))

    def _show_frame(self, image) -> None:
        """フレームを Tk へ転送する (UI スレッドで唯一残る描画処理)。

        PhotoImage は Tcl インタプリタを触るためメインスレッドでしか作れない。
        そのぶんここは徹底的に軽くする:

        * 画像サイズが変わらない限り PhotoImage を作り直さず paste で中身だけ差替
        * キャンバスのアイテムも作り直さない
        * 位置合わせ (coords) はサイズ変更時にだけ行う (_sync_canvas_size)
        * winfo_width() などの Tcl 呼び出しを毎フレーム行わない
        """
        try:
            if (self._photo is None or self._image_item is None
                    or self._photo_size != image.size):
                self._photo = ImageTk.PhotoImage(image)  # GC 防止に参照を保持
                self._photo_size = image.size
                self.canvas.delete("all")
                center_x, center_y = self._canvas_center
                self._image_item = self.canvas.create_image(
                    center_x, center_y, image=self._photo, anchor="center")
            else:
                self._photo.paste(image)
        except Exception:
            self._photo = None
            self._image_item = None

    def _draw_placeholder(self, dropping: bool = False) -> None:
        self.canvas.delete("all")
        self._image_item = None
        self._photo = None
        width = max(self.canvas.winfo_width(), 1)
        height = max(self.canvas.winfo_height(), 1)

        if dropping:
            headline, tint = "ここにドロップして読み込む", color("accent")
        elif self.dnd_ready:
            headline, tint = "動画ファイルをドラッグ＆ドロップ", color("text_dim")
        else:
            headline, tint = "動画ファイルを開いてください", color("text_dim")

        self.canvas.create_text(
            width // 2, height // 2 - 14, text=headline,
            fill=tint, font=(UI_FAMILY, 16))
        self.canvas.create_text(
            width // 2, height // 2 + 16,
            text="対応形式: MP4 / MOV / AVI / MKV / WebM",
            fill=color("border"), font=(UI_FAMILY, 12))

    def _on_canvas_resize(self, _event=None) -> None:
        if self._resize_job is not None:
            self.after_cancel(self._resize_job)
        self._resize_job = self.after(120, self._sync_canvas_size)

    def _sync_canvas_size(self) -> None:
        self._resize_job = None
        canvas_width = self.canvas.winfo_width()
        canvas_height = self.canvas.winfo_height()
        self._canvas_center = (canvas_width // 2, canvas_height // 2)
        if self._image_item is not None:
            try:  # 既存アイテムは作り直さず、中心だけ合わせ直す
                self.canvas.coords(self._image_item, *self._canvas_center)
            except tk.TclError:
                self._image_item = None

        width = max(canvas_width - 4, 16)
        height = max(canvas_height - 4, 16)
        self.engine.set_display_size(width, height)
        if self.engine.is_loaded:
            if not self.engine.is_playing:
                self.engine.seek(self.engine.position)  # 新しいサイズで描き直す
        else:
            self._draw_placeholder()

    # ==================================================================
    # 状態更新 / 終了処理
    # ==================================================================
    def _on_mode_change(self, value: str) -> None:
        self._set_clip_panel_visible(value == MODE_BATCH)
        self._update_ui_state()

    def _set_clip_panel_visible(self, visible: bool) -> None:
        """クリップ一覧の表示切り替え。

        空の行に weight が残ると単一モードで隙間ができるため、
        表示状態に合わせて row の weight も切り替える。
        """
        if visible:
            self.grid_rowconfigure(4, weight=1, minsize=150)
            self.clip_panel.grid()
        else:
            self.grid_rowconfigure(4, weight=0, minsize=0)
            self.clip_panel.grid_remove()

    def _on_copy_toggle(self) -> None:
        if self.copy_var.get():
            self._set_status("高速無劣化カット: キーフレーム単位でカットされます。")
        else:
            self._set_status("再エンコード: 指定位置ぴったりで切り出しますが時間がかかります。")

    def _update_ui_state(self) -> None:
        loaded = self.engine.is_loaded
        exporting = self.exporter is not None and self.exporter.is_alive()
        batch = self.mode_var.get() == MODE_BATCH

        state = "normal" if loaded and not exporting else "disabled"
        for button in self._nav_buttons:
            button.configure(state="normal" if loaded else "disabled")

        audio_state = "normal" if self.engine.has_audio else "disabled"
        self.mute_button.configure(state=audio_state)
        self.volume_slider.configure(state=audio_state)
        for widget in (self.set_in_button, self.set_out_button):
            widget.configure(state=state)
        self.add_clip_button.configure(state=state)

        self._set_clip_panel_visible(batch)

        has_target = len(self.clips) > 0 if batch else loaded
        self.export_button.configure(
            state="normal" if (loaded and has_target and not exporting) else "disabled",
            text="書き出し中…" if exporting else "書き出し")
        self.cancel_button.configure(state="normal" if exporting else "disabled")
        self._update_play_button()

    def _set_status(self, message: str, error: bool = False) -> None:
        self.status_var.set(message)
        self.status_label.configure(
            text_color=COLORS["danger"] if error else COLORS["text_dim"])
        if self._status_job is not None:
            self.after_cancel(self._status_job)
        self._status_job = self.after(8000, lambda: self.status_var.set(""))

    def _check_ffmpeg(self) -> None:
        path = find_ffmpeg()
        if path:
            self.ffmpeg_label.configure(text="ffmpeg: {}".format(os.path.basename(path)))
        else:
            self.ffmpeg_label.configure(text="ffmpeg: 未検出", text_color=COLORS["danger"])
            self.after(400, lambda: messagebox.showwarning(
                APP_NAME,
                "ffmpeg が見つかりませんでした。\n\n"
                "プレビューは使えますが、書き出しには ffmpeg が必要です。\n"
                "・macOS: brew install ffmpeg\n"
                "・Windows: https://ffmpeg.org/ から入手して PATH に追加\n"
                "・共通: pip install imageio-ffmpeg"))

    def show_shortcuts(self) -> None:
        messagebox.showinfo(APP_NAME, (
            "キーボードショートカット\n\n"
            "スペース       再生 / 一時停止\n"
            "I / O          In 点 / Out 点をセット\n"
            "A              リストに追加（複数一括モード）\n"
            "M              音声のミュート切り替え\n"
            "← / →          1 フレーム移動\n"
            "Shift + ← / →  5 秒移動\n"
            "Home / End     先頭 / 末尾へ\n"
            "Delete         選択中のクリップを削除\n"
            "Ctrl(⌘) + O    動画を開く\n"
            "Ctrl(⌘) + E    書き出し\n"
            "Esc            書き出しを中止"))

    def show_about(self) -> None:
        messagebox.showinfo(APP_NAME, (
            "{} v{}\n\n"
            "シンプルで軽快な動画切り出しツール。\n"
            "プレビューは OpenCV、音声は miniaudio、切り出しは ffmpeg を使用しています。\n"
            "動画ファイルはウィンドウへのドラッグ＆ドロップでも読み込めます。\n\n"
            "高速無劣化カットは再エンコードを行わないため一瞬で終わりますが、\n"
            "カット位置は最寄りのキーフレームに丸められます。\n"
            "フレーム単位で正確に切りたい場合はチェックを外してください。"
        ).format(APP_NAME, APP_VERSION))

    def _on_close(self) -> None:
        if self.exporter is not None and self.exporter.is_alive():
            if not messagebox.askyesno(APP_NAME, "書き出し中です。中止して終了しますか？"):
                return
            self.exporter.cancel()
            self.exporter.join(timeout=5)

        self.settings.update({
            "geometry": self.geometry(),
            "output_dir": self.output_dir_var.get(),
            "container": self.container_var.get(),
            "stream_copy": bool(self.copy_var.get()),
            "mode": self.mode_var.get(),
            "muted": bool(self.muted_var.get()),
            "volume": round(float(self.volume_var.get()), 3),
            "snap_keyframes": bool(self.snap_var.get()),
            "audio_mode": self.audio_mode_var.get(),
            "video_preset": self.preset_var.get(),
            "theme": self.theme_var.get(),
            "show_fps": bool(self.show_fps_var.get()),
        })
        save_settings(self.settings)

        # 予約済みの after を全て止めてから破棄する。
        # 残っていると破棄後に発火して "invalid command name" が出る
        # (CustomTkinter 自身の DPI 監視なども含めて解除する)。
        self._closing = True
        try:
            for job in self.tk.eval("after info").split():
                try:
                    self.after_cancel(job)
                except Exception:
                    pass
        except Exception:
            pass
        self._frame_job = self._state_job = None

        self.analyzer.cancel()
        self.engine.close()
        self.destroy()
