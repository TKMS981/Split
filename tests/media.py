"""テスト用の短い動画を ffmpeg の lavfi で作る小道具。"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from typing import Optional, Sequence

from split_app import ffmpeg_tools

_DIR = tempfile.mkdtemp(prefix="split_test_media_")


def ffmpeg_or_skip() -> str:
    path = ffmpeg_tools.find_ffmpeg()
    if not path:
        raise unittest.SkipTest("ffmpeg が見つかりません")
    return path


def make(name: str, args: Sequence[str]) -> str:
    """ffmpeg に args を渡して _DIR/name を作る (作成済みなら使い回す)。"""
    out = os.path.join(_DIR, name)
    if os.path.isfile(out):
        return out
    ffmpeg = ffmpeg_or_skip()
    completed = subprocess.run([ffmpeg, "-v", "error", "-y"] + list(args) + [out],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.PIPE, timeout=120)
    if completed.returncode != 0 or not os.path.isfile(out):
        raise unittest.SkipTest("テスト動画を作れませんでした: {}".format(
            completed.stderr.decode("utf-8", "replace")[-300:]))
    return out


def scene_clip(colors: Sequence[str] = ("red", "blue", "green"),
               seconds: float = 1.0, audio: bool = False,
               name: Optional[str] = None) -> str:
    """色が seconds ごとに切り替わる映像 (切り替わりは seconds の倍数)。"""
    inputs = []
    for tint in colors:
        inputs += ["-f", "lavfi", "-i",
                   "color=c={}:s=320x180:r=25:d={}".format(tint, seconds)]
    count = len(colors)
    graph = "".join("[{}]".format(i) for i in range(count)) + \
        "concat=n={}:v=1:a=0[v]".format(count)
    args = inputs + ["-filter_complex", graph, "-map", "[v]"]
    if audio:
        args += ["-f", "lavfi", "-t", str(seconds * count), "-i", "sine=f=440",
                 "-map", "{}:a".format(count), "-c:a", "aac"]
    args += ["-c:v", "mpeg4", "-q:v", "3"]
    return make(name or "scenes_{}_{}{}.mp4".format("-".join(colors), seconds,
                                                     "_a" if audio else ""), args)


def tone_with_silence() -> str:
    """0-2 秒は大きな音、2-4 秒は無音、4-6 秒は小さな音。"""
    return make("tone_silence.wav", [
        "-f", "lavfi", "-i",
        "aevalsrc='if(lt(t,2),0.9*sin(2*PI*440*t),if(lt(t,4),0,0.1*sin(2*PI*440*t)))'"
        ":s=48000:d=6",
    ])
