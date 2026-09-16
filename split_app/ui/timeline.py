"""シークバー兼タイムライン。

再生位置のスクラブに加えて、次の情報を 1 本の帯にまとめて表示する。

* フィルムストリップ (背景のサムネイル帯)
* In / Out 区間 (範囲外をディザで暗くして示す)
* 登録済みクリップ
* 音声波形 (表示 ON のときだけ帯の下に 1 レーン増える)
* キーフレーム位置 (無劣化カットが可能な位置)

CTkSlider では表現できないため tk.Canvas で自前描画している。
色は theme.color() 経由で解決しているので、テーマ切り替え後に redraw() を
呼べば追従する。
"""

from __future__ import annotations

import tkinter as tk
from typing import Callable, List, Optional, Sequence, Tuple

import numpy as np
from PIL import ImageTk

from ..analysis import compose_filmstrip
from ..timecode import format_timecode
from .theme import MONO_FAMILY, UI_FAMILY, color

# 目盛りの間隔 (秒)。ラベルは秒までしか出さないので、1 秒未満の刻みは
# 同じ文字列が並んでしまう。短い動画でも 1 秒刻みから始める。
_TICK_STEPS = (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600)

# キーフレームが密集しすぎたときに間引く最小間隔 (px)
_MIN_KEYFRAME_GAP = 3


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

        self._duration = 0.0
        self._position = 0.0
        self._in: Optional[float] = None
        self._out: Optional[float] = None
        self._clips: List[Tuple[float, float]] = []
        self._keyframes: List[float] = []
        self._scrubbing = False
        self._playhead_items: List[int] = []

        # フィルムストリップ (元画像と、現在の幅に合わせて合成した結果)
        self._thumbnails: List = []
        self._strip_photo = None
        self._strip_key: Optional[Tuple[int, int, int]] = None

        # ファイルの切れ目 (フォルダ読み込みで複数本を連結したとき)
        self._boundaries: List[float] = []

        # 音声波形 (waveform.Waveform。未解析なら None)
        self._waveform = None
        self._wave_visible = False
        self._relayout()

        self.bind("<Configure>", lambda _event: self.redraw())
        self.bind("<Button-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_release)

    # ------------------------------------------------------------------
    # 外部から状態を流し込む
    # ------------------------------------------------------------------
    def set_duration(self, duration: float) -> None:
        self._duration = max(0.0, duration or 0.0)
        self.redraw()

    def set_position(self, position: float) -> None:
        self._position = max(0.0, min(position, self._duration))
        self._update_playhead()

    def set_in_out(self, in_point: Optional[float], out_point: Optional[float]) -> None:
        self._in, self._out = in_point, out_point
        self.redraw()

    def set_clips(self, clips: Sequence[Tuple[float, float]]) -> None:
        self._clips = [(float(a), float(b)) for a, b in clips]
        self.redraw()

    def set_keyframes(self, keyframes: Sequence[float]) -> None:
        self._keyframes = list(keyframes)
        self.redraw()

    def set_thumbnails(self, images: Sequence) -> None:
        """フィルムストリップ用のサムネイルを差し替える。"""
        self._thumbnails = list(images)
        self._strip_key = None  # 再合成させる
        self.redraw()

    def set_boundaries(self, values: Sequence[float]) -> None:
        """連結したファイルの切れ目を示す位置。"""
        self._boundaries = [float(v) for v in values]
        self.redraw()

    def set_waveform(self, wave) -> None:
        """波形データを差し替える (解析中の途中経過もここへ流れてくる)。"""
        self._waveform = wave
        if self._wave_visible:
            self.redraw()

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
        self._strip_photo = None
        self._strip_key = None
        self._waveform = None
        self.redraw()

    @property
    def scrubbing(self) -> bool:
        return self._scrubbing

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
        return max(1, self.winfo_width() - self.PAD * 2)

    def _x_for(self, seconds: float) -> float:
        if self._duration <= 0:
            return float(self.PAD)
        ratio = max(0.0, min(1.0, seconds / self._duration))
        return self.PAD + ratio * self._usable_width()

    def _time_for(self, x: float) -> float:
        if self._duration <= 0:
            return 0.0
        ratio = (x - self.PAD) / float(self._usable_width())
        return max(0.0, min(1.0, ratio)) * self._duration

    # ------------------------------------------------------------------
    # 描画
    # ------------------------------------------------------------------
    def _rounded_bar(self, x0: float, y0: float, x1: float, y1: float,
                     radius: float, fill: str) -> None:
        """角丸の横長バーを描く。

        tk.Canvas に角丸矩形は無いので、両端の円と中央の矩形で合成する。
        """
        if x1 - x0 < 1:
            x1 = x0 + 1
        radius = max(0.0, min(radius, (y1 - y0) / 2.0, (x1 - x0) / 2.0))
        if radius <= 0:
            self.create_rectangle(x0, y0, x1, y1, fill=fill, outline="")
            return
        diameter = radius * 2
        self.create_oval(x0, y0, x0 + diameter, y1, fill=fill, outline="")
        self.create_oval(x1 - diameter, y0, x1, y1, fill=fill, outline="")
        self.create_rectangle(x0 + radius, y0, x1 - radius, y1, fill=fill, outline="")

    def redraw(self) -> None:
        self.delete("all")
        self._playhead_items = []
        width = self.winfo_width()
        if width <= 1:
            return
        right = width - self.PAD

        self._draw_clips()

        # トラック本体 (サムネイルがあればその上に描く)
        self.create_rectangle(
            self.PAD, self.TRACK_TOP, right, self.TRACK_BOTTOM,
            fill=color("track"), outline="",
        )
        has_strip = self._draw_filmstrip(right)
        self._draw_range(right, has_strip)
        self._draw_boundaries()
        self._draw_keyframes(right)
        if self._wave_visible:
            self._draw_waveform(right)
        # 帯の輪郭。控えめなスモーキーグレーで「板」として締める。
        self.create_rectangle(
            self.PAD, self.TRACK_TOP, right, self.TRACK_BOTTOM,
            fill="", outline=color("border"),
        )
        self._draw_ruler(right)

        for value, key in ((self._in, "in"), (self._out, "out")):
            if value is not None:
                self._draw_marker(value, color(key))

        self._draw_playhead()

    def _draw_clips(self) -> None:
        """登録済みクリップを角丸のピルとして帯の上に並べる。"""
        tint = color("clip")
        height = self.RIBBON_BOTTOM - self.RIBBON_TOP
        for start, end in self._clips:
            x0, x1 = self._x_for(start), self._x_for(end)
            self._rounded_bar(x0, self.RIBBON_TOP, max(x1, x0 + 3),
                              self.RIBBON_BOTTOM, height / 2.0, tint)

    def _draw_filmstrip(self, right: float) -> bool:
        """サムネイル帯を描く。描けたら True。"""
        if not self._thumbnails or self._duration <= 0:
            return False
        width = int(right - self.PAD)
        height = self.TRACK_BOTTOM - self.TRACK_TOP
        if width <= 0 or height <= 0:
            return False

        key = (width, height, len(self._thumbnails))
        if key != self._strip_key or self._strip_photo is None:
            strip = compose_filmstrip(self._thumbnails, width, height)
            if strip is None:
                return False
            try:
                # master を明示しないと既定のルートに作られる。ダイアログなど
                # 別の Tk インタプリタがあると「存在しない画像」になってしまう。
                self._strip_photo = ImageTk.PhotoImage(strip, master=self)
            except Exception:
                self._strip_photo = None
                return False
            self._strip_key = key

        self.create_image(self.PAD, self.TRACK_TOP, image=self._strip_photo, anchor="nw")
        return True

    def _draw_range(self, right: float, has_strip: bool) -> None:
        """In-Out 区間を示す。

        サムネイルがあるときは範囲外をディザ (stipple) で暗くして、
        サムネイル自体は見えたままにする。
        """
        if self._in is None or self._out is None:
            return
        low, high = min(self._in, self._out), max(self._in, self._out)
        if high <= low:
            return
        x0, x1 = self._x_for(low), self._x_for(high)

        # 選択中の範囲はアクセントカラーで囲んで「いま切り出す区間」を示す。
        tint = color("accent")
        if has_strip:
            shade = color("bg")
            for left, rightmost in ((self.PAD, x0), (x1, right)):
                if rightmost > left:
                    self.create_rectangle(
                        left, self.TRACK_TOP, rightmost, self.TRACK_BOTTOM,
                        fill=shade, outline="", stipple="gray75",
                    )
        else:
            self.create_rectangle(
                x0, self.TRACK_TOP, x1, self.TRACK_BOTTOM,
                fill=color("range"), outline="",
            )
        self.create_rectangle(
            x0, self.TRACK_TOP, x1, self.TRACK_BOTTOM,
            outline=tint, width=2,
        )

    def _draw_boundaries(self) -> None:
        """連結したファイルの継ぎ目を破線で示す。

        1 本に見えていても元は別ファイルなので、どこで切り替わるかが
        分かるようにしておく (無劣化カットの可否にも効いてくる)。
        """
        if not self._boundaries or self._duration <= 0:
            return
        tint = color("playhead")
        for seconds in self._boundaries:
            x = self._x_for(seconds)
            self.create_line(x, self.TRACK_TOP, x, self.TRACK_BOTTOM,
                             fill=tint, width=1, dash=(3, 3))

    def _draw_waveform(self, right: float) -> None:
        """音声波形レーンを描く。

        1 ピクセル 1 列まで間引いたピークを、In/Out の内 (アクセント色) と
        外 (淡色) の 2 本のポリゴンにまとめて描く。縦線を 1000 本並べると
        リサイズのたびに Canvas のアイテム数が跳ね上がって重くなるため。
        """
        top, bottom = self.WAVE_TOP, self.WAVE_BOTTOM
        self.create_rectangle(self.PAD, top, right, bottom,
                              fill=color("wave_bg"), outline=color("border"))

        wave = self._waveform
        width = int(right - self.PAD)
        if wave is None or width <= 2:
            self.create_text(
                (self.PAD + right) / 2.0, (top + bottom) / 2.0,
                text="音声波形なし" if self._duration > 0 else "",
                fill=color("text_dim"), font=(UI_FAMILY, 9))
            return

        buckets = wave.buckets
        filled = max(0, min(int(wave.filled), buckets))
        if buckets <= 0 or filled <= 0:
            return

        # 解析が終わっている範囲だけ描く (長尺動画では左から順に伸びていく)
        columns = max(1, int(round(width * filled / float(buckets))))
        edges = (np.arange(columns + 1, dtype=np.int64) * filled) // columns
        # indices が増えない区間では reduceat が要素をそのまま返すので、
        # 拡大時 (列数 > バケット数) も同じ式で扱える。
        values = np.maximum.reduceat(wave.peaks[:filled], edges[:columns])

        center = (top + bottom) / 2.0
        half = max(1.0, (bottom - top) / 2.0 - 1.5)
        # 録音レベルが低い素材でもレーンを使い切れるよう正規化する
        values = values * wave.display_scale()
        # 無音でも芯が 1px 残るようにして「レーンが空」と区別する
        heights = np.maximum(np.clip(values, 0.0, 1.0) * half, 0.6)
        xs = self.PAD + np.arange(columns, dtype=np.float64)

        low, high = None, None
        if self._in is not None and self._out is not None:
            low, high = min(self._in, self._out), max(self._in, self._out)
        if low is None or high <= low:
            self._wave_polygon(xs, heights, center, color("wave"), 0, columns)
            return

        # In/Out の境界を列番号に直して 3 区間に割る
        start = int(np.clip(round(self._x_for(low) - self.PAD), 0, columns))
        stop = int(np.clip(round(self._x_for(high) - self.PAD), 0, columns))
        dim = color("wave")
        self._wave_polygon(xs, heights, center, dim, 0, start)
        self._wave_polygon(xs, heights, center, color("wave_active"), start, stop)
        self._wave_polygon(xs, heights, center, dim, stop, columns)

    def _wave_polygon(self, xs, heights, center: float, tint: str,
                      start: int, stop: int) -> None:
        """波形の一区間を 1 個のポリゴンとして描く。"""
        if stop - start < 1:
            return
        points: List[float] = []
        for index in range(start, stop):
            points.append(float(xs[index]))
            points.append(center - float(heights[index]))
        for index in range(stop - 1, start - 1, -1):
            points.append(float(xs[index]))
            points.append(center + float(heights[index]))
        if len(points) >= 6:
            self.create_polygon(points, fill=tint, outline="")

    def _draw_keyframes(self, right: float) -> None:
        """キーフレーム位置を細い目盛りで示す。

        長尺動画では数千個になるため、3px 未満の間隔は間引く。
        """
        if not self._keyframes or self._duration <= 0:
            return
        tint = color("keyframe")
        last_x = -_MIN_KEYFRAME_GAP
        for seconds in self._keyframes:
            x = self._x_for(seconds)
            if x - last_x < _MIN_KEYFRAME_GAP:
                continue
            if x > right:
                break
            self.create_line(x, self.KEYFRAME_TOP, x, self.KEYFRAME_BOTTOM, fill=tint)
            last_x = x

    def _draw_ruler(self, right: float) -> None:
        if self._duration <= 0:
            self.create_text(
                self.PAD, self.TRACK_BOTTOM + 14, anchor="w",
                text="動画が読み込まれていません",
                fill=color("text_dim"), font=(UI_FAMILY, 10),
            )
            return

        step = _TICK_STEPS[-1]
        for candidate in _TICK_STEPS:
            if self._x_for(candidate) - self._x_for(0) >= 78:
                step = candidate
                break

        tick = 0.0
        while tick <= self._duration + 1e-6:
            x = self._x_for(tick)
            label = format_timecode(tick, with_ms=False)
            anchor = "n"
            if x < self.PAD + 24:
                anchor = "nw"
                x = self.PAD
            elif x > right - 24:
                anchor = "ne"
                x = right
            self.create_text(
                x, self.KEYFRAME_BOTTOM + 2, anchor=anchor, text=label,
                fill=color("text_dim"), font=(MONO_FAMILY, 9),
            )
            tick += step

    def _draw_marker(self, seconds: float, tint: str) -> None:
        """In / Out のトリムハンドル。

        細い縦線に、帯の上端をまたぐ角丸のつまみを重ねる
        (三角形の旗より編集ツールらしく、掴む場所も分かりやすい)。
        """
        x = self._x_for(seconds)
        self.create_line(x, self.TRACK_TOP - 3, x, self.TRACK_BOTTOM + 3,
                         fill=tint, width=2)
        self._rounded_bar(x - 5, self.TRACK_TOP - 3, x + 5, self.TRACK_TOP + 5,
                          4, tint)

    def _draw_playhead(self) -> None:
        """再生ヘッド。縦線と、上端の丸いつまみ。"""
        x = self._x_for(self._position)
        tint = color("playhead")
        line = self.create_line(
            x, self.RIBBON_TOP - 2, x, self.TRACK_BOTTOM + 6, fill=tint, width=2,
        )
        head = self.create_oval(
            x - 5, self.RIBBON_TOP - 6, x + 5, self.RIBBON_TOP + 4,
            fill=tint, outline="",
        )
        self._playhead_items = [line, head]

    def _update_playhead(self) -> None:
        """再生中に毎フレーム呼ばれるので、再描画せず座標だけ動かす。"""
        if not self._playhead_items:
            self.redraw()
            return
        x = self._x_for(self._position)
        line, head = self._playhead_items
        try:
            self.coords(line, x, self.RIBBON_TOP - 2, x, self.TRACK_BOTTOM + 6)
            self.coords(head, x - 5, self.RIBBON_TOP - 6, x + 5, self.RIBBON_TOP + 4)
        except tk.TclError:
            self.redraw()

    # ------------------------------------------------------------------
    # マウス操作
    # ------------------------------------------------------------------
    def _on_press(self, event) -> None:
        if self._duration <= 0:
            return
        if event.y <= self.RIBBON_BOTTOM and self._on_clip_select is not None:
            index = self._clip_index_at(event.x)
            if index is not None:
                self._on_clip_select(index)
                return
        self._scrubbing = True
        if self._on_scrub:
            self._on_scrub(True)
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
        seconds = self._time_for(x)
        self.set_position(seconds)
        if self._on_seek:
            self._on_seek(seconds)

    def _clip_index_at(self, x: float) -> Optional[int]:
        for index, (start, end) in enumerate(self._clips):
            if self._x_for(start) - 3 <= x <= self._x_for(end) + 3:
                return index
        return None
