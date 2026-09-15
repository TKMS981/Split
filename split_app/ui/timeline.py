"""シークバー兼タイムライン。

再生位置のスクラブに加えて、次の情報を 1 本の帯にまとめて表示する。

* フィルムストリップ (背景のサムネイル帯)
* In / Out 区間 (範囲外をディザで暗くして示す)
* 登録済みクリップ
* キーフレーム位置 (無劣化カットが可能な位置)

CTkSlider では表現できないため tk.Canvas で自前描画している。
色は theme.color() 経由で解決しているので、テーマ切り替え後に redraw() を
呼べば追従する。
"""

from __future__ import annotations

import tkinter as tk
from typing import Callable, List, Optional, Sequence, Tuple

from PIL import ImageTk

from ..analysis import compose_filmstrip
from ..timecode import format_timecode
from .theme import MONO_FAMILY, color

_TICK_STEPS = (0.1, 0.25, 0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600)

# キーフレームが密集しすぎたときに間引く最小間隔 (px)
_MIN_KEYFRAME_GAP = 3


class Timeline(tk.Canvas):
    HEIGHT = 72
    PAD = 14
    RIBBON_TOP = 4
    RIBBON_BOTTOM = 14
    TRACK_TOP = 18
    TRACK_BOTTOM = 50
    KEYFRAME_TOP = 50
    KEYFRAME_BOTTOM = 55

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
            height=self.HEIGHT,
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

    def clear_media(self) -> None:
        self._thumbnails = []
        self._keyframes = []
        self._strip_photo = None
        self._strip_key = None
        self.redraw()

    @property
    def scrubbing(self) -> bool:
        return self._scrubbing

    def apply_theme(self) -> None:
        """テーマ変更後に呼ぶ。"""
        self.configure(bg=color("panel"))
        self.redraw()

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
        self._draw_keyframes(right)
        self._draw_ruler(right)

        for value, key in ((self._in, "in"), (self._out, "out")):
            if value is not None:
                self._draw_marker(value, color(key))

        self._draw_playhead()

    def _draw_clips(self) -> None:
        for start, end in self._clips:
            x0, x1 = self._x_for(start), self._x_for(end)
            self.create_rectangle(
                x0, self.RIBBON_TOP, max(x1, x0 + 2), self.RIBBON_BOTTOM,
                fill=color("clip"), outline="",
            )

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
                self._strip_photo = ImageTk.PhotoImage(strip)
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

        if has_strip:
            shade = color("bg")
            for left, rightmost in ((self.PAD, x0), (x1, right)):
                if rightmost > left:
                    self.create_rectangle(
                        left, self.TRACK_TOP, rightmost, self.TRACK_BOTTOM,
                        fill=shade, outline="", stipple="gray50",
                    )
            self.create_rectangle(
                x0, self.TRACK_TOP, x1, self.TRACK_BOTTOM,
                outline=color("in"), width=1,
            )
        else:
            self.create_rectangle(
                x0, self.TRACK_TOP, x1, self.TRACK_BOTTOM,
                fill=color("range"), outline="",
            )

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
                fill=color("text_dim"), font=(MONO_FAMILY, 10),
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
        x = self._x_for(seconds)
        self.create_line(x, self.TRACK_TOP - 4, x, self.TRACK_BOTTOM + 4, fill=tint, width=2)
        self.create_polygon(
            x - 5, self.TRACK_TOP - 4, x + 5, self.TRACK_TOP - 4, x, self.TRACK_TOP + 3,
            fill=tint, outline="",
        )

    def _draw_playhead(self) -> None:
        x = self._x_for(self._position)
        tint = color("playhead")
        line = self.create_line(
            x, self.RIBBON_TOP - 2, x, self.TRACK_BOTTOM + 6, fill=tint, width=2,
        )
        head = self.create_polygon(
            x - 6, self.RIBBON_TOP - 6, x + 6, self.RIBBON_TOP - 6, x, self.RIBBON_TOP + 2,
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
            self.coords(
                head,
                x - 6, self.RIBBON_TOP - 6, x + 6, self.RIBBON_TOP - 6, x, self.RIBBON_TOP + 2,
            )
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
