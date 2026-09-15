"""切り出し区間 (クリップ) のデータモデル。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Iterator, List, Optional

from .config import MIN_CLIP_DURATION
from .timecode import format_duration, format_timecode, safe_filename


@dataclass
class Clip:
    """1 区間の In / Out。name が空なら書き出し時に自動命名する。"""

    start: float
    end: float
    name: str = ""

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)

    @property
    def start_tc(self) -> str:
        return format_timecode(self.start)

    @property
    def end_tc(self) -> str:
        return format_timecode(self.end)

    @property
    def duration_tc(self) -> str:
        return format_duration(self.duration)

    def normalized(self) -> "Clip":
        """In > Out のときは入れ替えた新しいクリップを返す。"""
        if self.start <= self.end:
            return Clip(self.start, self.end, self.name)
        return Clip(self.end, self.start, self.name)

    def validate(self, media_duration: float = 0.0) -> Optional[str]:
        """問題があればエラーメッセージを、無ければ None を返す。"""
        if self.start < 0:
            return "In 点が負の値です。"
        if self.duration < MIN_CLIP_DURATION:
            return "区間が短すぎます (In 点と Out 点を離してください)。"
        if media_duration > 0 and self.start >= media_duration:
            return "In 点が動画の長さを超えています。"
        return None

    def output_filename(self, source_stem: str, index: int, ext: str) -> str:
        """出力ファイル名 (拡張子込み) を決める。"""
        if self.name.strip():
            base = safe_filename(self.name)
        else:
            base = "{}_{:02d}".format(safe_filename(source_stem, "clip"), index)
        if not ext.startswith("."):
            ext = "." + ext
        return base + ext


class ClipList:
    """複数一括モードで扱うクリップの並び。"""

    def __init__(self) -> None:
        self._items: List[Clip] = []

    def __len__(self) -> int:
        return len(self._items)

    def __iter__(self) -> Iterator[Clip]:
        return iter(self._items)

    def __getitem__(self, index: int) -> Clip:
        return self._items[index]

    @property
    def items(self) -> List[Clip]:
        return list(self._items)

    def add(self, clip: Clip) -> int:
        self._items.append(clip.normalized())
        return len(self._items) - 1

    def replace(self, index: int, clip: Clip) -> None:
        if 0 <= index < len(self._items):
            self._items[index] = clip.normalized()

    def remove(self, index: int) -> None:
        if 0 <= index < len(self._items):
            del self._items[index]

    def move(self, index: int, delta: int) -> int:
        """項目を上下に動かし、移動後のインデックスを返す。"""
        new_index = index + delta
        if 0 <= index < len(self._items) and 0 <= new_index < len(self._items):
            self._items[index], self._items[new_index] = (
                self._items[new_index], self._items[index],
            )
            return new_index
        return index

    def clear(self) -> None:
        self._items.clear()

    def sort_by_time(self) -> None:
        self._items.sort(key=lambda clip: (clip.start, clip.end))

    @property
    def total_duration(self) -> float:
        return sum(clip.duration for clip in self._items)


def unique_path(path: str) -> str:
    """既存ファイルを上書きしないよう連番を付ける。"""
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    for counter in range(1, 1000):
        candidate = "{}_{}{}".format(stem, counter, ext)
        if not os.path.exists(candidate):
            return candidate
    return path
