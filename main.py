#!/usr/bin/env python3
"""Split - 動画切り出しデスクトップアプリ

エントリポイント。GUI だけで完結する (標準出力に依存しない) 構造にしてあり、
pythonw / PyInstaller --windowed でコンソールを出さずに起動できる。

    python3 main.py
"""

from __future__ import annotations

import logging
import os
import sys
import traceback
from pathlib import Path

# PyInstaller の onefile 実行時やショートカット起動でもパッケージを解決できるように
_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def _silence_streams() -> None:
    """pythonw / --windowed では stdout/stderr が None になるので差し替える。

    これをしないと print や subprocess の継承で例外になることがある。
    """
    for name in ("stdout", "stderr"):
        if getattr(sys, name, None) is None:
            try:
                setattr(sys, name, open(os.devnull, "w"))
            except OSError:
                pass


def _setup_logging(log_file: Path) -> None:
    handlers = [logging.FileHandler(str(log_file), encoding="utf-8")]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
    )


def _check_tk() -> tuple:
    """Tk が使えるかを調べる。(使える, メッセージ) を返す。

    macOS のシステム Python に付属する Tk 8.5 は最近の macOS では
    update() から戻ってこなくなる。GUI を出そうとすると固まってしまうため、
    ここで弾いて端末にメッセージを出す。
    """
    try:
        import tkinter
    except ImportError:
        return False, (
            "tkinter が見つかりません。\n"
            "  Linux: sudo apt install python3-tk\n"
            "  macOS: brew install python-tk@3.12"
        )
    try:
        version = float(tkinter.TkVersion)
    except (TypeError, ValueError):
        version = 0.0
    if version < 8.6:
        return False, (
            "Tk {} では正常に動作しません (8.6 以上が必要です)。\n"
            "\n"
            "macOS のシステム Python (/usr/bin/python3) に付属する Tk 8.5 は\n"
            "最近の macOS では画面の更新が止まってしまいます。\n"
            "\n"
            "対処:\n"
            "  brew install python-tk@3.12\n"
            "  /opt/homebrew/bin/python3.12 -m venv .venv\n"
            "  .venv/bin/python -m pip install -r requirements.txt\n"
            "  .venv/bin/python main.py\n"
            "\n"
            "詳しくは README.md と check_env.py を参照してください。"
        ).format(tkinter.TkVersion)
    return True, ""


def _show_error(title: str, message: str, gui: bool = True) -> None:
    """エラーを知らせる。GUI が使えないときは標準エラーへ出す。"""
    if gui:
        try:
            import tkinter as tk
            from tkinter import messagebox

            root = tk.Tk()
            root.withdraw()
            messagebox.showerror(title, message)
            root.destroy()
            return
        except Exception:
            pass
    try:
        sys.stderr.write("\n[{}] {}\n\n".format(title, message))
        sys.stderr.flush()
    except Exception:
        pass


def _check_dependencies() -> list:
    """不足している依存パッケージ名を返す。"""
    required = (
        ("customtkinter", "customtkinter"),
        ("cv2", "opencv-python"),
        ("PIL", "Pillow"),
        ("numpy", "numpy"),
    )
    missing = []
    for module, package in required:
        try:
            __import__(module)
        except ImportError:
            missing.append(package)
    return missing


def _selftest(video: str = "") -> int:
    """GUI を出さずに動作環境を点検する。

    配布した .app が壊れていないかを端末から確認するために使う。

        Split.app/Contents/MacOS/Split --selftest [動画ファイル]
    """
    import tempfile

    from split_app.config import APP_NAME, APP_VERSION, is_frozen, resource_dir

    ok = True

    def report(label: str, value: str, good: bool = True) -> None:
        nonlocal ok
        if not good:
            ok = False
        print("[{}] {:<22} {}".format(" OK " if good else " NG ", label, value))

    print("=" * 64)
    print(" {} v{} セルフテスト".format(APP_NAME, APP_VERSION))
    print("=" * 64)
    report("実行形態", "パッケージ版 ({})".format(resource_dir()) if is_frozen()
           else "スクリプト版")

    import tkinter
    report("Tk", str(tkinter.TkVersion), float(tkinter.TkVersion) >= 8.6)

    from split_app import ffmpeg_tools
    ffmpeg = ffmpeg_tools.find_ffmpeg()
    report("ffmpeg", ffmpeg or "見つかりません", bool(ffmpeg))
    if ffmpeg:
        inside = str(resource_dir()) in ffmpeg
        report("ffmpeg の出所", "同梱" if inside else "システム (PATH)")
        report("ffmpeg バージョン", ffmpeg_tools.ffmpeg_version()[:52])
    probe = ffmpeg_tools.find_ffprobe()
    print("[ 情報 ] {:<22} {}".format(
        "ffprobe", probe or "なし (ffmpeg で代替します)"))

    try:
        from tkinterdnd2 import TkinterDnD

        root = tkinter.Tk()
        root.withdraw()
        try:
            version = TkinterDnD._require(root)
            report("ドラッグ＆ドロップ", "tkdnd {}".format(version))
        finally:
            root.destroy()
    except Exception as exc:
        report("ドラッグ＆ドロップ", "使用不可: {}".format(exc), False)

    try:
        from split_app.audio import AudioTrack, audio_backend_name

        backend = audio_backend_name()
        report("音声プレビュー", backend or "miniaudio なし", bool(backend))
        if backend:
            track = AudioTrack()
            track._desired = (48000, 2)
            opened = track.ensure_device()
            report("音声出力デバイス",
                   "{} ({}Hz {}ch)".format(track.device_name or "既定",
                                           track.sample_rate, track.channels)
                   if opened else track.status, opened)
            track.close()
    except Exception as exc:
        report("音声プレビュー", "使用不可: {}".format(exc), False)

    for module in ("cv2", "PIL", "numpy", "customtkinter"):
        try:
            imported = __import__(module)
            report(module, getattr(imported, "__version__", "OK"))
        except Exception as exc:
            report(module, str(exc), False)

    # --- プロジェクトの保存 / 復元 (動画が無くても確認できる) ---
    try:
        from split_app import project as project_mod
        from split_app.clips import Clip

        data = project_mod.ProjectData(
            paths=[__file__],
            clips=[Clip(1.0, 2.5, "clip", "メモ", 1)],
            in_point=1.0, out_point=2.5, name_template="{stem}_{index:02d}")
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "selftest" + project_mod.PROJECT_EXTENSION)
            project_mod.save(path, data)
            restored = project_mod.load(path)
        same = (len(restored.clips) == 1
                and restored.clips[0].note == "メモ"
                and restored.in_point == 1.0)
        report("プロジェクト保存/復元", "往復に成功" if same else "内容が一致しません",
               same)
    except Exception as exc:
        report("プロジェクト保存/復元", "使用不可: {}".format(exc), False)

    if video:
        print("-" * 64)
        if not os.path.isfile(video):
            report("テスト動画", "見つかりません: {}".format(video), False)
            return 0 if ok else 1

        from split_app.analysis import list_keyframes
        from split_app.clips import Clip
        from split_app.exporter import Exporter, plan_exports

        info = ffmpeg_tools.probe(video)
        report("メタ情報", "{:.2f}秒 {}x{} {} 音声={}".format(
            info.duration, info.width, info.height, info.video_codec,
            info.has_audio) if info else "取得失敗", info is not None)

        keyframes = list_keyframes(video)
        report("キーフレーム解析", "{} 個".format(len(keyframes)), bool(keyframes))

        # 連結タイムライン: 同じ動画を 2 本並べて「1 本」として扱えるか。
        # concat demuxer が使える環境かどうかがこれで分かる。
        from split_app import playlist as playlist_mod
        from split_app.analysis import grab_thumbnail

        chain = playlist_mod.build([video, video])
        expected = (info.duration * 2) if info else 0.0
        joined = abs(chain.duration - expected) < 0.5 if expected else False
        report("連結タイムライン", "{:.2f}秒 (2 本合計)".format(chain.duration), joined)
        try:
            # 2 本目に当たる位置のフレームを取り出せれば、
            # concat 入力でのシークまで通っている
            offset = chain.duration * 0.75
            thumb = grab_thumbnail(chain.concat_path(), offset, (64, 36))
            report("連結位置のフレーム取得",
                   "{:.2f}秒 の 1 枚".format(offset), thumb is not None)
            # ファイルをまたぐ範囲が元ファイル単位へ割り戻されるか
            spans = chain.segments(info.duration - 0.5, info.duration + 0.5) \
                if info else []
            report("跨ぎ範囲の割り戻し", "{} 区間".format(len(spans)), len(spans) == 2)
        finally:
            chain.close()

        with tempfile.TemporaryDirectory() as tmp:
            end = min(info.duration if info else 2.0, 2.0)
            items = plan_exports(video, [Clip(0.0, end)], tmp)
            worker = Exporter(video, items)
            worker.start()
            worker.join(timeout=120)
            done = bool(worker.summary.succeeded)
            report("切り出しテスト", "成功" if done else "失敗: {}".format(
                worker.summary.failed), done)

    print("-" * 64)
    print("すべて正常です。" if ok else "問題が見つかりました。")
    return 0 if ok else 1


def main() -> int:
    _silence_streams()

    if "--selftest" in sys.argv:
        index = sys.argv.index("--selftest")
        target = sys.argv[index + 1] if len(sys.argv) > index + 1 else ""
        try:
            return _selftest(target)
        except Exception:
            traceback.print_exc()
            return 1
    if "--version" in sys.argv:
        from split_app.config import APP_NAME, APP_VERSION

        print("{} {}".format(APP_NAME, APP_VERSION))
        return 0

    from split_app.config import APP_NAME, log_path

    try:
        _setup_logging(log_path())
    except OSError:
        pass
    log = logging.getLogger("split")

    # GUI を出す前に Tk を確認する (壊れた Tk でダイアログを出すと固まるため)
    tk_ok, tk_message = _check_tk()
    if not tk_ok:
        _show_error(APP_NAME, tk_message, gui=False)
        log.error("unusable Tk: %s", tk_message.splitlines()[0])
        return 1

    missing = _check_dependencies()
    if missing:
        _show_error(
            APP_NAME,
            "必要なライブラリが不足しています:\n\n"
            + "\n".join("・" + name for name in missing)
            + "\n\n次のコマンドで導入してください:\n"
            "    pip install -r requirements.txt",
        )
        log.error("missing dependencies: %s", missing)
        return 1

    from split_app.ui.theme import setup_appearance

    setup_appearance()

    from split_app.ui.app import SplitApp

    try:
        app = SplitApp()
    except Exception as exc:  # 起動時の想定外エラーもダイアログで知らせる
        log.exception("failed to start")
        _show_error(APP_NAME, "起動に失敗しました。\n\n{}\n\n{}".format(
            exc, traceback.format_exc(limit=3)))
        return 1

    def _on_tk_error(exc_type, exc_value, exc_tb):
        """イベントハンドラ内の例外でアプリを落とさない。"""
        log.error("unhandled error", exc_info=(exc_type, exc_value, exc_tb))
        try:
            from tkinter import messagebox

            messagebox.showerror(APP_NAME, "エラーが発生しました。\n\n{}".format(exc_value))
        except Exception:
            pass

    app.report_callback_exception = _on_tk_error
    log.info("%s started", APP_NAME)
    app.mainloop()
    log.info("%s exited", APP_NAME)
    return 0


if __name__ == "__main__":
    sys.exit(main())
