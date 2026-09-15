"""音声プレビュー。

ffmpeg から PCM (s16le / 44.1kHz / ステレオ) をストリーミングで受け取り、
miniaudio の PlaybackDevice へ流し込む。

一時 WAV に書き出す方式ではなくストリーミングにしている理由:

* 長尺動画でもメモリ・ディスクを消費しない
  (44.1kHz ステレオ 16bit は 1 時間で約 600MB になる)
* シークは ffmpeg を張り直すだけで済み、映像側のフォールバックデコーダと
  同じ構造にできる
* 一時ファイルの後始末が不要で、パッケージ化後も挙動が変わらない

miniaudio が入っていない場合や音声トラックが無い場合は available が False に
なるだけで、映像のプレビューには影響しない。
"""

from __future__ import annotations

import queue
import subprocess
import threading
import time
from typing import Optional

import numpy as np

from . import ffmpeg_tools
from .config import AUDIO_FALLBACK_RATES

try:  # 音声は任意機能。無くてもアプリは動く。
    import miniaudio
except Exception:  # pragma: no cover - 環境依存
    miniaudio = None

SAMPLE_RATE = 48000                  # 既定 (動画に合わせて動的に変わる)
CHANNELS = 2
SAMPLE_WIDTH = 2                     # SIGNED16
FRAME_BYTES = CHANNELS * SAMPLE_WIDTH
BUFFER_MSEC = 80                     # 出力デバイスのバッファ (小さいほど低遅延)
CHUNK_BYTES = 8192                   # ffmpeg から一度に読むバイト数
QUEUE_CHUNKS = 64                    # 先読みするチャンク数

# 受け付けるサンプリングレートの範囲 (これを外れた値は既定値に落とす)
MIN_RATE, MAX_RATE = 8000, 192000


class AudioTrack:
    """動画の音声をデコードしながら再生する。

    位置の管理は「デバイスへ渡したフレーム数」を基準にしており、
    再生エンジンはこれを同期用のクロックとして使う。
    """

    def __init__(self) -> None:
        self.available = False
        self.status = "未初期化"

        # 実際に使用しているフォーマット (動画に合わせて決まる)
        self.sample_rate = SAMPLE_RATE
        self.channels = CHANNELS
        self.frame_bytes = CHANNELS * SAMPLE_WIDTH
        self.device_name = ""
        self.underruns = 0            # データが間に合わず無音で埋めた回数
        self._desired = (SAMPLE_RATE, CHANNELS)
        self._format_ready = False

        self._path: Optional[str] = None
        self._device = None
        self._device_running = False
        self._generator = None

        self._proc = None
        self._reader: Optional[threading.Thread] = None
        self._reader_stop = threading.Event()
        self._chunks: "queue.Queue[bytes]" = queue.Queue(maxsize=QUEUE_CHUNKS)
        self._residue = b""

        self._segment_start = 0.0     # 現在のストリームの開始位置 (秒)
        self._delivered = 0           # デバイスへ渡したフレーム数
        # 音声クロックの基準点 (位置, その時刻)。デバイスのコールバックは
        # 80ms ごとにしか来ないため、問い合わせ時は実時間で補間して返す。
        self._clock_anchor = None
        self._pending_seek: Optional[float] = 0.0
        self._playing = False
        self._volume = 1.0
        self._muted = False
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # 準備 / 破棄
    # ------------------------------------------------------------------
    def open(self, path: str, has_audio: bool = True,
             sample_rate: int = 0, channels: int = 0) -> bool:
        """動画を音声ソースとして開く。成功すれば True。

        sample_rate / channels に動画の音声トラックの値を渡すと、その形式で
        デバイスを開く。開けなかった場合は 48000Hz / 44100Hz ステレオへ
        自動的に落として (ffmpeg 側でリサンプルして) 再生を続ける。
        """
        self.close()
        self._path = path
        self._segment_start = 0.0
        self._delivered = 0
        self._pending_seek = 0.0
        self.underruns = 0
        self._format_ready = False

        # 動画の音声形式を希望値にする (異常値は既定へ)
        rate = int(sample_rate or 0)
        if not (MIN_RATE <= rate <= MAX_RATE):
            rate = SAMPLE_RATE
        count = int(channels or 0)
        # 3ch 以上はデバイスを開けないことがあるのでステレオへ落とす
        count = count if count in (1, 2) else CHANNELS
        self._desired = (rate, count)
        self._apply_format(rate, count)

        if miniaudio is None:
            self.available = False
            self.status = "miniaudio 未導入のため音声は再生されません"
            return False
        if not has_audio:
            self.available = False
            self.status = "この動画には音声トラックがありません"
            return False
        if not ffmpeg_tools.find_ffmpeg():
            self.available = False
            self.status = "ffmpeg が無いため音声は再生されません"
            return False

        self.available = True
        self.status = "音声あり"
        return True

    def _apply_format(self, rate: int, channels: int) -> None:
        self.sample_rate = rate
        self.channels = channels
        self.frame_bytes = channels * SAMPLE_WIDTH

    def _format_candidates(self):
        """デバイスを開くときに試す (レート, チャンネル数) の順序。"""
        seen = []
        wanted_rate, wanted_ch = self._desired
        for rate in (wanted_rate,) + AUDIO_FALLBACK_RATES:
            for channels in (wanted_ch, CHANNELS):
                pair = (rate, channels)
                if pair not in seen:
                    seen.append(pair)
        return seen

    def close(self) -> None:
        with self._lock:
            self._playing = False
            self._stop_device()
            self._stop_stream()
            if self._device is not None:
                try:
                    self._device.close()
                except Exception:
                    pass
            self._device = None
            self._generator = None
            self._path = None
            self.available = False

    # ------------------------------------------------------------------
    # 状態
    # ------------------------------------------------------------------
    @property
    def is_playing(self) -> bool:
        return self._playing and self._device_running

    @property
    def position(self) -> Optional[float]:
        """実際に耳に届いている位置の推定値 (秒)。

        デバイスのコールバックは 80ms ごとにしか来ないため、渡したフレーム数
        だけで位置を出すと 80ms 刻みの階段状になる。そのままでは映像側が
        「一気に 80ms 遅れた」と判断してフレームをまとめて捨ててしまうので、
        直近のコールバックを基準に実時間で補間して滑らかな値を返す。

        再生していないときは None を返し、呼び出し側は実時間へ切り替える。
        """
        if not self.is_playing:
            return None
        anchor = self._clock_anchor      # タプルごと読むので不整合が起きない
        if anchor is None:
            return self._segment_start
        base, wall = anchor
        return max(self._segment_start, base + (time.perf_counter() - wall))

    @property
    def volume(self) -> float:
        return self._volume

    @property
    def muted(self) -> bool:
        return self._muted

    def set_volume(self, value: float) -> None:
        self._volume = max(0.0, min(1.5, float(value)))

    def set_muted(self, muted: bool) -> None:
        self._muted = bool(muted)

    # ------------------------------------------------------------------
    # 操作
    # ------------------------------------------------------------------
    def play(self) -> None:
        """再生を開始/再開する。必要ならこのタイミングで ffmpeg を起動する。"""
        if not self.available:
            return
        with self._lock:
            # ffmpeg の出力形式をデバイスに合わせるため、先に確定させる
            if not self.ensure_device():
                return
            if self._pending_seek is not None:
                start = self._pending_seek
                self._pending_seek = None
                self._start_stream(start)
            elif self._proc is None:
                self._start_stream(self._segment_start
                                   + self._delivered / float(self.sample_rate))
            self._playing = True
            self._start_device()

    def pause(self) -> None:
        """一時停止。ffmpeg は残したままにして再開を速くする。"""
        with self._lock:
            self._playing = False
            self._stop_device()

    def seek(self, seconds: float) -> None:
        """再生位置を移動する。

        停止中は位置を覚えておくだけで ffmpeg は起動しない
        (タイムラインのドラッグ中に何度も呼ばれても負荷が増えない)。
        """
        if not self.available:
            return
        with self._lock:
            seconds = max(0.0, float(seconds))
            was_playing = self._playing
            self._stop_device()
            self._stop_stream()
            self._segment_start = seconds
            self._delivered = 0
            self._clock_anchor = None
            if was_playing:
                self._start_stream(seconds)
                self._playing = True
                self._start_device()
            else:
                self._pending_seek = seconds

    # ------------------------------------------------------------------
    # ffmpeg ストリーム
    # ------------------------------------------------------------------
    def _start_stream(self, start: float) -> None:
        self._stop_stream()
        ffmpeg = ffmpeg_tools.find_ffmpeg()
        if not ffmpeg or not self._path:
            self.available = False
            return

        cmd = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
            "-ss", "{:.3f}".format(max(0.0, start)), "-i", self._path,
            "-vn", "-sn", "-dn",
            "-f", "s16le", "-acodec", "pcm_s16le",
            "-ar", str(self.sample_rate), "-ac", str(self.channels),
            "pipe:1",
        ]
        try:
            self._proc = ffmpeg_tools.popen_hidden(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError:
            self._proc = None
            self.available = False
            self.status = "音声のデコードを開始できませんでした"
            return

        self._segment_start = max(0.0, start)
        self._delivered = 0
        self._clock_anchor = None
        self._residue = b""
        self._drain_queue()
        self._reader_stop = threading.Event()
        self._reader = threading.Thread(
            target=self._read_loop, args=(self._proc, self._reader_stop),
            name="split-audio-reader", daemon=True)
        self._reader.start()

    def _stop_stream(self) -> None:
        self._reader_stop.set()
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                if proc.stdout:
                    proc.stdout.close()
            except OSError:
                pass
            ffmpeg_tools.terminate_process(proc)
        reader, self._reader = self._reader, None
        if reader is not None and reader.is_alive():
            reader.join(timeout=1.0)
        self._drain_queue()
        self._residue = b""

    def _read_loop(self, proc, stop: threading.Event) -> None:
        """ffmpeg の出力を読み続けてキューに積む。"""
        stream = proc.stdout
        if stream is None:
            return
        got_any = False
        try:
            while not stop.is_set():
                data = stream.read(CHUNK_BYTES)
                if not data:
                    break
                got_any = True
                while not stop.is_set():
                    try:
                        self._chunks.put(data, timeout=0.2)
                        break
                    except queue.Full:
                        continue
        except (OSError, ValueError):
            pass
        if not got_any and not stop.is_set():
            # 音声トラックが無い / デコードできない
            self.available = False
            self.status = "音声を取得できませんでした"

    def _drain_queue(self) -> None:
        while True:
            try:
                self._chunks.get_nowait()
            except queue.Empty:
                return

    # ------------------------------------------------------------------
    # miniaudio デバイス
    # ------------------------------------------------------------------
    def ensure_device(self) -> bool:
        """出力デバイスを用意する (フォーマットはここで確定する)。

        動画の形式で開けなければ 48000Hz / 44100Hz ステレオへ順に落とす。
        ここで決まったフォーマットで ffmpeg にも出力させるので、
        二重のリサンプルは起きない。
        """
        if miniaudio is None:
            self.available = False
            self.status = "miniaudio 未導入のため音声は再生されません"
            return False
        if self._device is not None:
            return True

        errors = []
        for rate, channels in self._format_candidates():
            try:
                device = miniaudio.PlaybackDevice(
                    output_format=miniaudio.SampleFormat.SIGNED16,
                    nchannels=channels,
                    sample_rate=rate,
                    buffersize_msec=BUFFER_MSEC,
                )
            except Exception as exc:
                errors.append("{}Hz/{}ch: {}".format(rate, channels, exc))
                continue

            self._device = device
            self._apply_format(rate, channels)
            self._format_ready = True
            self.device_name = self._describe_device()
            wanted = self._desired
            if (rate, channels) != wanted:
                self.status = "音声 {}Hz {}ch（{}Hz {}ch へ変換して再生）".format(
                    wanted[0], wanted[1], rate, channels)
            else:
                self.status = "音声 {}Hz {}ch".format(rate, channels)
            return True

        self.available = False
        self.status = "音声デバイスを開けませんでした: {}".format(
            " / ".join(errors[:2]) if errors else "利用可能な出力先がありません")
        return False

    @staticmethod
    def _describe_device() -> str:
        """既定の出力デバイス名 (診断表示用)。"""
        if miniaudio is None:
            return ""
        try:
            playbacks = miniaudio.Devices().get_playbacks()
            return playbacks[0]["name"] if playbacks else ""
        except Exception:
            return ""

    def _start_device(self) -> None:
        if self._device_running:
            return
        if not self.ensure_device():
            return
        try:
            if self._generator is None:
                self._generator = self._stream_generator()
                next(self._generator)  # ジェネレータを開始位置まで進める
            self._device.start(self._generator)
            self._device_running = True
        except Exception as exc:  # 音声デバイスが無い環境でも落とさない
            self.available = False
            self.status = "音声デバイスを開始できませんでした: {}".format(exc)
            self._device_running = False

    def _stop_device(self) -> None:
        if self._device is not None and self._device_running:
            try:
                self._device.stop()
            except Exception:
                pass
        self._device_running = False

    def _stream_generator(self):
        """miniaudio のコールバック用ジェネレータ。

        required_frames を受け取り、そのフレーム数ぶんの PCM を返す。
        データが足りないときは無音で埋めて途切れを防ぐ。
        """
        required_frames = yield b""
        while True:
            want = int(required_frames) * self.frame_bytes
            data = self._take(want)
            if self._muted or self._volume != 1.0:
                data = self._apply_gain(data)
            self._delivered += len(data) // self.frame_bytes
            # 渡した時点ではまだ鳴っていないので、バッファぶん戻した位置を
            # 基準点として記録する (以降は実時間で補間される)
            self._clock_anchor = (
                self._segment_start + self._delivered / float(self.sample_rate)
                - BUFFER_MSEC / 1000.0,
                time.perf_counter(),
            )
            required_frames = yield data

    def _take(self, want: int) -> bytes:
        """再生に必要なバイト数を取り出す (不足分は無音で埋める)。"""
        buf = self._residue
        while len(buf) < want:
            try:
                buf += self._chunks.get_nowait()
            except queue.Empty:
                break
        if len(buf) < want:
            # データが間に合わなかった。無音で埋めてデバイスを止めない
            # (ここで短いデータを返すと miniaudio 側が停止してしまう)。
            self.underruns += 1
            buf += b"\x00" * (want - len(buf))
        self._residue = buf[want:]
        return buf[:want]

    def _apply_gain(self, data: bytes) -> bytes:
        if self._muted:
            return b"\x00" * len(data)
        try:
            samples = np.frombuffer(data, dtype="<i2").astype(np.float32)
            samples *= self._volume
            np.clip(samples, -32768, 32767, out=samples)
            return samples.astype("<i2").tobytes()
        except ValueError:
            return data


def audio_backend_name() -> str:
    """診断用: 利用可能な音声バックエンド名。"""
    if miniaudio is None:
        return ""
    return "miniaudio {}".format(getattr(miniaudio, "__version__", "?"))
