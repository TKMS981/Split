#!/usr/bin/env python3
"""Split の動作環境を診断する。

    python3 check_env.py

Python / Tk / 依存ライブラリ / ffmpeg が揃っているかを確認する。
特に macOS の「システム Python + Tk 8.5」は GUI が正常に動かないため、
ここで警告する。
"""

from __future__ import annotations

import os
import shutil
import sys

OK, NG, WARN = "  OK ", "  NG ", " 注意 "


def line(mark: str, text: str) -> None:
    print("[{}] {}".format(mark, text))


def main() -> int:
    print("=" * 60)
    print(" Split 環境チェック")
    print("=" * 60)
    print(" 必須")
    problems = 0

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

    # Python
    version = sys.version_info
    if version >= (3, 9):
        line(OK, "Python {}.{}.{}".format(*version[:3]))
    else:
        line(NG, "Python {}.{}.{} (3.9 以上が必要)".format(*version[:3]))
        problems += 1

    # Tk
    try:
        import tkinter

        tk_version = float(tkinter.TkVersion)
        if tk_version >= 8.6:
            line(OK, "Tk {}".format(tkinter.TkVersion))
        else:
            line(NG, "Tk {} (8.6 以上が必要。GUI が固まります)".format(tkinter.TkVersion))
            if sys.platform == "darwin":
                print("       macOS の /usr/bin/python3 に付属する Tk 8.5 は使えません。")
                print("       対処: brew install python-tk@3.12")
                print("             /opt/homebrew/bin/python3.12 -m venv .venv")
                print("       または https://www.python.org/downloads/ の公式版を使用")
            problems += 1
    except ImportError:
        line(NG, "tkinter が見つかりません (Linux: apt install python3-tk)")
        problems += 1

    # 依存ライブラリ
    for module, package in (("customtkinter", "customtkinter"),
                            ("cv2", "opencv-python"),
                            ("PIL", "Pillow"),
                            ("numpy", "numpy")):
        try:
            mod = __import__(module)
            ver = getattr(mod, "__version__", "?")
            line(OK, "{} {}".format(package, ver))
        except ImportError:
            line(NG, "{} が未導入 (pip install -r requirements.txt)".format(package))
            problems += 1

    # 任意ライブラリ (無くても起動はできるが機能が制限される)
    print("-" * 60)
    print(" 任意機能")
    try:
        import tkinterdnd2  # noqa: F401
        import tkinter as _tk

        root = _tk.Tk()
        root.withdraw()
        try:
            from tkinterdnd2 import TkinterDnD

            version = TkinterDnD._require(root)
            line(OK, "ドラッグ＆ドロップ: tkinterdnd2 / tkdnd {}".format(version))
        finally:
            root.destroy()
    except ImportError:
        line(WARN, "ドラッグ＆ドロップ: 未導入 (pip install tkinterdnd2)")
    except Exception as exc:
        line(WARN, "ドラッグ＆ドロップ: tkdnd を読み込めません ({})".format(exc))

    try:
        from split_app.audio import AudioTrack, audio_backend_name

        backend = audio_backend_name()
        if backend:
            line(OK, "音声プレビュー: {}".format(backend))
            # 実際に出力デバイスを開けるかまで確かめる
            track = AudioTrack()
            track._desired = (48000, 2)
            if track.ensure_device():
                line(OK, "音声出力デバイス: {} ({}Hz {}ch)".format(
                    track.device_name or "既定", track.sample_rate, track.channels))
            else:
                line(NG, "音声出力デバイス: {}".format(track.status))
                problems += 1
            track.close()
        else:
            line(WARN, "音声プレビュー: 未導入 (pip install miniaudio)")
    except Exception as exc:
        line(WARN, "音声プレビュー: 確認できません ({})".format(exc))

    # OS 連携 (無くても書き出しはできる)
    try:
        from split_app import notifier, power

        backend = power.backend_name()
        line(OK if backend else WARN,
             "書き出し中のスリープ防止: {}".format(backend or "この OS では未対応"))
        backend = notifier.backend_name()
        line(OK if backend else WARN,
             "デスクトップ通知: {}".format(backend or "使えるコマンドがありません"))
    except Exception as exc:
        line(WARN, "OS 連携: 確認できません ({})".format(exc))

    try:
        from split_app.config import (PROXY_MAX_HEIGHT, PROXY_MAX_WIDTH,
                                      PROXY_TRIGGER_WIDTH, hwaccel_mode)

        line(OK, "プロキシデコード: 幅 {}px 超で {}x{} へ縮小".format(
            PROXY_TRIGGER_WIDTH, PROXY_MAX_WIDTH, PROXY_MAX_HEIGHT))
        mode = hwaccel_mode()
        line(OK, "ハードウェアデコード: {}{}".format(
            mode, "（SPLIT_HWACCEL で変更可）" if mode == "off" else ""))
    except Exception:
        pass

    print("-" * 60)
    print(" 外部コマンド")

    # ffmpeg
    try:
        from split_app.ffmpeg_tools import ffmpeg_version, find_ffmpeg, find_ffprobe

        path = find_ffmpeg()
        if path:
            line(OK, "ffmpeg: {}".format(path))
            banner = ffmpeg_version()
            if banner:
                print("       {}".format(banner))
        else:
            line(NG, "ffmpeg が見つかりません (brew install ffmpeg / pip install imageio-ffmpeg)")
            problems += 1
        probe = find_ffprobe()
        if probe:
            line(OK, "ffprobe: {}".format(probe))
            line(OK, "キーフレーム解析 / スナップ: 利用可能")
        else:
            line(WARN, "ffprobe: 未検出 (メタ情報は OpenCV から取得します)")
            line(WARN, "キーフレーム解析 / スナップ: 使用できません (ffprobe が必要)")
        if path:
            line(OK, "フィルムストリップ生成: 利用可能 (ffmpeg)")
            from split_app.ffmpeg_tools import listed_encoders, listed_filters

            filters = listed_filters(path)
            missing = sorted({"scale", "select", "showinfo"} - filters)
            if missing:
                line(WARN, "シーン検出: 使用できません (ffmpeg に {} がありません)".format(
                    ", ".join(missing)))
            else:
                line(OK, "シーン検出: 利用可能 (select=gt(scene) + showinfo)")
            if "libx264" in listed_encoders(path):
                line(OK, "プレビュー用プロキシ: 利用可能 (libx264)")
            else:
                line(WARN, "プレビュー用プロキシ: libx264 が無いため mpeg4 で作ります")
            line(OK, "音声波形ピラミッド: 利用可能 (5ms / 4 倍ずつの段)")
            from split_app.ffmpeg_tools import detect_hardware_encoders

            encoders = detect_hardware_encoders(path)
            if encoders:
                line(OK, "GPU エンコード: {}".format(
                    ", ".join(encoder.describe() for encoder in encoders)))
            else:
                line(WARN, "GPU エンコード: 使用不可 (再エンコードは CPU の libx264 で行います)")
    except Exception as exc:
        line(NG, "ffmpeg の確認に失敗: {}".format(exc))
        problems += 1

    print("-" * 60)
    if problems:
        print("{} 件の問題があります。上記の対処を行ってください。".format(problems))
    else:
        print("問題なし。python3 main.py で起動できます。")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
