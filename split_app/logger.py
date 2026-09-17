"""ログとクラッシュレポート。

* setup_logging(): split.log (上限つきで世代交代) と、直近のログを覚えておく
  メモリ上のバッファを用意する。クラッシュレポートに「直前に何をしていたか」を
  添えるため。
* install_crash_handlers(): 捕まえられなかった例外を crash_report.log に記録する。
    - sys.excepthook ………… メインスレッドから抜けてきた例外 (続行できない)
    - threading.excepthook … ワーカースレッドで起きた例外
    - faulthandler ………… Python ごと落ちる致命的なエラー (セグメンテーション違反など)。
      ダイアログは出せないが、落ちた場所のスタックが残る
  Tk のイベント処理中の例外は Tk がこのフックを通さないので、SplitApp の
  report_callback_exception から report_exception() を呼ぶ。
* UI (ダイアログ) はここでは作らない。スレッドで起きた例外は pop_pending_crash() で
  UI スレッドが受け取って表示する (Tk はメインスレッドからしか触れないため)。

同じ場所で繰り返し起きる例外 (定期処理の中など) は、最初の 1 回だけ全文を書き、
以後は回数だけを数える。ログとダイアログが溢れないようにするため。
"""

from __future__ import annotations

import collections
import faulthandler
import logging
import logging.handlers
import os
import platform
import queue
import sys
import threading
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from .config import APP_NAME, APP_VERSION, config_dir, is_frozen

_log = logging.getLogger("split.crash")

LOG_MAX_BYTES = 1024 * 1024          # split.log 1 本の上限
LOG_BACKUPS = 3                      # split.log.1 〜 .3 まで残す
CRASH_MAX_BYTES = 1024 * 1024        # crash_report.log がこれを超えたら .old に回す
RECENT_LOG_LINES = 40                # レポートに添える直近のログ
REPEAT_LOG_INTERVAL = 60.0           # 繰り返す例外をログに書く間隔 (秒)

_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"


def crash_report_path() -> Path:
    return config_dir() / "crash_report.log"


# ---------------------------------------------------------------------------
# ログ
# ---------------------------------------------------------------------------
class _RecentRecords(logging.Handler):
    """直近のログ行をメモリに覚えておく (クラッシュレポートに添える)。"""

    def __init__(self, capacity: int = RECENT_LOG_LINES) -> None:
        super().__init__(level=logging.INFO)
        self.lines: "collections.deque[str]" = collections.deque(maxlen=capacity)
        self.setFormatter(logging.Formatter(_FORMAT))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.lines.append(self.format(record))
        except Exception:
            pass


_recent = _RecentRecords()


def setup_logging(log_file: Path) -> None:
    """split.log への記録を始める (1MB × 4 世代で頭打ち)。"""
    handlers: list = [_recent]
    try:
        handlers.append(logging.handlers.RotatingFileHandler(
            str(log_file), maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS,
            encoding="utf-8"))
    except OSError:
        pass                 # ログが書けなくてもアプリは動かす
    logging.basicConfig(level=logging.INFO, format=_FORMAT, handlers=handlers)


# ---------------------------------------------------------------------------
# クラッシュレポート
# ---------------------------------------------------------------------------
@dataclass
class CrashInfo:
    """UI に渡す 1 件分の情報。"""

    where: str              # どこで起きたか (UI 表示用)
    summary: str            # 例外の種類とメッセージ (1 行)
    report_path: Optional[Path]
    fatal: bool             # 続行できない (アプリを終える) 例外か
    first: bool             # このセッションで初めて起きた例外か
    count: int              # 同じ例外が起きた回数


_lock = threading.Lock()
_seen: dict = {}            # 例外の出所 -> [回数, 最後にログへ書いた時刻]
_pending: "queue.Queue[CrashInfo]" = queue.Queue()
_fault_file = None          # faulthandler が書き込むファイル (開いたままにする必要がある)
_installed = False


def _signature(exc_type, tb) -> tuple:
    """同じ例外かを見分けるキー (型と、発生源に近い 3 フレームの位置)。"""
    frames = traceback.extract_tb(tb)[-3:] if tb is not None else []
    return (getattr(exc_type, "__name__", str(exc_type)),
            tuple((os.path.basename(f.filename), f.lineno) for f in frames))


def _summary(exc_type, exc) -> str:
    name = getattr(exc_type, "__name__", str(exc_type))
    message = str(exc).strip().splitlines()
    text = "{}: {}".format(name, message[0]) if message else name
    return text if len(text) <= 300 else text[:297] + "..."


def _environment() -> str:
    try:
        import tkinter

        tk_version = str(tkinter.TkVersion)
    except Exception:
        tk_version = "-"
    return "\n".join([
        "アプリ     : {} {} ({})".format(APP_NAME, APP_VERSION,
                                          "パッケージ版" if is_frozen() else "スクリプト版"),
        "OS         : {} ({})".format(platform.platform(), platform.machine()),
        "Python     : {}".format(sys.version.split()[0]),
        "Tk         : {}".format(tk_version),
        "スレッド   : {}".format(threading.current_thread().name),
    ])


def _rotate(path: Path) -> None:
    try:
        if path.stat().st_size > CRASH_MAX_BYTES:
            os.replace(str(path), str(path.with_name(path.stem + ".old" + path.suffix)))
    except OSError:
        pass


def report_exception(exc_type, exc, tb, where: str, fatal: bool = False,
                     path: Optional[Path] = None) -> CrashInfo:
    """例外をクラッシュレポートに書き、UI へ渡す情報を返す。

    ここ自体で例外を出さないこと (例外処理の中で呼ばれるため)。
    """
    signature = _signature(exc_type, tb)
    now = time.monotonic()
    with _lock:
        entry = _seen.setdefault(signature, [0, 0.0])
        entry[0] += 1
        count, first = entry[0], entry[0] == 1
        log_now = first or now - entry[1] >= REPEAT_LOG_INTERVAL
        if log_now:
            entry[1] = now

    summary = _summary(exc_type, exc)
    report_path = path or _safe_crash_path()
    if first:
        _write_report(report_path, exc_type, exc, tb, where, fatal)
        _log.error("予期しない例外 (%s): %s", where, summary,
                   exc_info=(exc_type, exc, tb))
    elif log_now:
        _log.error("同じ例外が繰り返し発生しています (%d 回目, %s): %s", count, where, summary)
    return CrashInfo(where=where, summary=summary, report_path=report_path,
                     fatal=fatal, first=first, count=count)


def _safe_crash_path() -> Optional[Path]:
    try:
        return crash_report_path()
    except Exception:
        return None


def _write_report(path: Optional[Path], exc_type, exc, tb, where: str, fatal: bool) -> None:
    if path is None:
        return
    try:
        detail = "".join(traceback.format_exception(exc_type, exc, tb))
    except Exception:
        detail = "{!r}\n".format(exc)
    lines = [
        "=" * 72,
        "{} クラッシュレポート  {}".format(APP_NAME, time.strftime("%Y-%m-%d %H:%M:%S")),
        "=" * 72,
        "発生場所   : {}{}".format(where, "（続行できないため終了）" if fatal else ""),
        _environment(),
        "",
        "--- 例外 -------------------------------------------------------------",
        detail.rstrip(),
        "",
        "--- 直前のログ ({} 行) -------------------------------------------".format(
            len(_recent.lines)),
    ]
    lines += list(_recent.lines) or ["(なし)"]
    lines.append("")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if _fault_file is None:
            _rotate(path)       # faulthandler が開いている間は動かさない (Windows で失敗する)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------------------
# フック
# ---------------------------------------------------------------------------
def install_crash_handlers(show_fatal: Optional[Callable[["CrashInfo"], None]] = None) -> None:
    """未捕獲の例外と致命的なエラーを記録するフックを入れる (何度呼んでもよい)。

    show_fatal はメインスレッドから例外が抜けてきたときに呼ばれる。その時点では
    UI のイベントループが既に終わっているので、呼び出し側で単独のダイアログを出す。
    """
    global _installed, _fault_file
    if _installed:
        return
    _installed = True

    previous_hook = sys.excepthook

    def main_hook(exc_type, exc, tb):
        if issubclass(exc_type, KeyboardInterrupt):
            previous_hook(exc_type, exc, tb)
            return
        info = report_exception(exc_type, exc, tb, "メインスレッド", fatal=True)
        previous_hook(exc_type, exc, tb)       # 端末から起動したときは従来どおり表示する
        if show_fatal is not None:
            try:
                show_fatal(info)
            except Exception:
                pass

    def thread_hook(args):
        if args.exc_type is SystemExit:
            return
        name = args.thread.name if args.thread is not None else "?"
        info = report_exception(args.exc_type, args.exc_value, args.exc_traceback,
                                "スレッド {}".format(name))
        _pending.put(info)

    sys.excepthook = main_hook
    threading.excepthook = thread_hook

    # Python ごと落ちる場合 (ネイティブ拡張の不具合など) も、どこで落ちたかを残す
    try:
        path = crash_report_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        _rotate(path)
        _fault_file = open(path, "a", encoding="utf-8")
        faulthandler.enable(file=_fault_file, all_threads=True)
    except Exception:
        _fault_file = None


def pop_pending_crash() -> Optional[CrashInfo]:
    """スレッドなどで記録された例外を 1 件取り出す (UI スレッドから呼ぶ)。"""
    try:
        return _pending.get_nowait()
    except queue.Empty:
        return None


def recent_log_lines() -> list:
    return list(_recent.lines)
