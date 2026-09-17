"""長い処理の間だけ OS のスリープを止める。

* Windows: SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
  この指定は呼んだスレッドに結び付き、スレッドが終わると自動で消える。
  書き出しワーカーではなく、アプリが生きている間ずっと続く UI スレッドから
  start() / stop() を呼ぶこと。
* macOS: caffeinate -i -m -w <自分の PID>
  -w により、Split が強制終了されても caffeinate は自分で終わるので、
  スリープできないまま取り残されることがない (kill -9 で確認済み)。

どちらもシステムのスリープだけを止め、画面の消灯は止めない
(長い書き出しの間に画面が消えるのは構わないため)。ノート PC の蓋を
閉じたときのスリープは、OS の仕様上止められない。
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
from typing import Optional

_log = logging.getLogger("split.power")

# Windows の SetThreadExecutionState フラグ
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def backend_name(platform: str = sys.platform) -> str:
    """このOSで使うスリープ防止の手段 (使えなければ空文字)。"""
    if platform == "win32":
        return "SetThreadExecutionState"
    if platform == "darwin" and shutil.which("caffeinate"):
        return "caffeinate"
    return ""


class SleepInhibitor:
    """start() から stop() までスリープを止める。何度呼んでも安全。"""

    def __init__(self) -> None:
        self._active = False
        self._process: Optional[subprocess.Popen] = None
        self.backend = backend_name()

    @property
    def active(self) -> bool:
        return self._active

    def start(self, reason: str = "") -> bool:
        """スリープ防止を始める。できたら True (すでに有効でも True)。"""
        if self._active:
            return True
        try:
            if self.backend == "SetThreadExecutionState":
                self._active = self._set_windows_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
            elif self.backend == "caffeinate":
                self._active = self._start_caffeinate()
        except Exception as exc:        # 失敗しても書き出し自体は続ける
            _log.warning("スリープ防止を開始できません: %s", exc)
            self._active = False
        if self._active:
            _log.info("スリープ防止を開始 (%s): %s", self.backend, reason)
        return self._active

    def stop(self) -> None:
        """スリープ防止を解除する。"""
        if not self._active:
            return
        self._active = False
        try:
            if self.backend == "SetThreadExecutionState":
                self._set_windows_state(ES_CONTINUOUS)
            elif self.backend == "caffeinate":
                self._stop_caffeinate()
        except Exception as exc:
            _log.warning("スリープ防止の解除に失敗しました: %s", exc)
        _log.info("スリープ防止を解除 (%s)", self.backend)

    # ------------------------------------------------------------------
    @staticmethod
    def _set_windows_state(flags: int) -> bool:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        kernel32.SetThreadExecutionState.argtypes = [ctypes.c_uint]
        kernel32.SetThreadExecutionState.restype = ctypes.c_uint
        # 戻り値は直前の状態。0 なら失敗
        return kernel32.SetThreadExecutionState(flags) != 0

    def _start_caffeinate(self) -> bool:
        from .ffmpeg_tools import popen_hidden

        # -i: アイドルによるシステムスリープ / -m: ディスクのアイドルスリープ
        self._process = popen_hidden(
            ["caffeinate", "-i", "-m", "-w", str(os.getpid())],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return self._process.poll() is None

    def _stop_caffeinate(self) -> None:
        process, self._process = self._process, None
        if process is None or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)
