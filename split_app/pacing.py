"""UI の定期処理の間隔を決める (省電力)。

以前は描画ループが 3ms ごと (毎秒約 330 回)、状態ループが 40ms ごとに
常に回っていた。一時停止して何もしていなくても Python とイベントループが
起き続け、それだけで CPU を 1 コアの 10% 以上使っていた。

* 再生中 …… フレームを描いたら、次のフレームの予定時刻の少し手前まで眠る。
  届いていなければ 3ms ごとに見る (届いた直後に描けるように)。
* 操作の直後 (シーク・コマ送り・スクラブ) …… 結果のフレームをすぐ描くため
  しばらく 3ms ごとに見る。UI は操作のたびにループを起こし直す。
* 何もしていないとき …… 描画は 100ms、状態の更新は 250ms ごと。
"""

from __future__ import annotations

FRAME_POLL_MS = 3       # フレームを待っているときの間隔
FRAME_IDLE_MS = 100     # 一時停止して何もしていないとき
FRAME_EARLY_MS = 5      # 次のフレームの予定よりこれだけ早く起きる

STATE_ACTIVE_MS = 40    # 再生中・操作の直後・書き出し中 (25Hz)
STATE_BUSY_MS = 100     # 裏で解析などが動いている (進捗の表示)
STATE_IDLE_MS = 250     # 何もしていない

ACTIVITY_HOLD = 0.5     # 操作のあと、この秒数は素早く回す


def frame_delay(playing: bool, shown: bool, frame_duration: float,
                active: bool) -> int:
    """次に描画ループを回すまでの ms。

    playing: 再生中か / shown: 今回フレームを描いたか /
    frame_duration: 1 フレームの長さ (秒) / active: 操作の直後か。
    """
    if playing:
        if shown:
            # 次のフレームは frame_duration 後に届く。その少し手前まで眠る
            return max(FRAME_POLL_MS,
                       int(frame_duration * 1000) - FRAME_EARLY_MS)
        return FRAME_POLL_MS
    if active or shown:
        return FRAME_POLL_MS
    return FRAME_IDLE_MS


def state_delay(playing: bool, active: bool, exporting: bool,
                background_busy: bool) -> int:
    """次に状態ループを回すまでの ms。"""
    if playing or active or exporting:
        return STATE_ACTIVE_MS
    if background_busy:
        return STATE_BUSY_MS
    return STATE_IDLE_MS
