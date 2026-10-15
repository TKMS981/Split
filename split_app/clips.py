"""切り出し区間 (クリップ) のデータモデルと、出力ファイル名の組み立て。"""

from __future__ import annotations

import datetime as _datetime
import os
from dataclasses import dataclass, field
from typing import (Callable, Collection, Iterator, List, Optional, Sequence,
                    Tuple)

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
    enabled は一覧のチェックボックス。外した項目はリストに残したまま
    書き出しの対象から外れる。
    """

    start: float
    end: float
    name: str = ""
    note: str = ""
    seq: int = 0
    enabled: bool = True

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

    def copy(self, start: Optional[float] = None, end: Optional[float] = None) -> "Clip":
        """同じ中身の新しいクリップ (start / end を渡すとその範囲に差し替える)。"""
        return Clip(self.start if start is None else start,
                    self.end if end is None else end,
                    self.name, self.note, self.seq, self.enabled)

    def normalized(self) -> "Clip":
        """In > Out のときは入れ替えた新しいクリップを返す。"""
        if self.start <= self.end:
            return self.copy()
        return self.copy(self.end, self.start)

    def to_dict(self) -> dict:
        """プロジェクト保存用の辞書。"""
        return {"start": round(float(self.start), 4),
                "end": round(float(self.end), 4),
                "name": self.name, "note": self.note, "seq": int(self.seq),
                "enabled": bool(self.enabled)}

    @classmethod
    def from_dict(cls, data: dict) -> "Clip":
        """保存された辞書から復元する (欠けている項目は既定値)。"""
        return cls(
            start=float(data.get("start") or 0.0),
            end=float(data.get("end") or 0.0),
            name=str(data.get("name") or ""),
            note=str(data.get("note") or ""),
            seq=int(data.get("seq") or 0),
            # 以前の版のプロジェクトには無い項目。無ければ書き出す側に倒す
            enabled=data.get("enabled", True) is not False,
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


# ---------------------------------------------------------------------------
# カット (タイムライン上のクリックで区間を 2 つに分ける)
# ---------------------------------------------------------------------------
def split_clip(clip: Clip, at: float,
               min_duration: float = MIN_CLIP_DURATION) -> Optional[Tuple[Clip, Clip]]:
    """clip を at の位置で前後に分けた 2 つを返す。どちらかが短すぎれば None。

    名前・メモ・書き出し対象のチェックは両方へ引き継ぐ
    (同じ名前の出力は書き出し時に連番で避ける)。通し番号は付け直す。
    """
    clip = clip.normalized()
    if not clip.start + min_duration <= at <= clip.end - min_duration:
        return None
    head, tail = clip.copy(clip.start, at), clip.copy(at, clip.end)
    head.seq = tail.seq = 0
    return head, tail


@dataclass
class CutPlan:
    """カット 1 回ぶんの計画。

    targets が空でなければ登録済みクリップを分ける。空なら base
    (未登録の区間) を分けて、できた 2 つをリストへ追加する。
    """

    at: float                       # 実際に切る位置 (吸着後)
    raw: float                      # クリックした位置 (吸着前)
    low: float                      # 分ける区間の両端
    high: float
    targets: List[int] = field(default_factory=list)
    base: Optional[Clip] = None

    @property
    def snapped(self) -> bool:
        return abs(self.at - self.raw) >= 0.0005


def plan_cut(clips: Sequence[Clip], seconds: float, region: Tuple[float, float],
             snap: Optional[Callable[[float, float, float], float]] = None,
             min_duration: float = MIN_CLIP_DURATION) -> Optional[CutPlan]:
    """seconds の位置で切るとき、何をどこで分けるかを決める。

    1. 登録済みクリップが seconds を含んでいれば、それ (重なっていれば全部) を分ける。
    2. 含んでいなければ region (In/Out か動画全体) のうち、前後のクリップに
       挟まれた未登録の部分を分ける。既存のクリップと重なる項目は作らない。

    snap(seconds, low, high) を渡すと、両側に min_duration 以上が残る
    [low, high] の中で吸着先を選ばせる (キーフレーム吸着。範囲の外の
    キーフレームへ飛んで別の区間を切ってしまわないようにする)。
    端に近すぎる・範囲の外などで分けられないときは None。
    """
    items = list(clips)
    targets = [index for index, clip in enumerate(items)
               if clip.start < seconds < clip.end]
    base = None
    if targets:
        low = max(items[index].start for index in targets)
        high = min(items[index].end for index in targets)
    else:
        low, high = min(region), max(region)
        if not low < seconds < high:
            return None
        for clip in items:
            if clip.end <= seconds:
                low = max(low, clip.end)
            elif clip.start >= seconds:
                high = min(high, clip.start)
        base = Clip(low, high)

    inner_low, inner_high = low + min_duration, high - min_duration
    if inner_low > inner_high:
        return None
    at = snap(seconds, inner_low, inner_high) if snap is not None else seconds
    if not inner_low <= at <= inner_high:
        return None
    return CutPlan(at=at, raw=seconds, low=low, high=high, targets=targets, base=base)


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

    def indices_at(self, seconds: float) -> List[int]:
        """seconds を内側 (端を含まない) に含む項目のインデックス。"""
        return [index for index, clip in enumerate(self._items)
                if clip.start < seconds < clip.end]

    def split(self, index: int, at: float,
              min_duration: float = MIN_CLIP_DURATION) -> Optional[Tuple[int, int]]:
        """index の項目を at の位置で前後 2 つに分ける。

        前半は元の項目の位置と通し番号をそのまま引き継ぎ、後半はすぐ後ろへ
        新しい通し番号で差し込む。分けた後の (前半, 後半) のインデックスを
        返す。どちらかが短すぎて分けられないときは何もせず None。
        """
        if not 0 <= index < len(self._items):
            return None
        pieces = split_clip(self._items[index], at, min_duration)
        if pieces is None:
            return None
        head, tail = pieces
        head.seq = self._items[index].seq
        self._counter += 1
        tail.seq = self._counter
        self._items[index] = head
        self._items.insert(index + 1, tail)
        return index, index + 1

    def apply_cut(self, plan: "CutPlan") -> List[int]:
        """plan_cut() で決めたカットを適用し、新しくできた項目のインデックスを返す。"""
        if plan.base is not None:
            pieces = split_clip(plan.base, plan.at)
            return [self.add(piece) for piece in pieces] if pieces else []
        # 後ろから分けると、まだ分けていない項目のインデックスがずれない
        done = [index for index in sorted(set(plan.targets), reverse=True)
                if self.split(index, plan.at) is not None]
        made: List[int] = []
        for index in sorted(done):
            # 手前で分けた数だけ後ろへずれている
            position = index + sum(1 for other in done if other < index)
            made.extend((position, position + 1))
        return made

    def snapshot(self) -> Tuple[Tuple[Clip, ...], int]:
        """取り消し用に、いまの並びを丸ごと写し取る。"""
        return tuple(clip.copy() for clip in self._items), self._counter

    def restore(self, snapshot: Tuple[Tuple[Clip, ...], int]) -> None:
        items, counter = snapshot
        self._items = [clip.copy() for clip in items]
        self._counter = counter

    def fingerprint(self) -> Tuple[Tuple[float, float, str, str, int, bool], ...]:
        """並びの中身を比べるための値 (取り消してよいかの判定に使う)。"""
        return tuple((c.start, c.end, c.name, c.note, c.seq, c.enabled)
                     for c in self._items)

    # ------------------------------------------------------------------
    # 書き出し対象のチェック
    # ------------------------------------------------------------------
    def set_enabled(self, index: int, enabled: bool) -> bool:
        """index の項目のチェックを変える。変わったら True。"""
        if 0 <= index < len(self._items) and self._items[index].enabled != bool(enabled):
            self._items[index].enabled = bool(enabled)
            return True
        return False

    def set_all_enabled(self, enabled: bool) -> int:
        """全項目のチェックをそろえ、変わった件数を返す。"""
        return sum(1 for index in range(len(self._items))
                   if self.set_enabled(index, enabled))

    @property
    def enabled_count(self) -> int:
        return sum(1 for clip in self._items if clip.enabled)

    @property
    def enabled_duration(self) -> float:
        return sum(clip.duration for clip in self._items if clip.enabled)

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


def unique_path(path: str, taken: Collection[str] = ()) -> str:
    """既存ファイル (と taken に入っているパス) を上書きしないよう連番を付ける。

    taken は同じバッチで先に割り当てたパス。まだディスクに無いので、
    存在確認だけでは同名のクリップどうしの衝突を避けられない。
    """
    if not os.path.exists(path) and path not in taken:
        return path
    stem, ext = os.path.splitext(path)
    for counter in range(1, 1000):
        candidate = "{}_{}{}".format(stem, counter, ext)
        if not os.path.exists(candidate) and candidate not in taken:
            return candidate
    return path
