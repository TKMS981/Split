"""フォント・配色・ttk スタイルの定義。

config.COLORS は (ライトモード, ダークモード) のタプルを持つ。
CustomTkinter のウィジェットにはタプルをそのまま渡せば自動で切り替わるが、
tk.Canvas や ttk のように自前で色を指定する部分は color() で単色に解決する。
"""

from __future__ import annotations

import os
import sys
from tkinter import ttk

import customtkinter as ctk

from ..config import COLORS, THEME_SYSTEM

if sys.platform == "darwin":
    UI_FAMILY = "Helvetica Neue"
    MONO_FAMILY = "Menlo"
elif os.name == "nt":
    UI_FAMILY = "Yu Gothic UI"
    MONO_FAMILY = "Consolas"
else:
    UI_FAMILY = "Noto Sans CJK JP"
    MONO_FAMILY = "DejaVu Sans Mono"

_FONT_CACHE: dict = {}


def font(size: int = 13, weight: str = "normal", mono: bool = False):
    """CTkFont をキャッシュ付きで返す (root 作成後に呼ぶこと)。"""
    key = (size, weight, mono)
    cached = _FONT_CACHE.get(key)
    if cached is None:
        cached = ctk.CTkFont(
            family=MONO_FAMILY if mono else UI_FAMILY, size=size, weight=weight
        )
        _FONT_CACHE[key] = cached
    return cached


# ---------------------------------------------------------------------------
# テーマ
# ---------------------------------------------------------------------------
def current_mode() -> str:
    """実際に適用されている外観モード ("light" / "dark")。

    CustomTkinter は "System" を OS 設定に応じて解決した結果を返すため、
    自前描画側はこの値だけを見ればよい。
    """
    try:
        return ctk.get_appearance_mode().lower()
    except Exception:
        return "dark"


def color(key: str) -> str:
    """現在のモードで解決した単色を返す (tk.Canvas / ttk 用)。"""
    value = COLORS.get(key, "#000000")
    if isinstance(value, (tuple, list)):
        return value[1] if current_mode() == "dark" else value[0]
    return value


def setup_appearance(theme: str = THEME_SYSTEM) -> None:
    """外観モードを適用する (root 作成前でも後でも呼べる)。"""
    if theme not in ("System", "Dark", "Light"):
        theme = THEME_SYSTEM
    ctk.set_appearance_mode(theme)
    ctk.set_default_color_theme("dark-blue")


def setup_ttk_styles(root) -> None:
    """クリップ一覧に使う ttk.Treeview を現在のテーマに合わせる。

    テーマ切り替え時にもう一度呼べば配色が更新される。
    """
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except Exception:
        pass

    style.configure(
        "Split.Treeview",
        background=color("panel_alt"),
        fieldbackground=color("panel_alt"),
        foreground=color("text"),
        bordercolor=color("border"),
        borderwidth=0,
        rowheight=27,
        font=(MONO_FAMILY, 11),
    )
    style.configure(
        "Split.Treeview.Heading",
        background=color("panel"),
        foreground=color("text_dim"),
        relief="flat",
        borderwidth=0,
        font=(UI_FAMILY, 11),
    )
    style.map(
        "Split.Treeview",
        background=[("selected", color("accent"))],
        foreground=[("selected", "#ffffff")],
    )
    style.map(
        "Split.Treeview.Heading",
        background=[("active", color("panel_alt"))],
    )
    style.configure(
        "Split.Vertical.TScrollbar",
        background=color("panel_alt"),
        troughcolor=color("panel"),
        bordercolor=color("panel"),
        arrowcolor=color("text_dim"),
        borderwidth=0,
    )
