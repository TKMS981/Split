"""書き出し処理。別スレッドで ffmpeg を順に実行し、進捗をキューで返す。

書き出す範囲は「区間 (Segment)」の並びとして持つ。

    Segment = (入力ファイル, 開始秒, 終了秒)

1 本の動画から切り出す場合は区間が 1 件。フォルダ読み込み (連結タイムライン)
でファイルをまたぐ範囲を指定した場合は、元ファイルごとに分かれた複数件になる。
区間が複数のときは一時フォルダへ個別に書き出してから concat demuxer で
連結する。断片はすべて同じ設定で作られるため、連結自体は再エンコードなしで
一瞬で終わる。

「複数クリップを 1 本に結合」も同じ仕組みで、全クリップの区間を順に並べた
1 つの並びとして扱う。

H.264 の再エンコードは、使えればハードウェアエンコーダー (GPU) で行う。
失敗したら CPU (libx264) でやり直し、その書き出しの残りも CPU で続ける。
"""

from __future__ import annotations

import logging
import os
import queue
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Callable, Collection, List, Optional, Sequence, Tuple

from . import ffmpeg_tools
from .clips import Clip, render_name, unique_path
from .config import (EXPORT_SCOPE_RANGE, EXPORT_SCOPE_SELECTED, MERGE_SUFFIX,
                     PRESET_ORIGINAL)
from .ffmpeg_tools import ExportSettings, FFmpegResult, VideoEncoder

Segment = Tuple[str, float, float]

_log = logging.getLogger("split.export")


@dataclass
class ExportItem:
    """1 クリップ分の書き出し指示。"""

    clip: Clip
    destination: str
    # 実際に切り出す区間。空なら Exporter が source_path から組み立てる。
    segments: List[Segment] = field(default_factory=list)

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
    merged: bool = False
    elapsed: float = 0.0
    # H.264 の再エンコードで実際に使ったエンコーダー (使った順)
    encoders: List[str] = field(default_factory=list)
    # ハードウェアエンコードに失敗して CPU に切り替えたときの理由
    hardware_fallback: str = ""

    @property
    def ok(self) -> bool:
        return not self.failed and not self.cancelled


def _default_segments(source_path: str, clip: Clip) -> List[Segment]:
    return [(source_path, clip.start, clip.end)]


# ---------------------------------------------------------------------------
# 書き出す対象の絞り込み
# ---------------------------------------------------------------------------
def export_targets(clips: Sequence[Clip],
                   only: Optional[Collection[int]] = None) -> List[Tuple[int, Clip]]:
    """実際に書き出す (リスト上の番号, クリップ) の並び。

    チェックを外した (enabled が False の) 項目は必ず除く。only を渡すと
    そのインデックス (0 始まり) の項目だけに絞る。番号は 1 始まりの
    「リスト上の位置」のままにするので、一部だけ書き出しても自動命名の
    {index} が一覧の # 列と一致し、どれを外したかで名前が変わらない。
    """
    picked = None if only is None else {int(index) for index in only}
    return [(index, clip) for index, clip in enumerate(clips, start=1)
            if clip.enabled and (picked is None or index - 1 in picked)]


@dataclass
class ExportSelection:
    """書き出し対象を選んだ結果。plan_exports / plan_merge へそのまま渡す。

    clips は名前の番号を決める並び (リスト全体、または In/Out の 1 件)、
    only はそのうち書き出すインデックス (None なら有効な項目すべて)。
    error が空でなければ書き出せない理由。
    """

    clips: List[Clip] = field(default_factory=list)
    only: Optional[List[int]] = None
    error: str = ""

    @property
    def targets(self) -> List[Tuple[int, Clip]]:
        return [] if self.error else export_targets(self.clips, self.only)

    @property
    def count(self) -> int:
        return len(self.targets)


def select_export(clips: Sequence[Clip], scope: str,
                  selected: Optional[int] = None,
                  in_out: Optional[Tuple[float, float]] = None,
                  media_duration: float = 0.0) -> ExportSelection:
    """書き出しの対象 (scope) に応じて書き出すクリップを選び、中身を確かめる。

    * EXPORT_SCOPE_ENABLED  …… チェックした (有効な) クリップすべて
    * EXPORT_SCOPE_SELECTED …… 一覧で選択中のクリップ 1 件だけ
    * EXPORT_SCOPE_RANGE    …… リストに関係なく、いまの In/Out の範囲

    チェックを外したクリップは、選択していても書き出さない
    (「外した項目は書き出されない」を例外なく守る)。
    検査するのは書き出す項目だけなので、外した項目に不備があっても止めない。
    """
    if scope == EXPORT_SCOPE_RANGE:
        if in_out is None or in_out[0] is None or in_out[1] is None:
            return ExportSelection(error="In/Out を指定してください。")
        clip = Clip(min(in_out), max(in_out))
        error = clip.validate(media_duration)
        return ExportSelection(clips=[clip], error=error or "")

    items = list(clips)
    if scope == EXPORT_SCOPE_SELECTED:
        if selected is None or not 0 <= selected < len(items):
            return ExportSelection(clips=items, only=[],
                                   error="書き出すクリップを一覧で選択してください。")
        if not items[selected].enabled:
            return ExportSelection(clips=items, only=[selected], error=(
                "選択中のクリップ（{} 番）はチェックが外れています。"
                "チェックを入れてから書き出してください。").format(selected + 1))
        selection = ExportSelection(clips=items, only=[selected])
    else:
        if not items:
            return ExportSelection(error=(
                "リストが空です。In/Out を指定して「＋ 追加」を押してください。"))
        selection = ExportSelection(clips=items)
        if not selection.targets:
            return ExportSelection(clips=items, error=(
                "書き出すクリップがありません（すべてのチェックが外れています）。"))

    for number, clip in selection.targets:
        error = clip.validate(media_duration)
        if error:
            selection.error = "{} 番目のクリップ: {}".format(number, error)
            break
    return selection


def plan_exports(
    source_path: str,
    clips: Sequence[Clip],
    output_dir: str,
    settings: Optional[ExportSettings] = None,
    overwrite: bool = False,
    name_template: str = "",
    resolver: Optional[Callable[[Clip], List[Segment]]] = None,
    only: Optional[Collection[int]] = None,
) -> List[ExportItem]:
    """クリップ一覧から、出力先パスを確定した書き出し計画を作る。

    拡張子は設定から決まる (GIF なら .gif、音声のみなら .mp3/.m4a/.wav)。
    name_template を渡すと自動命名の書式を差し替えられる。
    resolver を渡すと、クリップを元ファイル単位の区間へ割り戻せる
    (フォルダ読み込みでファイルをまたぐ範囲を扱うため)。
    チェックを外したクリップと、only (0 始まりのインデックス) に
    入っていないクリップは計画に入れない (export_targets)。
    """
    settings = settings or ExportSettings()
    stem, source_ext = os.path.splitext(os.path.basename(source_path))
    ext = settings.output_extension(source_ext)

    items: List[ExportItem] = []
    used = set()
    for index, clip in export_targets(clips, only):
        filename = clip.output_filename(stem, index, ext, name_template)
        destination = os.path.join(output_dir, filename)
        # 同じバッチ内での名前衝突も避ける (同じ名前のクリップが並ぶことがある。
        # 例: 名前付きのクリップをタイムラインで分けたとき)
        if not overwrite or destination in used:
            destination = unique_path(destination, used)
        used.add(destination)
        segments = resolver(clip) if resolver else _default_segments(source_path, clip)
        items.append(ExportItem(clip=clip, destination=destination,
                                segments=list(segments)))
    return items


def plan_merge(
    source_path: str,
    clips: Sequence[Clip],
    output_dir: str,
    settings: Optional[ExportSettings] = None,
    overwrite: bool = False,
    name_template: str = "",
    only: Optional[Collection[int]] = None,
) -> str:
    """結合書き出しの出力先パスを決める。

    テンプレートは「最初の In 点から最後の Out 点までの 1 本」として
    展開し、通常の書き出しと区別が付くよう接尾辞を付ける。
    範囲は plan_exports と同じく、実際に書き出すクリップだけから決める。
    """
    settings = settings or ExportSettings()
    stem, source_ext = os.path.splitext(os.path.basename(source_path))
    ext = settings.output_extension(source_ext)
    targets = [clip for _number, clip in export_targets(clips, only)] or list(clips)
    span = Clip(min(clip.start for clip in targets),
                max(clip.end for clip in targets))
    base = render_name(name_template, stem, 1, span) + MERGE_SUFFIX
    destination = os.path.join(output_dir, base + ext)
    return destination if overwrite else unique_path(destination)


class Exporter(threading.Thread):
    """クリップを順に書き出すワーカースレッド。

    UI へは poll_event() で ("progress"|"item"|"encoder"|"done", payload) を渡す。
    """

    def __init__(
        self,
        source_path: str,
        items: Sequence[ExportItem],
        settings: Optional[ExportSettings] = None,
        allow_reencode_fallback: bool = True,
        merge_destination: str = "",
    ) -> None:
        super().__init__(name="split-exporter", daemon=True)
        self.source_path = source_path
        self.items = list(items)
        self.settings = settings or ExportSettings()
        self.allow_reencode_fallback = allow_reencode_fallback
        # 空でなければ「全クリップを 1 本に繋いでここへ書き出す」
        self.merge_destination = merge_destination
        self._cancel = threading.Event()
        self._events: "queue.Queue[Tuple[str, dict]]" = queue.Queue()
        base_dir = merge_destination or (items[0].destination if items else "")
        self.summary = ExportSummary(output_dir=os.path.dirname(base_dir))
        self._started_at = 0.0
        # 初めて再エンコードするときに決める (_video_encoder 参照)
        self._encoder: Optional[VideoEncoder] = None
        self._probed: dict = {}

    # ------------------------------------------------------------------
    def cancel(self) -> None:
        self._cancel.set()

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    @property
    def merging(self) -> bool:
        """結合モードか (1 件だけのときは通常の書き出しと変わらない)。"""
        return bool(self.merge_destination) and len(self.items) > 1

    def poll_event(self) -> Optional[Tuple[str, dict]]:
        try:
            return self._events.get_nowait()
        except queue.Empty:
            return None

    # ------------------------------------------------------------------
    def run(self) -> None:
        self._started_at = time.time()
        self.summary.merged = self.merging
        try:
            ffmpeg = ffmpeg_tools.require_ffmpeg()
            if self.merging:
                self._run_merge(ffmpeg)
            else:
                self._run_each(ffmpeg)
        except ffmpeg_tools.FFmpegNotFound as exc:
            self.summary.failed.append(("ffmpeg", str(exc)))
        except Exception as exc:
            # UI は done を受けてスリープ防止や進捗表示を片付けるので、
            # 想定外の例外でもスレッドを黙って終わらせない
            _log.exception("書き出し中に予期しないエラーが発生しました")
            self.summary.failed.append(("書き出し", "予期しないエラー: {}".format(exc)))
        finally:
            self._finish()

    def _finish(self) -> None:
        self.summary.cancelled = self._cancel.is_set()
        self.summary.elapsed = max(0.0, time.time() - self._started_at)
        self._events.put(("done", {"summary": self.summary}))

    # ------------------------------------------------------------------
    def _run_each(self, ffmpeg: str) -> None:
        """1 クリップ = 1 ファイルで書き出す (通常モード)。"""
        total = len(self.items)
        for index, item in enumerate(self.items):
            if self._cancel.is_set():
                break

            self._events.put(("item", {
                "index": index, "total": total, "filename": item.filename,
                "status": "start", "parts": len(self._segments_of(item)),
            }))
            os.makedirs(os.path.dirname(item.destination) or ".", exist_ok=True)

            result = self._produce(ffmpeg, self._segments_of(item),
                                   item.destination, item.filename,
                                   self._progress_for(index, total))

            if self._cancel.is_set() or result.cancelled:
                self._cleanup(item.destination)
                break

            if result.ok and self._written(item.destination):
                self.summary.succeeded.append(item.destination)
                self._record_encoder(result.encoder)
                status, message = "ok", ""
            else:
                message = result.log.strip() or \
                    "ffmpeg が異常終了しました (code {})".format(result.returncode)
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

    def _run_merge(self, ffmpeg: str) -> None:
        """全クリップを順に繋いだ 1 本を書き出す。"""
        destination = self.merge_destination
        filename = os.path.basename(destination)
        segments: List[Segment] = []
        for item in self.items:
            segments.extend(self._segments_of(item))

        self._events.put(("item", {
            "index": 0, "total": 1, "filename": filename,
            "status": "start", "parts": len(segments),
        }))
        os.makedirs(os.path.dirname(destination) or ".", exist_ok=True)
        result = self._produce(ffmpeg, segments, destination, filename,
                               self._progress_for(0, 1))

        if self._cancel.is_set() or result.cancelled:
            self._cleanup(destination)
            return
        if result.ok and self._written(destination):
            self.summary.succeeded.append(destination)
            self._record_encoder(result.encoder)
            status, message = "ok", ""
        else:
            message = result.log.strip() or \
                "結合に失敗しました (code {})".format(result.returncode)
            self.summary.failed.append((filename, message))
            self._cleanup(destination)
            status = "error"
        self._events.put(("item", {
            "index": 0, "total": 1, "filename": filename,
            "status": status, "message": message,
        }))
        self._events.put(("progress", {
            "index": 0, "total": 1, "clip": 1.0, "overall": 1.0,
        }))

    # ------------------------------------------------------------------
    def _segments_of(self, item: ExportItem) -> List[Segment]:
        if item.segments:
            return item.segments
        return _default_segments(self.source_path, item.clip)

    def _produce(self, ffmpeg: str, segments: Sequence[Segment],
                 destination: str, label: str, on_progress) -> FFmpegResult:
        """区間の並びから 1 つの出力ファイルを作る。

        区間が 1 件なら直接切り出す。複数なら一時フォルダへ個別に
        書き出してから連結する。
        """
        if not segments:
            return FFmpegResult(returncode=-1, log="書き出す区間がありません。")
        if len(segments) == 1:
            path, start, end = segments[0]
            return self._cut(ffmpeg, path, destination, start, end,
                             self.settings, label, on_progress)
        return self._cut_join(ffmpeg, segments, destination, label, on_progress)

    def _cut(self, ffmpeg: str, source: str, destination: str,
             start: float, end: float, settings: ExportSettings,
             label: str, on_progress) -> FFmpegResult:
        """1 区間を切り出す (失敗したら再エンコードで 1 度だけ再試行)。"""
        result = self._run_cut(ffmpeg, source, destination, start, end,
                               settings, label, on_progress)
        # 無応答で止めたときはやり直さない (ネットワークドライブの読み取りが
        # 止まった場合など、同じ入力で再び固まって待ち時間が増えるだけなので)
        if (not result.ok and not result.hung and not self._cancel.is_set()
                and settings.effective_stream_copy
                and self.allow_reencode_fallback):
            self._events.put(("item", {
                "index": 0, "total": 1, "filename": label, "status": "retry",
            }))
            result = self._run_cut(ffmpeg, source, destination, start, end,
                                   replace(settings, stream_copy=False),
                                   label, on_progress)
            if result.ok and label not in self.summary.reencoded:
                self.summary.reencoded.append(label)
        return result

    def _run_cut(self, ffmpeg: str, source: str, destination: str,
                 start: float, end: float, settings: ExportSettings,
                 label: str, on_progress) -> FFmpegResult:
        """1 回分の ffmpeg を実行する。

        ハードウェアエンコードに失敗したら CPU で 1 度だけやり直す。
        GPU のセッション数の上限や対応外の解像度 (VideoToolbox の H.264 は
        8192x8192 を開けない) は、起動時の試し書きでは見抜けないため。
        """
        ext = os.path.splitext(destination)[1]
        encoder = self._video_encoder(ffmpeg) if settings.encodes_h264(ext) else None
        result = self._execute(ffmpeg, source, destination, start, end,
                               settings, encoder, on_progress)

        if (encoder is not None and encoder.hardware and not result.ok and not result.hung
                and not result.cancelled and not self._cancel.is_set()):
            head = result.log.strip().splitlines()
            reason = head[0] if head else "code {}".format(result.returncode)
            _log.warning("%s で失敗したため CPU に切り替えます: %s",
                         encoder.describe(), reason)
            if not self.summary.hardware_fallback:
                self.summary.hardware_fallback = "{}: {}".format(
                    encoder.describe(), reason)
            # 同じ理由で次の項目も失敗しやすいので、この書き出しの間は CPU を使う
            failed, encoder = encoder, self._use_encoder(ffmpeg_tools.SOFTWARE_ENCODER)
            self._events.put(("item", {
                "index": 0, "total": 1, "filename": label,
                "status": "encoder_fallback", "failed": failed.describe(),
                "encoder": encoder.describe(),
            }))
            result = self._execute(ffmpeg, source, destination, start, end,
                                   settings, encoder, on_progress)

        if encoder is not None:
            result.encoder = encoder.describe()
        return result

    def _execute(self, ffmpeg: str, source: str, destination: str,
                 start: float, end: float, settings: ExportSettings,
                 encoder: Optional[VideoEncoder], on_progress) -> FFmpegResult:
        cmd = ffmpeg_tools.build_cut_command(
            source, destination, start, end, settings=settings, ffmpeg=ffmpeg,
            video_encoder=encoder)
        return ffmpeg_tools.run_ffmpeg(
            cmd, total_duration=max(0.0, end - start),
            on_progress=on_progress, cancel_event=self._cancel)

    def _video_encoder(self, ffmpeg: str) -> VideoEncoder:
        """H.264 の再エンコードに使うエンコーダー。

        初めて必要になったときに決める。無劣化コピーだけで終わる書き出しを
        GPU の検出 (試し書き) で待たせないため。
        """
        if self._encoder is None:
            encoder, note = ffmpeg_tools.resolve_video_encoder(
                self.settings.encoder, ffmpeg)
            if note:
                _log.info("%s", note)
            self._use_encoder(encoder)
            self._events.put(("encoder", {
                "description": encoder.describe(), "hardware": encoder.hardware,
            }))
        return self._encoder

    def _record_encoder(self, description: str) -> None:
        """書き出しに成功したファイルのエンコーダーを結果へ記録する。"""
        if description and description not in self.summary.encoders:
            self.summary.encoders.append(description)

    def _use_encoder(self, encoder: VideoEncoder) -> VideoEncoder:
        self._encoder = encoder
        _log.info("使用エンコーダー: %s", encoder.describe())
        return encoder

    def _cut_join(self, ffmpeg: str, segments: Sequence[Segment],
                  destination: str, label: str, on_progress) -> FFmpegResult:
        """複数区間を切り出して 1 本に連結する。

        再エンコードなら、まず 1 回の ffmpeg で全区間を処理する (中間ファイル
        なし)。条件が合わない・失敗したときは、区間ごとに一時ファイルへ
        書き出してから連結する従来の方式で行う。

        GIF は concat demuxer で繋げないので、いったん動画として繋いでから
        最後に GIF へ変換する。クロップは断片の時点で適用済みなので、
        変換時には外す。
        """
        if not self.settings.effective_stream_copy:
            result = self._join_single_pass(ffmpeg, segments, destination,
                                            label, on_progress)
            if result is not None:
                return result

        gif = self.settings.is_gif
        segment_settings = replace(self.settings, video_preset=PRESET_ORIGINAL) \
            if gif else self.settings
        segment_ext = ".mp4" if gif else (os.path.splitext(destination)[1] or ".mp4")
        # 断片 n 個 + 連結 1 回 (+ GIF 変換 1 回)
        steps = len(segments) + 1 + (1 if gif else 0)
        temp_dir = tempfile.mkdtemp(prefix="split_join_")
        try:
            produced = [os.path.join(temp_dir, "seg_{:04d}{}".format(index, segment_ext))
                        for index in range(len(segments))]
            total_duration = sum(max(0.0, end - start) for _, start, end in segments)
            used = [""] * len(segments)     # 断片ごとの H.264 エンコーダー

            def cut_piece(index: int) -> Optional[FFmpegResult]:
                """index 番目の断片を作る。失敗・中断なら結果を返す。"""
                if self._cancel.is_set():
                    return FFmpegResult(returncode=-1, cancelled=True)
                path, start, end = segments[index]
                self._events.put(("item", {
                    "index": index, "total": steps, "filename": label,
                    "status": "part", "part": index + 1, "parts": len(segments),
                }))
                result = self._cut(ffmpeg, path, produced[index], start, end,
                                   segment_settings, label,
                                   self._sub_progress(on_progress, index, steps))
                used[index] = result.encoder
                if result.ok and self._written(produced[index]):
                    return None
                if result.cancelled or self._cancel.is_set():
                    return result
                return FFmpegResult(
                    returncode=result.returncode,
                    log=result.log or "{} 番目の区間を切り出せませんでした。".format(
                        index + 1))

            for index in range(len(segments)):
                failure = cut_piece(index)
                if failure is not None:
                    return failure

            # 途中でハードウェアから CPU に切り替わった場合は、先に作った断片も
            # CPU で作り直す。-c copy での連結は「全断片が同じ設定」が前提だが、
            # エンコーダーが違うと SPS/PPS や B フレームの有無 (VideoToolbox は
            # 無し、libx264 は有り) が食い違う。ffmpeg と macOS の再生では
            # 問題なかったものの、厳格なプレーヤーや機器で崩れないよう揃えておく。
            current = self._encoder.describe() if self._encoder is not None else ""
            for index in range(len(segments)):
                if used[index] and used[index] != current:
                    failure = cut_piece(index)
                    if failure is not None:
                        return failure

            self._events.put(("item", {
                "index": len(segments), "total": steps, "filename": label,
                "status": "merge",
            }))
            joined = os.path.join(temp_dir, "joined" + segment_ext) if gif \
                else destination
            list_file = os.path.join(temp_dir, "segments.txt")
            ffmpeg_tools.write_concat_list(list_file, produced)
            result = ffmpeg_tools.run_ffmpeg(
                ffmpeg_tools.build_concat_command(list_file, joined, ffmpeg),
                total_duration=total_duration,
                on_progress=self._sub_progress(on_progress, len(segments), steps),
                cancel_event=self._cancel)
            if result.ok and gif and not self._cancel.is_set():
                self._events.put(("item", {
                    "index": steps - 1, "total": steps, "filename": label,
                    "status": "convert",
                }))
                cmd = ffmpeg_tools.build_cut_command(
                    joined, destination, 0.0, total_duration,
                    settings=replace(self.settings, crop=None), ffmpeg=ffmpeg)
                result = ffmpeg_tools.run_ffmpeg(
                    cmd, total_duration=total_duration,
                    on_progress=self._sub_progress(on_progress, steps - 1, steps),
                    cancel_event=self._cancel)
            # 断片はすべて current で揃っている (無劣化コピーなら空)
            result.encoder = current if any(used) else ""
            return result
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def _join_single_pass(self, ffmpeg: str, segments: Sequence[Segment],
                          destination: str, label: str,
                          on_progress) -> Optional[FFmpegResult]:
        """再エンコードの結合を 1 回の ffmpeg で行う (build_join_command 参照)。

        使えない条件のとき、または失敗したときは None を返す。失敗時に
        区間ごとの方式でやり直せば、GPU → CPU の切り替えなど従来の
        安全策がそのまま効く。無劣化コピーは concat フィルタを通せない
        (デコードが必要) ので対象外。
        """
        infos = [self._probe(path) for path in {path for path, _, _ in segments}]
        streams = ffmpeg_tools.single_pass_streams(infos, self.settings)
        if streams is None:
            return None
        width, height = (infos[0].width, infos[0].height) if streams[0] else (1, 1)
        if len(segments) > ffmpeg_tools.join_input_limit(width, height):
            return None

        ext = os.path.splitext(destination)[1]
        encoder = self._video_encoder(ffmpeg) if self.settings.encodes_h264(ext) else None
        self._events.put(("item", {
            "index": 0, "total": 1, "filename": label,
            "status": "join", "parts": len(segments),
        }))
        cmd = ffmpeg_tools.build_join_command(
            segments, destination, self.settings, with_video=streams[0],
            with_audio=streams[1], ffmpeg=ffmpeg, video_encoder=encoder)
        result = ffmpeg_tools.run_ffmpeg(
            cmd, total_duration=sum(max(0.0, end - start) for _, start, end in segments),
            on_progress=on_progress, cancel_event=self._cancel)

        if result.cancelled or self._cancel.is_set() or result.hung:
            return result           # 無応答は区間ごとの方式でやり直しても同じなので打ち切る
        if result.ok and self._written(destination):
            result.encoder = encoder.describe() if encoder is not None else ""
            return result
        head = result.log.strip().splitlines()
        _log.warning("1 回での結合に失敗したため区間ごとに書き出します: %s",
                     head[0] if head else "code {}".format(result.returncode))
        self._cleanup(destination)
        return None

    def _probe(self, path: str) -> Optional[ffmpeg_tools.VideoInfo]:
        """書き出し中に同じファイルを何度も調べないよう結果を覚えておく。"""
        if path not in self._probed:
            self._probed[path] = ffmpeg_tools.probe(path)
        return self._probed[path]

    # ------------------------------------------------------------------
    def _progress_for(self, index: int, total: int) -> Callable[[float], None]:
        """項目 index の進捗を全体の進捗へ変換して流す。"""
        def on_progress(fraction: float) -> None:
            self._events.put(("progress", {
                "index": index, "total": total, "clip": fraction,
                "overall": (index + max(0.0, min(1.0, fraction))) / float(total),
            }))
        return on_progress

    @staticmethod
    def _sub_progress(on_progress, step: int, steps: int):
        """1 項目の中の step 番目として進捗を按分する。"""
        def report(fraction: float) -> None:
            on_progress((step + max(0.0, min(1.0, fraction))) / float(steps))
        return report

    @staticmethod
    def _written(path: str) -> bool:
        try:
            return os.path.isfile(path) and os.path.getsize(path) > 0
        except OSError:
            return False

    @staticmethod
    def _cleanup(path: str) -> None:
        """失敗/中断で残った中途半端なファイルを消す。"""
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError:
            pass
