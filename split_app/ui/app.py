"""Split のメインウィンドウ。"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import List, Optional, Sequence, Tuple

import customtkinter as ctk
from PIL import ImageTk

try:  # ドラッグ＆ドロップは任意機能。無くてもアプリは起動する。
    from tkinterdnd2 import DND_FILES, TkinterDnD

    DND_AVAILABLE = True
except Exception:  # pragma: no cover - 環境依存
    DND_FILES = None
    TkinterDnD = None
    DND_AVAILABLE = False

from .. import playlist as playlist_mod
from .. import project as project_mod
from ..analysis import MediaAnalyzer, nearest_keyframe
from ..clips import SORT_MODES, SORT_TIME, Clip, ClipList, render_name, template_error
from ..config import (APP_NAME, APP_VERSION, AUDIO_BOTH, AUDIO_MODES, COLORS,
                      DEFAULT_NAME_TEMPLATE, GIF_MAX_SECONDS,
                      KEYFRAME_SNAP_TOLERANCE, MERGE_SUFFIX, MIN_CLIP_DURATION,
                      NAME_TEMPLATE_VARIABLES, ON_CLIP_TEXT, ON_IN_TEXT,
                      ON_OUT_TEXT, OPEN_FILETYPES, OUTPUT_CONTAINERS,
                      POSTROLL_SECONDS, PRESET_GIF, PRESET_ORIGINAL,
                      PREROLL_SECONDS, REVIEW_TAIL_SECONDS, SAME_AS_SOURCE,
                      SUPPORTED_EXTENSIONS, THEME_SYSTEM, THEMES,
                      VIDEO_PRESETS, load_settings, save_settings)
from ..exporter import Exporter, plan_exports, plan_merge
from ..ffmpeg_tools import (CropRect, ExportSettings, FFmpegNotFound,
                            find_ffmpeg, popen_hidden, require_ffmpeg)
from ..player import PlaybackEngine
from ..timecode import format_duration, format_timecode, parse_timecode
from ..video_source import VideoOpenError
from ..waveform import WaveformAnalyzer
from .dialogs import ExportResultDialog, PlaylistDialog
from .theme import (PAD_ITEM, PAD_SECTION, RADIUS_PILL, UI_FAMILY,
                    apply_window_icon, color, current_mode, font,
                    setup_appearance, setup_ttk_styles)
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
        self.waveform = WaveformAnalyzer()
        self.exporter: Optional[Exporter] = None
        self._merged_export = False     # 直前の書き出しが結合だったか
        self.keyframes: List[float] = []
        self._thumbnail_count = 0
        self._wave_ready = False
        self._applied_mode = ""
        self._tick = 0

        # source_path は ffmpeg へ渡す入力 (連結時はプレイリストのリストファイル)。
        # source_paths は実体のファイル一覧で、書き出しと保存はこちらを使う。
        self.source_path: Optional[str] = None
        self.source_paths: List[str] = []
        self.playlist: Optional[playlist_mod.Playlist] = None
        self.project_path: Optional[str] = None
        self.info = None
        self.in_point: Optional[float] = None
        self.out_point: Optional[float] = None

        # ループ再生と確認再生 (プレロール / ポストロール)
        self._review_until: Optional[float] = None
        self._summary_text = ""

        # クロップ範囲は解像度に依存しない 0.0-1.0 の割合 (x, y, w, h) で持つ。
        # プロキシデコードで表示サイズが変わっても指定がずれない。
        self.crop_rect: Optional[Tuple[float, float, float, float]] = None
        self._crop_drag: Optional[Tuple[int, int]] = None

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
        self._apply_window_icon()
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
        self.show_wave_var = tk.BooleanVar(
            value=self.settings.get("show_waveform", True))
        self.crop_var = tk.BooleanVar(value=False)      # クロップ編集モード
        self.crop_info_var = tk.StringVar(value="全体")
        self.name_template_var = tk.StringVar(
            value=self.settings.get("name_template", DEFAULT_NAME_TEMPLATE))
        self.merge_var = tk.BooleanVar(value=self.settings.get("merge_clips", False))
        self.loop_var = tk.BooleanVar(value=self.settings.get("loop", False))
        self.clip_sort_var = tk.StringVar(
            value=self.settings.get("clip_sort", SORT_TIME))
        self.source_var = tk.StringVar(value="")

        setup_ttk_styles(self)
        self._build_menu()
        self._build_layout()
        self._bind_keys()

        self._setup_dnd()

        self.engine.set_muted(bool(self.muted_var.get()))
        self.engine.set_volume(float(self.volume_var.get()))

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.timeline.set_waveform_visible(bool(self.show_wave_var.get()))
        self._applied_mode = current_mode()
        self._on_export_option_change()
        self.status_var.set("動画を開いてください。")
        self._update_ui_state()
        self._check_ffmpeg()
        self._frame_job = self.after(self.FRAME_POLL_MS, self._frame_loop)
        self._state_job = self.after(self.STATE_POLL_MS, self._state_loop)

    def _apply_window_icon(self) -> None:
        """ウィンドウとタスクバーのアイコンを設定する。

        CustomTkinter がウィンドウを組み直す際に設定が飛ぶことがあるので、
        少し遅らせてもう一度適用する。
        """
        apply_window_icon(self)
        self.after(300, lambda: apply_window_icon(self))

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
        file_menu.add_command(label="フォルダを開く…（連続タイムライン）",
                              accelerator="Ctrl+Shift+O", command=self.open_folder)
        file_menu.add_separator()
        file_menu.add_command(label="プロジェクトを開く…", command=self.open_project)
        file_menu.add_command(label="プロジェクトを保存", accelerator="Ctrl+S",
                              command=self.save_project)
        file_menu.add_command(label="名前を付けて保存…",
                              accelerator="Ctrl+Shift+S",
                              command=lambda: self.save_project(as_new=True))
        file_menu.add_separator()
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
        view_menu.add_checkbutton(label="音声波形を表示", variable=self.show_wave_var,
                                  command=self._on_waveform_toggle)
        view_menu.add_checkbutton(label="In-Out をループ再生", variable=self.loop_var,
                                  command=self._on_loop_toggle)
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
        bar = ctk.CTkFrame(self, fg_color=COLORS["panel"], corner_radius=0, height=60)
        bar.grid(row=row, column=0, sticky="ew")
        bar.grid_columnconfigure(2, weight=1)
        bar.grid_propagate(False)

        ctk.CTkLabel(bar, text=APP_NAME, font=font(23, "bold"),
                     text_color=COLORS["accent"]).grid(
            row=0, column=0, padx=(PAD_SECTION, 7), pady=14, sticky="w")
        ctk.CTkLabel(bar, text="v" + APP_VERSION, font=font(10),
                     text_color=COLORS["text_dim"]).grid(
            row=0, column=1, padx=(0, 18), pady=(20, 10), sticky="sw")

        self.file_label = ctk.CTkLabel(
            bar, text="動画が選択されていません", font=font(12),
            text_color=COLORS["text_dim"], anchor="w")
        self.file_label.grid(row=0, column=2, sticky="ew", padx=PAD_ITEM)

        ctk.CTkLabel(bar, text="テーマ", font=font(11, "bold"),
                     text_color=COLORS["text_dim"]).grid(
            row=0, column=3, padx=(0, 8), sticky="e")
        # ヘッダは panel (ライトでは白) の上なので、メニューの面は panel_alt。
        # field (白) にすると白地に白で輪郭が消えてしまう。
        ctk.CTkOptionMenu(
            bar, variable=self.theme_var, values=list(THEMES), width=100, height=32,
            font=font(12), command=self._on_theme_change,
            fg_color=COLORS["panel_alt"], button_color=COLORS["border"],
            button_hover_color=COLORS["accent"]).grid(row=0, column=4, padx=(0, 14))

        ctk.CTkButton(bar, text="フォルダ", width=92, height=36,
                      font=font(13), command=self.open_folder,
                      fg_color=COLORS["panel_alt"], hover_color=COLORS["hover"],
                      text_color=COLORS["text"]).grid(row=0, column=5, padx=(0, 8))
        ctk.CTkButton(bar, text="動画を開く", width=128, height=36,
                      font=font(13, "bold"), command=self.open_video,
                      fg_color=COLORS["accent"], hover_color=COLORS["accent_hover"]
                      ).grid(row=0, column=6, padx=(0, PAD_SECTION), pady=12)

    def _build_preview(self, row: int) -> None:
        wrap = ctk.CTkFrame(self, fg_color=COLORS["bg"], corner_radius=0)
        wrap.grid(row=row, column=0, sticky="nsew")
        wrap.grid_columnconfigure(0, weight=1)
        wrap.grid_rowconfigure(0, weight=1)

        # プレビューは 1px のスモーキーな輪郭で囲って面を締める
        # (tk.Canvas は角丸にできないため、枠線で「板」らしさを出す)。
        self.canvas = tk.Canvas(wrap, bg=color("preview_bg"), bd=0,
                                highlightthickness=1,
                                highlightbackground=color("border"),
                                highlightcolor=color("border"))
        self.canvas.grid(row=0, column=0, sticky="nsew",
                         padx=PAD_SECTION, pady=(PAD_ITEM * 2, PAD_ITEM))
        self.canvas.bind("<Configure>", self._on_canvas_resize)
        # クロップ編集中はドラッグで矩形選択、それ以外は従来どおり再生トグル
        self.canvas.bind("<Button-1>", self._on_canvas_press)
        self.canvas.bind("<B1-Motion>", self._on_canvas_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_canvas_release)

    def _build_transport(self, row: int) -> None:
        frame = ctk.CTkFrame(self, fg_color=COLORS["panel"], corner_radius=0)
        frame.grid(row=row, column=0, sticky="ew")
        frame.grid_columnconfigure(0, weight=1)

        self.timeline = Timeline(
            frame, on_seek=self._on_timeline_seek, on_scrub=self._on_scrub,
            on_clip_select=self._select_clip_index)
        self.timeline.grid(row=0, column=0, sticky="ew", padx=PAD_SECTION, pady=(8, 0))

        controls = ctk.CTkFrame(frame, fg_color="transparent")
        controls.grid(row=1, column=0, sticky="ew", padx=PAD_SECTION, pady=(2, 10))
        controls.grid_columnconfigure(0, weight=1, uniform="tp")
        controls.grid_columnconfigure(2, weight=1, uniform="tp")

        # 左: タイムコード (画面で一番大きい数字。等幅で桁を揃える)
        tc = ctk.CTkFrame(controls, fg_color="transparent")
        tc.grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(tc, textvariable=self.position_var, font=font(22, "bold", mono=True),
                     text_color=COLORS["text"]).pack(side="left")
        ctk.CTkLabel(tc, textvariable=self.duration_var, font=font(12, mono=True),
                     text_color=COLORS["text_dim"]).pack(side="left", padx=(9, 0), pady=(7, 0))

        # 中央: 再生コントロール
        center = ctk.CTkFrame(controls, fg_color="transparent")
        center.grid(row=0, column=1)
        self._nav_buttons: List[ctk.CTkButton] = []

        def nav(text, command, width=44, tooltip=""):
            btn = ctk.CTkButton(
                center, text=text, width=width, height=34, font=font(13),
                fg_color=COLORS["panel_alt"], hover_color=COLORS["hover"],
                text_color=COLORS["text"], command=command)
            btn.pack(side="left", padx=4)
            self._nav_buttons.append(btn)
            return btn

        nav("|◀", lambda: self.engine.seek(0))
        nav("-5s", lambda: self.engine.skip(-5))
        nav("◀|", lambda: self.engine.step(-1))
        self.play_button = ctk.CTkButton(
            center, text="▶  再生", width=118, height=36, font=font(14, "bold"),
            fg_color=COLORS["accent"], hover_color=COLORS["accent_hover"],
            command=self.toggle_play)
        self.play_button.pack(side="left", padx=9)
        self._nav_buttons.append(self.play_button)
        nav("|▶", lambda: self.engine.step(1))
        nav("+5s", lambda: self.engine.skip(5))
        nav("▶|", lambda: self.engine.seek(max(0.0, self.engine.duration - 0.05)))

        # 右: 音声コントロール (メディア情報はステータスバーへ)
        audio_box = ctk.CTkFrame(controls, fg_color="transparent")
        audio_box.grid(row=0, column=2, sticky="e")

        self.wave_switch = ctk.CTkSwitch(
            audio_box, text="波形", variable=self.show_wave_var,
            font=font(11), command=self._on_waveform_toggle,
            switch_width=32, switch_height=15, width=66,
            progress_color=COLORS["accent"], text_color=COLORS["text_dim"])
        self.wave_switch.pack(side="left", padx=(0, 14))

        self.mute_button = ctk.CTkButton(
            audio_box, text="🔊", width=42, height=34, font=font(14),
            fg_color=COLORS["panel_alt"], hover_color=COLORS["hover"],
            text_color=COLORS["text"], command=self.toggle_mute)
        self.mute_button.pack(side="left")

        self.volume_slider = ctk.CTkSlider(
            audio_box, from_=0.0, to=1.0, number_of_steps=20, width=104, height=16,
            variable=self.volume_var, command=self._on_volume_change,
            fg_color=COLORS["track"], progress_color=COLORS["accent"],
            button_color=COLORS["accent"], button_hover_color=COLORS["accent_hover"])
        self.volume_slider.pack(side="left", padx=(10, 0))

    def _build_marks(self, row: int) -> None:
        frame = ctk.CTkFrame(self, fg_color=COLORS["panel_alt"], corner_radius=0)
        frame.grid(row=row, column=0, sticky="ew")
        frame.grid_columnconfigure(6, weight=1)

        # モード切り替え
        ctk.CTkLabel(frame, text="モード", font=font(11, "bold"),
                     text_color=COLORS["text_dim"]).grid(
            row=0, column=0, padx=(PAD_SECTION, 8), pady=(10, 0), sticky="w")
        self.mode_button = ctk.CTkSegmentedButton(
            frame, values=[MODE_SINGLE, MODE_BATCH], variable=self.mode_var, width=124,
            font=font(12, "bold"), command=self._on_mode_change,
            selected_color=COLORS["accent"], selected_hover_color=COLORS["accent_hover"])
        self.mode_button.grid(row=1, column=0, padx=(PAD_SECTION, 14), pady=(3, 12),
                              sticky="w")

        # In 点
        ctk.CTkLabel(frame, text="In 点", font=font(11, "bold"),
                     text_color=COLORS["in"]).grid(
            row=0, column=1, padx=(0, PAD_ITEM), pady=(10, 0), sticky="w")
        in_row = ctk.CTkFrame(frame, fg_color="transparent")
        in_row.grid(row=1, column=1, padx=(0, 12), pady=(3, 12), sticky="w")
        self.in_entry = ctk.CTkEntry(in_row, textvariable=self.in_var, width=100,
                                     height=34, font=font(13, mono=True), justify="center")
        self.in_entry.pack(side="left")
        self.in_entry.bind("<Return>", lambda _e: self._apply_in_entry())
        self.in_entry.bind("<FocusOut>", lambda _e: self._apply_in_entry())
        self.set_in_button = ctk.CTkButton(
            in_row, text="セット", width=52, height=34, font=font(12, "bold"),
            fg_color=COLORS["in"], hover_color=COLORS["in_hover"], text_color=ON_IN_TEXT,
            command=self.set_in_point)
        self.set_in_button.pack(side="left", padx=5)
        ctk.CTkButton(in_row, text="⇥", width=30, height=34, font=font(12),
                      fg_color=COLORS["panel"], hover_color=COLORS["hover"],
                      text_color=COLORS["text"],
                      command=lambda: self._goto(self.in_point)).pack(side="left")

        # Out 点
        ctk.CTkLabel(frame, text="Out 点", font=font(11, "bold"),
                     text_color=COLORS["out"]).grid(
            row=0, column=2, padx=(0, PAD_ITEM), pady=(10, 0), sticky="w")
        out_row = ctk.CTkFrame(frame, fg_color="transparent")
        out_row.grid(row=1, column=2, padx=(0, 12), pady=(3, 12), sticky="w")
        self.out_entry = ctk.CTkEntry(out_row, textvariable=self.out_var, width=100,
                                      height=34, font=font(13, mono=True), justify="center")
        self.out_entry.pack(side="left")
        self.out_entry.bind("<Return>", lambda _e: self._apply_out_entry())
        self.out_entry.bind("<FocusOut>", lambda _e: self._apply_out_entry())
        self.set_out_button = ctk.CTkButton(
            out_row, text="セット", width=52, height=34, font=font(12, "bold"),
            fg_color=COLORS["out"], hover_color=COLORS["out_hover"],
            text_color=ON_OUT_TEXT, command=self.set_out_point)
        self.set_out_button.pack(side="left", padx=5)
        ctk.CTkButton(out_row, text="⇥", width=30, height=34, font=font(12),
                      fg_color=COLORS["panel"], hover_color=COLORS["hover"],
                      text_color=COLORS["text"],
                      command=lambda: self._goto(self.out_point)).pack(side="left")

        # 長さ
        ctk.CTkLabel(frame, text="長さ", font=font(11, "bold"),
                     text_color=COLORS["text_dim"]).grid(
            row=0, column=3, padx=(0, PAD_ITEM), pady=(10, 0), sticky="w")
        self.length_label = ctk.CTkLabel(
            frame, textvariable=self.length_var, font=font(16, "bold", mono=True),
            text_color=COLORS["text"])
        self.length_label.grid(row=1, column=3, padx=(0, 14), pady=(3, 12), sticky="w")

        # キーフレームスナップ
        ctk.CTkLabel(frame, text="精度", font=font(11, "bold"),
                     text_color=COLORS["text_dim"]).grid(
            row=0, column=4, padx=(0, PAD_ITEM), pady=(10, 0), sticky="w")
        self.snap_check = ctk.CTkCheckBox(
            frame, text="キーフレームに吸着", variable=self.snap_var,
            font=font(12), checkbox_width=19, checkbox_height=19,
            fg_color=COLORS["accent"], hover_color=COLORS["accent_hover"],
            command=self._on_snap_toggle)
        self.snap_check.grid(row=1, column=4, padx=(0, 12), pady=(3, 12), sticky="w")

        # 追加 / クリア
        action = ctk.CTkFrame(frame, fg_color="transparent")
        action.grid(row=1, column=5, pady=(3, 12), sticky="w")
        self.add_clip_button = ctk.CTkButton(
            action, text="＋ 追加", width=94, height=34, font=font(12, "bold"),
            fg_color=COLORS["clip"], hover_color=COLORS["clip_hover"],
            text_color=ON_CLIP_TEXT, command=self.add_clip)
        self.add_clip_button.pack(side="left")
        ctk.CTkButton(action, text="リセット", width=86, height=34, font=font(12),
                      fg_color=COLORS["panel"], hover_color=COLORS["hover"],
                      text_color=COLORS["text"],
                      command=self.reset_in_out).pack(side="left", padx=7)

        # --- 2 段目 --------------------------------------------------
        # 列をまたぐ 1 枚のフレームに載せる。個別の列に置くと 1 段目の
        # 列幅まで広がってしまい、狭いウィンドウで右端が切れるため。
        extra = ctk.CTkFrame(frame, fg_color="transparent")
        extra.grid(row=2, column=0, columnspan=7, sticky="ew",
                   padx=PAD_SECTION, pady=(0, 12))

        # 確認再生 (プレロール / ポストロール / ループ)
        ctk.CTkLabel(extra, text="確認", font=font(11, "bold"),
                     text_color=COLORS["text_dim"]).grid(
            row=0, column=0, padx=(0, 8), sticky="w")
        self.preroll_button = ctk.CTkButton(
            extra, text="In の {:.0f}秒前から".format(PREROLL_SECONDS),
            width=124, height=32, font=font(12),
            fg_color=COLORS["panel"], hover_color=COLORS["hover"],
            text_color=COLORS["text"], command=self.play_preroll)
        self.preroll_button.grid(row=0, column=1, padx=(0, 6))
        self.postroll_button = ctk.CTkButton(
            extra, text="Out の前後", width=104, height=32, font=font(12),
            fg_color=COLORS["panel"], hover_color=COLORS["hover"],
            text_color=COLORS["text"], command=self.play_postroll)
        self.postroll_button.grid(row=0, column=2, padx=(0, 6))
        self.loop_switch = ctk.CTkSwitch(
            extra, text="ループ再生", variable=self.loop_var, font=font(12),
            command=self._on_loop_toggle, switch_width=34, switch_height=16,
            progress_color=COLORS["accent"], text_color=COLORS["text"])
        self.loop_switch.grid(row=0, column=3, padx=(4, 22))

        # クロップ (プレビュー上のドラッグで範囲を決める)
        ctk.CTkLabel(extra, text="クロップ", font=font(11, "bold"),
                     text_color=COLORS["text_dim"]).grid(
            row=0, column=4, padx=(0, 8), sticky="w")
        crop_row = ctk.CTkFrame(extra, fg_color="transparent")
        crop_row.grid(row=0, column=5, sticky="w")
        self.crop_button = ctk.CTkButton(
            crop_row, text="範囲を指定", width=98, height=32, font=font(12, "bold"),
            fg_color=COLORS["panel"], hover_color=COLORS["hover"],
            text_color=COLORS["text"], command=self.toggle_crop_mode)
        self.crop_button.pack(side="left")
        self.crop_label = ctk.CTkLabel(
            crop_row, textvariable=self.crop_info_var, font=font(11, mono=True),
            text_color=COLORS["text_dim"], anchor="w", width=132)
        self.crop_label.pack(side="left", padx=(9, 0))
        self.crop_clear_button = ctk.CTkButton(
            crop_row, text="解除", width=54, height=32, font=font(12),
            fg_color=COLORS["panel"], hover_color=COLORS["hover"],
            text_color=COLORS["text"], command=self.clear_crop)
        self.crop_clear_button.pack(side="left")

    def _build_clip_panel(self, row: int) -> None:
        self.clip_panel = ctk.CTkFrame(self, fg_color=COLORS["panel"], corner_radius=0)
        self.clip_panel.grid(row=row, column=0, sticky="nsew")
        self.clip_panel.grid_columnconfigure(0, weight=1)
        self.clip_panel.grid_rowconfigure(1, weight=1)

        head = ctk.CTkFrame(self.clip_panel, fg_color="transparent")
        head.grid(row=0, column=0, columnspan=2, sticky="ew", padx=PAD_SECTION,
                  pady=(10, 4))
        head.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(head, text="切り出しリスト", font=font(13, "bold"),
                     text_color=COLORS["text"]).grid(row=0, column=0, sticky="w")
        self.clip_summary = ctk.CTkLabel(head, text="0 件", font=font(11, mono=True),
                                         text_color=COLORS["text_dim"])
        self.clip_summary.grid(row=0, column=1, sticky="w", padx=11)
        ctk.CTkLabel(head, text="並び順", font=font(11, "bold"),
                     text_color=COLORS["text_dim"]).grid(row=0, column=2, padx=(0, 6))
        ctk.CTkOptionMenu(
            head, variable=self.clip_sort_var, values=list(SORT_MODES),
            width=104, height=30, font=font(12), command=self._on_clip_sort,
            fg_color=COLORS["field"], button_color=COLORS["border"],
            button_hover_color=COLORS["accent"]).grid(row=0, column=3)

        # 一覧も 1px の輪郭で囲んでカードらしく見せる
        table_wrap = tk.Frame(self.clip_panel, bg=color("field"), bd=0,
                              highlightthickness=1,
                              highlightbackground=color("border"),
                              highlightcolor=color("border"))
        self.table_wrap = table_wrap
        table_wrap.grid(row=1, column=0, sticky="nsew", padx=(PAD_SECTION, 8),
                        pady=(0, 13))
        table_wrap.grid_rowconfigure(0, weight=1)
        table_wrap.grid_columnconfigure(0, weight=1)

        columns = ("no", "in", "out", "dur", "name", "note")
        self.tree = ttk.Treeview(
            table_wrap, columns=columns, show="headings", style="Split.Treeview",
            selectmode="browse", height=4)
        headings = (("no", "#", 46), ("in", "In 点", 128), ("out", "Out 点", 128),
                    ("dur", "長さ", 104), ("name", "出力名 (空欄=自動)", 240),
                    ("note", "メモ / ラベル", 260))
        for key, title, width in headings:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width,
                             anchor="center" if key in ("no", "in", "out", "dur") else "w",
                             stretch=(key == "note"))
        self.tree.grid(row=0, column=0, sticky="nsew")
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        self.tree.bind("<Double-1>", self._on_tree_double_click)

        scroll = ttk.Scrollbar(table_wrap, orient="vertical", command=self.tree.yview,
                               style="Split.Vertical.TScrollbar")
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scroll.set)

        side = ctk.CTkFrame(self.clip_panel, fg_color="transparent")
        side.grid(row=1, column=1, sticky="n", padx=(0, PAD_SECTION), pady=(0, 11))

        def side_button(text, command, position, color=None, hover=None):
            btn = ctk.CTkButton(
                side, text=text, width=110, height=30, font=font(11),
                fg_color=color or COLORS["panel_alt"],
                hover_color=hover or COLORS["hover"],
                text_color="#ffffff" if color else COLORS["text"],
                command=command)
            btn.grid(row=position[0], column=position[1], padx=3, pady=3)
            return btn

        side_button("現在値で更新", self.update_selected_clip, (0, 0))
        side_button("名前を変更", self.rename_selected_clip, (0, 1))
        side_button("メモを編集", self.edit_selected_note, (1, 0))
        side_button("一括リネーム", self.rename_all_clips, (1, 1))
        side_button("▲ 上へ", lambda: self.move_selected_clip(-1), (2, 0))
        side_button("▼ 下へ", lambda: self.move_selected_clip(1), (2, 1))
        side_button("削除", self.remove_selected_clip, (3, 0),
                    COLORS["danger"], COLORS["danger_hover"])
        side_button("全て消去", self.clear_clips, (3, 1))

    def _build_export_panel(self, row: int) -> None:
        frame = ctk.CTkFrame(self, fg_color=COLORS["panel_alt"], corner_radius=0)
        frame.grid(row=row, column=0, sticky="ew")
        frame.grid_columnconfigure(1, weight=1)

        # --- 保存先 ---
        ctk.CTkLabel(frame, text="保存先", font=font(11, "bold"),
                     text_color=COLORS["text_dim"]).grid(
            row=0, column=0, padx=(PAD_SECTION, 9), pady=(12, 5), sticky="w")
        self.output_entry = ctk.CTkEntry(
            frame, textvariable=self.output_dir_var, height=34, font=font(12),
            placeholder_text="書き出し先フォルダ")
        self.output_entry.grid(row=0, column=1, sticky="ew", pady=(12, 5))
        ctk.CTkButton(frame, text="参照…", width=72, height=34, font=font(12),
                      fg_color=COLORS["panel"], hover_color=COLORS["hover"],
                      text_color=COLORS["text"],
                      command=self.choose_output_dir).grid(
            row=0, column=2, padx=7, pady=(12, 5))
        ctk.CTkButton(frame, text="開く", width=58, height=34, font=font(12),
                      fg_color=COLORS["panel"], hover_color=COLORS["hover"],
                      text_color=COLORS["text"],
                      command=self.reveal_output_dir).grid(
            row=0, column=3, padx=(0, PAD_SECTION), pady=(12, 5))

        # --- ファイル名テンプレート / 結合 ---
        ctk.CTkLabel(frame, text="ファイル名", font=font(11, "bold"),
                     text_color=COLORS["text_dim"]).grid(
            row=1, column=0, padx=(PAD_SECTION, 9), pady=(0, 5), sticky="w")
        name_row = ctk.CTkFrame(frame, fg_color="transparent")
        name_row.grid(row=1, column=1, columnspan=3, sticky="ew",
                      padx=(0, PAD_SECTION), pady=(0, 5))
        name_row.grid_columnconfigure(0, weight=1)
        self.name_entry = ctk.CTkEntry(
            name_row, textvariable=self.name_template_var, height=32,
            font=font(12, mono=True), placeholder_text=DEFAULT_NAME_TEMPLATE)
        self.name_entry.grid(row=0, column=0, sticky="ew")
        self.name_entry.bind("<Return>", lambda _e: self._apply_name_template())
        self.name_entry.bind("<FocusOut>", lambda _e: self._apply_name_template())
        ctk.CTkButton(name_row, text="変数…", width=68, height=32, font=font(12),
                      fg_color=COLORS["panel"], hover_color=COLORS["hover"],
                      text_color=COLORS["text"],
                      command=self.show_name_variables).grid(
            row=0, column=1, padx=(7, 14))
        self.merge_check = ctk.CTkCheckBox(
            name_row, text="1 本に結合", variable=self.merge_var,
            font=font(12), checkbox_width=19, checkbox_height=19,
            fg_color=COLORS["accent"], hover_color=COLORS["accent_hover"],
            command=self._on_merge_toggle)
        self.merge_check.grid(row=0, column=2, sticky="w")

        # --- 出力オプション ---
        options = ctk.CTkFrame(frame, fg_color="transparent")
        options.grid(row=2, column=0, columnspan=4, sticky="ew", padx=PAD_SECTION,
                     pady=(3, 5))
        options.grid_columnconfigure(7, weight=1)

        def option_label(text, column):
            ctk.CTkLabel(options, text=text, font=font(11, "bold"),
                         text_color=COLORS["text_dim"]).grid(
                row=0, column=column, padx=(0, PAD_ITEM))

        option_label("形式", 0)
        self.container_menu = ctk.CTkOptionMenu(
            options, variable=self.container_var, values=list(OUTPUT_CONTAINERS),
            width=106, height=32, font=font(12), command=self._on_export_option_change,
            fg_color=COLORS["field"], button_color=COLORS["border"],
            button_hover_color=COLORS["accent"])
        self.container_menu.grid(row=0, column=1, padx=(0, 16))

        option_label("音声", 2)
        self.audio_menu = ctk.CTkOptionMenu(
            options, variable=self.audio_mode_var, values=list(AUDIO_MODES),
            width=170, height=32, font=font(12), command=self._on_export_option_change,
            fg_color=COLORS["field"], button_color=COLORS["border"],
            button_hover_color=COLORS["accent"])
        self.audio_menu.grid(row=0, column=3, padx=(0, 16))

        option_label("画質", 4)
        self.preset_menu = ctk.CTkOptionMenu(
            options, variable=self.preset_var, values=list(VIDEO_PRESETS),
            width=128, height=32, font=font(12), command=self._on_export_option_change,
            fg_color=COLORS["field"], button_color=COLORS["border"],
            button_hover_color=COLORS["accent"])
        self.preset_menu.grid(row=0, column=5, padx=(0, 18))

        self.copy_check = ctk.CTkCheckBox(
            options, text="高速無劣化カット", variable=self.copy_var,
            font=font(12), checkbox_width=19, checkbox_height=19,
            fg_color=COLORS["accent"], hover_color=COLORS["accent_hover"],
            command=self._on_export_option_change)
        self.copy_check.grid(row=0, column=6, sticky="w")

        # --- 進捗と実行ボタン ---
        bottom = ctk.CTkFrame(frame, fg_color="transparent")
        bottom.grid(row=3, column=0, columnspan=4, sticky="ew", padx=PAD_SECTION,
                    pady=(0, 12))
        bottom.grid_columnconfigure(0, weight=1)

        # 進捗バーは角丸のピル形に (0 の直角はこの画面で唯一浮いていた)
        self.progress = ctk.CTkProgressBar(
            bottom, height=6, corner_radius=RADIUS_PILL,
            fg_color=COLORS["track"], progress_color=COLORS["accent"])
        self.progress.grid(row=0, column=0, sticky="ew", pady=(0, 2))
        self.progress.set(0)
        ctk.CTkLabel(bottom, textvariable=self.progress_var, font=font(11, mono=True),
                     text_color=COLORS["text_dim"], width=180, anchor="e").grid(
            row=0, column=1, padx=(14, 14))

        self.export_button = ctk.CTkButton(
            bottom, text="書き出し", width=144, height=38, font=font(14, "bold"),
            fg_color=COLORS["accent"], hover_color=COLORS["accent_hover"],
            command=self.start_export)
        self.export_button.grid(row=0, column=2)
        self.cancel_button = ctk.CTkButton(
            bottom, text="中止", width=74, height=38, font=font(13),
            fg_color=COLORS["danger"], hover_color=COLORS["danger_hover"],
            command=self.cancel_export, state="disabled")
        self.cancel_button.grid(row=0, column=3, padx=(9, 0))

    def _build_statusbar(self, row: int) -> None:
        bar = ctk.CTkFrame(self, fg_color=COLORS["panel"], corner_radius=0, height=30)
        bar.grid(row=row, column=0, sticky="ew")
        bar.grid_columnconfigure(0, weight=1)
        bar.grid_propagate(False)
        self.status_label = ctk.CTkLabel(
            bar, textvariable=self.status_var, font=font(11),
            text_color=COLORS["text_dim"], anchor="w")
        self.status_label.grid(row=0, column=0, sticky="ew", padx=PAD_SECTION)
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
        ctk.CTkLabel(bar, textvariable=self.source_var, font=font(10, mono=True),
                     text_color=COLORS["accent"], anchor="e").grid(
            row=0, column=4, sticky="e", padx=(0, 14))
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
            "<Control-O>": lambda e: self._guard(self.open_folder),
            "<Command-O>": lambda e: self._guard(self.open_folder),
            "<Control-s>": lambda e: self._guard(self.save_project),
            "<Command-s>": lambda e: self._guard(self.save_project),
            "<Control-S>": lambda e: self._guard(
                lambda: self.save_project(as_new=True)),
            "<Command-S>": lambda e: self._guard(
                lambda: self.save_project(as_new=True)),
            "<l>": lambda e: self._guard(self.toggle_loop),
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
        # 平常時の 1px スモーキー枠に戻す (0 にすると輪郭が消えてしまう)
        self.canvas.configure(highlightthickness=1,
                              highlightbackground=color("border"),
                              highlightcolor=color("border"))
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

        folders = [p for p in paths if os.path.isdir(p)]
        if folders:
            # フォルダを落とされたら連続タイムラインとして読み込む
            self.load_folder(folders[0])
            return event.action

        videos = [p for p in paths
                  if os.path.splitext(p)[1].lower() in SUPPORTED_EXTENSIONS
                  and os.path.isfile(p)]
        if not videos:
            self._set_status(
                "対応していないファイルです（MP4 / MOV / AVI / MKV / WebM）。", error=True)
            return event.action

        if len(videos) > 1:
            # 複数ファイルのドロップは「連結タイムライン」として扱う
            chosen = PlaylistDialog(self, playlist_mod.sort_paths(videos),
                                    os.path.dirname(videos[0])).show()
            if not chosen:
                self._set_status("読み込みを取りやめました。")
                return event.action
            self.load_sources(chosen[0])
        else:
            self.load_video(videos[0])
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
        self.canvas.configure(bg=color("preview_bg"),
                              highlightbackground=color("border"),
                              highlightcolor=color("border"))
        self.table_wrap.configure(bg=color("field"),
                                  highlightbackground=color("border"),
                                  highlightcolor=color("border"))
        if self.engine.is_loaded:
            # 背景色が変わったのでフレームを描き直す。
            # seek() を使うと音声まで張り直されて再生中に音が途切れる。
            self.engine.refresh_frame()
            self._sync_crop_overlay()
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
        width, height = self.engine.size
        return ExportSettings(
            stream_copy=bool(self.copy_var.get()),
            container=self.container_var.get(),
            audio_mode=self.audio_mode_var.get(),
            video_preset=self.preset_var.get(),
            # 割合で持っているクロップ範囲を、ここで実ピクセルへ直す
            crop=CropRect.from_ratio(self.crop_rect, width, height),
        )

    def name_template(self) -> str:
        """使用するファイル名テンプレート (不正なら既定へ落とす)。"""
        template = self.name_template_var.get().strip()
        if not template or template_error(template):
            return DEFAULT_NAME_TEMPLATE
        return template

    def _example_filename(self, template: str = "") -> str:
        """いまの設定で 1 件目に付く名前 (テンプレートの確認用)。"""
        template = template or self.name_template_var.get().strip()
        source = self.source_path or "sample.mp4"
        stem, source_ext = os.path.splitext(os.path.basename(source))
        clip = self.current_clip() or Clip(0.0, 5.0)
        ext = self.export_settings().output_extension(source_ext)
        return render_name(template, stem, 1, clip) + ext

    def _apply_name_template(self) -> None:
        """入力されたテンプレートを検証して、問題があれば知らせる。"""
        template = self.name_template_var.get().strip()
        if not template:
            template = DEFAULT_NAME_TEMPLATE
            self.name_template_var.set(template)
        error = template_error(template)
        if error:
            self._set_status("ファイル名テンプレート: {}".format(error), error=True)
            return
        self.settings["name_template"] = template
        self._set_status("ファイル名の例: {}".format(self._example_filename(template)))

    def show_name_variables(self) -> None:
        """テンプレートで使える変数の一覧を出す。"""
        lines = ["書き出しファイル名に使える変数", ""]
        for token, description, example in NAME_TEMPLATE_VARIABLES:
            lines.append("  {:<11} {}".format(token, description))
        lines += [
            "",
            "記述例: {stem}_{index:02d}_{start_tc}-{end_tc}",
            "いまの設定での出力例: {}".format(self._example_filename()),
            "",
            "・{index:02d} のように桁数を指定できます。",
            "・リストで個別に名前を付けたクリップは、その名前が優先されます。",
            "・「1 本に結合」で書き出したファイルには {} が付きます。".format(MERGE_SUFFIX),
        ]
        messagebox.showinfo(APP_NAME, "\n".join(lines))

    def _on_merge_toggle(self) -> None:
        if self.merge_var.get():
            self._set_status(
                "結合: リストのクリップを 1 本に繋いで書き出します（ハイライト作成）。")
        else:
            self._set_status("結合: OFF（クリップごとに 1 ファイル）")
        self._update_ui_state()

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
    # クロップ
    # ==================================================================
    def toggle_crop_mode(self) -> None:
        """プレビュー上のドラッグで切り抜き範囲を決めるモードの ON/OFF。"""
        if not self.engine.is_loaded:
            self._set_status("先に動画を読み込んでください。", error=True)
            return
        active = not self.crop_var.get()
        self.crop_var.set(active)
        self.crop_button.configure(
            text="指定を終了" if active else "範囲を指定",
            fg_color=COLORS["accent"] if active else COLORS["panel"],
            hover_color=COLORS["accent_hover"] if active else COLORS["hover"],
            text_color="#ffffff" if active else COLORS["text"])
        try:
            self.canvas.configure(cursor="crosshair" if active else "")
        except tk.TclError:
            pass
        self._sync_crop_overlay()
        if active:
            self._set_status(
                "プレビュー上をドラッグして、切り出したい範囲を囲んでください。")
        else:
            self._set_status("クロップ範囲の指定を終了しました。")

    def clear_crop(self) -> None:
        """クロップを解除して全体を書き出す状態に戻す。"""
        if self.crop_rect is None:
            self._set_status("クロップは設定されていません。")
            return
        self.crop_rect = None
        self.crop_info_var.set("全体")
        self._sync_crop_overlay()
        self._on_export_option_change()
        self._set_status("クロップを解除しました。")

    def _image_rect(self) -> Optional[Tuple[float, float, float, float]]:
        """プレビュー内で映像が占めている矩形 (キャンバス座標)。"""
        if self._photo_size is None or not self.engine.is_loaded:
            return None
        width, height = self._photo_size
        center_x, center_y = self._canvas_center
        return (center_x - width / 2.0, center_y - height / 2.0,
                center_x + width / 2.0, center_y + height / 2.0)

    def _on_canvas_press(self, event):
        # クロップ編集中だけドラッグを横取りする (通常は従来どおり再生トグル)
        if self.crop_var.get() and self._image_rect() is not None:
            self._crop_drag = (event.x, event.y)
            return
        self._crop_drag = None
        self.toggle_play()

    def _on_canvas_drag(self, event):
        if self._crop_drag is not None:
            self._draw_crop_rect(self._crop_drag, (event.x, event.y), dragging=True)

    def _on_canvas_release(self, event):
        start, self._crop_drag = self._crop_drag, None
        if start is not None:
            self._commit_crop(start, (event.x, event.y))

    def _commit_crop(self, start, end) -> None:
        """ドラッグした矩形を割合に直して保持する。"""
        rect = self._image_rect()
        if rect is None:
            return
        left, top, right, bottom = rect
        x0, x1 = sorted((float(start[0]), float(end[0])))
        y0, y1 = sorted((float(start[1]), float(end[1])))
        x0, x1 = max(x0, left), min(x1, right)
        y0, y1 = max(y0, top), min(y1, bottom)
        if x1 - x0 < 12 or y1 - y0 < 12:
            self._sync_crop_overlay()
            self._set_status("範囲が小さすぎます。もう少し広く囲んでください。",
                             error=True)
            return
        span_x = max(1.0, right - left)
        span_y = max(1.0, bottom - top)
        self.crop_rect = ((x0 - left) / span_x, (y0 - top) / span_y,
                          (x1 - x0) / span_x, (y1 - y0) / span_y)
        self._update_crop_label()
        self._sync_crop_overlay()
        self._on_export_option_change()

    def _update_crop_label(self) -> None:
        crop = CropRect.from_ratio(self.crop_rect, *self.engine.size)
        if crop is None:
            self.crop_rect = None       # 全面の指定はクロップ無しと同じ
            self.crop_info_var.set("全体")
            return
        self.crop_info_var.set(crop.describe())
        self._set_status("クロップ範囲 {} に設定しました（再エンコードで書き出します）。"
                         .format(crop.describe()))

    def _sync_crop_overlay(self) -> None:
        """保持しているクロップ範囲をプレビューへ描き直す。

        フレームを描くたびに呼ぶと重いので、画像を作り直したときと
        範囲を変えたときだけ呼ぶ (tag=crop のアイテムだけを差し替える)。
        """
        self.canvas.delete("crop")
        rect = self._image_rect()
        if rect is None or self.crop_rect is None:
            return
        left, top, right, bottom = rect
        rx, ry, rw, rh = self.crop_rect
        span_x, span_y = right - left, bottom - top
        self._draw_crop_rect(
            (left + rx * span_x, top + ry * span_y),
            (left + (rx + rw) * span_x, top + (ry + rh) * span_y))

    def _draw_crop_rect(self, start, end, dragging: bool = False) -> None:
        """切り抜き枠を描く。範囲外はディザで暗く落として残る部分を示す。"""
        self.canvas.delete("crop")
        rect = self._image_rect()
        if rect is None:
            return
        left, top, right, bottom = rect
        x0, x1 = sorted((float(start[0]), float(end[0])))
        y0, y1 = sorted((float(start[1]), float(end[1])))
        x0, x1 = max(x0, left), min(x1, right)
        y0, y1 = max(y0, top), min(y1, bottom)

        tint, shade = color("crop"), color("crop_shade")
        for ax0, ay0, ax1, ay1 in ((left, top, right, y0),
                                   (left, y1, right, bottom),
                                   (left, y0, x0, y1),
                                   (x1, y0, right, y1)):
            if ax1 > ax0 and ay1 > ay0:
                self.canvas.create_rectangle(
                    ax0, ay0, ax1, ay1, fill=shade, outline="",
                    stipple="gray50", tags="crop")
        self.canvas.create_rectangle(x0, y0, x1, y1, outline=tint, width=2,
                                     tags="crop")
        for cx, cy in ((x0, y0), (x1, y0), (x0, y1), (x1, y1)):
            self.canvas.create_rectangle(cx - 4, cy - 4, cx + 4, cy + 4,
                                         fill=tint, outline="", tags="crop")
        if dragging:
            source_w, source_h = self.engine.size
            span_x = max(1.0, right - left)
            span_y = max(1.0, bottom - top)
            label = "{} x {}".format(int(round((x1 - x0) / span_x * source_w)),
                                     int(round((y1 - y0) / span_y * source_h)))
            self.canvas.create_text(
                (x0 + x1) / 2.0, max(top + 12, y0 - 12), text=label,
                fill=tint, font=(UI_FAMILY, 11, "bold"), tags="crop")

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

    def open_folder(self) -> None:
        """フォルダ内の動画をまとめて 1 本の連続タイムラインとして開く。"""
        initial = self.settings.get("last_dir") or os.path.expanduser("~")
        folder = filedialog.askdirectory(title="動画フォルダを選択",
                                         initialdir=initial)
        if folder:
            self.load_folder(folder)

    def load_folder(self, folder: str) -> None:
        """フォルダを走査し、並びを確認してから連続タイムラインにする。"""
        found = playlist_mod.scan_folder(folder)
        if not found:
            messagebox.showwarning(APP_NAME, (
                "このフォルダには対応する動画がありませんでした。\n\n{}\n\n"
                "対応形式: {}").format(
                    folder, " / ".join(e.lstrip(".").upper()
                                       for e in SUPPORTED_EXTENSIONS)))
            return
        truncated = 0
        if len(found) > playlist_mod.MAX_PARTS:
            truncated = len(found) - playlist_mod.MAX_PARTS
            found = found[:playlist_mod.MAX_PARTS]

        sort_mode = self.settings.get("playlist_sort", playlist_mod.SORT_NAME)
        found = playlist_mod.sort_paths(found, sort_mode)
        chosen = PlaylistDialog(self, found, folder, sort_mode).show()
        if not chosen:
            self._set_status("フォルダの読み込みを取りやめました。")
            return
        paths, sort_mode = chosen
        self.settings["playlist_sort"] = sort_mode
        self.settings["last_dir"] = folder
        if truncated:
            self._set_status(
                "ファイルが多いため先頭 {} 件だけを読み込みます（{} 件を除外）。".format(
                    playlist_mod.MAX_PARTS, truncated))
        self.load_sources(paths)

    def load_video(self, path: str) -> None:
        """1 本の動画を読み込む。"""
        self.load_sources([path])

    def load_sources(self, paths: Sequence[str], keep_clips: bool = False) -> bool:
        """1 本または複数本を読み込む。

        2 本以上を渡すと、ffmpeg の concat demuxer を使って「切れ目のない
        1 本」として扱う。タイムラインの時間軸も連結後のものになるので、
        In/Out もクリップもファイルをまたいで指定できる。

        keep_clips はプロジェクトの復元用で、読み込み後にクリップを
        入れ直す場合に一覧の初期化を抑える。
        """
        if self.exporter is not None and self.exporter.is_alive():
            self._set_status("書き出し中は別の動画を読み込めません。", error=True)
            return False
        paths = [p for p in paths if p]
        if not paths:
            return False

        new_playlist = None
        if len(paths) == 1:
            source_path, info = paths[0], None
            self._set_status("読み込み中… {}".format(os.path.basename(paths[0])))
            self.update_idletasks()
        else:
            def progress(done: int, total: int, name: str) -> None:
                self._set_status("読み込み中… {}/{} {}".format(done + 1, total, name))
                self.update_idletasks()

            new_playlist = playlist_mod.build(paths, on_progress=progress)
            if not len(new_playlist):
                messagebox.showerror(APP_NAME, "読み込める動画がありませんでした。")
                self._set_status("読み込みに失敗しました。", error=True)
                return False
            source_path = new_playlist.concat_path()
            info = new_playlist.media_info()

        try:
            info = self.engine.load(source_path, info=info)
        except (VideoOpenError, FFmpegNotFound, Exception) as exc:
            if new_playlist is not None:
                new_playlist.close()
            messagebox.showerror(APP_NAME, "動画を読み込めませんでした。\n\n{}".format(exc))
            self._set_status("読み込みに失敗しました。", error=True)
            return False

        # 以前のプレイリストの一時ファイルを片付ける
        if self.playlist is not None and self.playlist is not new_playlist:
            self.playlist.close()
        self.playlist = new_playlist
        self.source_path = source_path
        self.source_paths = list(paths)
        self.info = info
        self.settings["last_dir"] = os.path.dirname(paths[0])

        duration = self.engine.duration
        self.in_point = 0.0
        self.out_point = duration
        if not keep_clips:
            self.clips.clear()
            self._selected_index = None
            self._refresh_clip_table()

        # 解像度が変わると割合の意味が変わるので、クロップは持ち越さない
        if self.crop_var.get():
            self.toggle_crop_mode()
        self.crop_rect = None
        self.crop_info_var.set("全体")

        # キーフレーム・サムネイル・波形をバックグラウンドで集める
        self.keyframes = []
        self.timeline.clear_media()
        self.timeline.set_boundaries(
            new_playlist.boundaries() if new_playlist else [])
        self.analysis_var.set("解析中…")
        self.analyzer.start(source_path, duration, self.engine.size)
        self._start_waveform()

        label = self._source_label()
        self.title("{} — {}".format(APP_NAME, label))
        self.file_label.configure(text=label, text_color=COLORS["text"])
        self.duration_var.set("/ " + format_timecode(duration))
        self.timeline.set_duration(duration)
        self.source_var.set("連結 {} ファイル".format(len(paths))
                            if new_playlist else "")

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
            self.output_dir_var.set(os.path.dirname(paths[0]))

        self._sync_canvas_size()
        self.engine.seek(0.0)
        self._sync_in_out()
        self._update_ui_state()

        if new_playlist is not None:
            odd = playlist_mod.mismatched(new_playlist)
            self._set_status("{} を連続タイムラインとして読み込みました（{}）。".format(
                label, new_playlist.describe()))
            if odd:
                messagebox.showwarning(APP_NAME, (
                    "解像度が異なるファイルが含まれています。\n"
                    "連結再生が乱れる場合は、そのファイルを外してください。\n\n"
                    "・" + "\n・".join(odd[:6])))
        else:
            self._set_status(
                "読み込みました。I キーで In 点、O キーで Out 点を指定できます。")
        return True

    # ------------------------------------------------------------------
    def _source_label(self) -> str:
        """画面に出す読み込み元の名前。"""
        if self.playlist is not None and self.playlist.is_multi:
            folder = os.path.basename(os.path.dirname(self.source_paths[0]))
            return "{} ({} ファイル)".format(folder or "連結", len(self.source_paths))
        if self.source_paths:
            return os.path.basename(self.source_paths[0])
        return "動画が選択されていません"

    def _naming_path(self) -> str:
        """ファイル名テンプレートの {stem} と「元と同じ」拡張子の基準。

        連結タイムラインでは入力がリストファイルなので、そのままだと
        一時ファイル名が出力名になってしまう。フォルダ名 + 先頭ファイルの
        拡張子を持つ架空のパスを作って基準にする。
        """
        if not self.source_paths:
            return self.source_path or ""
        first = self.source_paths[0]
        if self.playlist is None or not self.playlist.is_multi:
            return first
        folder = os.path.dirname(first)
        stem = os.path.basename(folder) or os.path.splitext(os.path.basename(first))[0]
        return os.path.join(folder, stem + os.path.splitext(first)[1])

    def _segments_for(self, clip: Clip) -> List[Tuple[str, float, float]]:
        """クリップを「元ファイル単位の区間」へ割り戻す。

        連結タイムラインでファイルをまたぐ範囲は複数の区間になり、
        書き出し側が個別に切り出してから連結する。
        """
        if self.playlist is not None and self.playlist.is_multi:
            return self.playlist.segments(clip.start, clip.end)
        return [(self.source_path or "", clip.start, clip.end)]

    # ==================================================================
    # プロジェクト
    # ==================================================================
    def _collect_project(self) -> project_mod.ProjectData:
        """いまの作業状態をプロジェクトの形にまとめる。"""
        low, high = self._range()
        return project_mod.ProjectData(
            paths=list(self.source_paths),
            clips=[Clip(c.start, c.end, c.name, c.note, c.seq) for c in self.clips],
            in_point=low, out_point=high,
            position=self.engine.position if self.engine.is_loaded else 0.0,
            output_dir=self.output_dir_var.get().strip(),
            container=self.container_var.get(),
            audio_mode=self.audio_mode_var.get(),
            video_preset=self.preset_var.get(),
            stream_copy=bool(self.copy_var.get()),
            snap_keyframes=bool(self.snap_var.get()),
            name_template=self.name_template_var.get().strip() or DEFAULT_NAME_TEMPLATE,
            merge_clips=bool(self.merge_var.get()),
            crop=tuple(self.crop_rect) if self.crop_rect else None,
            mode=self.mode_var.get(),
            show_waveform=bool(self.show_wave_var.get()),
            loop=bool(self.loop_var.get()),
        )

    def save_project(self, as_new: bool = False) -> None:
        """作業状態を .splitproj へ保存する。"""
        if not self.source_paths:
            self._set_status("先に動画を読み込んでください。", error=True)
            return
        path = self.project_path
        if as_new or not path:
            path = filedialog.asksaveasfilename(
                title="プロジェクトを保存", parent=self,
                defaultextension=project_mod.PROJECT_EXTENSION,
                initialfile=project_mod.default_filename(self.source_paths),
                initialdir=(os.path.dirname(self.project_path) if self.project_path
                            else os.path.dirname(self.source_paths[0])),
                filetypes=project_mod.PROJECT_FILETYPES)
            if not path:
                return
        try:
            project_mod.save(path, self._collect_project())
        except OSError as exc:
            messagebox.showerror(APP_NAME, "保存できませんでした。\n{}".format(exc))
            self._set_status("プロジェクトを保存できませんでした。", error=True)
            return
        self.project_path = path
        self._update_title()
        self._set_status("プロジェクトを保存しました: {}".format(os.path.basename(path)))

    def open_project(self) -> None:
        """保存したプロジェクトを開いて作業状態を復元する。"""
        initial = os.path.dirname(self.project_path) if self.project_path \
            else (self.settings.get("last_dir") or os.path.expanduser("~"))
        path = filedialog.askopenfilename(
            title="プロジェクトを開く", initialdir=initial,
            filetypes=project_mod.PROJECT_FILETYPES)
        if path:
            self.load_project(path)

    def load_project(self, path: str) -> bool:
        try:
            data = project_mod.load(path)
        except project_mod.ProjectError as exc:
            messagebox.showerror(APP_NAME, "プロジェクトを開けませんでした。\n\n{}".format(exc))
            self._set_status("プロジェクトを開けませんでした。", error=True)
            return False

        missing = project_mod.missing_files(data)
        if missing:
            keep = [p for p in data.paths if p not in missing]
            message = "見つからないファイルがあります。\n\n・" + \
                "\n・".join(os.path.basename(m) for m in missing[:8])
            if not keep:
                messagebox.showerror(APP_NAME, message)
                return False
            if not messagebox.askyesno(
                    APP_NAME, message + "\n\n残りの {} ファイルだけで開きますか？".format(
                        len(keep))):
                return False
            data.paths = keep

        if not self.load_sources(data.paths, keep_clips=True):
            return False
        self._apply_project(data)
        self.project_path = path
        self._update_title()
        self._set_status("プロジェクトを開きました: {}（{}）".format(
            os.path.basename(path), data.describe()))
        return True

    def _apply_project(self, data: project_mod.ProjectData) -> None:
        """読み込んだプロジェクトの内容を画面へ反映する。"""
        self.clips.clear()
        for clip in data.clips:
            self.clips.add(clip)
        self._selected_index = None

        duration = self.engine.duration
        self.in_point = data.in_point if data.in_point is not None else 0.0
        self.out_point = data.out_point if data.out_point is not None else duration
        self.in_point = max(0.0, min(self.in_point, duration))
        self.out_point = max(0.0, min(self.out_point, duration))

        if data.output_dir:
            self.output_dir_var.set(data.output_dir)
        self.container_var.set(data.container)
        self.audio_mode_var.set(data.audio_mode)
        self.preset_var.set(data.video_preset)
        self.copy_var.set(bool(data.stream_copy))
        self.snap_var.set(bool(data.snap_keyframes))
        self.name_template_var.set(data.name_template)
        self.merge_var.set(bool(data.merge_clips))
        self.loop_var.set(bool(data.loop))
        if data.mode in (MODE_SINGLE, MODE_BATCH):
            self.mode_var.set(data.mode)
            self._on_mode_change(data.mode)
        if bool(data.show_waveform) != bool(self.show_wave_var.get()):
            self.show_wave_var.set(bool(data.show_waveform))
            self._on_waveform_toggle()

        self.crop_rect = tuple(data.crop) if data.crop else None
        self._update_crop_label()
        self._sync_crop_overlay()

        self._refresh_clip_table()
        self._sync_in_out()
        self._on_export_option_change()
        if data.position:
            self.engine.seek(max(0.0, min(data.position, duration)))

    def _update_title(self) -> None:
        name = self._source_label()
        if self.project_path:
            name = "{} — {}".format(
                os.path.splitext(os.path.basename(self.project_path))[0], name)
        self.title("{} — {}".format(APP_NAME, name))

    # ==================================================================
    # 再生コントロール
    # ==================================================================
    def toggle_play(self) -> None:
        if not self.engine.is_loaded:
            return
        # 手で再生し直したら確認再生の自動停止は解除する
        self._review_until = None
        self.engine.toggle()
        self._update_play_button()

    def _update_play_button(self) -> None:
        playing = self.engine.is_playing
        self.play_button.configure(text="⏸  一時停止" if playing else "▶  再生")

    def _on_timeline_seek(self, seconds: float) -> None:
        self._review_until = None      # 手で動かしたら確認再生は打ち切る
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

    def toggle_loop(self) -> None:
        self.loop_var.set(not self.loop_var.get())
        self._on_loop_toggle()

    def _on_loop_toggle(self) -> None:
        """In-Out 区間の繰り返し再生。"""
        active = bool(self.loop_var.get())
        self.settings["loop"] = active
        if not active:
            self._set_status("ループ再生: OFF")
            return
        low, high = self._range()
        if low is None or high is None or high - low < MIN_CLIP_DURATION:
            self._set_status("ループする区間がありません。In/Out を指定してください。",
                             error=True)
            return
        self._review_until = None
        self._set_status("ループ再生: ON（{} 〜 {} を繰り返します）".format(
            format_timecode(low), format_timecode(high)))
        if self.engine.is_loaded and not (low <= self.engine.position < high):
            self.engine.seek(low)

    def play_preroll(self) -> None:
        """In 点の手前から再生して、切り位置を確かめる。"""
        self._play_review(self.in_point, -PREROLL_SECONDS, REVIEW_TAIL_SECONDS,
                          "In")

    def play_postroll(self) -> None:
        """Out 点の直前から、その少し後ろまで再生する。"""
        self._play_review(self.out_point, -REVIEW_TAIL_SECONDS, POSTROLL_SECONDS,
                          "Out")

    def _play_review(self, target: Optional[float], lead: float, tail: float,
                     label: str) -> None:
        """target の周辺だけを再生して自動で止まる (確認再生)。"""
        if not self.engine.is_loaded:
            self._set_status("先に動画を読み込んでください。", error=True)
            return
        if target is None:
            self._set_status("{} 点が指定されていません。".format(label), error=True)
            return
        duration = self.engine.duration
        start = max(0.0, min(target + lead, duration))
        stop = max(start + 0.05, min(target + tail, duration))
        self._review_until = stop
        self.engine.seek(start)
        self.engine.play()
        self._update_play_button()
        self._set_status("{} 点を確認再生します（{} → {}）。".format(
            label, format_timecode(start), format_timecode(stop)))

    def _check_playback_range(self, position: float) -> None:
        """確認再生の停止とループ再生の折り返しを見る。

        再生ループ (25Hz) から呼ばれる。エンジン側に閾値を持たせると
        シークのたびに条件が絡むので、判定は UI 側に置いている。
        """
        if not self.engine.is_playing or self.timeline.scrubbing:
            return
        if self._review_until is not None:
            if position >= self._review_until - 0.005:
                self._review_until = None
                self.engine.pause()
                self._update_play_button()
                self._set_status("確認再生を終了しました。")
            return
        if not self.loop_var.get():
            return
        low, high = self._range()
        if low is None or high is None or high - low < MIN_CLIP_DURATION:
            return
        if position >= high - 0.005:
            self.engine.seek(low)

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

    def edit_selected_note(self) -> None:
        """選択中のクリップにメモ / ラベルを付ける。"""
        index = self._selected_index
        if index is None:
            self._set_status("メモを付ける項目を選択してください。", error=True)
            return
        current = self.clips[index]
        note = simpledialog.askstring(
            APP_NAME, "メモ / ラベル（例: ここ危ない、景色良い）:",
            initialvalue=current.note, parent=self)
        if note is None:
            return
        current.note = note.strip()
        self._refresh_clip_table(select=index)
        self._set_status("メモを更新しました。" if current.note else "メモを消しました。")

    def rename_all_clips(self) -> None:
        """一覧の全項目に、テンプレートで名前を付け直す。"""
        if not len(self.clips):
            self._set_status("リストが空です。", error=True)
            return
        template = simpledialog.askstring(
            APP_NAME,
            "一括リネームの書式（{index:02d} などの変数が使えます）:\n"
            "空欄にすると自動命名へ戻します。",
            initialvalue=self.name_template_var.get().strip() or DEFAULT_NAME_TEMPLATE,
            parent=self)
        if template is None:
            return
        template = template.strip()
        if template:
            error = template_error(template)
            if error:
                self._set_status("一括リネーム: {}".format(error), error=True)
                return
        stem = os.path.splitext(os.path.basename(self._naming_path()))[0]
        if template:
            changed = self.clips.rename_all(
                lambda index, clip: render_name(template, stem, index, clip))
        else:
            changed = self.clips.rename_all(lambda index, clip: "")
        self._refresh_clip_table(select=self._selected_index)
        self._set_status("{} 件の名前を変更しました。".format(changed) if template
                         else "{} 件を自動命名に戻しました。".format(changed))

    def _on_clip_sort(self, value: str = "") -> None:
        """一覧の並べ替え (時間順 / 追加順 / 名前順)。"""
        mode = value or self.clip_sort_var.get()
        self.clips.sort_by(mode)
        self.settings["clip_sort"] = mode
        selected = self._selected_index
        self._refresh_clip_table()
        if selected is not None:
            self._selected_index = None
        self._set_status("切り出しリストを{}に並べ替えました。".format(mode))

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
        """いま選ばれている並び順を適用し直す。"""
        self._on_clip_sort()

    def _refresh_clip_table(self, select: Optional[int] = None) -> None:
        self.tree.delete(*self.tree.get_children())
        for index, clip in enumerate(self.clips, start=1):
            self.tree.insert(
                "", "end", iid=str(index - 1),
                values=(index, clip.start_tc, clip.end_tc, clip.duration_tc,
                        clip.name or "(自動)", clip.note))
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

        template = self.name_template()
        # 出力名の基準は「実体のファイル」。連結タイムラインではリスト
        # ファイルが入力なので、そのままだと一時ファイル名が出力名になる。
        naming = self._naming_path()
        items = plan_exports(naming, clips, output_dir, settings,
                             name_template=template, resolver=self._segments_for)
        crossing = sum(1 for item in items if len(item.segments) > 1)

        # 結合は 2 件以上のときだけ意味がある (1 件なら通常の書き出しと同じ)
        merge_destination = ""
        if self.merge_var.get() and len(clips) > 1:
            merge_destination = plan_merge(naming, clips, output_dir,
                                           settings, name_template=template)

        self.engine.pause()
        self._update_play_button()

        self._merged_export = bool(merge_destination)
        self._export_started = time.strftime("%Y-%m-%d %H:%M:%S")
        self.exporter = Exporter(
            self.source_paths[0] if self.source_paths else (self.source_path or ""),
            items, settings, merge_destination=merge_destination)
        self.exporter.start()
        self.progress.set(0)
        if merge_destination:
            self.progress_var.set("0 / {} 準備中…".format(len(items) + 1))
            self._set_status("{} 件のクリップを 1 本に結合して書き出します（{}）。".format(
                len(items), settings.describe()))
        else:
            self.progress_var.set("0 / {} 準備中…".format(len(items)))
            message = "書き出しを開始しました（{} 件・{}）。".format(
                len(items), settings.describe())
            if crossing:
                message += "うち {} 件はファイルをまたぐため、区間ごとに切り出して連結します。".format(
                    crossing)
            self._set_status(message)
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
                name = payload.get("filename", "")
                if status == "start":
                    message = "書き出し中: {} ({}/{})".format(
                        name, payload["index"] + 1, payload["total"])
                    if payload.get("parts", 1) > 1:
                        # ファイルをまたぐ範囲は区間ごとに切り出してから繋ぐ
                        message += "  ※ {} 区間に分けて処理します".format(
                            payload["parts"])
                    self._set_status(message)
                elif status == "part":
                    self._set_status("区間を切り出し中: {} ({}/{})".format(
                        name, payload.get("part", 1), payload.get("parts", 1)))
                elif status == "merge":
                    self._set_status("1 本に連結しています: {}".format(name))
                elif status == "convert":
                    self._set_status("GIF に変換しています: {}".format(name))
                elif status == "retry":
                    self._set_status(
                        "{}: ストリームコピーに失敗したため再エンコードで再試行します…".format(
                            payload["filename"]))
                elif status == "error":
                    self._set_status("失敗: {}".format(payload["filename"]), error=True)
            elif kind == "done":
                self._finish_export(payload["summary"])

    def _finish_export(self, summary) -> None:
        merged, self._merged_export = self._merged_export, False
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
        self._summary_text = self._build_summary(summary, merged)

        if summary.failed:
            title = "書き出しに失敗があります（成功 {} / 失敗 {}）".format(
                count, len(summary.failed))
            self._set_status("書き出しが一部失敗しました。", error=True)
        elif merged:
            title = "1 本に結合して書き出しました"
            self._set_status("結合書き出し完了: {}".format(
                os.path.basename(summary.succeeded[0]) if summary.succeeded else ""))
        else:
            title = "書き出し完了（{} 件）".format(count)
            self._set_status("書き出し完了: {} 件".format(count))

        ExportResultDialog(
            self, title, self._summary_text, summary.output_dir,
            on_open=self.reveal_output_dir, failed=bool(summary.failed)).show()

    def _build_summary(self, summary, merged: bool) -> str:
        """結果ダイアログとログ保存に使うテキストを組み立てる。"""
        settings = self.export_settings()
        lines = [
            "{} v{} 書き出しログ".format(APP_NAME, APP_VERSION),
            "=" * 52,
            "開始: {}".format(getattr(self, "_export_started", "-")),
            "所要: {:.1f} 秒".format(summary.elapsed),
            "入力: {}".format(self._source_label()),
        ]
        if self.playlist is not None and self.playlist.is_multi:
            for index, part in enumerate(self.playlist.parts, start=1):
                lines.append("      {}. {}".format(index, part.name))
        lines += [
            "出力先: {}".format(summary.output_dir or "-"),
            "設定: {}".format(settings.describe()),
            "命名: {}".format(self.name_template()),
            "方式: {}".format("複数クリップを 1 本に結合" if merged
                            else "クリップごとに 1 ファイル"),
            "",
            "成功 {} 件".format(len(summary.succeeded)),
        ]
        for path in summary.succeeded:
            try:
                size = os.path.getsize(path) / (1024 * 1024)
                lines.append("  ・{}  ({:.1f} MB)".format(os.path.basename(path), size))
            except OSError:
                lines.append("  ・{}".format(os.path.basename(path)))
        if summary.reencoded:
            lines += ["", "再エンコードに切り替えた項目 {} 件".format(
                len(summary.reencoded))]
            lines += ["  ・{}".format(name) for name in summary.reencoded]
        if summary.failed:
            lines += ["", "失敗 {} 件".format(len(summary.failed))]
            for name, message in summary.failed:
                head = (message or "").strip().splitlines()
                lines.append("  ・{}: {}".format(name, head[0] if head else "原因不明"))
        return "\n".join(lines) + "\n"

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
                low, high = self._range()
                if (self.loop_var.get() and self._review_until is None
                        and low is not None and high is not None
                        and high - low >= MIN_CLIP_DURATION):
                    # ループ中に終端へ届いた場合も In 点へ戻す
                    self.engine.seek(low)
                    self.engine.play()
                else:
                    self._set_status("再生が終端に到達しました。")
                self._review_until = None
                self._update_play_button()
            elif event[0] == "catchup":
                self._set_status(
                    "映像が {:.0f}ms 遅れたため音声位置へ同期し直しました。"
                    .format(float(event[1]) * 1000))

        if self.engine.is_loaded:
            position = self.engine.position
            self.position_var.set(format_timecode(position))
            if not self.timeline.scrubbing:
                self.timeline.set_position(position)
            self._check_playback_range(position)

        self._poll_analyzer()
        self._poll_waveform()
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

    def _on_waveform_toggle(self) -> None:
        """波形レーンの表示切り替え (設定にも保存する)。"""
        visible = bool(self.show_wave_var.get())
        self.timeline.set_waveform_visible(visible)
        self.settings["show_waveform"] = visible
        if visible:
            if self.engine.is_loaded and not self._wave_ready:
                self._start_waveform()
            self._set_status("音声波形: ON")
        else:
            self.waveform.cancel()
            self._set_status("音声波形: OFF")

    def _start_waveform(self) -> None:
        """波形の解析を始める。

        キャッシュ済みならスレッドを起こさずその場で反映する。表示が
        OFF のときは解析自体を行わない (無駄に ffmpeg を起こさない)。
        """
        self._wave_ready = False
        if not self.show_wave_var.get() or not self.source_path:
            return
        cached = self.waveform.start(self.source_path, self.engine.duration)
        if cached is not None:
            self.timeline.set_waveform(cached)
            self._wave_ready = True

    def _poll_waveform(self) -> None:
        """波形スレッドからの途中経過と完成品をタイムラインへ流す。"""
        while True:
            event = self.waveform.poll_event()
            if event is None:
                return
            kind, payload = event
            self.timeline.set_waveform(payload)
            if kind == "waveform_done":
                self._wave_ready = payload is not None
                self._update_analysis_label(done=True)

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
        if self._wave_ready:
            parts.append("波形")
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
                # master を明示する (既定ルート任せだと別ウィンドウと取り違える)
                self._photo = ImageTk.PhotoImage(image, master=self.canvas)
                self._photo_size = image.size
                self.canvas.delete("all")
                center_x, center_y = self._canvas_center
                self._image_item = self.canvas.create_image(
                    center_x, center_y, image=self._photo, anchor="center")
                # delete("all") で消えた枠を描き直す (画像より前面に置く)
                self._sync_crop_overlay()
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
            width // 2, height // 2 - 15, text=headline,
            fill=tint, font=(UI_FAMILY, 17, "bold"))
        self.canvas.create_text(
            width // 2, height // 2 + 17,
            text="対応形式: MP4 / MOV / AVI / MKV / WebM",
            fill=color("keyframe"), font=(UI_FAMILY, 12))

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
                self.engine.refresh_frame()   # 新しいサイズで描き直す
            self._sync_crop_overlay()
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
        for widget in (self.set_in_button, self.set_out_button,
                       self.crop_button, self.crop_clear_button,
                       self.preroll_button, self.postroll_button):
            widget.configure(state=state)
        self.loop_switch.configure(state="normal" if loaded else "disabled")
        self.add_clip_button.configure(state=state)
        # 結合はリストを使う複数一括モードでのみ意味がある
        self.merge_check.configure(
            state="normal" if (batch and not exporting) else "disabled")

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
            "L              In-Out のループ再生\n"
            "Delete         選択中のクリップを削除\n"
            "クリック        再生 / 一時停止（クロップ指定中はドラッグで範囲選択）\n"
            "Ctrl(⌘) + O          動画を開く\n"
            "Ctrl(⌘) + Shift + O  フォルダを開く（連続タイムライン）\n"
            "Ctrl(⌘) + S          プロジェクトを保存\n"
            "Ctrl(⌘) + Shift + S  名前を付けて保存\n"
            "Ctrl(⌘) + E          書き出し\n"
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
            "show_waveform": bool(self.show_wave_var.get()),
            "name_template": self.name_template_var.get().strip()
                             or DEFAULT_NAME_TEMPLATE,
            "merge_clips": bool(self.merge_var.get()),
            "loop": bool(self.loop_var.get()),
            "clip_sort": self.clip_sort_var.get(),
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
        self.waveform.cancel()
        self.engine.close()
        if self.playlist is not None:
            self.playlist.close()    # 連結用の一時ファイルを消す
        self.destroy()
