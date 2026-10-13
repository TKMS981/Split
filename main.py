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


def _selftest_resilience(report) -> None:
    """設定ファイルの自動修復とクラッシュレポートの書き込みを、一時フォルダで点検する。

    わざと壊した設定や例外を使うので、その警告やスタックトレースは表示しない
    (点検の結果は report の行で示す。本物の問題と見分けがつかなくなるため)。
    """
    quiet = [logging.getLogger(name) for name in ("split.settings", "split.crash")]
    for logger in quiet:
        logger.disabled = True
    try:
        _selftest_resilience_checks(report)
    finally:
        for logger in quiet:
            logger.disabled = False


def _selftest_resilience_checks(report) -> None:
    import json
    import tempfile

    try:
        from split_app import config

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            good = {"theme": "Dark", "volume": 0.5}
            saved = config.save_settings(good, path) and config.save_settings(good, path)
            path.write_text('{"theme": "Dark", "vol', encoding="utf-8")   # 書きかけで壊れた状態
            restored = config.load_settings(path) == good
            written_back = json.loads(path.read_text(encoding="utf-8")) == good
        good_result = bool(saved and restored and written_back)
        report("設定ファイルの自動修復", "壊れた設定をバックアップから復元" if good_result else
               "saved={} restored={} written_back={}".format(saved, restored, written_back),
               good_result)
    except Exception as exc:
        report("設定ファイルの自動修復", "使用不可: {}".format(exc), False)

    try:
        from split_app import logger as crash_log

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "crash_report.log"
            try:
                raise RuntimeError("selftest")
            except RuntimeError:
                crash_log.report_exception(*sys.exc_info(), "セルフテスト", path=target)
            text = target.read_text(encoding="utf-8") if target.exists() else ""
        ok = "RuntimeError: selftest" in text and "Traceback" in text
        report("クラッシュレポート", "書き込みを確認" if ok else "書き込めません", ok)
        print("[ 情報 ] {:<22} {}".format("クラッシュレポートの場所", crash_log.crash_report_path()))
    except Exception as exc:
        report("クラッシュレポート", "使用不可: {}".format(exc), False)


def _selftest_os_integration(report) -> None:
    """二重起動の防止 / スリープ防止 / 通知 / タスクバー進捗を点検する。

    通知は実際には出さず、使うコマンドがあるかだけを見る (点検のたびに
    通知が飛ぶと煩わしいため)。Dock / タスクバーのアイコンも変えない。
    """
    import tempfile
    import time
    import tkinter

    try:
        from split_app.single_instance import SingleInstance

        with tempfile.TemporaryDirectory() as tmp:
            first, second = SingleInstance(Path(tmp)), SingleInstance(Path(tmp))
            primary = first.acquire() and first.serve()
            blocked = not second.acquire()
            delivered = blocked and second.notify_existing(timeout=3.0)
            message = None
            for _ in range(40):
                message = first.poll()
                if message is not None:
                    break
                time.sleep(0.05)
            first.close()
            third = SingleInstance(Path(tmp))
            released = third.acquire()
            third.close()
        good = bool(primary and blocked and delivered and released
                    and message and message.get("action") == "activate")
        report("二重起動の防止", "ロック・呼び出し・解放とも正常" if good else
               "primary={} blocked={} delivered={} released={}".format(
                   primary, blocked, delivered, released), good)
    except Exception as exc:
        report("二重起動の防止", "使用不可: {}".format(exc), False)

    try:
        from split_app.power import SleepInhibitor

        inhibitor = SleepInhibitor()
        if inhibitor.backend:
            started = inhibitor.start("selftest")
            inhibitor.stop()
            report("スリープ防止", "{} で開始/解除".format(inhibitor.backend)
                   if started else "{} を開始できません".format(inhibitor.backend), started)
        else:
            print("[ 情報 ] {:<22} {}".format("スリープ防止", "この OS では未対応"))
    except Exception as exc:
        report("スリープ防止", "使用不可: {}".format(exc), False)

    from split_app import notifier

    print("[ 情報 ] {:<22} {}".format(
        "デスクトップ通知", notifier.backend_name() or "使えません (通知は出ません)"))

    try:
        from split_app.ui.taskbar import TaskbarProgress

        root = tkinter.Tk()
        root.withdraw()
        try:
            name = TaskbarProgress(root).backend_name
        finally:
            root.destroy()
        print("[ 情報 ] {:<22} {}".format(
            "タスクバー/Dock 進捗", name or "この OS では未対応"))
    except Exception as exc:
        print("[ 情報 ] {:<22} 使用不可: {}".format("タスクバー/Dock 進捗", exc))


def _selftest(video: str = "") -> int:
    """GUI を出さずに動作環境を点検する。

    配布した .app が壊れていないかを端末から確認するために使う。

        Split.app/Contents/MacOS/Split --selftest [動画ファイル]
    """
    import subprocess
    import tempfile
    import time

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
        encoders = ffmpeg_tools.detect_hardware_encoders(ffmpeg)
        print("[ 情報 ] {:<22} {}".format(
            "GPU エンコード", ", ".join(encoder.describe() for encoder in encoders)
            or "なし (CPU で再エンコードします)"))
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

    # --- OS 連携 -------------------------------------------------------
    _selftest_os_integration(report)
    _selftest_resilience(report)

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

        # プレビュー用プロキシ: 同梱の ffmpeg で作れて、尺が元と揃うか。
        # 解像度に関係なく試す (4K でなくても作り方の確認にはなる)
        if info is not None:
            from split_app import proxy as proxy_mod
            from split_app.video_source import ProxyFileSource

            with tempfile.TemporaryDirectory() as tmp:
                out = os.path.join(tmp, "proxy.mp4")
                started = time.monotonic()
                result = ffmpeg_tools.run_ffmpeg(
                    proxy_mod.build_command(ffmpeg_tools.require_ffmpeg(), video, out, info),
                    total_duration=info.duration)
                made = result.ok and proxy_mod._duration_matches(out, info.duration)
                frame = None
                if made:
                    source = ProxyFileSource(out, info, proxy_mod.proxy_size(info.width, info.height))
                    try:
                        frame = source.frame_at(info.duration / 2)
                    finally:
                        source.close()
                report("プレビュー用プロキシ", "{:.1f} 秒で作成・シーク可".format(
                    time.monotonic() - started) if frame is not None
                    else "作成できません (元ファイルでプレビューします)", frame is not None)

        # 音声波形ピラミッド: 段が組めて、どの倍率でも同じ値の範囲で読めるか
        if info is not None and info.has_audio:
            from split_app import waveform as waveform_mod

            pyramid = waveform_mod.extract(video, info.duration)
            ok_wave = False
            detail = "作成できません"
            if pyramid is not None:
                full, ready_full = pyramid.columns(0.0, pyramid.duration, 800)
                half = pyramid.duration / 2
                zoom, ready_zoom = pyramid.columns(half, min(pyramid.duration, half + 1.0), 800)
                ok_wave = (ready_full == 800 and ready_zoom > 0
                           and float(zoom.max()) <= float(full.max()) + 1e-6)
                coarse = pyramid.bucket_seconds(pyramid.level_count - 1)
                detail = "{} 段 (1 本 {:.0f}ms〜{})".format(
                    pyramid.level_count, pyramid.bucket_seconds(0) * 1000,
                    "{:.0f}ms".format(coarse * 1000) if coarse < 1 else "{:.1f}秒".format(coarse))
            report("音声波形ピラミッド", detail, ok_wave)

        # シーン検出: 色の切り替わる 3 秒の映像を作り、1 秒と 2 秒で見つかるか
        from split_app.analysis import detect_scenes

        with tempfile.TemporaryDirectory() as tmp:
            sample = os.path.join(tmp, "scenes.mp4")
            sources = []
            for tint in ("red", "blue", "green"):
                sources += ["-f", "lavfi", "-i",
                            "color=c={}:s=320x180:r=25:d=1".format(tint)]
            made = ffmpeg_tools.run_hidden(
                [ffmpeg_tools.require_ffmpeg(), "-v", "error", "-y"] + sources + [
                    "-filter_complex", "[0][1][2]concat=n=3:v=1:a=0",
                    "-c:v", "mpeg4", "-q:v", "3", sample],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
            scenes = detect_scenes(sample, 3.0) if made.returncode == 0 else None
            found = scenes is not None and len(scenes) == 2 and \
                abs(scenes[0] - 1.0) < 0.1 and abs(scenes[1] - 2.0) < 0.1
            report("シーン検出", "{} か所 {}".format(
                len(scenes), ", ".join("{:.2f}秒".format(v) for v in scenes))
                if scenes is not None else "検出できません", found)

        # 差分描画: 変わった矩形だけを正しく割り出せるか
        import numpy as np
        from split_app.player import changed_box

        before = np.zeros((90, 160, 3), dtype=np.uint8)
        after = before.copy()
        after[40:44, 100:110] = 255
        box = changed_box(before, after)
        same = changed_box(before, before.copy())
        report("差分描画", "変化 {} / 変化なし {}".format(box, same),
               box == (96, 32, 112, 48) and same == ())

        with tempfile.TemporaryDirectory() as tmp:
            end = min(info.duration if info else 2.0, 2.0)
            items = plan_exports(video, [Clip(0.0, end)], tmp)
            worker = Exporter(video, items)
            worker.start()
            worker.join(timeout=120)
            done = bool(worker.summary.succeeded)
            report("切り出しテスト", "成功" if done else "失敗: {}".format(
                worker.summary.failed), done)

            # 再エンコード (GPU が使えれば GPU、駄目なら CPU に切り替わる)
            settings = ffmpeg_tools.ExportSettings(stream_copy=False)
            items = plan_exports(video, [Clip(0.0, end)], tmp, settings)
            worker = Exporter(video, items, settings)
            worker.start()
            worker.join(timeout=120)
            done = bool(worker.summary.succeeded)
            used = ", ".join(worker.summary.encoders) or "-"
            if worker.summary.hardware_fallback:
                used += " (GPU で失敗して CPU に切り替え)"
            report("再エンコードテスト", used if done else "失敗: {}".format(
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

    from split_app import logger as crash_log
    from split_app.config import APP_NAME, log_path

    try:
        crash_log.setup_logging(log_path())
    except OSError:
        pass
    log = logging.getLogger("split")

    def _show_fatal(info) -> None:
        """メインスレッドから例外が抜けてきたとき (UI のループは既に終わっている)。"""
        _show_error(APP_NAME, "予期しないエラーのため {} を終了します。\n\n{}\n\n"
                    "詳細はクラッシュレポートに記録しました:\n{}".format(
                        APP_NAME, info.summary, info.report_path or "-"))

    # 予期しない例外で黙って落ちないよう、できるだけ早く入れる
    crash_log.install_crash_handlers(show_fatal=_show_fatal)

    # 二重起動なら、起動中のウィンドウを前面に出してこのプロセスは終わる。
    # Tk より先に判定するので、2 つ目のプロセスは GUI の準備をせずに済む。
    from split_app import single_instance

    instance = None
    if not single_instance.multi_instance_allowed():
        instance = single_instance.SingleInstance()
        if not instance.acquire():
            if instance.notify_existing():
                log.info("already running: activated the existing window")
                return 0
            log.warning("already running but the existing instance did not respond")
            _show_error(APP_NAME, "{} はすでに起動しています。\n\n"
                        "起動中のウィンドウが応答しません。しばらく待つか、"
                        "起動中の {} を終了してから開き直してください。".format(APP_NAME, APP_NAME))
            return 1
        instance.serve()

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
        app = SplitApp(instance=instance)
    except Exception:  # 起動時の想定外エラーもダイアログで知らせる
        info = crash_log.report_exception(*sys.exc_info(), "起動処理", fatal=True)
        _show_error(APP_NAME, "起動に失敗しました。\n\n{}\n\n"
                    "詳細はクラッシュレポートに記録しました:\n{}".format(
                        info.summary, info.report_path or "-"))
        return 1

    # イベント処理中の例外は SplitApp 自身がクラッシュレポートと案内を出す
    log.info("%s started", APP_NAME)
    try:
        app.mainloop()
    finally:
        if instance is not None:
            instance.close()
    log.info("%s exited", APP_NAME)
    return 0


if __name__ == "__main__":
    sys.exit(main())
