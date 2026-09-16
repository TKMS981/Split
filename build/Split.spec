# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller ビルド定義 (Split)。

    pyinstaller --noconfirm --clean build/Split.spec

macOS では Split.app、Windows では Split.exe を生成する。
いずれも console=False / --windowed 相当でコンソールは表示しない。
"""

import os
import shutil
import sys
import tempfile

from PyInstaller.utils.hooks import collect_data_files

PROJECT_ROOT = os.path.abspath(os.path.join(os.getcwd()))
ASSETS = os.path.join(PROJECT_ROOT, "assets")

# ffmpeg を同梱するか (True にすると配布先に ffmpeg が無くても動く)
BUNDLE_FFMPEG = True

datas = collect_data_files("customtkinter")  # テーマ JSON などを取り込む
binaries = []
hiddenimports = ["PIL._tkinter_finder"]

# --- ドラッグ＆ドロップ (tkinterdnd2) -------------------------------------
# tkdnd は Tcl の拡張なので、.dylib/.dll/.so と *.tcl をまとめて同梱する
# 必要がある。collect_data_files は tkinterdnd2/tkdnd/<platform>/ 以下の
# 構成をそのまま保持するため、実行時のパス解決がそのまま通る。
try:
    dnd_datas = collect_data_files("tkinterdnd2", include_py_files=False)
    if not dnd_datas:
        raise RuntimeError("tkdnd のリソースが見つかりません")
    datas += dnd_datas
    print("[Split.spec] tkinterdnd2 の資材を {} 件同梱します".format(len(dnd_datas)))
except Exception as exc:
    print("[Split.spec] tkinterdnd2 の同梱をスキップ: {}".format(exc))

# --- 音声プレビュー (miniaudio) ------------------------------------------
# miniaudio は cffi 製の単一 C 拡張。PyInstaller が拾い損ねないよう明示する。
try:
    import miniaudio  # noqa: F401

    hiddenimports += ["miniaudio", "_miniaudio", "_cffi_backend"]
    print("[Split.spec] miniaudio を同梱します")
except Exception as exc:
    print("[Split.spec] miniaudio の同梱をスキップ: {}".format(exc))

if BUNDLE_FFMPEG:
    try:
        import imageio_ffmpeg

        source = imageio_ffmpeg.get_ffmpeg_exe()
        staged_dir = os.path.join(tempfile.gettempdir(), "split_bundled_ffmpeg")
        os.makedirs(staged_dir, exist_ok=True)
        staged = os.path.join(staged_dir, "ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        shutil.copy2(source, staged)
        os.chmod(staged, 0o755)
        binaries.append((staged, "."))
        print("[Split.spec] ffmpeg を同梱します: {}".format(source))
    except Exception as exc:  # 同梱できなくてもビルドは続行 (実行時に PATH を探す)
        print("[Split.spec] ffmpeg の同梱をスキップ: {}".format(exc))

icon_mac = os.path.join(ASSETS, "icon.icns")
icon_win = os.path.join(ASSETS, "icon.ico")

# アイコンは 2 箇所で要る。
#   * 実行ファイル自体の見た目 (エクスプローラ / ショートカット) → EXE(icon=...)
#   * 実行中ウィンドウとタスクバーの見た目 → アプリが起動時に読み込む
# 後者のために、アイコンファイル自体も assets/ として同梱する。
for _icon in (icon_mac, icon_win):
    if os.path.exists(_icon):
        datas.append((_icon, "assets"))
        print("[Split.spec] アイコンを同梱します: {}".format(os.path.basename(_icon)))

a = Analysis(
    [os.path.join(PROJECT_ROOT, "main.py")],
    pathex=[PROJECT_ROOT],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    # imageio_ffmpeg は「ビルド時に ffmpeg 本体を取り出す」ためだけに使う。
    # 実行時は同梱した ffmpeg を直接見るので、パッケージごと入れると
    # 同じ 47MB のバイナリが二重に入ってしまう。
    excludes=["matplotlib", "scipy", "pandas", "PyQt5", "PySide2", "PySide6",
              "IPython", "imageio_ffmpeg", "imageio"],
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data)

if sys.platform == "darwin":
    exe = EXE(
        pyz, a.scripts, [], exclude_binaries=True, name="Split",
        debug=False, strip=False, upx=False,
        console=False,  # コンソール非表示
        icon=icon_mac if os.path.exists(icon_mac) else None,
    )
    coll = COLLECT(
        exe, a.binaries, a.datas, strip=False, upx=False, name="Split",
    )
    app = BUNDLE(
        coll,
        name="Split.app",
        icon=icon_mac if os.path.exists(icon_mac) else None,
        bundle_identifier="com.split.videosplitter",
        info_plist={
            "CFBundleName": "Split",
            "CFBundleDisplayName": "Split",
            "CFBundleShortVersionString": "1.0.0",
            "CFBundleVersion": "1.0.0",
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "11.0",
            "NSHumanReadableCopyright": "Split",
            "CFBundleDocumentTypes": [{
                "CFBundleTypeName": "Movie",
                "CFBundleTypeRole": "Viewer",
                "LSItemContentTypes": ["public.movie", "public.mpeg-4"],
            }],
        },
    )
else:
    exe = EXE(
        pyz, a.scripts, a.binaries, a.datas, [],
        name="Split", debug=False, strip=False, upx=True,
        runtime_tmpdir=None,
        console=False,  # コンソール非表示
        icon=icon_win if os.path.exists(icon_win) else None,
    )
