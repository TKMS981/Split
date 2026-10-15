"""Split のメインウィンドウ。"""

from __future__ import annotations

import gc
import logging
import os
import subprocess
import sys
import threading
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

from .. import logger as crash_log
from .. import notifier
from .. import pacing
from .. import proxy as proxy_mod
from .. import playlist as playlist_mod
from .. import project as project_mod
from ..analysis import (MediaAnalyzer, SceneAnalyzer, adjacent_scene,
                        nearest_keyframe, scene_bounds)
from ..clips import (SORT_MODES, SORT_TIME, Clip, ClipList, CutPlan, plan_cut,
                     render_name, template_error)
from ..config import (APP_NAME, APP_VERSION, AUDIO_BOTH, AUDIO_MODES, COLORS,
                      DEFAULT_NAME_TEMPLATE, ENCODER_AUTO, ENCODER_AUTO_LABEL,
                      ENCODER_CPU, ENCODER_CPU_LABEL, EXPORT_SCOPE_ENABLED,
                      EXPORT_SCOPE_RANGE, EXPORT_SCOPE_SELECTED, EXPORT_SCOPES,
                      GIF_MAX_SECONDS,
                      KEYFRAME_SNAP_TOLERANCE, MERGE_SUFFIX, MIN_CLIP_DURATION,
                      NAME_TEMPLATE_VARIABLES, ON_CLIP_TEXT, ON_IN_TEXT,
                      ON_OUT_TEXT, OPEN_FILETYPES, OUTPUT_CONTAINERS,
                      POSTROLL_SECONDS, PRESET_GIF, PRESET_ORIGINAL, PROBE_TIMEOUT,
                      PREROLL_SECONDS, REVIEW_TAIL_SECONDS, SAME_AS_SOURCE,
                      SUPPORTED_EXTENSIONS, THEME_SYSTEM, THEMES,
                      VIDEO_PRESETS, last_settings_recovery, load_settings,
                      save_settings)
from ..exporter import (ExportSelection, Exporter, plan_exports, plan_merge,
                        select_export)
from ..ffmpeg_tools import (CropRect, ExportSettings, FFmpegNotFound,
                            VideoEncoder, choose_video_encoder,
                            detect_hardware_encoders, find_ffmpeg,
                            hardware_encoder_label, popen_hidden,
                            require_ffmpeg)
from ..player import DIRTY_KEY, PlaybackEngine
from ..power import SleepInhibitor
from ..timecode import format_duration, format_timecode, parse_timecode
from ..video_source import VideoOpenError
from ..waveform import WaveformAnalyzer
from .dialogs import CrashDialog, ExportResultDialog, PlaylistDialog, ProgressDialog
from .taskbar import TaskbarProgress
from .theme import (PAD_ITEM, PAD_SECTION, RADIUS_CARD, RADIUS_PILL, UI_FAMILY,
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
    # 間隔は状況で変える (pacing.py)。再生中は次のフレームの予定に合わせて
    # 眠り、何もしていないときはゆっくり回す。操作があればすぐ起こし直す。
    FRAME_POLL_MS = pacing.FRAME_POLL_MS    # フレームを待っているとき
    STATE_POLL_MS = pacing.STATE_ACTIVE_MS  # 再生中・操作直後の状態更新 (25Hz)

    def __init__(self, instance=None) -> None:
        """instance は二重起動の受付 (single_instance.SingleInstance)。無くても動く。"""
        super().__init__()
        self.instance = instance
        # イベント処理中の例外は Tk が捕まえてここへ渡す (sys.excepthook は通らない)
        self.report_callback_exception = self._on_callback_exception
        self._crash_dialog_open = False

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
        # 再生中はサムネイルの並列取り出しを控えて、再生のデコードを優先する
        self.analyzer = MediaAnalyzer(busy=lambda: self.engine.is_playing)
        self.waveform = WaveformAnalyzer()
        self.proxy_builder = proxy_mod.ProxyBuilder()
        self.scene_analyzer = SceneAnalyzer()
        self.scenes: List[float] = []
        self._scene_state = ""          # "" / "waiting" / "running" / "done" / "failed"
        self._scene_progress = 0.0
        self._proxy_state = ""           # "" / "building" / "ready" / "failed"
        self._proxy_progress = 0.0
        self._proxy_request = None       # (元の入力, キー, VideoInfo)
        self.exporter: Optional[Exporter] = None
        # 書き出し中だけ OS のスリープを止め、進捗をタスクバー / Dock に出す
        self.power = SleepInhibitor()
        self.taskbar = TaskbarProgress(self)
        self._merged_export = False     # 直前の書き出しが結合だったか
        self.keyframes: List[float] = []
        self._thumbnail_count = 0
        self._wave_ready = False
        # 裏の解析が動いているか (状態表示の「…」と、状態ループの間隔に使う)
        self._analysis_running = False
        self._wave_running = False
        self._applied_mode = ""
        self._tick = 0
        # 省電力: 操作の直後だけ定期処理を詰める期限 / 最後に外観を確かめた時刻 /
        # プレビューが見えているか (最小化中は描かない)
        self._active_until = 0.0
        self._last_drift_check = 0.0
        self._preview_visible = True
        # 実行中のループ ("frame" / "state")。実行中のループを外から予約し直すと、
        # 終わりに自分でも予約するので周回が二重になってしまう
        self._loops_running: set = set()

        # source_path は ffmpeg へ渡す入力 (連結時はプレイリストのリストファイル)。
        # source_paths は実体のファイル一覧で、書き出しと保存はこちらを使う。
        self.source_path: Optional[str] = None
        self.source_paths: List[str] = []
        self.playlist: Optional[playlist_mod.Playlist] = None
        # 進捗ダイアログを出して裏で読み込んでいる最中か (二重の読み込みを防ぐ)
        self._loading = False
        self.project_path: Optional[str] = None
        self.info = None
        self.in_point: Optional[float] = None
        self.out_point: Optional[float] = None

        # ループ再生と確認再生 (プレロール / ポストロール)
        self._review_until: Optional[float] = None
        self._summary_text = ""
        # 再生していないときに行う明示的なガベージコレクションの理由 (_run_pending_gc)
        self._gc_reason = ""

        # クロップ範囲は解像度に依存しない 0.0-1.0 の割合 (x, y, w, h) で持つ。
        # プロキシデコードで表示サイズが変わっても指定がずれない。
        self.crop_rect: Optional[Tuple[float, float, float, float]] = None
        self._crop_drag: Optional[Tuple[int, int]] = None

        self._photo = None
        self._photo_size = None
        # 差分描画: 表示中の画像の番号と、部分転送用の作業画像 (大きさ別)
        self._shown_seq = -1
        self._scratch_photos: dict = {}
        self._paint_stats = {"full": 0, "partial": 0, "skipped": 0}
        self._image_item = None
        self._canvas_center = (0, 0)
        self._shown_frames = 0
        self._fps_window = time.perf_counter()
        self._resume_after_scrub = False
        self._selected_index: Optional[int] = None
        # カットの取り消し用: (カット前の並び, カット後の並びの中身) を積む
        self._cut_history: List[tuple] = []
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
        # エンコーダーは (キー, 表示名) の選択肢で持つ。GPU は起動後に裏で
        # 検出して選択肢へ加える。検出が終わるまで _hardware_encoders は None。
        saved_encoder = str(self.settings.get("video_encoder") or ENCODER_AUTO)
        self._hardware_encoders: Optional[List[VideoEncoder]] = None
        self._encoder_choices = self._encoder_options(saved_encoder)
        self.encoder_var = tk.StringVar(value=self._encoder_label(saved_encoder))
        self.theme_var = tk.StringVar(value=self.settings.get("theme", THEME_SYSTEM))
        self.analysis_var = tk.StringVar(value="")
        self.fps_var = tk.StringVar(value="")
        self.show_fps_var = tk.BooleanVar(value=self.settings.get("show_fps", False))
        self.show_wave_var = tk.BooleanVar(
            value=self.settings.get("show_waveform", True))
        self.crop_var = tk.BooleanVar(value=False)      # クロップ編集モード
        self.cut_var = tk.BooleanVar(value=False)       # タイムラインのカッターモード
        self.crop_info_var = tk.StringVar(value="全体")
        self.name_template_var = tk.StringVar(
            value=self.settings.get("name_template", DEFAULT_NAME_TEMPLATE))
        self.merge_var = tk.BooleanVar(value=self.settings.get("merge_clips", False))
        # 複数一括モードで何を書き出すか (チェックした / 選択中 / In/Out)
        self.export_scope_var = tk.StringVar(
            value=self.settings.get("export_scope", EXPORT_SCOPE_ENABLED))
        self.notify_var = tk.BooleanVar(value=self.settings.get("notify_export", True))
        self.loop_var = tk.BooleanVar(value=self.settings.get("loop", False))
        self.proxy_var = tk.BooleanVar(value=self.settings.get("proxy_preview", True))
        self.scene_var = tk.BooleanVar(value=self.settings.get("detect_scenes", True))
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
        self.toggle_sidebar(bool(self.settings.get("show_sidebar", True)))
        self.timeline.set_waveform_visible(bool(self.show_wave_var.get()))
        self._applied_mode = current_mode()
        self._on_export_option_change()
        self.status_var.set("動画を開いてください。")
        recovery = last_settings_recovery()
        if recovery:
            self._set_status(recovery + "。", error=True)
        self._update_ui_state()
        self._check_ffmpeg()
        self._start_encoder_detection()
        # 起動時に作ったウィジェットなど (約 4 万個) は終了まで生き続けるので、
        # 以後の GC の走査対象から外す。gc.collect() が 4ms (最大 15ms) から
        # ほぼ 0ms になり、明示的な GC や自動 GC で再生が引っかからなくなる。
        # 外すのは循環参照の検出だけで、参照カウントによる解放は従来どおり行われる。
        gc.collect()
        gc.freeze()
        # シーク・再生などの操作があったら、ゆっくり回っているループを起こす
        self.engine.on_activity = self._on_engine_activity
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
        view_menu.add_checkbutton(label="4K などは軽量プロキシでプレビュー",
                                  variable=self.proxy_var,
                                  command=self._on_proxy_toggle)
        view_menu.add_separator()
        view_menu.add_command(label="サイドパネルを開閉", command=self.toggle_sidebar)
        view_menu.add_command(label="設定…", command=self.toggle_settings)
        menubar.add_cascade(label="表示", menu=view_menu)

        accel = "⌘" if sys.platform == "darwin" else "Ctrl+"
        timeline_menu = tk.Menu(menubar, tearoff=0)
        timeline_menu.add_command(label="拡大", accelerator=accel + "=",
                                  command=lambda: self.timeline.zoom(2.0))
        timeline_menu.add_command(label="縮小", accelerator=accel + "-",
                                  command=lambda: self.timeline.zoom(0.5))
        timeline_menu.add_command(label="全体を表示", accelerator=accel + "0",
                                  command=lambda: self.timeline.zoom_to_fit())
        timeline_menu.add_separator()
        timeline_menu.add_checkbutton(label="カッターモード（クリックでカット）",
                                      accelerator="C", variable=self.cut_var,
                                      command=lambda: self.toggle_cut_mode(
                                          bool(self.cut_var.get())))
        timeline_menu.add_command(label="再生ヘッドの位置でカット", accelerator=accel + "B",
                                  command=self.cut_at_playhead)
        timeline_menu.add_command(label="カットを取り消す", accelerator=accel + "Z",
                                  command=self.undo_cut)
        timeline_menu.add_separator()
        timeline_menu.add_command(label="前のシーンへ", accelerator="[",
                                  command=lambda: self.jump_scene(-1))
        timeline_menu.add_command(label="次のシーンへ", accelerator="]",
                                  command=lambda: self.jump_scene(1))
        timeline_menu.add_command(label="現在のシーンを In/Out に設定",
                                  command=lambda: self.scene_to_range())
        timeline_menu.add_command(label="現在のシーンをクリップに追加", accelerator="Shift+S",
                                  command=lambda: self.scene_to_clip())
        timeline_menu.add_command(label="全シーンをクリップに追加",
                                  command=self.all_scenes_to_clips)
        timeline_menu.add_separator()
        timeline_menu.add_checkbutton(label="シーンの切り替わりを自動検出",
                                      variable=self.scene_var,
                                      command=self._on_scene_toggle)
        timeline_menu.add_command(label="シーン検出をやり直す",
                                  command=lambda: self._start_scenes(force=True))
        menubar.add_cascade(label="タイムライン", menu=timeline_menu)

        help_menu = tk.Menu(menubar, tearoff=0)
        help_menu.add_command(label="キーボードショートカット", command=self.show_shortcuts)
        help_menu.add_command(label="{} について".format(APP_NAME), command=self.show_about)
        menubar.add_cascade(label="ヘルプ", menu=help_menu)

        try:
            self.configure(menu=menubar)
        except tk.TclError:
            pass

    # サイドパネルの幅 (ウィンドウ幅の 30%、この範囲に収める)
    SIDEBAR_MIN_WIDTH = 340
    SIDEBAR_MAX_WIDTH = 460

    def _build_layout(self) -> None:
        """画面の骨組み。

            ┌ ヘッダ ──────────────────────────────────────────┐
            │ プレビュー                          │ サイドパネル │
            │ タイムライン / 再生操作             │ ・モード     │
            │ 編集ツールバー (In/Out・確認・クロップ) │ ・リスト     │
            │                                     │ ・書き出し   │
            └ ステータスバー ──────────────────────────────────┘

        余った高さはすべてプレビューに回す (weight を持つ行はプレビューだけ)。
        以前はリストと書き出し設定まで縦に積んでいたため、プレビューが
        ウィンドウの高さの 16〜33% しかなく、最小サイズでは書き出しボタンが
        画面外へはみ出していた。使用頻度の低い設定は ⚙ の設定ページへ退避している。
        """
        self.grid_columnconfigure(0, weight=1)
        self.grid_columnconfigure(1, weight=0, minsize=self.SIDEBAR_MIN_WIDTH)
        self.grid_rowconfigure(1, weight=1)
        self._sidebar_width = self.SIDEBAR_MIN_WIDTH

        self._build_header(0)

        main = ctk.CTkFrame(self, fg_color=COLORS["bg"], corner_radius=0)
        main.grid(row=1, column=0, sticky="nsew")
        main.grid_columnconfigure(0, weight=1)
        main.grid_rowconfigure(0, weight=1)         # プレビューだけが伸び縮みする
        self._build_preview(main, 0)
        self._build_transport(main, 1)
        self._build_edit_toolbar(main, 2)

        self._build_sidebar(1)
        self._build_statusbar(2)
        self.bind("<Configure>", self._on_window_configure, add="+")
        # 起動時にはすでに最終的な大きさになっていて <Configure> が来ないことがある
        self.after(50, lambda: self._fit_sidebar_width(self.winfo_width()))

    # ------------------------------------------------------------------
    def _build_header(self, row: int) -> None:
        bar = ctk.CTkFrame(self, fg_color=COLORS["panel"], corner_radius=0, height=48)
        bar.grid(row=row, column=0, columnspan=2, sticky="ew")
        bar.grid_columnconfigure(2, weight=1)
        bar.grid_propagate(False)

        ctk.CTkLabel(bar, text=APP_NAME, font=font(20, "bold"),
                     text_color=COLORS["accent"]).grid(
            row=0, column=0, padx=(PAD_SECTION, 6), pady=8, sticky="w")
        ctk.CTkLabel(bar, text="v" + APP_VERSION, font=font(10),
                     text_color=COLORS["text_dim"]).grid(
            row=0, column=1, padx=(0, 14), pady=(14, 8), sticky="sw")

        self.file_label = ctk.CTkLabel(
            bar, text="動画が選択されていません", font=font(12),
            text_color=COLORS["text_dim"], anchor="w")
        self.file_label.grid(row=0, column=2, sticky="ew", padx=PAD_ITEM)

        ctk.CTkButton(bar, text="フォルダ", width=84, height=32,
                      font=font(12), command=self.open_folder,
                      fg_color=COLORS["panel_alt"], hover_color=COLORS["hover"],
                      text_color=COLORS["text"]).grid(row=0, column=3, padx=(0, 8))
        ctk.CTkButton(bar, text="動画を開く", width=112, height=32,
                      font=font(12, "bold"), command=self.open_video,
                      fg_color=COLORS["accent"], hover_color=COLORS["accent_hover"]
                      ).grid(row=0, column=4, padx=(0, 14))
        # サイドパネルの開閉と設定ページ。どちらも状態が分かるよう色で示す
        self.sidebar_button = ctk.CTkButton(
            bar, text="◧ パネル", width=76, height=32, font=font(12),
            fg_color=COLORS["panel_alt"], hover_color=COLORS["hover"],
            text_color=COLORS["text"], command=self.toggle_sidebar)
        self.sidebar_button.grid(row=0, column=5, padx=(0, 8))
        self.settings_button = ctk.CTkButton(
            bar, text="⚙ 設定", width=72, height=32, font=font(12),
            fg_color=COLORS["panel_alt"], hover_color=COLORS["hover"],
            text_color=COLORS["text"], command=self.toggle_settings)
        self.settings_button.grid(row=0, column=6, padx=(0, PAD_SECTION))

    def _build_preview(self, parent, row: int) -> None:
        # プレビューは 1px のスモーキーな輪郭で囲って面を締める
        # (tk.Canvas は角丸にできないため、枠線で「板」らしさを出す)。
        self.canvas = tk.Canvas(parent, bg=color("preview_bg"), bd=0,
                                highlightthickness=1,
                                highlightbackground=color("border"),
                                highlightcolor=color("border"))
        self.canvas.grid(row=row, column=0, sticky="nsew",
                         padx=(PAD_SECTION, 10), pady=(10, 8))
        self.canvas.bind("<Configure>", self._on_canvas_resize)
        # クロップ編集中はドラッグで矩形選択、それ以外は従来どおり再生トグル
        self.canvas.bind("<Button-1>", self._on_canvas_press)
        self.canvas.bind("<B1-Motion>", self._on_canvas_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_canvas_release)

    def _build_transport(self, parent, row: int) -> None:
        frame = ctk.CTkFrame(parent, fg_color=COLORS["panel"], corner_radius=0)
        frame.grid(row=row, column=0, sticky="ew")
        frame.grid_columnconfigure(0, weight=1)

        self.timeline = Timeline(
            frame, on_seek=self._on_timeline_seek, on_scrub=self._on_scrub,
            on_clip_select=self._select_clip_index,
            on_context=self._on_timeline_context,
            on_cut=self._on_timeline_cut, cut_resolver=self._resolve_cut)
        self.timeline.grid(row=0, column=0, sticky="ew", padx=(PAD_SECTION - 14, 0),
                           pady=(4, 0))

        controls = ctk.CTkFrame(frame, fg_color="transparent")
        controls.grid(row=1, column=0, sticky="ew", padx=(PAD_SECTION, 10), pady=(0, 8))
        # 左右を同じ幅にして、再生ボタンを常に中央へ置く
        controls.grid_columnconfigure(0, weight=1, uniform="tp")
        controls.grid_columnconfigure(2, weight=1, uniform="tp")

        # 左: タイムコード。総時間は下に小さく重ねて横幅を節約する
        tc = ctk.CTkFrame(controls, fg_color="transparent")
        tc.grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(tc, textvariable=self.position_var, font=font(17, "bold", mono=True),
                     text_color=COLORS["text"], height=20).pack(anchor="w")
        ctk.CTkLabel(tc, textvariable=self.duration_var, font=font(10, mono=True),
                     text_color=COLORS["text_dim"], height=13).pack(anchor="w")

        # 中央: 再生コントロール
        center = ctk.CTkFrame(controls, fg_color="transparent")
        center.grid(row=0, column=1)
        self._nav_buttons: List[ctk.CTkButton] = []

        def nav(text, command):
            btn = ctk.CTkButton(
                center, text=text, width=34, height=32, font=font(12),
                fg_color=COLORS["panel_alt"], hover_color=COLORS["hover"],
                text_color=COLORS["text"], command=command)
            btn.pack(side="left", padx=3)
            self._nav_buttons.append(btn)
            return btn

        nav("|◀", lambda: self.engine.seek(0))
        nav("-5s", lambda: self.engine.skip(-5))
        nav("◀|", lambda: self.engine.step(-1))
        self.play_button = ctk.CTkButton(
            center, text="▶  再生", width=92, height=34, font=font(13, "bold"),
            fg_color=COLORS["accent"], hover_color=COLORS["accent_hover"],
            command=self.toggle_play)
        self.play_button.pack(side="left", padx=7)
        self._nav_buttons.append(self.play_button)
        nav("|▶", lambda: self.engine.step(1))
        nav("+5s", lambda: self.engine.skip(5))
        nav("▶|", lambda: self.engine.seek(max(0.0, self.engine.duration - 0.05)))

        # 右: 音声 (波形の表示切り替えは ⚙ 設定と「表示」メニューへ)
        audio_box = ctk.CTkFrame(controls, fg_color="transparent")
        audio_box.grid(row=0, column=2, sticky="e")
        self.mute_button = ctk.CTkButton(
            audio_box, text="🔊", width=34, height=32, font=font(13),
            fg_color=COLORS["panel_alt"], hover_color=COLORS["hover"],
            text_color=COLORS["text"], command=self.toggle_mute)
        self.mute_button.pack(side="left")
        self.volume_slider = ctk.CTkSlider(
            audio_box, from_=0.0, to=1.0, number_of_steps=20, width=84, height=16,
            variable=self.volume_var, command=self._on_volume_change,
            fg_color=COLORS["track"], progress_color=COLORS["accent"],
            button_color=COLORS["accent"], button_hover_color=COLORS["accent_hover"])
        self.volume_slider.pack(side="left", padx=(6, 0))

    def _toolbar_label(self, parent, text: str, tint=None):
        return ctk.CTkLabel(parent, text=text, font=font(11, "bold"),
                            text_color=tint or COLORS["text_dim"])

    def _small_button(self, parent, text: str, command, width: int, **kwargs):
        """ツールバー用の小さいボタン (色やフォントは kwargs で上書きできる)。"""
        options = dict(fg_color=COLORS["panel"], hover_color=COLORS["hover"],
                       text_color=COLORS["text"], font=font(12))
        options.update(kwargs)
        return ctk.CTkButton(parent, text=text, width=width, height=30,
                             command=command, **options)

    def _build_edit_toolbar(self, parent, row: int) -> None:
        """In/Out と、カット位置を詰めるための道具を 2 行にまとめる。

        1 行目: In / Out / 長さ / リセット
        2 行目: カッター / キーフレーム吸着 / ループ / 確認再生 / クロップ
        """
        frame = ctk.CTkFrame(parent, fg_color=COLORS["panel_alt"], corner_radius=0)
        frame.grid(row=row, column=0, sticky="ew")

        # --- 1 行目 --------------------------------------------------
        marks = ctk.CTkFrame(frame, fg_color="transparent")
        marks.pack(fill="x", padx=(PAD_SECTION, 10), pady=(8, 4))

        def mark_group(label: str, tint, variable, apply, setter, target, key):
            box = ctk.CTkFrame(marks, fg_color="transparent")
            box.pack(side="left", padx=(0, 10))
            self._toolbar_label(box, label, tint).pack(side="left", padx=(0, 4))
            entry = ctk.CTkEntry(box, textvariable=variable, width=104, height=30,
                                 font=font(11, mono=True), justify="center")
            entry.pack(side="left")
            entry.bind("<Return>", lambda _e: apply())
            entry.bind("<FocusOut>", lambda _e: apply())
            button = ctk.CTkButton(
                box, text="セット", width=46, height=30, font=font(12, "bold"),
                fg_color=COLORS[key], hover_color=COLORS[key + "_hover"],
                text_color=ON_IN_TEXT if key == "in" else ON_OUT_TEXT, command=setter)
            button.pack(side="left", padx=3)
            self._small_button(box, "⇥", lambda: self._goto(target()), 26).pack(side="left")
            return entry, button

        self.in_entry, self.set_in_button = mark_group(
            "In", COLORS["in"], self.in_var, self._apply_in_entry,
            self.set_in_point, lambda: self.in_point, "in")
        self.out_entry, self.set_out_button = mark_group(
            "Out", COLORS["out"], self.out_var, self._apply_out_entry,
            self.set_out_point, lambda: self.out_point, "out")

        length_box = ctk.CTkFrame(marks, fg_color="transparent")
        length_box.pack(side="left")
        self._toolbar_label(length_box, "長さ").pack(side="left", padx=(0, 4))
        self.length_label = ctk.CTkLabel(
            length_box, textvariable=self.length_var, font=font(13, "bold", mono=True),
            text_color=COLORS["text"])
        self.length_label.pack(side="left")
        self._small_button(marks, "リセット", self.reset_in_out, 58).pack(side="right")

        # --- 2 行目 --------------------------------------------------
        tools = ctk.CTkFrame(frame, fg_color="transparent")
        tools.pack(fill="x", padx=(PAD_SECTION, 10), pady=(0, 8))

        # カッター: ON の間はタイムラインのクリックが「その位置でカット」になる。
        # この行は最小幅のウィンドウでほぼ埋まっているので、再生操作の
        # ボタンと同じ幅のアイコンだけにする (説明はメニューとステータスに出す)
        self.cut_button = self._small_button(
            tools, "✂", lambda: self.toggle_cut_mode(), 34, font=font(15))
        self.cut_button.pack(side="left", padx=(0, 8))

        self.snap_check = ctk.CTkCheckBox(
            tools, text="KF 吸着", variable=self.snap_var,
            font=font(12), checkbox_width=18, checkbox_height=18, width=76,
            fg_color=COLORS["accent"], hover_color=COLORS["accent_hover"],
            command=self._on_snap_toggle)
        self.snap_check.pack(side="left", padx=(0, 10))
        self.loop_switch = ctk.CTkSwitch(
            tools, text="ループ", variable=self.loop_var, font=font(12), width=78,
            command=self._on_loop_toggle, switch_width=32, switch_height=16,
            progress_color=COLORS["accent"], text_color=COLORS["text"])
        self.loop_switch.pack(side="left", padx=(0, 12))

        self._toolbar_label(tools, "確認").pack(side="left", padx=(0, 5))
        self.preroll_button = self._small_button(
            tools, "In {:.0f}秒前".format(PREROLL_SECONDS), self.play_preroll, 76)
        self.preroll_button.pack(side="left", padx=(0, 4))
        self.postroll_button = self._small_button(
            tools, "Out 前後", self.play_postroll, 72)
        self.postroll_button.pack(side="left", padx=(0, 14))

        self._toolbar_label(tools, "クロップ").pack(side="left", padx=(0, 5))
        self.crop_button = self._small_button(
            tools, "範囲を指定", self.toggle_crop_mode, 84, font=font(12, "bold"))
        self.crop_button.pack(side="left")
        self.crop_label = ctk.CTkLabel(
            tools, textvariable=self.crop_info_var, font=font(11, mono=True),
            text_color=COLORS["text_dim"], anchor="w")
        self.crop_label.pack(side="left", padx=(7, 7))
        self.crop_clear_button = self._small_button(tools, "解除", self.clear_crop, 44)
        self.crop_clear_button.pack(side="left")

    # ------------------------------------------------------------------
    # サイドパネル
    # ------------------------------------------------------------------
    def _build_sidebar(self, row: int) -> None:
        """右のサイドパネル。通常ページ (リスト + 書き出し) と設定ページを切り替える。"""
        self.sidebar = ctk.CTkFrame(self, fg_color=COLORS["panel"], corner_radius=0)
        self.sidebar.grid(row=row, column=1, sticky="nsew")
        self.sidebar.grid_columnconfigure(0, weight=1)
        self.sidebar.grid_rowconfigure(0, weight=1)

        self.sidebar_main = ctk.CTkFrame(self.sidebar, fg_color="transparent",
                                         corner_radius=0)
        self.sidebar_main.grid(row=0, column=0, sticky="nsew")
        self.sidebar_main.grid_columnconfigure(0, weight=1)
        self.sidebar_main.grid_rowconfigure(1, weight=1)    # リストが伸び縮みする

        mode_row = ctk.CTkFrame(self.sidebar_main, fg_color="transparent")
        mode_row.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 8))
        mode_row.grid_columnconfigure(1, weight=1)
        self._toolbar_label(mode_row, "モード").grid(row=0, column=0, padx=(0, 10))
        self.mode_button = ctk.CTkSegmentedButton(
            mode_row, values=[MODE_SINGLE, MODE_BATCH], variable=self.mode_var,
            height=30, font=font(12, "bold"), command=self._on_mode_change,
            selected_color=COLORS["accent"], selected_hover_color=COLORS["accent_hover"])
        self.mode_button.grid(row=0, column=1, sticky="ew")

        self._build_clip_panel(self.sidebar_main, 1)
        self._build_export_panel(self.sidebar_main, 2)

        self.settings_page = ctk.CTkFrame(self.sidebar, fg_color="transparent",
                                          corner_radius=0)
        self.settings_page.grid(row=0, column=0, sticky="nsew")
        self._build_settings_page(self.settings_page)
        self.settings_page.grid_remove()

    def _build_clip_panel(self, parent, row: int) -> None:
        # 単一モードでは一覧の代わりに短い説明を出す (_set_clip_panel_visible)
        self.single_hint = ctk.CTkLabel(
            parent, font=font(12), text_color=COLORS["text_dim"], justify="left",
            anchor="nw", wraplength=300,
            text="単一モード: タイムラインの In〜Out を 1 本書き出します。\n\n"
                 "複数の区間をまとめて書き出すときは「複数一括」に切り替え、"
                 "In/Out を決めるたびに A キー（または ＋ 追加）でリストへ加えます。")
        self.single_hint.grid(row=row, column=0, sticky="nsew", padx=16, pady=(6, 8))

        self.clip_panel = ctk.CTkFrame(parent, fg_color="transparent", corner_radius=0)
        self.clip_panel.grid(row=row, column=0, sticky="nsew", padx=14, pady=(0, 8))
        self.clip_panel.grid_columnconfigure(0, weight=1)
        self.clip_panel.grid_rowconfigure(1, weight=1)

        head = ctk.CTkFrame(self.clip_panel, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        head.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(head, text="切り出しリスト", font=font(13, "bold"),
                     text_color=COLORS["text"]).grid(row=0, column=0, sticky="w")
        self.clip_summary = ctk.CTkLabel(head, text="0 件", font=font(10, mono=True),
                                         text_color=COLORS["text_dim"])
        self.clip_summary.grid(row=0, column=1, sticky="w", padx=8)
        self.add_clip_button = ctk.CTkButton(
            head, text="＋ 追加", width=70, height=28, font=font(12, "bold"),
            fg_color=COLORS["clip"], hover_color=COLORS["clip_hover"],
            text_color=ON_CLIP_TEXT, command=self.add_clip)
        self.add_clip_button.grid(row=0, column=2, sticky="e")

        # 一覧も 1px の輪郭で囲んでカードらしく見せる
        table_wrap = tk.Frame(self.clip_panel, bg=color("field"), bd=0,
                              highlightthickness=1,
                              highlightbackground=color("border"),
                              highlightcolor=color("border"))
        self.table_wrap = table_wrap
        table_wrap.grid(row=1, column=0, sticky="nsew")
        table_wrap.grid_rowconfigure(0, weight=1)
        table_wrap.grid_columnconfigure(0, weight=1)

        # 幅が限られるので、In/Out は 1 時間未満なら mm:ss.mmm で出し、
        # 出力名とメモは 1 列にまとめる (_refresh_clip_table)。
        # 先頭の列は「書き出し対象のチェックボックス + 番号」。Treeview に
        # チェックボックスの部品は無いので記号で描き、クリックで切り替える
        # (見出しのクリックで全件)。番号と同じ列にしているのは、列を増やすと
        # 最小幅のサイドパネルで In/Out の時刻が欠けてしまうため。
        columns = ("on", "in", "out", "dur", "label")
        self.tree = ttk.Treeview(
            table_wrap, columns=columns, show="headings", style="Split.Treeview",
            selectmode="browse", height=4)
        headings = (("on", self.CHECK_ON + " #", 40), ("in", "In", 80),
                    ("out", "Out", 80), ("dur", "長さ", 80), ("label", "名前 / メモ", 18))
        for key, title, width in headings:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, minwidth=width,
                             anchor="w" if key == "label" else "center",
                             stretch=(key == "label"))
        self.tree.heading("on", command=self.toggle_all_clips_enabled)
        self.tree.grid(row=0, column=0, sticky="nsew")
        self.tree.bind("<Button-1>", self._on_tree_click)
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        self.tree.bind("<Double-1>", self._on_tree_double_click)
        # 右クリック (macOS の 2 本指クリック / Control+クリックを含む) で操作メニュー
        for sequence in ("<Button-2>", "<Button-3>", "<Control-Button-1>"):
            self.tree.bind(sequence, self._on_tree_context)

        scroll = ttk.Scrollbar(table_wrap, orient="vertical", command=self.tree.yview,
                               style="Split.Vertical.TScrollbar")
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scroll.set)

        # 操作ボタンは 1 行に。使う頻度の低いものは「…」メニューへ
        actions = ctk.CTkFrame(self.clip_panel, fg_color="transparent")
        actions.grid(row=2, column=0, sticky="ew", pady=(6, 0))
        actions.grid_columnconfigure(0, weight=1)
        self._small_button(actions, "現在値で更新", self.update_selected_clip, 96,
                           fg_color=COLORS["panel_alt"]).grid(row=0, column=0, sticky="w")
        self._small_button(actions, "▲", lambda: self.move_selected_clip(-1), 30,
                           fg_color=COLORS["panel_alt"]).grid(row=0, column=1, padx=(4, 0))
        self._small_button(actions, "▼", lambda: self.move_selected_clip(1), 30,
                           fg_color=COLORS["panel_alt"]).grid(row=0, column=2, padx=(4, 0))
        self._small_button(actions, "削除", self.remove_selected_clip, 48,
                           fg_color=COLORS["danger"], hover_color=COLORS["danger_hover"],
                           text_color="#ffffff").grid(row=0, column=3, padx=(4, 0))
        self.clip_menu_button = self._small_button(
            actions, "…", self._show_clip_menu, 34, fg_color=COLORS["panel_alt"])
        self.clip_menu_button.grid(row=0, column=4, padx=(4, 0))

        self.clip_menu = tk.Menu(self, tearoff=0)
        self.clip_menu.add_command(label="名前を変更…", command=self.rename_selected_clip)
        self.clip_menu.add_command(label="メモを編集…", command=self.edit_selected_note)
        self.clip_menu.add_command(label="In/Out に読み込む",
                                   command=self._on_tree_double_click)
        self.clip_menu.add_separator()
        self.clip_menu.add_command(label="書き出し対象のチェックを切り替え",
                                   command=self.toggle_selected_clip_enabled)
        self.clip_menu.add_command(label="すべてチェック",
                                   command=lambda: self.set_all_clips_enabled(True))
        self.clip_menu.add_command(label="すべてのチェックを外す",
                                   command=lambda: self.set_all_clips_enabled(False))
        self.clip_menu.add_separator()
        self.clip_menu.add_command(label="一括リネーム…", command=self.rename_all_clips)
        sort_menu = tk.Menu(self.clip_menu, tearoff=0)
        for mode in SORT_MODES:
            sort_menu.add_radiobutton(label=mode, value=mode, variable=self.clip_sort_var,
                                      command=self._on_clip_sort)
        self.clip_menu.add_cascade(label="並び順", menu=sort_menu)
        self.clip_menu.add_separator()
        self.clip_menu.add_command(label="全て消去", command=self.clear_clips)

    def _build_export_panel(self, parent, row: int) -> None:
        frame = ctk.CTkFrame(parent, fg_color=COLORS["panel_alt"], corner_radius=0)
        frame.grid(row=row, column=0, sticky="ew")
        frame.grid_columnconfigure(0, weight=1)
        body = ctk.CTkFrame(frame, fg_color="transparent")
        body.grid(row=0, column=0, sticky="ew", padx=14, pady=(10, 12))
        body.grid_columnconfigure(1, weight=1)
        body.grid_columnconfigure(3, weight=1)

        ctk.CTkLabel(body, text="書き出し", font=font(13, "bold"),
                     text_color=COLORS["text"]).grid(row=0, column=0, columnspan=4,
                                                     sticky="w", pady=(0, 6))

        # --- 保存先 ---
        dest = ctk.CTkFrame(body, fg_color="transparent")
        dest.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(0, 6))
        dest.grid_columnconfigure(1, weight=1)
        # textvariable を渡した CTkEntry はプレースホルダーを出さないので、
        # 空欄でも何の欄か分かるようラベルを付ける (空欄 = 元動画と同じフォルダ)
        self._toolbar_label(dest, "保存先").grid(row=0, column=0, padx=(0, 6))
        self.output_entry = ctk.CTkEntry(
            dest, textvariable=self.output_dir_var, height=30, font=font(11))
        self.output_entry.grid(row=0, column=1, sticky="ew")
        self._small_button(dest, "参照…", self.choose_output_dir, 54).grid(
            row=0, column=2, padx=(5, 0))
        self._small_button(dest, "開く", self.reveal_output_dir, 44).grid(
            row=0, column=3, padx=(4, 0))

        # --- 出力オプション ---
        def option_menu(variable, values, column, row_, columnspan=1):
            menu = ctk.CTkOptionMenu(
                body, variable=variable, values=list(values), height=30, width=100,
                font=font(12), command=self._on_export_option_change,
                dynamic_resizing=False,
                fg_color=COLORS["field"], button_color=COLORS["border"],
                button_hover_color=COLORS["accent"])
            menu.grid(row=row_, column=column, columnspan=columnspan, sticky="ew",
                      pady=3)
            return menu

        self._toolbar_label(body, "形式").grid(row=2, column=0, sticky="w", padx=(0, 6))
        self.container_menu = option_menu(self.container_var, OUTPUT_CONTAINERS, 1, 2)
        self._toolbar_label(body, "画質").grid(row=2, column=2, sticky="w", padx=(10, 6))
        self.preset_menu = option_menu(self.preset_var, VIDEO_PRESETS, 3, 2)
        self._toolbar_label(body, "音声").grid(row=3, column=0, sticky="w", padx=(0, 6))
        self.audio_menu = option_menu(self.audio_mode_var, AUDIO_MODES, 1, 3, columnspan=3)

        # 書き出す対象 (複数一括モードのときだけ出す。単一モードは常に In/Out)
        self.scope_label = self._toolbar_label(body, "対象")
        self.scope_label.grid(row=4, column=0, sticky="w", padx=(0, 6))
        self.scope_menu = option_menu(self.export_scope_var, EXPORT_SCOPES, 1, 4,
                                      columnspan=3)
        self.scope_menu.configure(command=self._on_export_scope_change)

        checks = ctk.CTkFrame(body, fg_color="transparent")
        checks.grid(row=5, column=0, columnspan=4, sticky="ew", pady=(6, 8))
        self.copy_check = ctk.CTkCheckBox(
            checks, text="高速無劣化カット", variable=self.copy_var,
            font=font(12), checkbox_width=18, checkbox_height=18,
            fg_color=COLORS["accent"], hover_color=COLORS["accent_hover"],
            command=self._on_export_option_change)
        self.copy_check.pack(side="left", padx=(0, 12))
        self.merge_check = ctk.CTkCheckBox(
            checks, text="1 本に結合", variable=self.merge_var,
            font=font(12), checkbox_width=18, checkbox_height=18,
            fg_color=COLORS["accent"], hover_color=COLORS["accent_hover"],
            command=self._on_merge_toggle)
        self.merge_check.pack(side="left")

        # --- 進捗と実行ボタン ---
        progress_row = ctk.CTkFrame(body, fg_color="transparent")
        progress_row.grid(row=6, column=0, columnspan=4, sticky="ew", pady=(0, 6))
        progress_row.grid_columnconfigure(0, weight=1)
        # 進捗バーは角丸のピル形に (0 の直角はこの画面で唯一浮いていた)
        self.progress = ctk.CTkProgressBar(
            progress_row, height=6, corner_radius=RADIUS_PILL,
            fg_color=COLORS["track"], progress_color=COLORS["accent"])
        self.progress.grid(row=0, column=0, sticky="ew")
        self.progress.set(0)
        ctk.CTkLabel(progress_row, textvariable=self.progress_var, font=font(10, mono=True),
                     text_color=COLORS["text_dim"], anchor="e").grid(
            row=0, column=1, padx=(10, 0))

        buttons = ctk.CTkFrame(body, fg_color="transparent")
        buttons.grid(row=7, column=0, columnspan=4, sticky="ew")
        buttons.grid_columnconfigure(0, weight=1)
        self.export_button = ctk.CTkButton(
            buttons, text="書き出し", height=38, font=font(14, "bold"),
            fg_color=COLORS["accent"], hover_color=COLORS["accent_hover"],
            command=self.start_export)
        self.export_button.grid(row=0, column=0, sticky="ew")
        self.cancel_button = ctk.CTkButton(
            buttons, text="中止", width=64, height=38, font=font(13),
            fg_color=COLORS["danger"], hover_color=COLORS["danger_hover"],
            command=self.cancel_export, state="disabled")
        self.cancel_button.grid(row=0, column=1, padx=(8, 0))

    def _build_settings_page(self, page) -> None:
        """使う頻度の低い設定 (⚙)。変更はその場で反映され、次回起動時も保持される。"""
        page.grid_columnconfigure(0, weight=1)

        head = ctk.CTkFrame(page, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 4))
        head.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(head, text="設定", font=font(15, "bold"),
                     text_color=COLORS["text"]).grid(row=0, column=0, sticky="w")
        ctk.CTkButton(head, text="完了", width=64, height=30, font=font(12, "bold"),
                      fg_color=COLORS["accent"], hover_color=COLORS["accent_hover"],
                      command=self.toggle_settings).grid(row=0, column=1)

        def section(row_: int, title: str):
            box = ctk.CTkFrame(page, fg_color=COLORS["panel_alt"], corner_radius=RADIUS_CARD)
            box.grid(row=row_, column=0, sticky="ew", padx=12, pady=(8, 0))
            box.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(box, text=title, font=font(11, "bold"),
                         text_color=COLORS["text_dim"]).grid(
                row=0, column=0, sticky="w", padx=12, pady=(8, 2))
            return box

        # --- 表示 ---
        view = section(1, "表示")
        ctk.CTkSegmentedButton(
            view, values=list(THEMES), variable=self.theme_var, height=30,
            font=font(12), command=self._on_theme_change,
            selected_color=COLORS["accent"], selected_hover_color=COLORS["accent_hover"]
        ).grid(row=1, column=0, sticky="ew", padx=12, pady=(2, 8))
        self.wave_switch = ctk.CTkSwitch(
            view, text="音声波形を表示", variable=self.show_wave_var,
            font=font(12), command=self._on_waveform_toggle,
            switch_width=32, switch_height=16,
            progress_color=COLORS["accent"], text_color=COLORS["text"])
        self.wave_switch.grid(row=2, column=0, sticky="w", padx=12, pady=(0, 6))
        self.fps_switch = ctk.CTkSwitch(
            view, text="描画 FPS を表示（ステータスバー）", variable=self.show_fps_var,
            font=font(12), command=self._on_fps_toggle,
            switch_width=32, switch_height=16,
            progress_color=COLORS["accent"], text_color=COLORS["text"])
        self.fps_switch.grid(row=3, column=0, sticky="w", padx=12, pady=(0, 10))

        # --- ファイル名 ---
        naming = section(2, "書き出すファイル名")
        name_row = ctk.CTkFrame(naming, fg_color="transparent")
        name_row.grid(row=1, column=0, sticky="ew", padx=12, pady=(2, 4))
        name_row.grid_columnconfigure(0, weight=1)
        self.name_entry = ctk.CTkEntry(
            name_row, textvariable=self.name_template_var, height=30,
            font=font(12, mono=True), placeholder_text=DEFAULT_NAME_TEMPLATE)
        self.name_entry.grid(row=0, column=0, sticky="ew")
        self.name_entry.bind("<Return>", lambda _e: self._apply_name_template())
        self.name_entry.bind("<FocusOut>", lambda _e: self._apply_name_template())
        self._small_button(name_row, "変数…", self.show_name_variables, 58).grid(
            row=0, column=1, padx=(6, 0))
        ctk.CTkLabel(naming, text="Enter で確定。例はステータスバーに表示されます。",
                     font=font(10), text_color=COLORS["text_dim"]).grid(
            row=2, column=0, sticky="w", padx=12, pady=(0, 10))

        # --- エンコーダー ---
        encoding = section(3, "再エンコードのエンコーダー")
        self.encoder_menu = ctk.CTkOptionMenu(
            encoding, variable=self.encoder_var,
            values=[label for _, label in self._encoder_choices],
            height=30, font=font(12), dynamic_resizing=False,
            command=self._on_encoder_change,
            fg_color=COLORS["field"], button_color=COLORS["border"],
            button_hover_color=COLORS["accent"])
        self.encoder_menu.grid(row=1, column=0, sticky="ew", padx=12, pady=(2, 4))
        self.encoder_hint = ctk.CTkLabel(
            encoding, text="", font=font(11),
            text_color=COLORS["text_dim"], anchor="w")
        self.encoder_hint.grid(row=2, column=0, sticky="w", padx=12, pady=(0, 10))

        # --- 通知 ---
        notice = section(4, "書き出しが終わったとき")
        ctk.CTkSwitch(
            notice, text="完了・失敗を OS の通知で知らせる", variable=self.notify_var,
            font=font(12), switch_width=32, switch_height=16,
            progress_color=COLORS["accent"], text_color=COLORS["text"]
        ).grid(row=1, column=0, sticky="w", padx=12, pady=(2, 4))
        ctk.CTkLabel(notice, text="書き出し中はスリープを止め、進捗を Dock / タスクバーに表示します。",
                     font=font(10), text_color=COLORS["text_dim"], justify="left",
                     wraplength=300).grid(row=2, column=0, sticky="w", padx=12, pady=(0, 10))

    def _build_statusbar(self, row: int) -> None:
        bar = ctk.CTkFrame(self, fg_color=COLORS["panel"], corner_radius=0, height=26)
        bar.grid(row=row, column=0, columnspan=2, sticky="ew")
        bar.grid_columnconfigure(0, weight=1)
        bar.grid_propagate(False)
        self.status_label = ctk.CTkLabel(
            bar, textvariable=self.status_var, font=font(11), height=24,
            text_color=COLORS["text_dim"], anchor="w")
        self.status_label.grid(row=0, column=0, sticky="ew", padx=PAD_SECTION)
        # 右側は短い情報だけ。FPS は表示 ON のときだけ文字が入る
        for column, (variable, tint) in enumerate((
                (self.fps_var, COLORS["accent"]),
                (self.analysis_var, COLORS["text_dim"]),
                (self.media_info_var, COLORS["text_dim"]),
                (self.source_var, COLORS["accent"])), start=1):
            ctk.CTkLabel(bar, textvariable=variable, font=font(10, mono=True), height=24,
                         text_color=tint, anchor="e").grid(
                row=0, column=column, sticky="e", padx=(0, 12))
        self.ffmpeg_label = ctk.CTkLabel(bar, text="", font=font(10, mono=True), height=24,
                                         text_color=COLORS["text_dim"], anchor="e")
        self.ffmpeg_label.grid(row=0, column=5, sticky="e", padx=(0, 16))

    # ------------------------------------------------------------------
    # レイアウトの切り替え
    # ------------------------------------------------------------------
    def _on_window_configure(self, event) -> None:
        """サイドパネルの幅をウィンドウ幅に合わせる (30%、上下限つき)。

        ルートへの <Configure> は子ウィジェットの分まで届くので、
        ウィンドウ自身の変化だけを見る。
        """
        if event.widget is self:
            self._fit_sidebar_width(event.width)

    def _fit_sidebar_width(self, window_width: int) -> None:
        width = int(min(self.SIDEBAR_MAX_WIDTH,
                        max(self.SIDEBAR_MIN_WIDTH, window_width * 0.30)))
        if width == self._sidebar_width:
            return
        self._sidebar_width = width
        if self.sidebar.winfo_manager():
            self.grid_columnconfigure(1, minsize=width)
        self.single_hint.configure(wraplength=width - 36)

    def toggle_sidebar(self, visible: Optional[bool] = None) -> None:
        """サイドパネルの開閉。閉じるとプレビューが横いっぱいに広がる。"""
        if visible is None:
            visible = not self.sidebar.winfo_manager()
        if visible:
            self.sidebar.grid()
            self.grid_columnconfigure(1, minsize=self._sidebar_width)
        else:
            self.sidebar.grid_remove()
            self.grid_columnconfigure(1, minsize=0)
        self.settings["show_sidebar"] = bool(visible)
        self.sidebar_button.configure(
            fg_color=COLORS["panel_alt"] if visible else COLORS["accent"],
            text_color=COLORS["text"] if visible else "#ffffff")

    def toggle_settings(self) -> None:
        """⚙ 設定ページとリスト/書き出しページを切り替える。"""
        showing = bool(self.settings_page.winfo_manager())
        if showing:
            self.settings_page.grid_remove()
            self.sidebar_main.grid()
        else:
            self.toggle_sidebar(True)       # 閉じていても設定は見えるようにする
            self.sidebar_main.grid_remove()
            self.settings_page.grid()
        self.settings_button.configure(
            fg_color=COLORS["panel_alt"] if showing else COLORS["accent"],
            text_color=COLORS["text"] if showing else "#ffffff")

    def _show_clip_menu(self) -> None:
        button = self.clip_menu_button
        try:
            self.clip_menu.tk_popup(button.winfo_rootx(),
                                    button.winfo_rooty() + button.winfo_height())
        finally:
            self.clip_menu.grab_release()

    def _on_tree_context(self, event) -> str:
        """一覧の右クリック: その行を選んでから操作メニューを出す。"""
        row = self.tree.identify_row(event.y)
        if row:
            self.tree.selection_set(row)
            self._on_tree_select()
        try:
            self.clip_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.clip_menu.grab_release()
        return "break"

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
            "<Escape>": lambda e: self._guard(self._on_escape),
            # ⌘C / Ctrl+C (コピーの癖) ではカッターモードを切り替えない
            "<c>": lambda e: None if self._has_command_modifier(e)
            else self._guard(self.toggle_cut_mode),
            "<Control-b>": lambda e: self._guard(self.cut_at_playhead),
            "<Command-b>": lambda e: self._guard(self.cut_at_playhead),
            "<Control-z>": lambda e: self._guard(self.undo_cut),
            "<Command-z>": lambda e: self._guard(self.undo_cut),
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
            "<bracketleft>": lambda e: self._guard(lambda: self.jump_scene(-1)),
            "<bracketright>": lambda e: self._guard(lambda: self.jump_scene(1)),
            "<S>": lambda e: self._guard(self.scene_to_clip),
            "<Control-equal>": lambda e: self._guard(lambda: self.timeline.zoom(2.0)),
            "<Command-equal>": lambda e: self._guard(lambda: self.timeline.zoom(2.0)),
            "<Control-plus>": lambda e: self._guard(lambda: self.timeline.zoom(2.0)),
            "<Command-plus>": lambda e: self._guard(lambda: self.timeline.zoom(2.0)),
            "<Control-minus>": lambda e: self._guard(lambda: self.timeline.zoom(0.5)),
            "<Command-minus>": lambda e: self._guard(lambda: self.timeline.zoom(0.5)),
            "<Control-0>": lambda e: self._guard(lambda: self.timeline.zoom_to_fit()),
            "<Command-0>": lambda e: self._guard(lambda: self.timeline.zoom_to_fit()),
            "<Control-e>": lambda e: self._guard(self.start_export),
            "<Command-e>": lambda e: self._guard(self.start_export),
        }
        for sequence, handler in bindings.items():
            try:
                self.bind_all(sequence, handler)
            except tk.TclError:
                pass

    @staticmethod
    def _has_command_modifier(event) -> bool:
        """Ctrl (macOS は ⌘ も) が押されているか。

        Windows では NumLock が Mod1 として届くので、Mod1 を見るのは macOS だけ。
        """
        mask = 0x4 | (0x8 if sys.platform == "darwin" else 0)
        return bool(getattr(event, "state", 0) & mask)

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
        """ドロップを受け取る。中身の処理は、ドロップの処理が終わってから行う。

        ここ (tkdnd のドロップ処理の中) でダイアログを開いてはいけない。
        macOS (Cocoa) も Windows (OLE) も、ドロップの処理が戻るまでドラッグ元
        (Finder / エクスプローラー) を待たせている。その中で並び順の確認
        ダイアログや読み込みの進捗ダイアログ (どちらもモーダルで、入れ子の
        イベントループと grab を使う) を出すと、ドラッグが終わらないまま
        アプリとドラッグ元の両方が応答しなくなる。1 本なら即座に読み込みが
        終わってダイアログを出さないので、「2 本以上を落とすと固まる」
        症状になっていた。
        """
        self._on_drop_leave()
        if event is None:
            return None
        try:
            paths = [str(p) for p in self.tk.splitlist(event.data)]
        except tk.TclError:
            paths = [event.data]
        action = getattr(event, "action", None)
        # ドロップを先に完了させ、ダイアログや読み込みは次のイベントで行う
        self.after(1, lambda: self._open_dropped(paths))
        return action

    def _open_dropped(self, paths: Sequence[str]) -> None:
        """ドロップされたものを開く (フォルダなら連続タイムライン、複数なら並べて連結)。"""
        if self._loading:
            self._set_status("読み込み中です。終わるまでお待ちください。", error=True)
            return

        folders = [p for p in paths if os.path.isdir(p)]
        if folders:
            # フォルダを落とされたら連続タイムラインとして読み込む
            self.load_folder(folders[0])
            return

        videos = [p for p in paths
                  if os.path.splitext(p)[1].lower() in SUPPORTED_EXTENSIONS
                  and os.path.isfile(p)]
        if not videos:
            self._set_status(
                "対応していないファイルです（MP4 / MOV / AVI / MKV / WebM）。", error=True)
            return

        if len(videos) > 1:
            # 複数ファイルのドロップは「連結タイムライン」として扱う
            chosen = PlaylistDialog(self, playlist_mod.sort_paths(videos),
                                    os.path.dirname(videos[0])).show()
            if not chosen:
                self._set_status("読み込みを取りやめました。")
                return
            self.load_sources(chosen[0])
        else:
            self.load_video(videos[0])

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
        self._style_clip_rows()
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
            encoder=self.encoder_preference(),
            frame_size=(width, height),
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
        # 音声のみは映像を作らないのでエンコーダーは関係ない
        self.encoder_menu.configure(state="disabled" if settings.audio_only else "normal")

        message = "書き出し設定: {}".format(settings.describe())
        if forced and self.copy_var.get():
            message += "（この設定では再エンコードが必要です）"
        self._set_status(message)

    # ==================================================================
    # エンコーダー
    # ==================================================================
    def _encoder_options(self, keep: str = "") -> List[Tuple[str, str]]:
        """エンコーダーの選択肢 (キー, 表示名)。

        GPU の検出が終わるまでは、前回選んだ GPU (keep) も残しておく。
        """
        choices = [(ENCODER_AUTO, ENCODER_AUTO_LABEL), (ENCODER_CPU, ENCODER_CPU_LABEL)]
        if self._hardware_encoders is not None:
            choices += [(encoder.name, encoder.label)
                        for encoder in self._hardware_encoders]
        elif keep and keep not in (ENCODER_AUTO, ENCODER_CPU):
            choices.append((keep, hardware_encoder_label(keep)))
        return choices

    def _encoder_label(self, key: str) -> str:
        for choice, label in self._encoder_choices:
            if choice == key:
                return label
        return ENCODER_AUTO_LABEL

    def encoder_preference(self) -> str:
        """選択中のエンコーダーのキー (ENCODER_AUTO / ENCODER_CPU / エンコーダー名)。"""
        label = self.encoder_var.get()
        for key, text in self._encoder_choices:
            if text == label:
                return key
        return ENCODER_AUTO

    def _start_encoder_detection(self) -> None:
        """使える GPU エンコーダーを裏で調べる。

        試し書きで ffmpeg を何度か起動するため、UI スレッドで待つと
        起動が遅れる。結果はキャッシュされ、書き出し時にはそれを使う。
        """
        found: List[List[VideoEncoder]] = []

        def work() -> None:
            try:
                found.append(detect_hardware_encoders())
            except Exception:
                logging.getLogger("split").exception("GPU エンコーダーの検出に失敗しました")
                found.append([])

        worker = threading.Thread(target=work, name="split-encoders", daemon=True)
        worker.start()

        def poll() -> None:
            if worker.is_alive():
                self.after(200, poll)
            else:
                self._apply_hardware_encoders(found[0] if found else [])

        self.after(200, poll)
        self._update_encoder_hint()

    def _apply_hardware_encoders(self, found: Sequence[VideoEncoder]) -> None:
        """検出結果を選択肢へ反映する。"""
        current = self.encoder_preference()
        self._hardware_encoders = list(found)
        self._encoder_choices = self._encoder_options()
        self.encoder_menu.configure(values=[label for _, label in self._encoder_choices])
        if current not in [key for key, _ in self._encoder_choices]:
            # 前回選んだ GPU がこの PC では使えない (設定を別の PC から移したなど)
            self.encoder_var.set(ENCODER_AUTO_LABEL)
            self._set_status("{} が見つからないため、エンコーダーを「自動」に戻しました。".format(
                hardware_encoder_label(current)))
        self._update_encoder_hint()

    def _update_encoder_hint(self) -> None:
        """いまの選択で実際に使うエンコーダーを隣に表示する。"""
        if self._hardware_encoders is None:
            text = "GPU を確認中…"
        else:
            encoder, _ = choose_video_encoder(self.encoder_preference(),
                                              self._hardware_encoders)
            text = "使用エンコーダー: {}".format(encoder.describe())
        self.encoder_hint.configure(text=text)

    def _on_encoder_change(self, _value=None) -> None:
        self._update_encoder_hint()
        self._set_status("エンコーダー: {}（クロップや解像度変更などの再エンコードで使います）".format(
            self.encoder_var.get()))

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
        if self._loading:
            self._set_status("読み込み中です。終わるまでお待ちください。", error=True)
            return
        sort_mode = self.settings.get("playlist_sort", playlist_mod.SORT_NAME)

        def scan(report, cancel_event):
            # ネットワークドライブや外付け HDD では一覧の取得や日時順の
            # 並べ替え (ファイルごとの stat) だけでも時間がかかる
            def found_some(count: int) -> None:
                report("フォルダをスキャン中…",
                       "{} 件の動画が見つかりました".format(count))

            report("フォルダをスキャン中…", folder)
            paths = playlist_mod.scan_folder(folder, on_progress=found_some,
                                             cancel_event=cancel_event)
            truncated = max(0, len(paths) - playlist_mod.MAX_PARTS)
            paths = paths[:playlist_mod.MAX_PARTS]
            # まずは名前・サイズ・日時だけの軽い一覧を作る。尺などの詳細は
            # 並びを確定したあと build() で 1 本ずつ調べる
            stats = playlist_mod.stat_files(
                paths, cancel_event=cancel_event,
                on_progress=lambda done, count: report(
                    "ファイル一覧を作成中…", "{}/{} ファイル".format(done, count),
                    done / count if count else None))
            return playlist_mod.sort_paths(paths, sort_mode, stats), truncated, stats

        dialog = ProgressDialog(self, "フォルダの読み込み", "フォルダをスキャン中…")
        self._loading = True
        try:
            scanned = dialog.run(scan)
        except playlist_mod.Cancelled:
            scanned = None
        except Exception as exc:
            logging.getLogger("split").exception("フォルダの走査に失敗しました")
            messagebox.showerror(APP_NAME, "フォルダを読み込めませんでした。\n\n{}".format(exc))
            self._set_status("フォルダの読み込みに失敗しました。", error=True)
            return
        finally:
            self._loading = False
        if scanned is None:
            self._set_status("フォルダの読み込みを取りやめました。")
            return
        found, truncated, stats = scanned
        if not found:
            messagebox.showwarning(APP_NAME, (
                "このフォルダには対応する動画がありませんでした。\n\n{}\n\n"
                "対応形式: {}").format(
                    folder, " / ".join(e.lstrip(".").upper()
                                       for e in SUPPORTED_EXTENSIONS)))
            return

        chosen = PlaylistDialog(self, found, folder, sort_mode, stats=stats).show()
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
        if self._loading:
            self._set_status("読み込み中です。終わるまでお待ちください。", error=True)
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
            self._loading = True
            try:
                built = self._build_playlist(paths)
            finally:
                self._loading = False
            if built is None:
                return False
            new_playlist, info = built
            source_path = info.path
            # 読み込めずに飛ばしたファイルは連結対象から外す (保存・書き出しにも使う)
            paths = new_playlist.paths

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
        self._keyframe_progress = None
        self._analysis_running = True
        self.analyzer.start(
            source_path, duration, self.engine.size,
            parts=([(part.path, part.start) for part in new_playlist.parts]
                   if new_playlist is not None and new_playlist.is_multi else None))
        self._start_waveform()
        self._start_proxy(source_path, paths, info)
        self._scene_paths = list(paths)
        self.scenes = []
        self.timeline.set_scenes([])
        self._start_scenes()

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
        self._request_gc("動画の切り替え")
        return True

    def _build_playlist(self, paths: Sequence[str]):
        """各ファイルの尺を裏で調べ、連続タイムラインを組み立てる。

        数十 GB の素材でもウィンドウが固まらないよう、解析はワーカー
        スレッドで行い、その間は進捗ダイアログを出す。1 ファイルの解析は
        PROBE_TIMEOUT 秒で打ち切り、読めなかったものは飛ばして知らせる。
        成功すれば (Playlist, 連結後の VideoInfo)、だめなら None を返す。
        """
        total = len(paths)

        def work(report, cancel_event):
            def progress(done: int, count: int, name: str) -> None:
                if done >= count:
                    report("タイムラインを準備中…", "", None)
                    return
                report("フォルダを解析中… ({}/{} ファイル)".format(done + 1, count),
                       name, done / count if count else None)

            playlist = playlist_mod.build(paths, on_progress=progress,
                                          cancel_event=cancel_event)
            if not len(playlist):
                return playlist, None
            try:
                # 連結リストの書き出しと合計サイズの集計もディスクに触るので裏で行う
                return playlist, playlist.media_info()
            except Exception:
                playlist.close()
                raise

        dialog = ProgressDialog(
            self, "動画の読み込み",
            "フォルダを解析中… (1/{} ファイル)".format(total),
            stall_after=PROBE_TIMEOUT + 10.0)
        self._set_status("読み込み中… {} ファイル".format(total))
        try:
            result = dialog.run(work)
        except playlist_mod.Cancelled:
            result = None
        except Exception as exc:
            logging.getLogger("split").exception("連続タイムラインの構築に失敗しました")
            messagebox.showerror(APP_NAME, "動画を読み込めませんでした。\n\n{}".format(exc))
            self._set_status("読み込みに失敗しました。", error=True)
            return None
        if result is None:
            self._set_status("読み込みを取りやめました。")
            return None

        playlist, info = result
        if info is None:
            message = "読み込める動画がありませんでした。"
            if playlist.skipped:
                message += "\n\n" + self._skipped_text(playlist.skipped)
            messagebox.showerror(APP_NAME, message)
            self._set_status("読み込みに失敗しました。", error=True)
            return None
        if playlist.skipped:
            messagebox.showwarning(APP_NAME, (
                "{} 件のファイルを読み込めなかったため、外して連結しました。\n\n"
                "{}").format(len(playlist.skipped),
                             self._skipped_text(playlist.skipped)))
        return playlist, info

    @staticmethod
    def _skipped_text(skipped, limit: int = 8) -> str:
        lines = ["・{} — {}".format(name, reason) for name, reason in skipped[:limit]]
        if len(skipped) > limit:
            lines.append("ほか {} 件".format(len(skipped) - limit))
        return "\n".join(lines)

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
            clips=[clip.copy() for clip in self.clips],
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
        # 範囲だけを差し替え、名前・メモ・通し番号・書き出し対象のチェックは残す
        clip = self.clips[index].copy(clip.start, clip.end)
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
        self._style_clip_rows()
        for index, clip in enumerate(self.clips, start=1):
            # サイドパネルは幅が限られるので、1 時間未満の In/Out は mm:ss.mmm、
            # 出力名とメモは 1 列にまとめる
            label = clip.name or "(自動)"
            if clip.note:
                label += " — " + clip.note
            self.tree.insert(
                "", "end", iid=str(index - 1),
                tags=() if clip.enabled else ("off",),
                values=("{} {}".format(self.CHECK_ON if clip.enabled else self.CHECK_OFF,
                                       index),
                        format_duration(clip.start), format_duration(clip.end),
                        clip.duration_tc, label))
        self.timeline.set_clips([(c.start, c.end, c.enabled) for c in self.clips])
        self._update_clip_summary()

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
        if self.export_scope_var.get() == EXPORT_SCOPE_SELECTED:
            self._update_export_button()

    # ------------------------------------------------------------------
    # 書き出し対象のチェック
    # ------------------------------------------------------------------
    CHECK_ON = "☑"
    CHECK_OFF = "☐"

    def _style_clip_rows(self) -> None:
        """チェックを外した行は文字を淡くする (テーマ切り替えのたびに貼り直す)。"""
        try:
            self.tree.tag_configure("off", foreground=color("text_dim"))
        except tk.TclError:
            pass

    def _update_clip_summary(self) -> None:
        total, enabled = len(self.clips), self.clips.enabled_count
        if enabled == total:
            text = "{} 件 · 計 {}".format(total, format_duration(self.clips.total_duration))
        else:
            # 外した項目があるときは、書き出すぶんの件数と長さを出す
            text = "{} / {} 件 · 計 {}".format(
                enabled, total, format_duration(self.clips.enabled_duration))
        self.clip_summary.configure(text=text)

    def _on_tree_click(self, event) -> Optional[str]:
        """チェックボックスの列のクリックで、その行の書き出し対象を切り替える。"""
        if self.tree.identify_region(event.x, event.y) != "cell":
            return None
        if self.tree.identify_column(event.x) != "#1":
            return None
        row = self.tree.identify_row(event.y)
        if not row:
            return None
        self.set_clip_enabled(int(row), not self.clips[int(row)].enabled)
        return "break"          # 選択は動かさない (チェックだけを素早く付け外しできる)

    def set_clip_enabled(self, index: int, enabled: bool) -> None:
        if not 0 <= index < len(self.clips):
            return
        if not self.clips.set_enabled(index, enabled):
            return
        self._refresh_clip_table(select=self._selected_index)
        self._set_status("{} 番を書き出し対象に{}（{} / {} 件）。".format(
            index + 1, "含めました" if enabled else "含めません",
            self.clips.enabled_count, len(self.clips)))

    def toggle_selected_clip_enabled(self) -> None:
        index = self._selected_index
        if index is None or not 0 <= index < len(self.clips):
            self._set_status("切り替える項目を選択してください。", error=True)
            return
        self.set_clip_enabled(index, not self.clips[index].enabled)

    def set_all_clips_enabled(self, enabled: bool) -> None:
        if not len(self.clips):
            return
        self.clips.set_all_enabled(enabled)
        self._refresh_clip_table(select=self._selected_index)
        self._set_status("すべての項目を書き出し対象に{}。".format(
            "しました" if enabled else "しません"))

    def toggle_all_clips_enabled(self) -> None:
        """チェック列の見出し: 1 件でも外れていれば全部入れ、全部入っていれば全部外す。"""
        self.set_all_clips_enabled(self.clips.enabled_count < len(self.clips))

    def _on_tree_double_click(self, event=None) -> Optional[str]:
        # チェック列の素早い 2 回クリックは「付けて外す」なので読み込まない
        if event is not None and self.tree.identify_column(event.x) == "#1":
            return "break"
        if self._selected_index is None:
            return None
        clip = self.clips[self._selected_index]
        self.in_point, self.out_point = clip.start, clip.end
        self._sync_in_out()
        self._goto(clip.start)
        self._set_status("選択したクリップを In/Out に読み込みました。")
        return None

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

    def _export_scope(self) -> str:
        """実際に使う書き出し対象。単一モードは常に In/Out の範囲。"""
        if self.mode_var.get() != MODE_BATCH:
            return EXPORT_SCOPE_RANGE
        scope = self.export_scope_var.get()
        return scope if scope in EXPORT_SCOPES else EXPORT_SCOPE_ENABLED

    def _export_selection(self) -> ExportSelection:
        """いまの状態で書き出すクリップ (exporter.select_export に任せる)。"""
        low, high = self._range()
        in_out = (low, high) if low is not None and high is not None else None
        return select_export(self.clips, self._export_scope(),
                             selected=self._selected_index, in_out=in_out,
                             media_duration=self.engine.duration)

    def _collect_clips(self) -> Optional[ExportSelection]:
        """書き出す対象を決める。書き出せないときは理由を伝えて None。"""
        selection = self._export_selection()
        if selection.error:
            if self._export_scope() == EXPORT_SCOPE_RANGE and self.in_point is None:
                self._set_status(selection.error, error=True)
            else:
                messagebox.showwarning(APP_NAME, selection.error)
            return None
        return selection

    def _on_export_scope_change(self, value: str = "") -> None:
        scope = value or self.export_scope_var.get()
        self.settings["export_scope"] = scope
        self._update_ui_state()
        hints = {
            EXPORT_SCOPE_ENABLED: "チェックの入ったクリップをすべて書き出します。",
            EXPORT_SCOPE_SELECTED: "一覧で選択しているクリップだけを書き出します。",
            EXPORT_SCOPE_RANGE: "リストに関係なく、いまの In/Out の範囲を書き出します。",
        }
        self._set_status("書き出し対象: {} — {}".format(scope, hints.get(scope, "")))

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

        selection = self._collect_clips()
        if selection is None:
            return
        clips = [clip for _number, clip in selection.targets]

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
        items = plan_exports(naming, selection.clips, output_dir, settings,
                             name_template=template, resolver=self._segments_for,
                             only=selection.only)
        crossing = sum(1 for item in items if len(item.segments) > 1)

        # 結合は 2 件以上のときだけ意味がある (1 件なら通常の書き出しと同じ)
        merge_destination = ""
        if self.merge_var.get() and len(clips) > 1:
            merge_destination = plan_merge(naming, selection.clips, output_dir,
                                           settings, name_template=template,
                                           only=selection.only)

        self.engine.pause()
        self._update_play_button()

        self._merged_export = bool(merge_destination)
        self._export_started = time.strftime("%Y-%m-%d %H:%M:%S")
        self.exporter = Exporter(
            self.source_paths[0] if self.source_paths else (self.source_path or ""),
            items, settings, merge_destination=merge_destination)
        self.exporter.start()
        self.power.start("書き出し中")
        self.taskbar.set(0.0)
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
                self.taskbar.set(payload["overall"])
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
                elif status == "join":
                    self._set_status("{} 区間をまとめて切り出して繋いでいます: {}".format(
                        payload.get("parts", 1), name))
                elif status == "convert":
                    self._set_status("GIF に変換しています: {}".format(name))
                elif status == "retry":
                    self._set_status(
                        "{}: ストリームコピーに失敗したため再エンコードで再試行します…".format(
                            payload["filename"]))
                elif status == "encoder_fallback":
                    self._set_status(
                        "{}: {} で失敗したため {} で再試行します…".format(
                            payload["filename"], payload["failed"], payload["encoder"]))
                elif status == "error":
                    self._set_status("失敗: {}".format(payload["filename"]), error=True)
            elif kind == "encoder":
                self._set_status("使用エンコーダー: {}".format(payload["description"]))
            elif kind == "done":
                self._finish_export(payload["summary"])

    def _finish_export(self, summary) -> None:
        # 何があってもまずスリープ防止を解除する (以降で例外が出ても残さない)
        self.power.stop()
        self._request_gc("書き出しの終了")
        merged, self._merged_export = self._merged_export, False
        self.exporter = None
        self._update_ui_state()

        if summary.cancelled:
            self.taskbar.clear()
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

        # 結果ダイアログを閉じるまで、成功は満タン、失敗は満タンの赤で残す
        # (失敗の割合で長さを決めると、全件失敗のとき赤が見えなくなる)
        self.taskbar.set(1.0, error=bool(summary.failed))
        self._notify_export(summary, title)
        try:
            ExportResultDialog(
                self, title, self._summary_text, summary.output_dir,
                on_open=self.reveal_output_dir, failed=bool(summary.failed)).show()
        finally:
            self.taskbar.clear()

    def _notify_export(self, summary, title: str) -> None:
        """書き出しの完了 / 失敗を OS の通知で知らせる (⚙ 設定で OFF にできる)。"""
        if not self.notify_var.get():
            return
        if summary.failed:
            name, message = summary.failed[0]
            head = (message or "").strip().splitlines()
            body = "{}: {}".format(name, head[-1] if head else "原因不明")
            if len(summary.failed) > 1:
                body += "（ほか {} 件）".format(len(summary.failed) - 1)
            notifier.notify(APP_NAME, body[:200], subtitle=title, error=True)
        else:
            names = [os.path.basename(path) for path in summary.succeeded]
            body = names[0] if len(names) == 1 else "{} ほか {} 件".format(names[0], len(names) - 1)
            notifier.notify(APP_NAME, "{}（{:.1f} 秒）".format(body, summary.elapsed),
                            subtitle=title)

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
        ]
        if summary.encoders:
            lines.append("使用エンコーダー: {}".format(", ".join(summary.encoders)))
        if summary.hardware_fallback:
            lines.append("  ※ ハードウェアで失敗したため CPU に切り替え ({})".format(
                summary.hardware_fallback))
        lines += [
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
        shown = False
        self._loops_running.add("frame")
        try:
            frame = self.engine.poll_frame()
            if frame is not None:
                shown = True
                if self._preview_visible:
                    self._show_frame(frame[1])
                self._shown_frames += 1
        finally:
            # 例外が出ても次を予約する (例外自体は Tk 経由でクラッシュレポートへ)
            self._loops_running.discard("frame")
            if not self._closing:
                delay = pacing.frame_delay(
                    self.engine.is_playing, shown, self.engine.frame_duration,
                    time.monotonic() < self._active_until)
                self._frame_job = self.after(delay, self._frame_loop)

    def _state_loop(self) -> None:
        """描画以外の更新をまとめて行うループ (25Hz)。

        タイムコードのラベル更新や再生ヘッドの移動は Tk の再描画を伴うため、
        フレーム描画とは別の遅い周期で回す。
        """
        if self._closing:
            return
        self._loops_running.add("state")
        try:
            self._state_tick()
        finally:
            # 途中で例外が出ても止めない。以前は 1 回の例外でこのループが止まり、
            # タイムコードや書き出しの進捗がそれきり更新されなくなっていた
            self._loops_running.discard("state")
            if not self._closing:
                self._state_job = self.after(self._state_interval(), self._state_loop)

    def _state_interval(self) -> int:
        exporting = self.exporter is not None and self.exporter.is_alive()
        return pacing.state_delay(
            self.engine.is_playing, time.monotonic() < self._active_until,
            exporting, self._background_busy())

    def _on_engine_activity(self) -> None:
        """シーク・再生などの直後: ゆっくり回っているループを今すぐ起こす。

        一時停止中は描画ループを 100ms、状態ループを 250ms 間隔に落として
        いるので、そのままだとシークの結果が出るまで最大でそれだけ待たされる。
        """
        if self._closing:
            return
        self._active_until = time.monotonic() + pacing.ACTIVITY_HOLD
        for name, attr, callback, delay in (
                ("frame", "_frame_job", self._frame_loop, self.FRAME_POLL_MS),
                ("state", "_state_job", self._state_loop, 1)):
            if name in self._loops_running:
                continue        # 終わりに自分で (詰めた間隔で) 予約し直す
            job = getattr(self, attr)
            if job is not None:
                try:
                    self.after_cancel(job)
                except Exception:
                    pass
            setattr(self, attr, self.after(delay, callback))

    def _check_preview_visible(self) -> None:
        """最小化されている間はフレームを描かず、縮小などの下ごしらえも止める。"""
        try:
            visible = bool(self.winfo_viewable()) and self.state() != "iconic"
        except tk.TclError:
            visible = True
        if visible == self._preview_visible:
            return
        self._preview_visible = visible
        self.engine.set_render_enabled(visible)

    def _state_tick(self) -> None:
        """状態ループ 1 回分の処理。

        処理ごとに例外を切り分ける。1 つの処理が壊れて毎回例外を出しても、
        後ろの処理 (書き出しの進捗など) まで巻き添えで止まらないようにするため。
        """
        self._tick += 1
        steps = [self._poll_engine, self._poll_analyzer, self._poll_waveform,
                 self._poll_proxy, self._poll_scenes,
                 self._poll_exporter, self._poll_instance, self._poll_crashes,
                 self._run_pending_gc, self._update_fps_readout]
        now = time.monotonic()
        if now - self._last_drift_check >= 0.5:   # 状態ループの間隔によらず 0.5 秒ごと
            self._last_drift_check = now
            steps += [self._check_appearance_drift, self._check_preview_visible]
        for step in steps:
            if self._closing:
                return
            try:
                step()
            except Exception:
                self._on_callback_exception(*sys.exc_info())

    def _poll_engine(self) -> None:
        """再生エンジンからのイベントと、再生位置の表示。"""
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
            elif event[0] == "stalled":
                self._set_status(
                    "プレビューのデコードが応答しないため停止しました。"
                    "再生やシークでやり直せます（ネットワーク上のファイルなら接続を確認してください）。",
                    error=True)
                self._update_play_button()

        if self.engine.is_loaded:
            position = self.engine.position
            self.position_var.set(format_timecode(position))
            if not self.timeline.scrubbing:
                self.timeline.set_position(position)
            self._check_playback_range(position)

    # ------------------------------------------------------------------
    # 予期しない例外
    # ------------------------------------------------------------------
    def _on_callback_exception(self, exc_type, exc, tb) -> None:
        """ボタン操作や定期処理の中で起きた例外。記録して案内する (アプリは落とさない)。"""
        info = crash_log.report_exception(exc_type, exc, tb, "画面の処理")
        self._show_crash(info)

    def _poll_crashes(self) -> None:
        """ワーカースレッドで起きた例外 (logger が記録済み) を案内する。"""
        while True:
            info = crash_log.pop_pending_crash()
            if info is None:
                return
            self._show_crash(info)

    def _show_crash(self, info) -> None:
        """クラッシュ案内を出す。同じ例外の 2 回目以降はステータスバーだけにする。

        定期処理の中の例外は 40ms ごとに繰り返し起きうるので、ダイアログは
        1 種類につき 1 回、同時に 1 枚までにする。
        """
        if not info.first or self._crash_dialog_open or self._closing:
            try:
                self._set_status("エラーが繰り返し発生しています（{} 回目）: {}".format(
                    info.count, info.summary), error=True)
            except Exception:
                pass
            return
        self._crash_dialog_open = True
        try:
            try:
                result = CrashDialog(self, info).show()
            except Exception:
                # ダイアログすら作れない状態でも、最低限の案内は出す
                messagebox.showerror(APP_NAME, "予期しないエラーが発生しました。\n\n{}\n\n"
                                     "詳細: {}".format(info.summary, info.report_path or "-"))
                result = "continue"
        finally:
            self._crash_dialog_open = False
        if result == "quit":
            self._quit_after_crash()

    def _quit_after_crash(self) -> None:
        """クラッシュ案内から「終了」を選んだとき。通常の終了処理を試し、駄目なら破棄だけする。"""
        try:
            self._on_close()
        except Exception:
            crash_log.report_exception(*sys.exc_info(), "終了処理")
            try:
                self.destroy()
            except Exception:
                pass

    def _request_gc(self, reason: str) -> None:
        """明示的なガベージコレクションを予約する (実行は _run_pending_gc)。"""
        self._gc_reason = reason

    def _run_pending_gc(self) -> None:
        """予約された gc.collect() を、再生もスクラブもしていないときに行う。

        起動後に gc.freeze() しているので通常は 1ms もかからないが、
        再生中に割り込ませてフレームを落とす理由は無いので止まるまで待つ。
        CPython のメモリは大半が参照カウントで即座に解放されるので、ここで
        拾えるのは循環参照 (例外のトレースバックやクロージャ) だけになる。
        """
        if not self._gc_reason or self.engine.is_playing or self.timeline.scrubbing:
            return
        reason, self._gc_reason = self._gc_reason, ""
        started = time.perf_counter()
        collected = gc.collect()
        logging.getLogger("split.memory").debug(
            "gc.collect (%s): %d objects, %.1f ms", reason, collected,
            (time.perf_counter() - started) * 1000)

    def _poll_instance(self) -> None:
        """二重起動したプロセスからの依頼 (前面に出す) を処理する。"""
        if self.instance is None:
            return
        while True:
            message = self.instance.poll()
            if message is None:
                return
            if message.get("action") == "activate":
                self.bring_to_front()

    def bring_to_front(self) -> None:
        """最小化や他のアプリの裏から、このウィンドウを前面へ出す。

        macOS では focus_force がアプリ自体を前面にする (Finder の裏から
        前面へ出ることを確認済み)。Windows では二重起動側が
        AllowSetForegroundWindow で許可を渡しているので前面に出られる。
        """
        try:
            self.deiconify()
            self.lift()
            # Windows で他のウィンドウの裏から確実に出すため、一瞬だけ最前面にする
            self.attributes("-topmost", True)
            self.after(250, lambda: self.attributes("-topmost", False))
            self.focus_force()
        except tk.TclError:
            return
        self._set_status("{} はすでに起動しています。このウィンドウをお使いください。".format(APP_NAME))

    # ------------------------------------------------------------------
    # プレビュー用プロキシ
    # ------------------------------------------------------------------
    def _start_proxy(self, source_path: str, paths: Sequence[str], info) -> None:
        """高解像度の動画なら、プレビュー用の軽いプロキシを用意する。

        作成済みならすぐ切り替え、無ければ裏で作り始める。プレビューは
        できあがるまで元ファイル (GPU デコード + ffmpeg 側の縮小) で動く。
        書き出しは常に元ファイルから行う。
        """
        self.proxy_builder.cancel()
        self.scene_analyzer.cancel()
        self._proxy_state = ""
        self._proxy_progress = 0.0
        self._proxy_request = None
        if not proxy_mod.enabled() or not proxy_mod.wanted(info):
            return
        self._proxy_request = (source_path, proxy_mod.cache_key(paths), info)
        if self.proxy_var.get():
            self._run_proxy_request()

    def _run_proxy_request(self) -> None:
        if self._proxy_request is None:
            return
        source_path, key, info = self._proxy_request
        ready = proxy_mod.cached(key)
        if ready:
            self._switch_to_proxy(ready, announce=False)
            return
        self._proxy_state = "building"
        self._proxy_progress = 0.0
        self.proxy_builder.start(source_path, key, info)
        self._update_analysis_label()

    def _switch_to_proxy(self, path: str, announce: bool = True) -> None:
        info = self._proxy_request[2] if self._proxy_request else None
        if info is None or not self.engine.use_proxy(
                path, proxy_mod.proxy_size(info.width, info.height)):
            self._proxy_state = "failed"
        else:
            self._proxy_state = "ready"
            if self._scene_state == "waiting":
                self._start_scenes()        # 軽いプロキシで解析する
            if announce:
                self._set_status("プレビューを軽量プロキシに切り替えました"
                                 "（書き出しは元の画質のままです）。")
        self._update_analysis_label()

    def _poll_proxy(self) -> None:
        while True:
            event = self.proxy_builder.poll_event()
            if event is None:
                return
            kind, payload = event
            if kind == "progress":
                self._proxy_progress = float(payload)
            elif kind == "ready":
                if self.proxy_var.get():
                    self._switch_to_proxy(str(payload))
            elif kind == "failed":
                self._proxy_state = "failed"
                if self._scene_state == "waiting":
                    self._start_scenes()    # 元ファイルで解析する
                self._set_status("プレビュー用プロキシを作れませんでした。"
                                 "元のファイルでプレビューを続けます。")
            self._update_analysis_label()

    # ------------------------------------------------------------------
    # シーンチェンジ
    # ------------------------------------------------------------------
    def _start_scenes(self, force: bool = False) -> None:
        """シーンの切り替わりを裏で検出する。

        プロキシを作っている最中なら、できあがるのを待ってそちらで解析する
        (720p の H.264 は 4K の元ファイルより桁違いに速くデコードできる。
        時間軸は元と同じであることを確かめてある)。結果はキャッシュする。
        """
        self.scene_analyzer.cancel()
        self._scene_progress = 0.0
        if not self.scene_var.get() or not self.engine.is_loaded or not self.source_path:
            self._scene_state = ""
            self._update_analysis_label()
            return
        if self._proxy_state == "building" and not force:
            self._scene_state = "waiting"
            return

        paths = getattr(self, "_scene_paths", None) or list(self.source_paths)
        key = proxy_mod.cache_key(paths)
        if self._proxy_state == "ready" and self.engine.proxy_path:
            parts = [(self.engine.proxy_path, 0.0, self.engine.duration)]
            use_hwaccel = False         # 小さな H.264 は GPU を使わないほうが速い
        elif self.playlist is not None and self.playlist.is_multi:
            parts = [(part.path, part.start, part.duration)
                     for part in self.playlist.parts]
            use_hwaccel = True
        else:
            parts = [(self.source_path, 0.0, self.engine.duration)]
            use_hwaccel = True
        # やり直しのときはキャッシュを読まない (結果は同じキーへ書き直す)
        cached = self.scene_analyzer.start(parts, cache_key=key, use_hwaccel=use_hwaccel,
                                           use_cache=not force)
        if cached is not None:
            self._apply_scenes(cached, done=True)
            return
        self._scene_state = "running"
        self._update_analysis_label()

    def _poll_scenes(self) -> None:
        while True:
            event = self.scene_analyzer.poll_event()
            if event is None:
                return
            kind, payload = event
            if kind == "scene_progress":
                self._scene_progress = float(payload)
            elif kind == "scenes":
                self._apply_scenes(payload, done=False)
            elif kind == "scenes_done":
                if payload is None:
                    self._scene_state = "failed"
                    self._set_status("シーンの切り替わりを検出できませんでした。")
                else:
                    self._apply_scenes(payload, done=True)
                    self._set_status("シーンの切り替わりを {} か所検出しました"
                                     "（[ / ] で移動、右クリックでクリップ化）。".format(
                                         len(self.scenes)))
            self._update_analysis_label()

    def _apply_scenes(self, scenes, done: bool) -> None:
        self.scenes = [float(value) for value in scenes]
        self.timeline.set_scenes(self.scenes)
        if done:
            self._scene_state = "done"
        self._update_analysis_label()

    def _on_scene_toggle(self) -> None:
        if self.scene_var.get():
            self._start_scenes()
        else:
            self.scene_analyzer.cancel()
            self._scene_state = ""
            self.scenes = []
            self.timeline.set_scenes([])
            self._update_analysis_label()

    # ==================================================================
    # カット (タイムライン上のクリックで区間を分けてリストへ登録)
    # ==================================================================
    def toggle_cut_mode(self, active: Optional[bool] = None) -> None:
        """カッターモードの ON/OFF。active を省くと反転する。"""
        if active is None:
            active = not self.timeline.cut_mode
        if active and not self.engine.is_loaded:
            self.cut_var.set(False)
            self._set_status("先に動画を読み込んでください。", error=True)
            return
        self.cut_var.set(active)
        self.timeline.set_cut_mode(active)
        self.cut_button.configure(
            fg_color=COLORS["accent"] if active else COLORS["panel"],
            hover_color=COLORS["accent_hover"] if active else COLORS["hover"],
            text_color="#ffffff" if active else COLORS["text"])
        if active:
            self._set_status(
                "カッターモード: タイムラインをクリックした位置で区間を分け、"
                "切り出しリストに登録します（C / Esc で終了）。")
        else:
            self._set_status("カッターモードを終了しました。")

    def _on_escape(self) -> None:
        """Esc: カッターモード中ならそれを抜け、そうでなければ書き出しを中止する。"""
        if self.timeline.cut_mode:
            self.toggle_cut_mode(False)
        else:
            self.cancel_export()

    def _cut_plan(self, seconds: float, exact: bool = False) -> Optional[CutPlan]:
        """seconds で切るときの計画 (切れないなら None)。

        リストのクリップを含む位置ならそれを、含まなければ In/Out
        (位置を含まないときは動画全体) のうち未登録の部分を分ける。
        キーフレーム吸着が ON なら、分ける区間の内側のキーフレームへ寄せる。
        exact (シーンの切り替わりへ吸着済み) のときは吸着しない。
        """
        if not self.engine.is_loaded:
            return None
        duration = self.engine.duration
        seconds = max(0.0, min(float(seconds), duration))
        low, high = self._range()
        if low is None or high is None or not low < seconds < high:
            low, high = 0.0, duration
        snap = None if exact else self._snap_cut
        return plan_cut(self.clips, seconds, (low, high), snap=snap)

    def _snap_cut(self, seconds: float, low: float, high: float) -> float:
        """カット位置の吸着。分ける区間 [low, high] の外のキーフレームへは寄せない。"""
        if not self.snap_var.get() or not self.keyframes:
            return seconds
        snapped = nearest_keyframe(self.keyframes, seconds, KEYFRAME_SNAP_TOLERANCE,
                                   low=low, high=high)
        return seconds if snapped is None else snapped

    def _resolve_cut(self, seconds: float, exact: bool) -> Optional[float]:
        """タイムラインの切断プレビュー線用: 実際に切られる位置。"""
        plan = self._cut_plan(seconds, exact)
        return plan.at if plan is not None else None

    def _on_timeline_cut(self, seconds: float, exact: bool) -> None:
        self.cut_at(seconds, exact=exact)

    def cut_at_playhead(self) -> None:
        """再生ヘッドの位置でカットする (カッターモードでなくても使える)。"""
        if not self.engine.is_loaded:
            self._set_status("先に動画を読み込んでください。", error=True)
            return
        self.cut_at(self.engine.position)

    def cut_at(self, seconds: float, exact: bool = False) -> bool:
        """seconds の位置で区間を 2 つに分け、切り出しリストへ登録する。"""
        if not self.engine.is_loaded:
            return False
        plan = self._cut_plan(seconds, exact)
        if plan is None:
            self._set_status(
                "{} では切れません（区間の端に近すぎるか、分けられる区間がありません）。"
                .format(format_timecode(seconds)), error=True)
            return False

        before = self.clips.snapshot()
        made = self.clips.apply_cut(plan)
        if not made:
            self._set_status("{} では切れません。".format(format_timecode(plan.at)),
                             error=True)
            return False
        self._cut_history.append((before, self.clips.fingerprint()))
        del self._cut_history[:-50]

        if self.mode_var.get() != MODE_BATCH:
            self.mode_var.set(MODE_BATCH)
            self._on_mode_change(MODE_BATCH)
        self._refresh_clip_table(select=made[-1])

        note = self._snap_note(plan.raw, plan.at) if plan.snapped else ""
        if plan.base is not None:
            message = "{} – {} を {} で分けて 2 件追加しました（計 {} 件）。".format(
                format_timecode(plan.low), format_timecode(plan.high),
                format_timecode(plan.at), len(self.clips))
        else:
            message = "{} で {} 件のクリップを分割しました（計 {} 件）。".format(
                format_timecode(plan.at), len(made) // 2, len(self.clips))
        self._set_status(message + note)
        return True

    def undo_cut(self) -> None:
        """直前のカットを取り消す (カットの後にリストを変えていたら取り消さない)。"""
        if not self._cut_history:
            self._set_status("取り消せるカットはありません。")
            return
        before, after = self._cut_history[-1]
        if self.clips.fingerprint() != after:
            # カットの後で追加・削除・並べ替えなどをしている。戻すと
            # その操作まで消えてしまうので、履歴ごと捨てる
            self._cut_history.clear()
            self._set_status("カットの後にリストが変更されたため、取り消せません。",
                             error=True)
            return
        self._cut_history.pop()
        self.clips.restore(before)
        self._selected_index = None
        self._refresh_clip_table()
        self._set_status("カットを取り消しました（{} 件）。".format(len(self.clips)))

    def _scene_at(self, seconds: Optional[float] = None) -> Optional[Tuple[float, float]]:
        if not self.engine.is_loaded:
            return None
        if seconds is None:
            seconds = self.engine.position
        return scene_bounds(self.scenes, seconds, self.engine.duration)

    def jump_scene(self, direction: int) -> None:
        """前 / 次のシーンの切り替わりへ移動する。"""
        if not self.engine.is_loaded:
            return
        if not self.scenes:
            self._set_status("シーンの切り替わりがまだありません"
                             "（タイムライン → シーン検出）。")
            return
        target = adjacent_scene(self.scenes, self.engine.position, direction,
                                self.engine.duration)
        if target is None:
            self._set_status("これより{}にシーンはありません。".format(
                "後" if direction > 0 else "前"))
            return
        self.engine.seek(target)
        self.timeline.set_position(target)
        self._set_status("シーン {} / {}  {}".format(
            self.scenes.index(target) + 1 if target in self.scenes else 0,
            len(self.scenes), format_timecode(target)))

    def scene_to_range(self, seconds: Optional[float] = None) -> Optional[Tuple[float, float]]:
        """シーンの範囲をそのまま In/Out にする (キーフレーム吸着はしない)。"""
        bounds = self._scene_at(seconds)
        if bounds is None:
            return None
        self.in_point, self.out_point = bounds
        self._sync_in_out()
        self._set_status("シーンを In/Out に設定しました: {} – {}".format(
            format_timecode(bounds[0]), format_timecode(bounds[1])))
        return bounds

    def scene_to_clip(self, seconds: Optional[float] = None) -> None:
        """シーンの範囲をクリップとしてリストに追加する。"""
        if self.scene_to_range(seconds) is not None:
            self.add_clip()

    def all_scenes_to_clips(self) -> None:
        if not self.engine.is_loaded or not self.scenes:
            self._set_status("シーンの切り替わりがまだありません。", error=True)
            return
        edges = [0.0] + list(self.scenes) + [self.engine.duration]
        added = 0
        for start, end in zip(edges, edges[1:]):
            clip = Clip(start, end)
            if clip.validate(self.engine.duration):
                continue
            self.clips.add(clip)
            added += 1
        if self.mode_var.get() != MODE_BATCH:
            self.mode_var.set(MODE_BATCH)
            self._on_mode_change(MODE_BATCH)
        self._refresh_clip_table()
        self._set_status("{} 個のシーンをクリップに追加しました。".format(added))

    def _on_timeline_context(self, seconds: float, x_root: int, y_root: int) -> None:
        """タイムラインの右クリック: その位置のシーンに対する操作。"""
        menu = tk.Menu(self, tearoff=0)
        start, end = scene_bounds(self.scenes, seconds, self.engine.duration)
        label = "{} – {}".format(format_timecode(start), format_timecode(end))
        if self.scenes:
            menu.add_command(label="このシーンの先頭へジャンプ",
                             command=lambda: (self.engine.seek(start),
                                              self.timeline.set_position(start)))
            menu.add_command(label="このシーンを In/Out に設定  ({})".format(label),
                             command=lambda: self.scene_to_range(seconds))
            menu.add_command(label="このシーンをクリップに追加",
                             command=lambda: self.scene_to_clip(seconds))
            menu.add_separator()
        menu.add_command(label="ここへ移動",
                         command=lambda: (self.engine.seek(seconds),
                                          self.timeline.set_position(seconds)))
        menu.add_command(label="拡大", command=lambda: self.timeline.zoom(2.0, anchor=seconds))
        menu.add_command(label="全体を表示", command=self.timeline.zoom_to_fit)
        try:
            menu.tk_popup(x_root, y_root)
        finally:
            menu.grab_release()

    def _on_proxy_toggle(self) -> None:
        if self.proxy_var.get():
            self._set_status("プロキシプレビュー: ON")
            if self._proxy_state not in ("building", "ready"):
                self._run_proxy_request()
        else:
            self.proxy_builder.cancel()
            if self._proxy_state == "ready":
                self.engine.use_original()
            self._proxy_state = ""
            self._set_status("プロキシプレビュー: OFF（元のファイルでプレビューします）")
            self._update_analysis_label()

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
            self._wave_running = False
            self._update_analysis_label()
            self._set_status("音声波形: OFF")

    def _start_waveform(self) -> None:
        """波形の解析を始める。

        キャッシュ済みならスレッドを起こさずその場で反映する。表示が
        OFF のときは解析自体を行わない (無駄に ffmpeg を起こさない)。
        """
        self._wave_ready = False
        self._wave_running = False
        if not self.show_wave_var.get() or not self.source_path:
            return
        # 連結タイムラインはリストファイルが毎回作り直されるので、元ファイル群の
        # 識別子でキャッシュを引く (以前はここが毎回外れていた)
        identity = (self.playlist.identity()
                    if self.playlist is not None and self.playlist.is_multi else "")
        cached = self.waveform.start(self.source_path, self.engine.duration,
                                     identity=identity)
        if cached is not None:
            self.timeline.set_waveform(cached)
            self._wave_ready = True
        else:
            self._wave_running = True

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
                self._wave_running = False
                self._update_analysis_label()

    def _poll_analyzer(self) -> None:
        """解析スレッドからの結果をタイムラインへ反映する。"""
        while True:
            event = self.analyzer.poll_event()
            if event is None:
                return
            kind, payload = event
            if kind == "keyframe_progress":
                self._keyframe_progress = payload
            elif kind == "keyframes":
                self.keyframes = list(payload)
                self.timeline.set_keyframes(self.keyframes)
            elif kind == "thumbnails":
                self.timeline.set_thumbnails(payload)
                self._thumbnail_count = sum(1 for image in payload if image is not None)
            elif kind == "done":
                self._analysis_running = False
                self._request_gc("サムネイル生成の完了")
            self._update_analysis_label()

    def _background_busy(self) -> bool:
        """裏で解析・波形・シーン検出・プロキシ作成のどれかが動いているか。"""
        return (self._analysis_running or self._wave_running
                or getattr(self, "_scene_state", "") in ("running", "waiting")
                or getattr(self, "_proxy_state", "") == "building")

    def _update_analysis_label(self, done: Optional[bool] = None) -> None:
        """解析状況の表示。末尾の「…」は、実際にどれかが動いている間だけ付ける。

        以前は呼び出し側が渡す done で決めていたため、最後に呼んだのが
        途中経過の通知だと、全部終わっても「…」が消えなかった。
        """
        if done is None:
            done = not self._background_busy()
        parts = []
        progress = getattr(self, "_keyframe_progress", None)
        if progress is not None:
            # 連結タイムラインはファイルごとに解析するので、どこまで進んだかを出す
            parts.append("ファイルを解析中… {}/{}".format(progress[0] + 1, progress[1]))
        if self.keyframes:
            parts.append("KF {}".format(len(self.keyframes)))
        count = getattr(self, "_thumbnail_count", 0)
        if count:
            parts.append("サムネ {}".format(count))
        if self._wave_ready:
            parts.append("波形")
        scene_state = getattr(self, "_scene_state", "")
        if scene_state == "running":
            parts.append("シーン検出 {:.0f}%".format(self._scene_progress * 100))
        elif scene_state == "done" and self.scenes:
            parts.append("シーン {}".format(len(self.scenes)))
        proxy_state = getattr(self, "_proxy_state", "")
        if proxy_state == "building":
            parts.append("プロキシ {:.0f}%".format(self._proxy_progress * 100))
        elif proxy_state == "ready":
            parts.append("プロキシ使用中")
        if not parts:
            self.analysis_var.set("ファイルを解析中…")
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
        mark = getattr(image, "info", {}).get(DIRTY_KEY)
        try:
            if (mark is not None and self._photo is not None
                    and self._image_item is not None
                    and self._photo_size == image.size
                    and mark[0] == self._shown_seq):
                # 表示中の画像からの差分だけが届いた
                box = mark[2]
                if box == ():
                    self._paint_stats["skipped"] += 1     # 変化なし: 転送しない
                    self._shown_seq = mark[1]
                    return
                if box is not None:
                    self._paste_region(image, box)
                    self._paint_stats["partial"] += 1
                    self._shown_seq = mark[1]
                    return
            if (self._photo is None or self._image_item is None
                    or self._photo_size != image.size):
                # 大きさが変わったら作り直す。先にキャンバスのアイテムと古い
                # PhotoImage を手放し、Tk 側の画像 (1080p で約 8MB) を解放してから
                # 新しく作る (一瞬でも新旧 2 枚を抱えない)
                self.canvas.delete("all")
                self._image_item = None
                self._photo = None
                # master を明示する (既定ルート任せだと別ウィンドウと取り違える)
                self._photo = ImageTk.PhotoImage(image, master=self.canvas)
                self._photo_size = image.size
                center_x, center_y = self._canvas_center
                self._image_item = self.canvas.create_image(
                    center_x, center_y, image=self._photo, anchor="center")
                # delete("all") で消えた枠を描き直す (画像より前面に置く)
                self._sync_crop_overlay()
            else:
                self._photo.paste(image)
            self._paint_stats["full"] += 1
            self._shown_seq = mark[1] if mark is not None else -1
        except Exception:
            self._photo = None
            self._image_item = None
            self._shown_seq = -1

    def _paste_region(self, image, box) -> None:
        """変わった矩形だけを表示中の Tk 画像へ写す。

        PIL の ImageTk.PhotoImage.paste は全面しか書き換えられないので、
        矩形と同じ大きさの作業用画像へ貼ってから Tk の photo copy で
        表示中の画像の該当位置へ写す。作業用画像は大きさごとに使い回す
        (矩形は DIRTY_BLOCK 単位なので、大きさの種類は限られる)。
        """
        x0, y0, x1, y1 = box
        size = (x1 - x0, y1 - y0)
        scratch = self._scratch_photos.pop(size, None)
        if scratch is None:
            scratch = ImageTk.PhotoImage("RGB", size, master=self.canvas)
        self._scratch_photos[size] = scratch          # 最近使った順に並べ直す
        while len(self._scratch_photos) > 6:
            self._scratch_photos.pop(next(iter(self._scratch_photos)))
        scratch.paste(image.crop(box))
        self.canvas.tk.call(str(self._photo), "copy", str(scratch), "-to", x0, y0)

    def _draw_placeholder(self, dropping: bool = False) -> None:
        self.canvas.delete("all")
        self._image_item = None
        self._photo = None
        self._shown_seq = -1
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
        """切り出しリストの表示切り替え。単一モードでは代わりに説明を出す。

        どちらもサイドパネルの同じ場所に置いているので、プレビューの高さは
        モードを切り替えても変わらない (以前はリストの分だけ縮んでいた)。
        """
        if visible:
            self.single_hint.grid_remove()
            self.clip_panel.grid()
        else:
            self.clip_panel.grid_remove()
            self.single_hint.grid()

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
        for widget in (self.set_in_button, self.set_out_button, self.cut_button,
                       self.crop_button, self.crop_clear_button,
                       self.preroll_button, self.postroll_button):
            widget.configure(state=state)
        self.loop_switch.configure(state="normal" if loaded else "disabled")
        self.add_clip_button.configure(state=state)
        # 結合はリストを使う複数一括モードでのみ意味がある
        self.merge_check.configure(
            state="normal" if (batch and not exporting) else "disabled")

        self._set_clip_panel_visible(batch)

        if batch:
            self.scope_label.grid()
            self.scope_menu.grid()
            self.scope_menu.configure(state="disabled" if exporting else "normal")
        else:
            self.scope_label.grid_remove()
            self.scope_menu.grid_remove()
        self._update_export_button()
        self.cancel_button.configure(state="normal" if exporting else "disabled")
        self._update_play_button()

    def _update_export_button(self) -> None:
        """書き出しボタンの状態と、書き出す件数の表示。"""
        loaded = self.engine.is_loaded
        exporting = self.exporter is not None and self.exporter.is_alive()
        scope = self._export_scope()
        has_target = loaded and (scope == EXPORT_SCOPE_RANGE or len(self.clips) > 0)
        text = "書き出し"
        if exporting:
            text = "書き出し中…"
        elif loaded and self.mode_var.get() == MODE_BATCH:
            count = self._export_selection().count
            if count:
                text = "書き出し（{} 件）".format(count)
        self.export_button.configure(
            state="normal" if (has_target and not exporting) else "disabled", text=text)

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
            "C              カッターモード切替（タイムラインのクリックでカット）\n"
            "Ctrl(⌘) + B    再生ヘッドの位置でカット\n"
            "Ctrl(⌘) + Z    カットを取り消す\n"
            "Delete         選択中のクリップを削除\n"
            "クリック        再生 / 一時停止（クロップ指定中はドラッグで範囲選択）\n"
            "Ctrl(⌘) + O          動画を開く\n"
            "Ctrl(⌘) + Shift + O  フォルダを開く（連続タイムライン）\n"
            "Ctrl(⌘) + S          プロジェクトを保存\n"
            "Ctrl(⌘) + Shift + S  名前を付けて保存\n"
            "Ctrl(⌘) + E          書き出し\n"
            "Esc            カッターモードを終了 / 書き出しを中止"))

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
        self.power.stop()
        self.taskbar.clear()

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
            "video_encoder": self.encoder_preference(),
            "theme": self.theme_var.get(),
            "show_fps": bool(self.show_fps_var.get()),
            "proxy_preview": bool(self.proxy_var.get()),
            "detect_scenes": bool(self.scene_var.get()),
            "show_waveform": bool(self.show_wave_var.get()),
            "name_template": self.name_template_var.get().strip()
                             or DEFAULT_NAME_TEMPLATE,
            "merge_clips": bool(self.merge_var.get()),
            "export_scope": self.export_scope_var.get(),
            "notify_export": bool(self.notify_var.get()),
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
        self.proxy_builder.cancel()
        self.waveform.cancel()
        self.engine.close()
        if self.playlist is not None:
            self.playlist.close()    # 連結用の一時ファイルを消す
        self.destroy()
