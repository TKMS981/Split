"""外部プロセス (ffmpeg など) の死活監視。

監視対象ごとに「生きている合図」(beat) を受け取る。合図は、書き出しなら
進捗の値が進んだとき、パイプ読み取りならデータが届いたときに送る。

合図が timeout 秒途絶えても、すぐには止めない。そのプロセスの CPU 時間を
CPU_WINDOW 秒あけて 2 回測り、増えていなければ「固まった」とみなして
強制終了する。出力が無くても CPU を使っている ffmpeg は処理中だからだ
(GIF のパレット生成は、全フレームを読み終えるまで 1 枚も出力しない)。
逆に、停止した・ネットワークドライブの読み取りで止まった ffmpeg は CPU を
使わないので確実に見分けられる。

止めるのは監視スレッドの側なので、読み取りでブロックしているスレッドにも
EOF が届いて戻ってくる。UI がいつまでも待たされることがなくなる。

監視は 1 本のスレッドでまとめて行う (プレビューはシークのたびに ffmpeg を
起動し直すので、そのたびにスレッドを作らないため)。
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import subprocess
import sys
import threading
import time
from typing import Callable, Optional

_log = logging.getLogger("split.watchdog")

POLL_INTERVAL = 0.1     # 監視の間隔 (中止の反映もこの間隔で行う)
CPU_WINDOW = 5.0        # 合図が途絶えてから CPU 時間の増加を見る時間
CPU_EPSILON = 0.02      # これ以下の増加は「使っていない」とみなす (秒)
KILL_GRACE = 2.0        # 中止時に terminate してから kill へ切り替えるまで


def process_cpu_seconds(pid: int) -> Optional[float]:
    """プロセスが使った CPU 時間 (ユーザー + システム、秒)。取れなければ None。"""
    try:
        if sys.platform.startswith("linux"):
            with open("/proc/{}/stat".format(pid), "rb") as handle:
                fields = handle.read().rsplit(b")", 1)[1].split()
            # ")" の後ろは state から始まる。utime / stime は 14 / 15 番目の項目
            ticks = int(fields[11]) + int(fields[12])
            return ticks / float(os.sysconf("SC_CLK_TCK"))
        if sys.platform == "darwin":
            completed = subprocess.run(["ps", "-o", "cputime=", "-p", str(pid)],
                                       stdin=subprocess.DEVNULL, capture_output=True,
                                       text=True, timeout=3)
            return _parse_cputime(completed.stdout.strip())
        if sys.platform == "win32":
            return _windows_cpu_seconds(pid)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None
    return None


_CPUTIME_RE = re.compile(r"^(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+(?:\.\d+)?)$")


def _parse_cputime(text: str) -> Optional[float]:
    """ps の cputime ("0:01.23" / "1:02:03.45" / "2-01:02:03") を秒にする。"""
    match = _CPUTIME_RE.match(text)
    if not match:
        return None
    days, hours, minutes, seconds = match.groups()
    return (int(days or 0) * 86400 + int(hours or 0) * 3600
            + int(minutes) * 60 + float(seconds))


def _windows_cpu_seconds(pid: int) -> Optional[float]:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.restype = wintypes.HANDLE
    handle = kernel32.OpenProcess(0x1000, False, pid)    # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        creation, exit_, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if not kernel32.GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(exit_),
                                        ctypes.byref(kernel), ctypes.byref(user)):
            return None

        def seconds(value) -> float:     # FILETIME は 100 ナノ秒単位
            return ((value.dwHighDateTime << 32) | value.dwLowDateTime) / 1e7

        return seconds(kernel) + seconds(user)
    finally:
        kernel32.CloseHandle(handle)


class Watch:
    """1 つのプロセスの監視。watch() で作る。"""

    def __init__(self, monitor: "_Monitor", process: subprocess.Popen, name: str,
                 timeout: float, cancel_event: Optional[threading.Event],
                 armed: bool, on_hang: Optional[Callable[["Watch"], None]]) -> None:
        self._monitor = monitor
        self.process = process
        self.name = name
        self.timeout = timeout
        self.cancel_event = cancel_event
        self.on_hang = on_hang
        self.hung = False           # 無応答で止めた
        self.cancelled = False      # 中止要求で止めた
        self._armed = armed
        self._last_beat = time.monotonic()
        self._cpu_mark: Optional[tuple] = None
        self._terminated_at: Optional[float] = None

    # ------------------------------------------------------------------
    def beat(self) -> None:
        """生きている合図 (進捗が進んだ / データが届いた)。"""
        self._last_beat = time.monotonic()
        self._cpu_mark = None

    def arm(self) -> None:
        """合図を待ち始める (ここから timeout を数える)。"""
        self.beat()
        self._armed = True

    def disarm(self) -> None:
        """合図が来ないのが正常な間は監視を休む (一時停止中のデコーダーなど)。"""
        self._armed = False
        self._cpu_mark = None

    @contextlib.contextmanager
    def armed(self):
        """with の中だけ監視する (パイプからの 1 回の読み取りを囲む)。"""
        self.arm()
        try:
            yield self
        finally:
            self.disarm()

    def close(self) -> None:
        """監視をやめる (プロセスには何もしない)。"""
        self._monitor.remove(self)

    # ------------------------------------------------------------------
    def _check(self, now: float) -> bool:
        """監視スレッドから呼ばれる。監視を続けるなら True。"""
        process = self.process
        if process.poll() is not None:
            return False

        if self.cancel_event is not None and self.cancel_event.is_set():
            if self._terminated_at is None:
                self.cancelled = True
                self._terminated_at = now
                _terminate(process)
            elif now - self._terminated_at >= KILL_GRACE:
                _kill(process)
            return True

        if not self._armed or now - self._last_beat < self.timeout:
            return True

        # 合図が途絶えた。CPU を使っているかで、処理中か固まったかを見分ける
        if self._cpu_mark is None:
            self._cpu_mark = (now, process_cpu_seconds(process.pid))
            return True
        marked_at, marked_cpu = self._cpu_mark
        if now - marked_at < CPU_WINDOW:
            return True
        cpu = process_cpu_seconds(process.pid)
        if cpu is not None and marked_cpu is not None and cpu - marked_cpu > CPU_EPSILON:
            self.beat()             # 出力は無いが計算している: 処理中とみなす
            return True

        self.hung = True
        silent = now - self._last_beat
        _log.warning("%s が %.0f 秒応答せず CPU も使っていないため強制終了します (pid %s)",
                     self.name, silent, process.pid)
        _kill(process)
        if self.on_hang is not None:
            try:
                self.on_hang(self)
            except Exception:
                _log.exception("on_hang の処理に失敗しました")
        return False


class _Monitor:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._watches: set = set()
        self._thread: Optional[threading.Thread] = None

    def add(self, watch: Watch) -> None:
        with self._lock:
            self._watches.add(watch)
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="split-watchdog",
                                                daemon=True)
                self._thread.start()

    def remove(self, watch: Watch) -> None:
        with self._lock:
            self._watches.discard(watch)

    def active(self) -> int:
        with self._lock:
            return len(self._watches)

    def _run(self) -> None:
        while True:
            with self._lock:
                watches = list(self._watches)
                if not watches:
                    self._thread = None
                    return
            now = time.monotonic()
            for watch in watches:
                try:
                    keep = watch._check(now)
                except Exception:
                    _log.exception("プロセスの監視中にエラーが発生しました")
                    keep = False
                if not keep:
                    self.remove(watch)
            time.sleep(POLL_INTERVAL)


_monitor = _Monitor()


def watch(process: subprocess.Popen, name: str, timeout: float,
          cancel_event: Optional[threading.Event] = None, armed: bool = True,
          on_hang: Optional[Callable[[Watch], None]] = None) -> Watch:
    """プロセスの監視を始める。終わったら close() すること。

    armed=False で始めると、arm() / armed() を呼ぶまで無応答の判定をしない
    (中止要求だけは常に反映する)。
    """
    handle = Watch(_monitor, process, name, timeout, cancel_event, armed, on_hang)
    _monitor.add(handle)
    return handle


def active_watches() -> int:
    """監視中のプロセス数 (テスト・診断用)。"""
    return _monitor.active()


def _terminate(process: subprocess.Popen) -> None:
    try:
        process.terminate()
    except OSError:
        pass


def _kill(process: subprocess.Popen) -> None:
    # 固まったプロセスは SIGTERM を処理できない (停止中なら保留される) ので、いきなり kill する
    try:
        process.kill()
    except OSError:
        pass
