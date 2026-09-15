"""書き出し処理。別スレッドで ffmpeg を順に実行し、進捗をキューで返す。"""

from __future__ import annotations

import os
import queue
import threading
from dataclasses import dataclass, field, replace
from typing import List, Optional, Sequence, Tuple

from . import ffmpeg_tools
from .clips import Clip, unique_path
from .ffmpeg_tools import ExportSettings


@dataclass
class ExportItem:
    """1 クリップ分の書き出し指示。"""

    clip: Clip
    destination: str

    @property
    def filename(self) -> str:
        return os.path.basename(self.destination)


@dataclass
class ExportSummary:
    succeeded: List[str] = field(default_factory=list)
    failed: List[Tuple[str, str]] = field(default_factory=list)
    reencoded: List[str] = field(default_factory=list)
    cancelled: bool = False
    output_dir: str = ""

    @property
    def ok(self) -> bool:
        return not self.failed and not self.cancelled


def plan_exports(
    source_path: str,
    clips: Sequence[Clip],
    output_dir: str,
    settings: Optional[ExportSettings] = None,
    overwrite: bool = False,
) -> List[ExportItem]:
    """クリップ一覧から、出力先パスを確定した書き出し計画を作る。

    拡張子は設定から決まる (GIF なら .gif、音声のみなら .mp3/.m4a/.wav)。
    """
    settings = settings or ExportSettings()
    stem, source_ext = os.path.splitext(os.path.basename(source_path))
    ext = settings.output_extension(source_ext)

    items: List[ExportItem] = []
    used = set()
    for index, clip in enumerate(clips, start=1):
        filename = clip.output_filename(stem, index, ext)
        destination = os.path.join(output_dir, filename)
        if not overwrite:
            destination = unique_path(destination)
        # 同じバッチ内での名前衝突も避ける
        while destination in used:
            destination = unique_path(destination)
        used.add(destination)
        items.append(ExportItem(clip=clip, destination=destination))
    return items


class Exporter(threading.Thread):
    """クリップを順に書き出すワーカースレッド。

    UI へは poll_event() で ("progress"|"item"|"done", payload) を渡す。
    """

    def __init__(
        self,
        source_path: str,
        items: Sequence[ExportItem],
        settings: Optional[ExportSettings] = None,
        allow_reencode_fallback: bool = True,
    ) -> None:
        super().__init__(name="split-exporter", daemon=True)
        self.source_path = source_path
        self.items = list(items)
        self.settings = settings or ExportSettings()
        self.allow_reencode_fallback = allow_reencode_fallback
        self._cancel = threading.Event()
        self._events: "queue.Queue[Tuple[str, dict]]" = queue.Queue()
        self.summary = ExportSummary(
            output_dir=os.path.dirname(items[0].destination) if items else ""
        )

    # ------------------------------------------------------------------
    def cancel(self) -> None:
        self._cancel.set()

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def poll_event(self) -> Optional[Tuple[str, dict]]:
        try:
            return self._events.get_nowait()
        except queue.Empty:
            return None

    # ------------------------------------------------------------------
    def run(self) -> None:
        total = len(self.items)
        try:
            ffmpeg = ffmpeg_tools.require_ffmpeg()
        except ffmpeg_tools.FFmpegNotFound as exc:
            self.summary.failed.append(("ffmpeg", str(exc)))
            self._events.put(("done", {"summary": self.summary}))
            return

        for index, item in enumerate(self.items):
            if self._cancel.is_set():
                break

            self._events.put(("item", {
                "index": index, "total": total, "filename": item.filename,
                "status": "start",
            }))

            def on_progress(fraction: float, _index: int = index) -> None:
                self._events.put(("progress", {
                    "index": _index,
                    "total": total,
                    "clip": fraction,
                    "overall": (_index + fraction) / float(total),
                }))

            os.makedirs(os.path.dirname(item.destination) or ".", exist_ok=True)
            result = self._cut(ffmpeg, item, self.settings, on_progress)

            # ストリームコピーが失敗したら再エンコードで自動リトライ
            if (not result.ok and not self._cancel.is_set()
                    and self.settings.effective_stream_copy
                    and self.allow_reencode_fallback):
                self._events.put(("item", {
                    "index": index, "total": total, "filename": item.filename,
                    "status": "retry",
                }))
                result = self._cut(ffmpeg, item,
                                   replace(self.settings, stream_copy=False),
                                   on_progress)
                if result.ok:
                    self.summary.reencoded.append(item.filename)

            if self._cancel.is_set() or result.cancelled:
                self._cleanup(item.destination)
                break

            if result.ok and os.path.isfile(item.destination) \
                    and os.path.getsize(item.destination) > 0:
                self.summary.succeeded.append(item.destination)
                status = "ok"
                message = ""
            else:
                message = result.log.strip() or "ffmpeg が異常終了しました (code {})".format(
                    result.returncode)
                self.summary.failed.append((item.filename, message))
                self._cleanup(item.destination)
                status = "error"

            self._events.put(("item", {
                "index": index, "total": total, "filename": item.filename,
                "status": status, "message": message,
            }))
            self._events.put(("progress", {
                "index": index, "total": total, "clip": 1.0,
                "overall": (index + 1) / float(total),
            }))

        self.summary.cancelled = self._cancel.is_set()
        self._events.put(("done", {"summary": self.summary}))

    # ------------------------------------------------------------------
    def _cut(self, ffmpeg, item: ExportItem, settings: ExportSettings, on_progress):
        cmd = ffmpeg_tools.build_cut_command(
            self.source_path, item.destination,
            item.clip.start, item.clip.end,
            settings=settings, ffmpeg=ffmpeg,
        )
        return ffmpeg_tools.run_ffmpeg(
            cmd,
            total_duration=item.clip.duration,
            on_progress=on_progress,
            cancel_event=self._cancel,
        )

    @staticmethod
    def _cleanup(path: str) -> None:
        """失敗/中断で残った中途半端なファイルを消す。"""
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError:
            pass
