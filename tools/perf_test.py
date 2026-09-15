#!/usr/bin/env python3
"""プレビュー再生の自動検証。

    python tools/perf_test.py                 # テスト素材を生成して検証
    python tools/perf_test.py 動画.mp4 ...     # 指定した動画で検証

判定基準:
    * 音声がデバイスへ連続出力されていること (無音でないデータが届いている)
    * 実効描画 FPS が目標の 90% 以上 (60fps なら 54fps 以上)
    * 映像と音声の同期誤差が ±30ms 以内
"""

from __future__ import annotations

import os
import statistics
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 本番の設定ファイルを汚さない
os.environ.setdefault("SPLIT_CONFIG_DIR",
                      os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   ".perf_test_config"))

import numpy as np

from split_app import ffmpeg_tools

FPS_TOLERANCE = 0.90        # 目標 fps に対して許容する下限
SYNC_TOLERANCE_MS = 30.0    # 映像と音声のズレの許容値
WARMUP_SEC = 1.0            # 音声の立ち上がりは判定から除く
MEASURE_SEC = 8.0
VOLUME = 0.15               # 確認用に小さめの音量で鳴らす


def make_sample(path: str, width: int, height: int, fps: int, seconds: int = 15) -> str:
    """テスト用の動画を生成する (H.264 + AAC 48kHz)。"""
    if os.path.exists(path):
        return path
    ffmpeg = ffmpeg_tools.require_ffmpeg()
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size={}x{}:rate={}:duration={}".format(
            width, height, fps, seconds),
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration={}".format(seconds),
        "-c:v", "libx264", "-preset", "veryfast", "-g", str(fps * 2),
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "48000", "-ac", "2",
        "-shortest", path,
    ]
    ffmpeg_tools.run_hidden(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=600)
    return path


def measure(video: str) -> dict:
    """1 本の動画を再生して各指標を測る。"""
    import split_app.ui.app as appmod

    app = appmod.SplitApp()
    app.geometry("1280x900+20+40")

    result: dict = {"path": video}
    shown: list = []
    drift: list = []
    audio_rms: list = []

    original_show = app._show_frame

    def show(image):
        original_show(image)
        shown.append(time.perf_counter())

    app._show_frame = show

    # デバイスへ渡る PCM を覗いて、実際に音が出ているかを確かめる
    def install_audio_probe():
        track = app.engine.audio
        original_take = track._take

        def take(want):
            data = original_take(want)
            array = np.frombuffer(data, dtype="<i2")
            if array.size:
                audio_rms.append(float(np.sqrt((array.astype(np.float32) ** 2).mean())))
            return data

        track._take = take

    state: dict = {}

    def stage_load():
        app.load_video(video)
        app.muted_var.set(False)
        app.volume_var.set(VOLUME)
        app._apply_audio_settings()

    def stage_play():
        install_audio_probe()
        shown.clear()
        drift.clear()
        audio_rms.clear()
        state["start"] = time.perf_counter()
        app.toggle_play()

    def sample():
        if app.engine.is_playing:
            audio_position = app.engine.audio.position
            if audio_position is not None:
                drift.append((time.perf_counter() - state["start"],
                              app.engine.position - audio_position))
            app.after(20, sample)

    def stage_stop():
        app.toggle_play()
        start = state["start"]
        fps = app.engine.fps

        steady = [t for t in shown if t - start >= WARMUP_SEC]
        span = (steady[-1] - steady[0]) if len(steady) > 1 else 0.0
        gaps = [(steady[i + 1] - steady[i]) * 1000 for i in range(len(steady) - 1)]
        steady_drift = [d for t, d in drift if t >= WARMUP_SEC]
        loud = [r for r in audio_rms if r > 50]

        result.update({
            "native": app.engine.size,
            "decode": app.engine.decode_size,
            "proxy": app.engine.is_proxy,
            "target_fps": fps,
            "fps": (len(steady) / span) if span else 0.0,
            "gap_median": statistics.median(gaps) if gaps else 0.0,
            "gap_max": max(gaps) if gaps else 0.0,
            "gap_sd": statistics.pstdev(gaps) if len(gaps) > 1 else 0.0,
            "drops": app.engine.dropped_frames,
            "drift_mean_ms": (statistics.mean(steady_drift) * 1000) if steady_drift else 0.0,
            "drift_max_ms": (max(abs(d) for d in steady_drift) * 1000) if steady_drift else 0.0,
            "audio_calls": len(audio_rms),
            "audio_loud": len(loud),
            "audio_rms": statistics.median(loud) if loud else 0.0,
            "underruns": app.engine.audio.underruns,
            "audio_format": "{}Hz {}ch".format(app.engine.audio.sample_rate,
                                               app.engine.audio.channels),
            "device": app.engine.audio.device_name,
        })
        app._on_close()

    app.after(400, stage_load)
    app.after(3500, stage_play)
    app.after(3520, sample)
    app.after(int(3500 + MEASURE_SEC * 1000), stage_stop)
    app.mainloop()
    return result


def report(result: dict) -> bool:
    name = os.path.basename(result["path"])
    target = result["target_fps"]
    fps_ok = result["fps"] >= target * FPS_TOLERANCE
    sync_ok = result["drift_max_ms"] <= SYNC_TOLERANCE_MS
    audio_ok = result["audio_loud"] > 0 and result["audio_calls"] > 0

    print("=" * 68)
    print(" {}".format(name))
    print("=" * 68)
    print("  解像度        : {}x{}{}".format(
        result["native"][0], result["native"][1],
        "  → プロキシ {}x{} でデコード".format(*result["decode"]) if result["proxy"] else ""))
    print("  音声          : {} / 出力先 {}".format(
        result["audio_format"], result["device"] or "既定"))
    print("-" * 68)
    print("  [{}] 描画 FPS      : {:.1f} / 目標 {:.0f} ({:.0f}%)  中央 {:.1f}ms  SD {:.1f}ms  最大 {:.1f}ms".format(
        "OK" if fps_ok else "NG", result["fps"], target,
        100 * result["fps"] / target if target else 0,
        result["gap_median"], result["gap_sd"], result["gap_max"]))
    print("  [{}] 音声出力      : デバイス呼び出し {} 回 / 非無音 {} 回 (RMS {:.0f})  無音埋め {} 回".format(
        "OK" if audio_ok else "NG", result["audio_calls"], result["audio_loud"],
        result["audio_rms"], result["underruns"]))
    print("  [{}] 同期誤差      : 平均 {:+.1f}ms / 最大 {:.1f}ms  (許容 ±{:.0f}ms)".format(
        "OK" if sync_ok else "NG", result["drift_mean_ms"], result["drift_max_ms"],
        SYNC_TOLERANCE_MS))
    print("       破棄フレーム  : {}".format(result["drops"]))
    return fps_ok and sync_ok and audio_ok


def main() -> int:
    videos = sys.argv[1:]
    if not videos:
        here = os.path.dirname(os.path.abspath(__file__))
        media = os.path.join(here, ".perf_media")
        os.makedirs(media, exist_ok=True)
        print("テスト素材を準備しています…")
        videos = [
            make_sample(os.path.join(media, "testA_1080p60.mp4"), 1920, 1080, 60),
            make_sample(os.path.join(media, "testB_4k60.mp4"), 3840, 2160, 60),
        ]

    passed = True
    for video in videos:
        passed &= report(measure(video))
    print("=" * 68)
    print("総合判定: {}".format("合格" if passed else "不合格"))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
