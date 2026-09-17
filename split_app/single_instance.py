"""アプリの二重起動を防ぐ。

1 つ目のプロセスは設定フォルダのロックファイルを OS のファイルロックで
押さえ、127.0.0.1 の空きポートで待ち受ける。2 つ目のプロセスはロックを
取れないので、そのポートへ「前面に出して」と頼んでから終了する。

* ファイルロックはプロセスが落ちると OS が外すので、異常終了しても次の
  起動を妨げない (PID ファイルの生死判定のような後始末が要らない)。
* 待ち受けポートと合言葉 (token) は別ファイルに置く。Windows のバイト
  範囲ロックは他プロセスからの読み取りも拒むため、ロックファイル自体には
  書けない。合言葉は、同じ PC の別プログラムから勝手に操作されないため。
* Windows では、裏にいるプロセスは自分から前面に出られない
  (SetForegroundWindow の制限)。起動操作を受けた 2 つ目のプロセスが
  AllowSetForegroundWindow で 1 つ目に許可を渡してから依頼する。

開発時などに複数起動したいときは SPLIT_MULTI_INSTANCE=1 を設定する。
"""

from __future__ import annotations

import errno
import hmac
import json
import logging
import os
import queue
import secrets
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from .config import APP_SLUG, config_dir

_log = logging.getLogger("split.instance")

# 「他のプロセスが持っている」ことを表す errno。これ以外 (ネットワーク
# ドライブで flock が使えない等) は、起動を止めないよう 1 つ目として扱う。
_LOCKED_ERRNOS = {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK,
                  getattr(errno, "EDEADLK", -1), getattr(errno, "EDEADLOCK", -1)}

_MAX_MESSAGE = 64 * 1024


def multi_instance_allowed() -> bool:
    return os.environ.get("SPLIT_MULTI_INSTANCE", "").strip() not in ("", "0")


class SingleInstance:
    """二重起動の判定と、既存プロセスへの呼び出し。

        instance = SingleInstance()
        if not instance.acquire():
            instance.notify_existing()   # 既存ウィンドウを前面へ
            return
        instance.serve()                 # 以降の起動を受け付ける
        ...
        message = instance.poll()        # UI スレッドから定期的に見る
    """

    def __init__(self, directory: Optional[Path] = None, name: str = APP_SLUG) -> None:
        self.directory = Path(directory) if directory else config_dir()
        self.lock_path = self.directory / "{}.lock".format(name)
        self.info_path = self.directory / "{}.instance.json".format(name)
        self._lock_fd: Optional[int] = None
        self._server: Optional[socket.socket] = None
        self._token = ""
        self._messages: "queue.Queue[dict]" = queue.Queue()
        self.primary = False

    # ------------------------------------------------------------------
    # 1 つ目のプロセス側
    # ------------------------------------------------------------------
    def acquire(self) -> bool:
        """ロックを取る。取れたら (= 1 つ目なら) True。"""
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self.lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            _log.warning("ロックファイルを開けないため二重起動の確認を省きます: %s", exc)
            self.primary = True
            return True

        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in _LOCKED_ERRNOS:
                return False
            _log.warning("ファイルロックが使えないため二重起動の確認を省きます: %s", exc)
            self.primary = True
            return True

        self._lock_fd = fd
        self.primary = True
        return True

    def serve(self) -> bool:
        """2 つ目以降の起動からの依頼を待ち受ける (別スレッド)。"""
        try:
            server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            server.bind(("127.0.0.1", 0))
            server.listen(4)
        except OSError as exc:
            _log.warning("二重起動の待ち受けを開始できません: %s", exc)
            return False

        self._server = server
        self._token = secrets.token_hex(16)
        info = {"pid": os.getpid(), "port": server.getsockname()[1], "token": self._token}
        try:
            temp = self.info_path.with_suffix(".tmp")
            with open(temp, "w", encoding="utf-8") as handle:
                json.dump(info, handle)
            if os.name != "nt":
                os.chmod(temp, 0o600)
            os.replace(temp, self.info_path)
        except OSError as exc:
            _log.warning("起動情報を書き込めません: %s", exc)

        threading.Thread(target=self._accept_loop, name="split-instance",
                         daemon=True).start()
        return True

    def _accept_loop(self) -> None:
        server = self._server
        while server is not None:
            try:
                conn, _addr = server.accept()
            except OSError:
                return          # close() でソケットが閉じられた
            with conn:
                try:
                    conn.settimeout(2.0)
                    message = self._read_message(conn)
                    if message is None:
                        continue
                    self._messages.put(message)
                    conn.sendall(b"ok\n")
                except OSError:
                    continue
            server = self._server

    def _read_message(self, conn: socket.socket) -> Optional[dict]:
        data = b""
        while b"\n" not in data and len(data) < _MAX_MESSAGE:
            chunk = conn.recv(4096)
            if not chunk:
                break
            data += chunk
        try:
            message = json.loads(data.split(b"\n", 1)[0].decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        if not isinstance(message, dict):
            return None
        if not hmac.compare_digest(str(message.get("token", "")), self._token):
            _log.warning("合言葉の一致しない起動依頼を無視しました")
            return None
        message.pop("token", None)
        return message

    def poll(self) -> Optional[dict]:
        """届いた依頼を 1 件取り出す (無ければ None)。UI スレッドから呼ぶ。"""
        try:
            return self._messages.get_nowait()
        except queue.Empty:
            return None

    def close(self) -> None:
        """待ち受けとロックを解放する (終了時)。"""
        server, self._server = self._server, None
        if server is not None:
            try:
                server.close()
            except OSError:
                pass
            # 自分が書いた起動情報だけを消す (後から起動した別プロセスの分は残す)
            if self._read_info().get("token") == self._token:
                try:
                    self.info_path.unlink()
                except OSError:
                    pass
        if self._lock_fd is not None:
            try:
                os.close(self._lock_fd)     # 閉じればロックも外れる
            except OSError:
                pass
            self._lock_fd = None

    # ------------------------------------------------------------------
    # 2 つ目のプロセス側
    # ------------------------------------------------------------------
    def notify_existing(self, action: str = "activate", timeout: float = 5.0) -> bool:
        """起動中のプロセスへ依頼を送る。届いたら True。

        1 つ目がちょうど起動途中で、まだ待ち受けていないこともあるので、
        timeout の間は少し待って再試行する。
        """
        deadline = time.monotonic() + timeout
        while True:
            info = self._read_info()
            if info.get("port") and info.get("token"):
                _allow_foreground(info.get("pid"))
                if self._send(info, action):
                    return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.15)

    def _read_info(self) -> dict:
        try:
            with open(self.info_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    @staticmethod
    def _send(info: dict, action: str) -> bool:
        payload = json.dumps({"token": info["token"], "action": action,
                              "pid": os.getpid()}).encode("utf-8") + b"\n"
        try:
            with socket.create_connection(("127.0.0.1", int(info["port"])),
                                          timeout=1.0) as conn:
                conn.sendall(payload)
                conn.settimeout(2.0)
                return conn.recv(16).startswith(b"ok")
        except (OSError, ValueError):
            return False


def _allow_foreground(pid) -> None:
    """Windows: 既存プロセスが前面に出られるよう許可を渡す。"""
    if sys.platform != "win32" or not pid:
        return
    try:
        import ctypes

        ctypes.windll.user32.AllowSetForegroundWindow(int(pid))
    except Exception:
        pass
