"""シークバー兼タイムライン。

再生位置のスクラブに加えて、次の情報を 1 本の帯にまとめて表示する。

* フィルムストリップ (背景のサムネイル帯)
* In / Out 区間 (範囲外をディザで暗くして示す)
* 登録済みクリップ
* 音声波形 (表示 ON のときだけ帯の下に 1 レーン増える)
* キーフレーム位置 (無劣化カットが可能な位置)
* シーンの切り替わり (自動検出したシーンマーカー。クリックで吸着)
* カッター (カットモード中だけ、マウスの位置に切断プレビュー線を出す)

Ctrl (macOS は ⌘) + ホイールで拡大・縮小、ホイール / 横スクロールで
表示範囲を動かせる。座標変換はすべて表示範囲を通すので、各層は
見えている範囲のぶんだけを描く (波形は解像度の段を選んで読む)。

CTkSlider では表現できないため tk.Canvas で自前描画している。
色は theme.color() 経由で解決しているので、テーマ切り替え後に redraw() を
呼べば追従する。

描画は「層」ごとに Canvas のアイテムを持ち続ける方式にしている。
再生位置・In/Out・波形の途中経過・サムネイルの到着では、既存アイテムの
coords / itemconfigure を書き換えるだけで、削除と再生成はしない。
数が変わるもの (クリップ・キーフレーム・ファイルの切れ目) はその層だけを
作り直す。全体を作り直すのは、幅・長さ・テーマ・波形レーンの有無が
変わったときだけ。以前は In/Out を変えるたびに約 500 個のアイテムを
作り直しており、1 回 4ms ほどかかっていた。
"""

from __future__ import annotations

import bisect
import sys
import tkinter as tk
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
from PIL import ImageTk

from ..analysis import compose_filmstrip_range
from ..timecode import format_timecode
from .theme import MONO_FAMILY, UI_FAMILY, color

# 目盛りの間隔 (秒)。ラベルは秒までしか出さないので、1 秒未満の刻みは
# 同じ文字列が並んでしまう。短い動画でも 1 秒刻みから始める。
_TICK_STEPS = (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600)
# 拡大したときに使う 1 秒未満の刻み (ラベルにミリ秒を付ける)
_FINE_TICK_STEPS = (0.05, 0.1, 0.25, 0.5)

# 拡大の限度 (表示する最短の範囲、秒) と 1 段あたりの倍率
MIN_VIEW_SPAN = 0.25
ZOOM_STEP = 1.25

# この距離 (px) 以内でクリックしたらシーンの切り替わりへ吸着する
SCENE_SNAP_PX = 6

# キーフレームが密集しすぎたときに間引く最小間隔 (px)
_MIN_KEYFRAME_GAP = 3

# 描画の層 (下から順)。層だけを作り直したときは、redraw() で層の直後に
# 置いた目印 ("anchor:<層>") の直下へ戻して重なり順を保つ。
_LAYERS = ("clips", "track", "strip", "range", "bounds", "scenes", "keys", "wave",
           "outline", "ruler", "markers", "playhead", "cutter")

# カットモードのカーソル (前から順に試す)。Tk の標準カーソルにハサミは無いので、
# 細い十字にして、ハサミの記号は切断プレビュー線の横に描く。
_CUT_CURSORS = ("tcross", "crosshair")


class Timeline(tk.Canvas):
    """帯の縦位置は上から順に ribbon / track / (waveform) / keyframe / ruler。

    波形レーンは表示 ON のときだけ挿入される。その下の要素はまとめて
    ずれるので、位置は _relayout() でインスタンス側に置き直している
    (クラス定数は「波形 OFF のときの値」として残す)。
    """

    BASE_HEIGHT = 72
    PAD = 14
    RIBBON_TOP = 4
    RIBBON_BOTTOM = 14
    TRACK_TOP = 18
    TRACK_BOTTOM = 50
    KEYFRAME_TOP = 50
    KEYFRAME_BOTTOM = 55

    # 波形レーン
    WAVE_GAP = 3            # 帯との隙間
    WAVE_HEIGHT = 30

    def __init__(
        self,
        master,
        on_seek: Optional[Callable[[float], None]] = None,
        on_scrub: Optional[Callable[[bool], None]] = None,
        on_clip_select: Optional[Callable[[int], None]] = None,
        on_context: Optional[Callable[[float, int, int], None]] = None,
        on_view_change: Optional[Callable[[float, float], None]] = None,
        on_cut: Optional[Callable[[float, bool], None]] = None,
        cut_resolver: Optional[Callable[[float, bool], Optional[float]]] = None,
        **kwargs
    ) -> None:
        super().__init__(
            master,
            height=self.BASE_HEIGHT,
            bg=color("panel"),
            highlightthickness=0,
            bd=0,
            **kwargs
        )
        self._on_seek = on_seek
        self._on_scrub = on_scrub
        self._on_clip_select = on_clip_select
        self._on_context = on_context
        self._on_view_change = on_view_change
        # カット: on_cut(秒, exact) を呼ぶ。exact はシーンの切り替わりへ吸着した
        # ことを示す (その位置からさらにキーフレームへ動かさない)。
        # cut_resolver(秒, exact) は実際に切られる位置 (切れないなら None) を返し、
        # プレビュー線をその位置に出すのに使う。
        self._on_cut = on_cut
        self._cut_resolver = cut_resolver
        self._cut_mode = False
        self._cut_hover: Optional[Tuple[float, float]] = None     # マウスの (x, y)
        self._cut_cursor: Optional[str] = None

        self._duration = 0.0
        self._position = 0.0
        self._in: Optional[float] = None
        self._out: Optional[float] = None
        self._clips: List[Tuple[float, float]] = []
        self._clip_enabled: List[bool] = []     # 書き出し対象のチェック
        self._keyframes: List[float] = []
        self._scenes: List[float] = []
        self._scrubbing = False
        # 表示範囲 (秒)。_view_span が 0 なら全体を表示している
        self._view_start = 0.0
        self._view_span = 0.0
        self._redraw_job = None

        # 書き換えで使い回すアイテムの ID (redraw() で作り直す)。
        # 空なら、まだ描けていない (幅が決まっていない) ということ。
        self._items: Dict[str, object] = {}
        self._width = 0          # 最後に描いたときの幅

        # フィルムストリップ (元画像と、現在の幅に合わせて合成した結果)
        self._thumbnails: List = []
        self._strip_photo = None
        self._strip_key: Optional[Tuple[int, int, int]] = None
        self._has_strip = False

        # ファイルの切れ目 (フォルダ読み込みで複数本を連結したとき)
        self._boundaries: List[float] = []

        # 音声波形 (waveform.Waveform。未解析なら None)
        self._waveform = None
        self._wave_visible = False
        # 描いた波形の形 (列の x 座標, 振幅, 中心の y)。In/Out の変更では
        # 解析結果を読み直さず、これから強調部分の座標だけを作る。
        self._wave_shape: Optional[Tuple[np.ndarray, np.ndarray, float]] = None
        self._relayout()

        self.bind("<Configure>", lambda _event: self.redraw())
        self.bind("<Button-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Motion>", self._on_motion)
        self.bind("<Leave>", self._on_leave)
        # 右クリック (macOS は 2 番ボタンと Control+クリックも)
        for sequence in ("<Button-3>", "<Button-2>", "<Control-Button-1>"):
            if sequence == "<Button-2>" and sys.platform != "darwin":
                continue
            self.bind(sequence, self._on_context_click)
        # ホイール: 修飾キー付きで拡大縮小、無しで横移動
        self.bind("<MouseWheel>", self._on_wheel)
        self.bind("<Shift-MouseWheel>", lambda e: self._on_wheel(e, pan=True))
        for modifier in ("Control", "Command") if sys.platform == "darwin" else ("Control",):
            try:
                self.bind("<{}-MouseWheel>".format(modifier),
                          lambda e: self._on_wheel(e, zoom=True))
            except tk.TclError:
                pass
        self.bind("<Button-4>", lambda e: self._on_wheel(e, delta=1))     # Linux
        self.bind("<Button-5>", lambda e: self._on_wheel(e, delta=-1))

    # ------------------------------------------------------------------
    # 外部から状態を流し込む
    # ------------------------------------------------------------------
    def set_duration(self, duration: float) -> None:
        self._duration = max(0.0, duration or 0.0)
        self._view_start, self._view_span = 0.0, 0.0     # 別の動画では全体表示に戻す
        self.redraw()
        self._notify_view()

    def set_position(self, position: float) -> None:
        self._position = max(0.0, min(position, self._duration))
        if self.zoomed and not self._scrubbing:
            start, end = self.view_range
            if not start <= self._position <= end:
                # 再生ヘッドが表示範囲を出たら、少し手前から見えるようにめくる
                self.set_view(self._position - self._view_span * 0.1, self._view_span)
                return
        self._update_playhead()

    def set_scenes(self, scenes: Sequence[float]) -> None:
        """自動検出したシーンの切り替わり (秒)。"""
        self._scenes = sorted(float(v) for v in scenes)
        self._rebuild_layer("scenes")

    @property
    def scenes(self) -> List[float]:
        return list(self._scenes)

    # ------------------------------------------------------------------
    # 表示範囲 (ズーム)
    # ------------------------------------------------------------------
    @property
    def zoomed(self) -> bool:
        return self._view_span > 0 and self._view_span < self._duration - 1e-9

    @property
    def view_range(self) -> Tuple[float, float]:
        if not self.zoomed:
            return 0.0, self._duration
        return self._view_start, self._view_start + self._view_span

    @property
    def zoom_factor(self) -> float:
        start, end = self.view_range
        return self._duration / (end - start) if end > start else 1.0

    def set_view(self, start: float, span: float) -> None:
        """表示範囲を変える (範囲は動画の内側に丸める)。"""
        if self._duration <= 0:
            return
        span = max(min(MIN_VIEW_SPAN, self._duration), min(span, self._duration))
        if span >= self._duration - 1e-9:
            start, span = 0.0, 0.0
        else:
            start = max(0.0, min(start, self._duration - span))
        if (start, span) == (self._view_start, self._view_span):
            return
        self._view_start, self._view_span = start, span
        self._request_redraw()
        self._notify_view()

    def zoom(self, factor: float, anchor: Optional[float] = None) -> None:
        """factor 倍に拡大する (1 未満で縮小)。anchor の秒位置を画面上で固定する。"""
        if self._duration <= 0 or factor <= 0:
            return
        start, end = self.view_range
        span = end - start
        if anchor is None:
            anchor = self._position if start <= self._position <= end else (start + end) / 2
        ratio = (anchor - start) / span if span > 0 else 0.5
        new_span = span / factor
        self.set_view(anchor - ratio * new_span, new_span)

    def zoom_to_fit(self) -> None:
        self.set_view(0.0, self._duration)

    def pan(self, fraction: float) -> None:
        """表示幅の fraction 倍だけ横へずらす (正で右へ)。"""
        if not self.zoomed:
            return
        self.set_view(self._view_start + self._view_span * fraction, self._view_span)

    def _notify_view(self) -> None:
        if self._on_view_change is not None:
            start, end = self.view_range
            try:
                self._on_view_change(start, end)
            except Exception:
                pass

    def _request_redraw(self) -> None:
        """ホイールの連続入力をまとめて 1 回の描き直しにする。"""
        if self._redraw_job is not None:
            return

        def run() -> None:
            self._redraw_job = None
            self.redraw()

        try:
            self._redraw_job = self.after_idle(run)
        except tk.TclError:
            self._redraw_job = None

    def set_in_out(self, in_point: Optional[float], out_point: Optional[float]) -> None:
        self._in, self._out = in_point, out_point
        if not self._items:
            self.redraw()
            return
        self._update_range()
        self._update_wave_active()
        self._update_markers()
        self._update_cutter()

    def set_clips(self, clips: Sequence[Sequence]) -> None:
        """登録済みクリップ。(開始, 終了) か (開始, 終了, 書き出し対象か) の並び。"""
        self._clips = [(float(c[0]), float(c[1])) for c in clips]
        self._clip_enabled = [bool(c[2]) if len(c) > 2 else True for c in clips]
        self._rebuild_layer("clips")
        self._update_cutter()       # 切ったばかりの位置はもう切れない

    def set_keyframes(self, keyframes: Sequence[float]) -> None:
        self._keyframes = list(keyframes)
        self._rebuild_layer("keys")
        self._update_cutter()

    def set_thumbnails(self, images: Sequence) -> None:
        """フィルムストリップ用のサムネイルを差し替える。"""
        self._thumbnails = list(images)
        self._strip_key = None  # 再合成させる
        if not self._items:
            self.redraw()
            return
        self._update_strip()
        self._update_range()    # サムネイルの有無で範囲の示し方が変わる

    def set_boundaries(self, values: Sequence[float]) -> None:
        """連結したファイルの切れ目を示す位置。"""
        self._boundaries = [float(v) for v in values]
        self._rebuild_layer("bounds")

    def set_waveform(self, wave) -> None:
        """波形データを差し替える (解析中の途中経過もここへ流れてくる)。"""
        self._waveform = wave
        if not self._wave_visible:
            return
        if not self._items:
            self.redraw()
            return
        self._update_wave()

    def set_waveform_visible(self, visible: bool) -> None:
        """波形レーンの表示切り替え。高さもここで変わる。"""
        visible = bool(visible)
        if visible == self._wave_visible:
            return
        self._wave_visible = visible
        self._relayout()
        self.redraw()

    @property
    def waveform_visible(self) -> bool:
        return self._wave_visible

    def clear_media(self) -> None:
        self._thumbnails = []
        self._keyframes = []
        self._scenes = []
        self._strip_photo = None
        self._strip_key = None
        self._waveform = None
        self.redraw()

    @property
    def scrubbing(self) -> bool:
        return self._scrubbing

    # ------------------------------------------------------------------
    # カットモード
    # ------------------------------------------------------------------
    @property
    def cut_mode(self) -> bool:
        return self._cut_mode

    def set_cut_mode(self, active: bool) -> None:
        """クリックでカットするモードの ON/OFF。

        ON の間はクリックがシーク (スクラブ) ではなくカットになり、
        マウスの位置に切断プレビュー線とハサミの記号を出す。
        """
        active = bool(active)
        if active == self._cut_mode:
            return
        self._cut_mode = active
        if active:
            try:        # マウスがすでに帯の上にあれば、すぐ線を出す
                x = self.winfo_pointerx() - self.winfo_rootx()
                y = self.winfo_pointery() - self.winfo_rooty()
            except tk.TclError:
                x = y = -1
            inside = 0 <= x < self.winfo_width() and 0 <= y < self.winfo_height()
            self._cut_hover = (float(x), float(y)) if inside else None
        else:
            self._cut_hover = None
        self._set_cursor(self._cut_cursor_name() if active else "")
        self._update_cutter()

    def _cut_cursor_name(self) -> str:
        """この環境で使えるカット用カーソル (最初に 1 度だけ調べる)。"""
        if self._cut_cursor is None:
            self._cut_cursor = ""
            current = str(self.cget("cursor"))
            for name in _CUT_CURSORS:
                try:
                    self.configure(cursor=name)
                except tk.TclError:
                    continue
                self._cut_cursor = name
                break
            try:
                self.configure(cursor=current)
            except tk.TclError:
                pass
        return self._cut_cursor

    def _set_cursor(self, wanted: str) -> None:
        try:
            if str(self.cget("cursor")) != wanted:
                self.configure(cursor=wanted)
        except tk.TclError:
            pass

    def _cut_seconds_at(self, x: float, y: float) -> Tuple[float, bool]:
        """x の位置で切るときの秒数と、シーンの切り替わりへ吸着したかどうか。"""
        scene = self.scene_near(x) if y <= self.TRACK_BOTTOM + 2 else None
        if scene is not None:
            return scene, True
        return self._time_for(x), False

    def cut_target(self, x: float, y: float = 0.0) -> Optional[float]:
        """x の位置をクリックしたら実際に切られる秒数 (切れないなら None)。"""
        if self._duration <= 0:
            return None
        seconds, exact = self._cut_seconds_at(x, y)
        if self._cut_resolver is None:
            return seconds
        try:
            return self._cut_resolver(seconds, exact)
        except Exception:
            return None

    def apply_theme(self) -> None:
        """テーマ変更後に呼ぶ。"""
        self.configure(bg=color("panel"))
        self.redraw()

    # ------------------------------------------------------------------
    # レイアウト
    # ------------------------------------------------------------------
    def _relayout(self) -> None:
        """波形レーンの有無に応じて各段の縦位置を決め直す。

        クラス定数と同じ名前でインスタンス側に置くので、描画メソッドは
        波形の有無を気にせず self.KEYFRAME_TOP などを見ればよい。
        """
        if self._wave_visible:
            lane = self.WAVE_GAP + self.WAVE_HEIGHT
            self.WAVE_TOP = Timeline.TRACK_BOTTOM + self.WAVE_GAP
            self.WAVE_BOTTOM = self.WAVE_TOP + self.WAVE_HEIGHT
        else:
            lane = 0
            self.WAVE_TOP = self.WAVE_BOTTOM = Timeline.TRACK_BOTTOM
        self.KEYFRAME_TOP = Timeline.KEYFRAME_TOP + lane
        self.KEYFRAME_BOTTOM = Timeline.KEYFRAME_BOTTOM + lane
        height = self.BASE_HEIGHT + lane
        try:
            self.configure(height=height)
        except tk.TclError:
            pass

    # ------------------------------------------------------------------
    # 座標変換
    # ------------------------------------------------------------------
    def _usable_width(self) -> int:
        # 描画済みなら覚えている幅を使う (キーフレーム数千個の変換で
        # 毎回 winfo_width を問い合わせると、それだけで遅くなる)。
        # 幅が変われば <Configure> で redraw() され、ここも更新される。
        width = self._width if self._items else self.winfo_width()
        return max(1, width - self.PAD * 2)

    def _right(self) -> float:
        return self.PAD + self._usable_width()

    def _x_for(self, seconds: float) -> float:
        """秒 → x 座標。表示範囲の外は帯の外側の座標になる (丸めない)。"""
        if self._duration <= 0:
            return float(self.PAD)
        start, end = self.view_range
        seconds = max(0.0, min(seconds, self._duration))
        return self.PAD + (seconds - start) / (end - start) * self._usable_width()

    def _xc(self, seconds: float) -> float:
        """_x_for を帯の左右端に丸めたもの (範囲の塗りなど端で切れる物用)。"""
        return max(float(self.PAD), min(self._x_for(seconds), self._right()))

    def _visible_x(self, seconds: float) -> bool:
        x = self._x_for(seconds)
        return self.PAD - 0.5 <= x <= self._right() + 0.5

    def _time_for(self, x: float) -> float:
        if self._duration <= 0:
            return 0.0
        start, end = self.view_range
        ratio = (x - self.PAD) / float(self._usable_width())
        return start + max(0.0, min(1.0, ratio)) * (end - start)

    def _visible_slice(self, values: Sequence[float]) -> Sequence[float]:
        """昇順の時刻列のうち表示範囲に入るもの (二分探索で切り出す)。"""
        start, end = self.view_range
        return values[bisect.bisect_left(values, start):bisect.bisect_right(values, end)]

    # ------------------------------------------------------------------
    # アイテム操作の小道具
    # ------------------------------------------------------------------
    def _place(self, item: int, coords: Sequence[float], visible: bool = True) -> None:
        """座標を書き換えて表示する (visible=False なら隠すだけ)。"""
        if visible:
            self.coords(item, *coords)
            self.itemconfigure(item, state="normal")
        else:
            self.itemconfigure(item, state="hidden")

    @staticmethod
    def _bar_coords(x0: float, y0: float, x1: float, y1: float, radius: float):
        """角丸バーを構成する (左の円, 右の円, 中央の矩形) の座標。

        tk.Canvas に角丸矩形は無いので、両端の円と中央の矩形で合成する。
        角を丸められないほど小さいときは円を None にする。
        """
        if x1 - x0 < 1:
            x1 = x0 + 1
        radius = max(0.0, min(radius, (y1 - y0) / 2.0, (x1 - x0) / 2.0))
        if radius <= 0:
            return None, None, (x0, y0, x1, y1)
        diameter = radius * 2
        return ((x0, y0, x0 + diameter, y1), (x1 - diameter, y0, x1, y1),
                (x0 + radius, y0, x1 - radius, y1))

    def _rounded_bar(self, x0: float, y0: float, x1: float, y1: float,
                     radius: float, fill: str, tag: str) -> List[int]:
        """角丸の横長バーを作る。_move_bar() で動かせるよう ID を返す。"""
        items = [
            self.create_oval(0, 0, 0, 0, fill=fill, outline="", tags=tag),
            self.create_oval(0, 0, 0, 0, fill=fill, outline="", tags=tag),
            self.create_rectangle(0, 0, 0, 0, fill=fill, outline="", tags=tag),
        ]
        self._move_bar(items, x0, y0, x1, y1, radius)
        return items

    def _move_bar(self, items: Sequence[int], x0: float, y0: float, x1: float,
                  y1: float, radius: float) -> None:
        for item, coords in zip(items, self._bar_coords(x0, y0, x1, y1, radius)):
            self._place(item, coords or (), visible=coords is not None)

    def _hide(self, items: Sequence[int]) -> None:
        for item in items:
            self.itemconfigure(item, state="hidden")

    # ------------------------------------------------------------------
    # 描画 (全体)
    # ------------------------------------------------------------------
    def redraw(self) -> None:
        """全層を作り直す。幅・長さ・テーマ・波形レーンが変わったときに呼ぶ。"""
        self.delete("all")
        self._items = {}
        self._wave_shape = None
        width = self.winfo_width()
        if width <= 1:
            return
        self._width = width
        self._items["built"] = True     # 以降の _x_for は覚えた幅を使う
        for layer in _LAYERS:
            getattr(self, "_build_" + layer)()
            self.create_line(0, 0, 0, 0, state="hidden", tags=("anchor:" + layer,))

    def _rebuild_layer(self, layer: str) -> None:
        """1 つの層だけ作り直す (アイテムの数が変わるもの向け)。"""
        if not self._items:
            self.redraw()
            return
        self.delete(layer)
        getattr(self, "_build_" + layer)()
        # 新しく作ったアイテムは最前面に来るので、本来の位置へ戻す
        self.tag_lower(layer, "anchor:" + layer)

    # ------------------------------------------------------------------
    # 各層
    # ------------------------------------------------------------------
    def _build_clips(self) -> None:
        """登録済みクリップを角丸のピルとして帯の上に並べる。

        チェックを外した (書き出さない) クリップは灰色にする。
        """
        tints = {True: color("clip"), False: color("keyframe")}
        height = self.RIBBON_BOTTOM - self.RIBBON_TOP
        view_start, view_end = self.view_range
        for (start, end), enabled in zip(self._clips, self._clip_enabled):
            if end < view_start or start > view_end:
                continue
            x0, x1 = self._xc(start), self._xc(end)
            self._rounded_bar(x0, self.RIBBON_TOP, max(x1, x0 + 3),
                              self.RIBBON_BOTTOM, height / 2.0, tints[enabled], "clips")

    def _build_track(self) -> None:
        # トラック本体 (サムネイルがあればその下に隠れる)
        self.create_rectangle(
            self.PAD, self.TRACK_TOP, self._right(), self.TRACK_BOTTOM,
            fill=color("track"), outline="", tags="track",
        )

    def _build_strip(self) -> None:
        self._items["strip"] = self.create_image(
            self.PAD, self.TRACK_TOP, anchor="nw", state="hidden", tags="strip")
        self._update_strip()

    def _update_strip(self) -> None:
        """サムネイル帯の画像を差し替える。"""
        item = self._items.get("strip")
        if item is None:
            return
        self._has_strip = False
        width = int(self._right() - self.PAD)
        height = self.TRACK_BOTTOM - self.TRACK_TOP
        if not self._thumbnails or self._duration <= 0 or width <= 0 or height <= 0:
            self.itemconfigure(item, state="hidden")
            return

        view = self.view_range
        key = (width, height, len(self._thumbnails), view)
        if key != self._strip_key or self._strip_photo is None:
            # 古い帯の Tk 画像を先に解放してから作り直す
            self._strip_photo = None
            strip = compose_filmstrip_range(self._thumbnails, width, height,
                                            view[0], view[1], self._duration)
            photo = None
            if strip is not None:
                try:
                    # master を明示しないと既定のルートに作られる。ダイアログなど
                    # 別の Tk インタプリタがあると「存在しない画像」になってしまう。
                    photo = ImageTk.PhotoImage(strip, master=self)
                except Exception:
                    photo = None
            if photo is None:
                self._strip_photo = None
                self.itemconfigure(item, state="hidden")
                return
            self._strip_photo = photo
            self._strip_key = key

        self.itemconfigure(item, image=self._strip_photo, state="normal")
        self._has_strip = True

    def _build_range(self) -> None:
        """In-Out 区間を示すアイテム (範囲外の影 2 枚・塗り・枠)。"""
        shade = color("bg")
        top, bottom = self.TRACK_TOP, self.TRACK_BOTTOM
        self._items["range"] = (
            self.create_rectangle(0, top, 0, bottom, fill=shade, outline="",
                                  stipple="gray75", state="hidden", tags="range"),
            self.create_rectangle(0, top, 0, bottom, fill=shade, outline="",
                                  stipple="gray75", state="hidden", tags="range"),
            self.create_rectangle(0, top, 0, bottom, fill=color("range"), outline="",
                                  state="hidden", tags="range"),
            self.create_rectangle(0, top, 0, bottom, outline=color("accent"), width=2,
                                  state="hidden", tags="range"),
        )
        self._update_range()

    def _update_range(self) -> None:
        """In-Out 区間を示す。

        サムネイルがあるときは範囲外をディザ (stipple) で暗くして、
        サムネイル自体は見えたままにする。選択中の範囲はアクセントカラーで
        囲んで「いま切り出す区間」を示す。
        """
        items = self._items.get("range")
        if not items:
            return
        shade_left, shade_right, fill, frame = items
        if self._in is None or self._out is None:
            self._hide(items)
            return
        low, high = min(self._in, self._out), max(self._in, self._out)
        if high <= low:
            self._hide(items)
            return

        view_start, view_end = self.view_range
        if high < view_start or low > view_end:
            # 区間が表示範囲の外: 全体を範囲外として暗くするだけ
            x0 = x1 = self.PAD if high < view_start else self._right()
        else:
            x0, x1 = self._xc(low), self._xc(high)
        top, bottom, right = self.TRACK_TOP, self.TRACK_BOTTOM, self._right()
        if self._has_strip:
            self._place(shade_left, (self.PAD, top, x0, bottom), visible=x0 > self.PAD)
            self._place(shade_right, (x1, top, right, bottom), visible=right > x1)
            self._hide((fill,))
        else:
            self._hide((shade_left, shade_right))
            self._place(fill, (x0, top, x1, bottom), visible=x1 > x0)
        self._place(frame, (x0, top, x1, bottom), visible=x1 > x0)

    def _build_bounds(self) -> None:
        """連結したファイルの継ぎ目を破線で示す。

        1 本に見えていても元は別ファイルなので、どこで切り替わるかが
        分かるようにしておく (無劣化カットの可否にも効いてくる)。
        """
        if not self._boundaries or self._duration <= 0:
            return
        tint = color("playhead")
        for seconds in self._visible_slice(self._boundaries):
            x = self._x_for(seconds)
            self.create_line(x, self.TRACK_TOP, x, self.TRACK_BOTTOM,
                             fill=tint, width=1, dash=(3, 3), tags="bounds")

    def _build_scenes(self) -> None:
        """自動検出したシーンの切り替わり。

        帯を縦に貫く細い線と、帯の上端に掛かる小さな三角 (つまみ) で示す。
        クリックすると切り替わりの位置へ吸着し、右クリックでシーン単位の
        操作 (In/Out 設定・クリップ登録) を出す。
        """
        if not self._scenes or self._duration <= 0:
            return
        tint = color("scene")
        top, bottom = self.TRACK_TOP, self.TRACK_BOTTOM
        last_x = -_MIN_KEYFRAME_GAP
        for seconds in self._visible_slice(self._scenes):
            x = self._x_for(seconds)
            if x - last_x < _MIN_KEYFRAME_GAP:
                continue
            self.create_line(x, top, x, bottom, fill=tint, width=1, tags="scenes")
            self.create_polygon(x - 4, top - 1, x + 4, top - 1, x, top + 5,
                                fill=tint, outline="", tags="scenes")
            last_x = x

    def scene_near(self, x: float, tolerance: float = SCENE_SNAP_PX) -> Optional[float]:
        """x 座標の近くにあるシーンの切り替わり (無ければ None)。"""
        if not self._scenes or self._duration <= 0:
            return None
        seconds = self._time_for(x)
        index = bisect.bisect_left(self._scenes, seconds)
        best = None
        for candidate in self._scenes[max(0, index - 1):index + 1]:
            distance = abs(self._x_for(candidate) - x)
            if distance <= tolerance and (best is None or distance < best[0]):
                best = (distance, candidate)
        return best[1] if best else None

    def _build_keys(self) -> None:
        """キーフレーム位置を細い目盛りで示す。

        長尺動画では数千個になるため、3px 未満の間隔は間引く。
        """
        if not self._keyframes or self._duration <= 0:
            return
        tint = color("keyframe")
        last_x = -_MIN_KEYFRAME_GAP
        for seconds in self._visible_slice(self._keyframes):
            x = self._x_for(seconds)
            if x - last_x < _MIN_KEYFRAME_GAP:
                continue
            self.create_line(x, self.KEYFRAME_TOP, x, self.KEYFRAME_BOTTOM,
                             fill=tint, tags="keys")
            last_x = x

    def _build_wave(self) -> None:
        """音声波形レーン。

        1 ピクセル 1 列まで間引いたピークを、淡色の全体ポリゴンと、
        In/Out の内側だけを重ねるアクセント色のポリゴンの 2 枚で描く。
        縦線を 1000 本並べるとリサイズのたびに Canvas のアイテム数が
        跳ね上がって重くなるため。
        """
        if not self._wave_visible:
            return
        top, bottom, right = self.WAVE_TOP, self.WAVE_BOTTOM, self._right()
        self.create_rectangle(self.PAD, top, right, bottom,
                              fill=color("wave_bg"), outline=color("border"), tags="wave")
        # ポリゴンは 3 点以上ないと作れないので、仮の座標で作って隠しておく
        self._items["wave"] = (
            self.create_text((self.PAD + right) / 2.0, (top + bottom) / 2.0, text="",
                             fill=color("text_dim"), font=(UI_FAMILY, 9), tags="wave"),
            self.create_polygon(0, 0, 0, 0, 0, 0, fill=color("wave"), outline="",
                                state="hidden", tags="wave"),
            self.create_polygon(0, 0, 0, 0, 0, 0, fill=color("wave_active"), outline="",
                                state="hidden", tags="wave"),
        )
        self._update_wave()

    def _update_wave(self) -> None:
        """波形の形を作り直す (解析の途中経過が届いたとき)。"""
        items = self._items.get("wave")
        if not items:
            return
        label, dim, active = items
        self._wave_shape = None

        wave = self._waveform
        width = int(self._right() - self.PAD)
        if wave is None or width <= 2:
            self.itemconfigure(label, text="音声波形なし" if self._duration > 0 else "")
            self._hide((dim, active))
            return
        self.itemconfigure(label, text="")

        # 表示範囲を列数に割って、段 (解像度) を選んで読む。拡大・縮小しても
        # 読む量は列数ぶんだけで、元のピークを走査し直さない
        start, end = self.view_range
        values, columns = wave.columns(start, end, width)
        if columns <= 0:
            self._hide((dim, active))
            return
        values = values[:columns]

        top, bottom = self.WAVE_TOP, self.WAVE_BOTTOM
        center = (top + bottom) / 2.0
        half = max(1.0, (bottom - top) / 2.0 - 1.5)
        # 録音レベルが低い素材でもレーンを使い切れるよう正規化する
        values = values * wave.display_scale()
        # 無音でも芯が 1px 残るようにして「レーンが空」と区別する
        heights = np.maximum(np.clip(values, 0.0, 1.0) * half, 0.6)
        xs = self.PAD + np.arange(columns, dtype=np.float64)

        self._wave_shape = (xs, heights, center)
        self._place_polygon(dim, 0, columns)
        self._update_wave_active()

    def _update_wave_active(self) -> None:
        """In/Out の内側の波形だけをアクセント色で重ねる。"""
        items, shape = self._items.get("wave"), self._wave_shape
        if not items or shape is None:
            return
        active = items[2]
        columns = len(shape[0])
        if self._in is None or self._out is None:
            self._hide((active,))
            return
        low, high = min(self._in, self._out), max(self._in, self._out)
        if high <= low:
            self._hide((active,))
            return
        # In/Out の境界を列番号に直す
        start = int(np.clip(round(self._xc(low) - self.PAD), 0, columns))
        stop = int(np.clip(round(self._xc(high) - self.PAD), 0, columns))
        self._place_polygon(active, start, stop)

    def _place_polygon(self, item: int, start: int, stop: int) -> None:
        """波形の start..stop 列を 1 個のポリゴンの座標にして当てはめる。"""
        xs, heights, center = self._wave_shape
        if stop - start < 2:        # 2 列未満では面にならない
            self._hide((item,))
            return
        seg_x, seg_h = xs[start:stop], heights[start:stop]
        # 上の縁を左から右へ、下の縁を右から左へたどる
        outline = np.concatenate((
            np.column_stack((seg_x, center - seg_h)),
            np.column_stack((seg_x[::-1], center + seg_h[::-1])),
        ))
        self._place(item, outline.ravel().tolist())

    def _build_outline(self) -> None:
        # 帯の輪郭。控えめなスモーキーグレーで「板」として締める。
        self.create_rectangle(
            self.PAD, self.TRACK_TOP, self._right(), self.TRACK_BOTTOM,
            fill="", outline=color("border"), tags="outline",
        )

    def _build_ruler(self) -> None:
        if self._duration <= 0:
            self.create_text(
                self.PAD, self.TRACK_BOTTOM + 14, anchor="w",
                text="動画が読み込まれていません",
                fill=color("text_dim"), font=(UI_FAMILY, 10), tags="ruler",
            )
            return

        right = self._right()
        view_start, view_end = self.view_range
        step = _TICK_STEPS[-1]
        for candidate in _FINE_TICK_STEPS + _TICK_STEPS:
            if candidate < 1 and not self.zoomed:
                continue        # 全体表示では 1 秒未満の刻みは使わない
            if self._x_for(view_start + candidate) - self._x_for(view_start) >= 78:
                step = candidate
                break
        fine = step < 1

        index = int(view_start / step)
        tick = index * step
        if tick < view_start - 1e-9:
            index += 1
        while True:
            tick = index * step          # 足し算を重ねると誤差が溜まるので毎回掛ける
            if tick > min(view_end, self._duration) + 1e-6:
                break
            index += 1
            x = self._x_for(tick)
            label = format_timecode(tick, with_ms=fine)
            anchor = "n"
            if x < self.PAD + 24:
                anchor = "nw"
                x = self.PAD
            elif x > right - 24:
                anchor = "ne"
                x = right
            self.create_text(
                x, self.KEYFRAME_BOTTOM + 2, anchor=anchor, text=label,
                fill=color("text_dim"), font=(MONO_FAMILY, 9), tags="ruler",
            )
        if self.zoomed:
            # 拡大中であることと倍率を右上に小さく出す
            self.create_text(
                right, self.RIBBON_TOP - 3, anchor="ne",
                text="×{:.1f}".format(self.zoom_factor),
                fill=color("text_dim"), font=(MONO_FAMILY, 8), tags="ruler",
            )

    def _build_markers(self) -> None:
        """In / Out のトリムハンドル。

        細い縦線に、帯の上端をまたぐ角丸のつまみを重ねる
        (三角形の旗より編集ツールらしく、掴む場所も分かりやすい)。
        """
        markers = {}
        for key in ("in", "out"):
            tint = color(key)
            line = self.create_line(0, 0, 0, 0, fill=tint, width=2,
                                    state="hidden", tags="markers")
            markers[key] = [line] + self._rounded_bar(0, 0, 1, 1, 4, tint, "markers")
        self._items["markers"] = markers
        self._update_markers()

    def _update_markers(self) -> None:
        markers = self._items.get("markers")
        if not markers:
            return
        for key, value in (("in", self._in), ("out", self._out)):
            items = markers[key]
            if value is None:
                self._hide(items)
                continue
            if not self._visible_x(value):
                self._hide(items)
                continue
            x = self._x_for(value)
            self._place(items[0], (x, self.TRACK_TOP - 3, x, self.TRACK_BOTTOM + 3))
            self._move_bar(items[1:], x - 5, self.TRACK_TOP - 3, x + 5,
                           self.TRACK_TOP + 5, 4)

    def _build_playhead(self) -> None:
        """再生ヘッド。縦線と、上端の丸いつまみ。"""
        tint = color("playhead")
        self._items["playhead"] = (
            self.create_line(0, 0, 0, 0, fill=tint, width=2, tags="playhead"),
            self.create_oval(0, 0, 0, 0, fill=tint, outline="", tags="playhead"),
        )
        self._update_playhead()

    def _update_playhead(self) -> None:
        """再生中に毎フレーム呼ばれるので、再描画せず座標だけ動かす。"""
        items = self._items.get("playhead")
        if not items:
            self.redraw()
            return
        x = self._x_for(self._position)
        line, head = items
        try:
            if not self._visible_x(self._position):
                self.itemconfigure(line, state="hidden")
                self.itemconfigure(head, state="hidden")
                return
            self.coords(line, x, self.RIBBON_TOP - 2, x, self.TRACK_BOTTOM + 6)
            self.coords(head, x - 5, self.RIBBON_TOP - 6, x + 5, self.RIBBON_TOP + 4)
            self.itemconfigure(line, state="normal")
            self.itemconfigure(head, state="normal")
        except tk.TclError:
            self.redraw()

    def _build_cutter(self) -> None:
        """カットモードの切断プレビュー線。

        マウスの位置 (吸着前) を細い破線で、実際に切られる位置を太い線で示し、
        その横にハサミの記号とタイムコードを出す。切れない位置では線を淡くする。
        """
        tint = color("cut")
        self._items["cutter"] = (
            self.create_line(0, 0, 0, 0, fill=color("text_dim"), width=1, dash=(2, 2),
                             state="hidden", tags="cutter"),
            self.create_line(0, 0, 0, 0, fill=tint, width=2, state="hidden",
                             tags="cutter"),
            self.create_rectangle(0, 0, 0, 0, fill=color("panel"), outline=tint,
                                  state="hidden", tags="cutter"),
            self.create_text(0, 0, text="", fill=tint, font=(MONO_FAMILY, 9),
                             state="hidden", tags="cutter"),
        )
        self._update_cutter()

    def _update_cutter(self) -> None:
        items = self._items.get("cutter")
        if not items:
            return
        guide, blade, box, label = items
        hover = self._cut_hover
        if not self._cut_mode or hover is None or self._duration <= 0:
            self._hide(items)
            return
        x, y = hover
        raw_x = max(float(self.PAD), min(x, self._right()))
        target = self.cut_target(x, y)
        top = self.RIBBON_TOP - 2
        bottom = max(self.TRACK_BOTTOM, self.WAVE_BOTTOM) + 3

        if target is None:
            tint, blade_x = color("text_dim"), raw_x
            text = "✂ ここでは切れません"
        else:
            tint, blade_x = color("cut"), self._x_for(target)
            text = "✂ " + format_timecode(target)
            if abs(blade_x - raw_x) >= 1:
                text += " 吸着"
        self._place(guide, (raw_x, top, raw_x, bottom), visible=abs(blade_x - raw_x) >= 1)
        self.itemconfigure(blade, fill=tint)
        self._place(blade, (blade_x, top, blade_x, bottom),
                    visible=self._visible_x(target) if target is not None else True)

        # ラベルは線の右に出し、右端で収まらなければ左へ回す
        self.itemconfigure(label, text=text, fill=tint)
        self.itemconfigure(box, outline=tint)
        self._place(label, (0, 0))
        left, _top, right, _bottom = self.bbox(label) or (0, 0, 0, 0)
        width = right - left
        mid = (self.TRACK_TOP + self.TRACK_BOTTOM) / 2.0
        anchor_x = max(float(self.PAD), min(blade_x, self._right()))   # 表示範囲外の吸着先
        lx = anchor_x + 6
        if lx + width + 4 > self._right():
            lx = anchor_x - 6 - width
        self.coords(label, lx + width / 2.0, mid)
        self._place(box, (lx - 3, mid - 8, lx + width + 3, mid + 8))

    # ------------------------------------------------------------------
    # マウス操作
    # ------------------------------------------------------------------
    def _on_press(self, event) -> None:
        if self._duration <= 0:
            return
        if self._cut_mode:
            # カットモード: クリックした位置で切る (シークもクリップ選択もしない)
            self._cut_hover = (float(event.x), float(event.y))
            if self._on_cut is not None:
                seconds, exact = self._cut_seconds_at(event.x, event.y)
                self._on_cut(seconds, exact)
            self._update_cutter()
            return
        if event.y <= self.RIBBON_BOTTOM and self._on_clip_select is not None:
            index = self._clip_index_at(event.x)
            if index is not None:
                self._on_clip_select(index)
                return
        self._scrubbing = True
        if self._on_scrub:
            self._on_scrub(True)
        # シーンの切り替わりの近くを押したら、その位置へぴたりと合わせる
        scene = self.scene_near(event.x) if event.y <= self.TRACK_BOTTOM + 2 else None
        if scene is not None:
            self._seek_seconds(scene)
        else:
            self._seek_to(event.x)

    def _on_drag(self, event) -> None:
        if self._scrubbing:
            self._seek_to(event.x)

    def _on_release(self, _event) -> None:
        if not self._scrubbing:
            return
        self._scrubbing = False
        if self._on_scrub:
            self._on_scrub(False)

    def _seek_to(self, x: float) -> None:
        self._seek_seconds(self._time_for(x))

    def _seek_seconds(self, seconds: float) -> None:
        self.set_position(seconds)
        if self._on_seek:
            self._on_seek(seconds)

    def _on_motion(self, event) -> None:
        """シーンマーカーの上では指のカーソルにして「押せる」ことを示す。

        カットモード中は常にカット用のカーソルにして、切断プレビュー線を動かす。
        """
        if self._cut_mode:
            self._cut_hover = (float(event.x), float(event.y))
            self._set_cursor(self._cut_cursor_name())
            self._update_cutter()
            return
        over = (event.y <= self.TRACK_BOTTOM + 2
                and self.scene_near(event.x) is not None)
        self._set_cursor("hand2" if over else "")

    def _on_leave(self, _event=None) -> None:
        if self._cut_hover is not None:
            self._cut_hover = None
            self._update_cutter()

    def _on_context_click(self, event) -> str:
        if self._duration <= 0 or self._on_context is None:
            return "break"
        scene = self.scene_near(event.x)
        seconds = scene if scene is not None else self._time_for(event.x)
        self._on_context(seconds, event.x_root, event.y_root)
        return "break"

    def _on_wheel(self, event, zoom: bool = False, pan: bool = False,
                  delta: Optional[int] = None) -> str:
        """ホイール / トラックパッド。修飾キー付きで拡大縮小、無しで横移動。"""
        if self._duration <= 0:
            return ""
        if delta is None:
            raw = getattr(event, "delta", 0) or 0
            # Windows は 1 段 120、macOS は小さな値が細かく届く
            delta = raw / 120.0 if abs(raw) >= 120 else (1 if raw > 0 else -1 if raw < 0 else 0)
        if not delta:
            return "break"
        if zoom:
            self.zoom(ZOOM_STEP ** delta, anchor=self._time_for(event.x))
            return "break"
        if self.zoomed:
            self.pan(-0.1 * delta)
            return "break"
        return ""

    def _clip_index_at(self, x: float) -> Optional[int]:
        for index, (start, end) in enumerate(self._clips):
            if self._x_for(start) - 3 <= x <= self._x_for(end) + 3:
                return index
        return None
