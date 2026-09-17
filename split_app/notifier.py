"""OS ネイティブのデスクトップ通知。

追加のライブラリは使わず、各 OS に標準で入っているコマンドを起動する。

* macOS: osascript の display notification (通知元は「スクリプトエディタ」と
  表示される。初回は macOS が通知の許可を求めることがある)
* Windows: Windows PowerShell 5.1 からトースト通知 (Windows 10 / 11)
* Linux: notify-send (libnotify) があれば

通知は補助的な機能なので、送れなくても例外は出さずに False を返す。
コマンドの起動は待たない (PowerShell の起動には 1 秒ほどかかるため)。
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import threading
from typing import List, Optional, Tuple

from .config import APP_NAME

_log = logging.getLogger("split.notify")

# 文字列はスクリプトに埋め込まず引数で渡す。引用符や改行を含むファイル名でも
# エスケープ漏れでスクリプトが壊れたり、任意のコードが実行されたりしない。
_APPLESCRIPT = (
    "on run argv\n"
    "  display notification (item 2 of argv) with title (item 1 of argv) "
    "subtitle (item 3 of argv) sound name (item 4 of argv)\n"
    "end run"
)

# PowerShell には環境変数で渡し、XML に入れる前にエスケープする。
# AppUserModelID は Windows PowerShell 自身のもの (未登録の ID だと表示されない)。
_POWERSHELL = r"""
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null
$title = [System.Security.SecurityElement]::Escape($env:SPLIT_NOTIFY_TITLE)
$body = [System.Security.SecurityElement]::Escape($env:SPLIT_NOTIFY_BODY)
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml("<toast><visual><binding template='ToastGeneric'><text>$title</text><text>$body</text></binding></visual></toast>")
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
$appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)
"""

_TIMEOUT = 20.0     # これを過ぎても終わらない通知コマンドは止める


def backend_name(platform: str = sys.platform) -> str:
    """通知に使うコマンド (使えなければ空文字)。"""
    if platform == "darwin":
        return "osascript" if shutil.which("osascript") else ""
    if platform == "win32":
        return "powershell" if _powershell() else ""
    return "notify-send" if shutil.which("notify-send") else ""


def build_command(title: str, message: str, subtitle: str = "", error: bool = False,
                  platform: str = sys.platform
                  ) -> Optional[Tuple[List[str], Optional[dict]]]:
    """通知を出すコマンドと環境変数。使えない OS なら None。"""
    backend = backend_name(platform)
    if backend == "osascript":
        sound = "Basso" if error else "Glass"
        return ["osascript", "-e", _APPLESCRIPT, title, message, subtitle, sound], None
    if backend == "powershell":
        env = dict(os.environ)
        env["SPLIT_NOTIFY_TITLE"] = title if not subtitle else "{} - {}".format(title, subtitle)
        env["SPLIT_NOTIFY_BODY"] = message
        return [_powershell(), "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
                "-Command", _POWERSHELL], env
    if backend == "notify-send":
        summary = title if not subtitle else "{} - {}".format(title, subtitle)
        return ["notify-send", "--app-name", APP_NAME,
                "--urgency", "critical" if error else "normal", summary, message], None
    return None


def notify(title: str, message: str, subtitle: str = "", error: bool = False) -> bool:
    """デスクトップ通知を送る。コマンドを起動できたら True (表示の成否は待たない)。"""
    built = build_command(title, message, subtitle, error)
    if built is None:
        return False
    cmd, env = built
    try:
        from .ffmpeg_tools import popen_hidden

        process = popen_hidden(cmd, env=env, stdout=subprocess.DEVNULL,
                               stderr=subprocess.PIPE)
    except OSError as exc:
        _log.warning("通知を送れません: %s", exc)
        return False
    threading.Thread(target=_reap, args=(process, cmd[0]), name="split-notify",
                     daemon=True).start()
    return True


def _reap(process: subprocess.Popen, name: str) -> None:
    """終了を待って結果をログに残す (ゾンビプロセスを残さない)。"""
    try:
        _stdout, stderr = process.communicate(timeout=_TIMEOUT)
    except subprocess.TimeoutExpired:
        process.kill()
        _stdout, stderr = process.communicate()
    if process.returncode != 0:
        text = (stderr or b"").decode("utf-8", "replace").strip().splitlines()
        _log.warning("通知コマンド %s が失敗しました (code %s): %s", os.path.basename(name),
                     process.returncode, text[-1] if text else "")


def _powershell() -> str:
    """Windows PowerShell 5.1 のパス (トーストに使う WinRT は 7 系には無い)。"""
    root = os.environ.get("SystemRoot", r"C:\Windows")
    path = os.path.join(root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    if os.path.isfile(path):
        return path
    return shutil.which("powershell.exe") or ""
