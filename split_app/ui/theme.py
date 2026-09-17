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

from ..config import COLORS, ON_ACCENT_TEXT, THEME_SYSTEM, asset_path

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

# ---------------------------------------------------------------------------
# デザイントークン
# ---------------------------------------------------------------------------
# 角丸は「カード > コントロール > 小物」の 3 段階に統一する。
# 個々のウィジェットに数値を散らすと必ずばらつくので、ここだけを見ればよい
# ようにしている。
RADIUS_CARD = 12        # パネル / カード状のまとまり
RADIUS_CONTROL = 9      # ボタン・入力欄・メニュー
RADIUS_SMALL = 7        # チェックボックスなどの小物
RADIUS_PILL = 1000      # スライダー / プログレスバー (完全な丸)

# 余白。窮屈にならない下限値。
PAD_SECTION = 18        # セクションの左右
PAD_ROW = 12            # 行の上下
PAD_ITEM = 6            # 隣り合う部品の間隔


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


def _apply_design_tokens() -> None:
    """CustomTkinter の既定テーマを Split のデザインで上書きする。

    ウィジェットごとに corner_radius や色を書いて回ると必ず取りこぼしが出る
    (OptionMenu のドロップダウンなど、こちらから触らない部分もある) ので、
    ThemeManager の既定値そのものを差し替える。
    set_default_color_theme() が辞書を読み直すため、必ずその後に呼ぶこと。
    """
    theme = ctk.ThemeManager.theme

    def merge(widget: str, **values) -> None:
        entry = theme.get(widget)
        if entry is None:
            return
        for key, value in values.items():
            entry[key] = list(value) if isinstance(value, tuple) else value

    merge("CTk", fg_color=COLORS["bg"])
    merge("CTkToplevel", fg_color=COLORS["bg"])
    merge("CTkFrame",
          corner_radius=RADIUS_CARD, border_width=0,
          fg_color=COLORS["panel"], top_fg_color=COLORS["panel_alt"],
          border_color=COLORS["border"])
    merge("CTkLabel", text_color=COLORS["text"])
    merge("CTkButton",
          corner_radius=RADIUS_CONTROL, border_width=0,
          fg_color=COLORS["accent"], hover_color=COLORS["accent_hover"],
          border_color=COLORS["border"], text_color=ON_ACCENT_TEXT,
          text_color_disabled=COLORS["text_dim"])
    # 入力欄は面より一段明るく (ダーク) / 白 (ライト) にして、
    # 1px のスモーキーな輪郭で囲む。2px 枠は野暮ったいので薄くする。
    merge("CTkEntry",
          corner_radius=RADIUS_CONTROL, border_width=1,
          fg_color=COLORS["field"], border_color=COLORS["border"],
          text_color=COLORS["text"], placeholder_text_color=COLORS["text_dim"])
    merge("CTkTextbox",
          corner_radius=RADIUS_CONTROL, border_width=1,
          fg_color=COLORS["field"], border_color=COLORS["border"],
          text_color=COLORS["text"])
    merge("CTkCheckBox",
          corner_radius=RADIUS_SMALL, border_width=2,
          fg_color=COLORS["accent"], hover_color=COLORS["accent_hover"],
          border_color=COLORS["border"], checkmark_color="#ffffff",
          text_color=COLORS["text"], text_color_disabled=COLORS["text_dim"])
    merge("CTkRadioButton",
          border_width_checked=5, border_width_unchecked=2,
          fg_color=COLORS["accent"], hover_color=COLORS["accent_hover"],
          border_color=COLORS["border"], text_color=COLORS["text"])
    merge("CTkOptionMenu",
          corner_radius=RADIUS_CONTROL,
          fg_color=COLORS["field"], button_color=COLORS["border"],
          button_hover_color=COLORS["accent"], text_color=COLORS["text"],
          text_color_disabled=COLORS["text_dim"])
    merge("CTkComboBox",
          corner_radius=RADIUS_CONTROL, border_width=1,
          fg_color=COLORS["field"], border_color=COLORS["border"],
          button_color=COLORS["border"], button_hover_color=COLORS["accent"],
          text_color=COLORS["text"])
    merge("DropdownMenu",
          fg_color=COLORS["panel"], hover_color=COLORS["hover"],
          text_color=COLORS["text"])
    merge("CTkSegmentedButton",
          corner_radius=RADIUS_CONTROL, border_width=2,
          fg_color=COLORS["panel"], unselected_color=COLORS["panel"],
          unselected_hover_color=COLORS["hover"],
          selected_color=COLORS["accent"],
          selected_hover_color=COLORS["accent_hover"],
          text_color=COLORS["text"], text_color_disabled=COLORS["text_dim"])
    merge("CTkProgressBar",
          corner_radius=RADIUS_PILL, border_width=0,
          fg_color=COLORS["track"], progress_color=COLORS["accent"])
    merge("CTkSlider",
          corner_radius=RADIUS_PILL, button_corner_radius=RADIUS_PILL,
          border_width=5, button_length=0,
          fg_color=COLORS["track"], progress_color=COLORS["accent"],
          button_color=COLORS["accent"], button_hover_color=COLORS["accent_hover"])
    merge("CTkSwitch",
          corner_radius=RADIUS_PILL, border_width=3, button_length=0,
          fg_color=COLORS["track"], progress_color=COLORS["accent"],
          button_color=("#ffffff", "#f2f3f7"),
          button_hover_color=("#ffffff", "#ffffff"),
          text_color=COLORS["text"], text_color_disabled=COLORS["text_dim"])
    merge("CTkScrollbar",
          corner_radius=RADIUS_PILL, border_spacing=4, fg_color="transparent",
          button_color=COLORS["border"], button_hover_color=COLORS["text_dim"])


# ウィンドウアイコンの画像。Tk インタプリタ (ルートウィンドウ) ごとに 1 枚だけ持つ。
# 以前はダイアログを開くたびに作ってリストへ足していたため、開いた回数だけ
# 画像が溜まり続けていた。
_ICON_ATTR = "_split_icon_photo"


def apply_window_icon(window) -> None:
    """ウィンドウとタスクバーのアイコンを Split のものにする。

    実行ファイルへ埋め込んだアイコンが使われるのはエクスプローラや
    ショートカットで、起動中のウィンドウ (= タスクバーのボタン) には
    別途ウィンドウ側へ設定する必要がある。

    これを呼ばないと CustomTkinter が 200ms 後に自前のロゴを設定してしまう
    (iconbitmap を先に呼んだウィンドウは上書きしない作りになっている)。
    """
    ico = asset_path("icon.ico")
    if ico is not None:
        try:
            if sys.platform == "win32":
                # -default は以降に開くダイアログにも効く
                window.iconbitmap(default=str(ico))
            window.iconbitmap(str(ico))
            return
        except Exception:
            pass

    png = asset_path("icon.png")
    if png is None:
        return
    try:      # ico を扱えない環境 (macOS / Linux) はビットマップで設定する
        from PIL import Image, ImageTk

        root = window._root()
        photo = getattr(root, _ICON_ATTR, None)
        if photo is None:
            photo = ImageTk.PhotoImage(
                Image.open(str(png)).resize((64, 64), Image.LANCZOS), master=root)
            # Python 側の参照が消えると Tk の画像も消えるので、ルートに持たせる
            # (ルートが破棄されれば一緒に解放される)
            setattr(root, _ICON_ATTR, photo)
        window.iconphoto(True, photo)
    except Exception:
        pass


def setup_appearance(theme: str = THEME_SYSTEM) -> None:
    """外観モードを適用する (root 作成前でも後でも呼べる)。"""
    if theme not in ("System", "Dark", "Light"):
        theme = THEME_SYSTEM
    ctk.set_appearance_mode(theme)
    ctk.set_default_color_theme("dark-blue")
    _apply_design_tokens()


def setup_ttk_styles(root) -> None:
    """クリップ一覧に使う ttk.Treeview を現在のテーマに合わせる。

    テーマ切り替え時にもう一度呼べば配色が更新される。
    """
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except Exception:
        pass

    # 行間を広めに取り、見出しは小さく淡く。枠線は描かず、面の明度差だけで
    # 表を成立させる (macOS の一覧表示に寄せた見え方)。
    style.configure(
        "Split.Treeview",
        background=color("field"),
        fieldbackground=color("field"),
        foreground=color("text"),
        bordercolor=color("border"),
        borderwidth=0,
        rowheight=28,
        font=(MONO_FAMILY, 10),
    )
    style.configure(
        "Split.Treeview.Heading",
        background=color("panel_alt"),
        foreground=color("text_dim"),
        relief="flat",
        borderwidth=0,
        padding=(6, 7),
        font=(UI_FAMILY, 10, "bold"),
    )
    style.map(
        "Split.Treeview",
        background=[("selected", color("accent"))],
        foreground=[("selected", "#ffffff")],
    )
    style.map(
        "Split.Treeview.Heading",
        background=[("active", color("hover"))],
        foreground=[("active", color("text"))],
    )
    # スクロールバーは矢印を消して細いつまみだけにする。
    style.configure(
        "Split.Vertical.TScrollbar",
        background=color("border"),
        troughcolor=color("field"),
        bordercolor=color("field"),
        arrowcolor=color("field"),
        arrowsize=0,
        borderwidth=0,
        relief="flat",
        width=10,
    )
    style.map(
        "Split.Vertical.TScrollbar",
        background=[("active", color("text_dim"))],
    )
