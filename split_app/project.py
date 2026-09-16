"""切り出し作業の保存と復元 (.splitproj)。

中身は JSON なので、テキストエディタで開いて確認したり、他のツールから
生成したりできる。保存するのは「やり直せるだけの情報」に絞っている。

* 入力ファイル (単体 / フォルダ読み込みの並び順そのまま)
* In / Out と切り出しリスト (名前とメモを含む)
* 出力設定 (形式・音声・画質・無劣化カット・吸着・命名規則・結合・クロップ)

動画そのものは保存しない。プロジェクトを他の PC へ渡す場合に備えて、
パスは絶対パスとプロジェクトからの相対パスの両方を書き出し、読み込み時に
絶対パスが見つからなければ相対パスで探し直す。
"""

from __future__ import annotations

import datetime as _datetime
import json
import os
from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

from .clips import Clip
from .config import (APP_NAME, APP_VERSION, AUDIO_BOTH, DEFAULT_NAME_TEMPLATE,
                     PRESET_ORIGINAL, SAME_AS_SOURCE)

PROJECT_EXTENSION = ".splitproj"
PROJECT_FILETYPES = [
    ("Split プロジェクト", "*" + PROJECT_EXTENSION),
    ("すべてのファイル", "*.*"),
]

# 保存形式の版。読み込み時に未知の版を弾くために使う。
FORMAT_VERSION = 1


class ProjectError(RuntimeError):
    """プロジェクトを読み込めなかったとき。"""


@dataclass
class ProjectData:
    """プロジェクト 1 件分の内容。"""

    # --- 入力 ---
    paths: List[str] = field(default_factory=list)
    # --- 編集状態 ---
    clips: List[Clip] = field(default_factory=list)
    in_point: Optional[float] = None
    out_point: Optional[float] = None
    position: float = 0.0
    # --- 出力設定 ---
    output_dir: str = ""
    container: str = SAME_AS_SOURCE
    audio_mode: str = AUDIO_BOTH
    video_preset: str = PRESET_ORIGINAL
    stream_copy: bool = True
    snap_keyframes: bool = True
    name_template: str = DEFAULT_NAME_TEMPLATE
    merge_clips: bool = False
    crop: Optional[Tuple[float, float, float, float]] = None
    # --- 表示 ---
    mode: str = ""
    show_waveform: bool = True
    loop: bool = False
    # --- 付帯情報 ---
    saved_at: str = ""
    app_version: str = ""

    @property
    def is_playlist(self) -> bool:
        return len(self.paths) > 1

    def describe(self) -> str:
        parts = ["{} ファイル".format(len(self.paths)) if self.is_playlist
                 else os.path.basename(self.paths[0]) if self.paths else "入力なし",
                 "クリップ {} 件".format(len(self.clips))]
        if self.saved_at:
            parts.append(self.saved_at.replace("T", " ")[:16])
        return " / ".join(parts)


# ---------------------------------------------------------------------------
# 保存
# ---------------------------------------------------------------------------
def _relative(path: str, base_dir: str) -> str:
    """プロジェクトから見た相対パス (別ドライブなどで作れなければ空)。"""
    try:
        return os.path.relpath(path, base_dir).replace("\\", "/")
    except ValueError:
        return ""


def to_dict(data: ProjectData, project_path: str = "") -> dict:
    base_dir = os.path.dirname(os.path.abspath(project_path)) if project_path else ""
    sources = []
    for path in data.paths:
        absolute = os.path.abspath(path)
        entry = {"path": absolute}
        if base_dir:
            relative = _relative(absolute, base_dir)
            if relative:
                entry["relative"] = relative
        sources.append(entry)

    return {
        "app": APP_NAME,
        "format": FORMAT_VERSION,
        "app_version": APP_VERSION,
        "saved_at": _datetime.datetime.now().replace(microsecond=0).isoformat(),
        "sources": sources,
        "edit": {
            "in_point": data.in_point,
            "out_point": data.out_point,
            "position": round(float(data.position or 0.0), 3),
            "clips": [clip.to_dict() for clip in data.clips],
        },
        "export": {
            "output_dir": data.output_dir,
            "container": data.container,
            "audio_mode": data.audio_mode,
            "video_preset": data.video_preset,
            "stream_copy": bool(data.stream_copy),
            "snap_keyframes": bool(data.snap_keyframes),
            "name_template": data.name_template,
            "merge_clips": bool(data.merge_clips),
            "crop": list(data.crop) if data.crop else None,
        },
        "view": {
            "mode": data.mode,
            "show_waveform": bool(data.show_waveform),
            "loop": bool(data.loop),
        },
    }


def save(path: str, data: ProjectData) -> None:
    """プロジェクトを書き出す。失敗時は OSError を送出する。"""
    payload = to_dict(data, path)
    directory = os.path.dirname(os.path.abspath(path))
    if directory:
        os.makedirs(directory, exist_ok=True)
    # 途中で落ちても元のファイルを壊さないよう、書き切ってから差し替える
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    os.replace(temporary, path)


# ---------------------------------------------------------------------------
# 読み込み
# ---------------------------------------------------------------------------
def _resolve(entry, base_dir: str) -> str:
    """保存されたパスを、いまの環境で開けるパスへ直す。"""
    if isinstance(entry, str):
        candidates = [entry]
    else:
        candidates = [entry.get("path") or ""]
        relative = entry.get("relative")
        if relative:
            candidates.append(os.path.normpath(os.path.join(base_dir, relative)))
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    return candidates[0] if candidates else ""


def from_dict(payload: dict, project_path: str = "") -> ProjectData:
    if not isinstance(payload, dict):
        raise ProjectError("プロジェクトの形式が不正です。")
    version = payload.get("format")
    if version is not None and int(version) > FORMAT_VERSION:
        raise ProjectError(
            "このプロジェクトは新しい版の {} で作られています (format {})。".format(
                APP_NAME, version))

    base_dir = os.path.dirname(os.path.abspath(project_path)) if project_path else ""
    sources = payload.get("sources") or []
    paths = [_resolve(entry, base_dir) for entry in sources]
    paths = [path for path in paths if path]

    edit = payload.get("edit") or {}
    export = payload.get("export") or {}
    view = payload.get("view") or {}

    crop = export.get("crop")
    crop_value = None
    if isinstance(crop, (list, tuple)) and len(crop) == 4:
        try:
            crop_value = tuple(float(v) for v in crop)
        except (TypeError, ValueError):
            crop_value = None

    def number(value):
        try:
            return None if value is None else float(value)
        except (TypeError, ValueError):
            return None

    clips = []
    for raw in edit.get("clips") or []:
        if isinstance(raw, dict):
            try:
                clips.append(Clip.from_dict(raw))
            except (TypeError, ValueError):
                continue

    return ProjectData(
        paths=paths,
        clips=clips,
        in_point=number(edit.get("in_point")),
        out_point=number(edit.get("out_point")),
        position=number(edit.get("position")) or 0.0,
        output_dir=str(export.get("output_dir") or ""),
        container=str(export.get("container") or SAME_AS_SOURCE),
        audio_mode=str(export.get("audio_mode") or AUDIO_BOTH),
        video_preset=str(export.get("video_preset") or PRESET_ORIGINAL),
        stream_copy=bool(export.get("stream_copy", True)),
        snap_keyframes=bool(export.get("snap_keyframes", True)),
        name_template=str(export.get("name_template") or DEFAULT_NAME_TEMPLATE),
        merge_clips=bool(export.get("merge_clips", False)),
        crop=crop_value,
        mode=str(view.get("mode") or ""),
        show_waveform=bool(view.get("show_waveform", True)),
        loop=bool(view.get("loop", False)),
        saved_at=str(payload.get("saved_at") or ""),
        app_version=str(payload.get("app_version") or ""),
    )


def load(path: str) -> ProjectData:
    """プロジェクトを読み込む。失敗時は ProjectError を送出する。"""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except OSError as exc:
        raise ProjectError("ファイルを開けませんでした: {}".format(exc))
    except ValueError as exc:
        raise ProjectError("JSON として読めませんでした: {}".format(exc))
    data = from_dict(payload, path)
    if not data.paths:
        raise ProjectError("入力ファイルが 1 つも記録されていません。")
    return data


def missing_files(data: ProjectData) -> List[str]:
    """記録されていたのに見つからないファイルの一覧。"""
    return [path for path in data.paths if not os.path.isfile(path)]


def default_filename(paths: Sequence[str]) -> str:
    """保存ダイアログの初期ファイル名。"""
    if not paths:
        return "project" + PROJECT_EXTENSION
    stem = os.path.splitext(os.path.basename(paths[0]))[0]
    if len(paths) > 1:
        folder = os.path.basename(os.path.dirname(paths[0]))
        stem = folder or stem
    return (stem or "project") + PROJECT_EXTENSION
