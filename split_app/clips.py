"""切り出し区間 (クリップ) のデータモデルと、出力ファイル名の組み立て。"""

from __future__ import annotations

import datetime as _datetime
import os
from dataclasses import dataclass
from typing import Iterator, List, Optional

from .config import DEFAULT_NAME_TEMPLATE, MIN_CLIP_DURATION
from .timecode import (format_duration, format_timecode, safe_filename,
                       timecode_for_filename)

# 一覧の並べ替え
SORT_TIME = "時間順"
SORT_ADDED = "追加順"
SORT_NAME = "名前順"
SORT_MODES = (SORT_TIME, SORT_ADDED, SORT_NAME)


@dataclass
class Clip:
    """1 区間の In / Out。name が空なら書き出し時に自動命名する。

    note は「ここ危ない」「景色良い」のような覚書き。書き出しには影響しないが、
    プロジェクトに保存され、一覧にも表示される。
    seq は登録した順番で、並べ替えたあとでも「追加順」へ戻せるようにする。
    """

    start: float
    end: float
    name: str = ""
    note: str = ""
    seq: int = 0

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
            return Clip(self.start, self.end, self.name, self.note, self.seq)
        return Clip(self.end, self.start, self.name, self.note, self.seq)

    def to_dict(self) -> dict:
        """プロジェクト保存用の辞書。"""
        return {"start": round(float(self.start), 4),
                "end": round(float(self.end), 4),
                "name": self.name, "note": self.note, "seq": int(self.seq)}

    @classmethod
    def from_dict(cls, data: dict) -> "Clip":
        """保存された辞書から復元する (欠けている項目は既定値)。"""
        return cls(
            start=float(data.get("start") or 0.0),
            end=float(data.get("end") or 0.0),
            name=str(data.get("name") or ""),
            note=str(data.get("note") or ""),
            seq=int(data.get("seq") or 0),
        )

    def validate(self, media_duration: float = 0.0) -> Optional[str]:
        """問題があればエラーメッセージを、無ければ None を返す。"""
        if self.start < 0:
            return "In 点が負の値です。"
        if self.duration < MIN_CLIP_DURATION:
            return "区間が短すぎます (In 点と Out 点を離してください)。"
        if media_duration > 0 and self.start >= media_duration:
            return "In 点が動画の長さを超えています。"
        return None

    def output_filename(self, source_stem: str, index: int, ext: str,
                        template: str = "") -> str:
        """出力ファイル名 (拡張子込み) を決める。

        リストで個別に名前を付けたクリップはその名前を最優先する。
        付いていない場合だけテンプレートで自動命名する。
        """
        if self.name.strip():
            base = safe_filename(self.name)
        else:
            base = render_name(template, source_stem, index, self)
        if not ext.startswith("."):
            ext = "." + ext
        return base + ext


# ---------------------------------------------------------------------------
# ファイル名テンプレート
# ---------------------------------------------------------------------------
def name_context(source_stem: str, index: int, clip: "Clip",
                 when: Optional[_datetime.datetime] = None) -> dict:
    """テンプレートへ渡す変数の一覧。

    タイムコードはコロンとピリオドを含むとファイル名に使えないので、
    hhmmss_mmm の形へ直したものを渡す。
    """
    when = when or _datetime.datetime.now()
    return {
        "stem": safe_filename(source_stem, "clip"),
        "index": int(index),
        "start_tc": timecode_for_filename(clip.start),
        "end_tc": timecode_for_filename(clip.end),
        "duration": timecode_for_filename(clip.duration),
        "name": safe_filename(clip.name, "") if clip.name.strip() else "",
        "note": safe_filename(clip.note, "") if clip.note.strip() else "",
        "date": when.strftime("%Y%m%d"),
        "time": when.strftime("%H%M"),
    }


def render_name(template: str, source_stem: str, index: int, clip: "Clip",
                when: Optional[_datetime.datetime] = None) -> str:
    """テンプレートを展開して拡張子なしのファイル名を作る。

    書式指定もそのまま使えるので {index:02d} のような桁揃えが書ける。
    壊れたテンプレートで書き出しを止めてしまわないよう、展開できない
    ときは既定のテンプレートへ黙って落とす (入力時に UI 側が警告する)。
    """
    context = name_context(source_stem, index, clip, when)
    for candidate in (template, DEFAULT_NAME_TEMPLATE):
        if not (candidate or "").strip():
            continue
        try:
            rendered = candidate.format(**context)
        except (KeyError, IndexError, ValueError, AttributeError, TypeError):
            continue
        rendered = safe_filename(rendered, "")
        if rendered:
            return rendered
    return "{}_{:02d}".format(safe_filename(source_stem, "clip"), index)


def template_error(template: str) -> str:
    """テンプレートの不備を説明する文字列 (問題なければ空文字)。"""
    template = (template or "").strip()
    if not template:
        return ""
    sample = Clip(0.0, 1.0)
    try:
        rendered = template.format(**name_context("sample", 1, sample))
    except KeyError as exc:
        return "使用できない変数 {{{}}} が含まれています。".format(
            str(exc).strip("'\""))
    except (IndexError, ValueError, AttributeError, TypeError):
        return "書式の指定が不正です (例: {index:02d})。"
    if not safe_filename(rendered, ""):
        return "ファイル名が空になります。"
    return ""


class ClipList:
    """複数一括モードで扱うクリップの並び。"""

    def __init__(self) -> None:
        self._items: List[Clip] = []
        self._counter = 0          # 追加順を覚えるための通し番号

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
        item = clip.normalized()
        if not item.seq:
            self._counter += 1
            item.seq = self._counter
        else:
            self._counter = max(self._counter, item.seq)
        self._items.append(item)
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
        self._counter = 0

    def sort_by_time(self) -> None:
        self._items.sort(key=lambda clip: (clip.start, clip.end))

    def sort_by(self, mode: str) -> None:
        """一覧を並べ替える。

        「追加順」に戻せるよう、登録時に振った通し番号を保持している。
        """
        if mode == SORT_NAME:
            # 名前が空 (自動命名) のものは後ろへ回す
            self._items.sort(key=lambda clip: (not clip.name.strip(),
                                               clip.name.lower(), clip.start))
        elif mode == SORT_ADDED:
            self._items.sort(key=lambda clip: clip.seq)
        else:
            self.sort_by_time()

    def rename_all(self, renderer) -> int:
        """全項目の名前を付け直す。renderer(index, clip) が新しい名前を返す。"""
        changed = 0
        for index, clip in enumerate(self._items, start=1):
            name = (renderer(index, clip) or "").strip()
            if name != clip.name:
                clip.name = name
                changed += 1
        return changed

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
