"""独立したウィンドウで出すダイアログ。

* PlaylistDialog …… フォルダ読み込み時にファイルの並びを確認・調整する
* ProgressDialog …… 時間のかかる処理を裏で走らせ、進み具合を見せる
* ExportResultDialog …… 書き出し結果のサマリと後片付け (フォルダを開く / ログ保存)
* CrashDialog …… 予期しないエラーの案内 (続行 / 終了 / クラッシュレポートを開く)

どちらも CTkToplevel なので、テーマ (ThemeManager) はメインウィンドウと
共通のものが自動で適用される。
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import customtkinter as ctk

from ..config import APP_NAME, COLORS
from ..playlist import SORT_MODES, SORT_NAME, sort_paths, stat_files
from .theme import (PAD_ITEM, PAD_SECTION, apply_window_icon, font,
                    setup_ttk_styles)


class _ModalDialog(ctk.CTkToplevel):
    """親ウィンドウの中央に出る、閉じるまで操作を受け取るウィンドウ。"""

    def __init__(self, parent, title: str, size=(760, 520)) -> None:
        super().__init__(parent)
        self.title(title)
        self.result = None
        self._parent = parent
        self.configure(fg_color=COLORS["bg"])
        self.minsize(*size)
        self.transient(parent)
        # CustomTkinter が自前のロゴを入れてしまう前に設定する
        apply_window_icon(self)
        self.protocol("WM_DELETE_WINDOW", self._on_cancel)
        self.bind("<Escape>", lambda _e: self._on_cancel())
        self._place(size)

    def _place(self, size) -> None:
        """親の中央に置く (画面外へはみ出さないように丸める)。"""
        self.update_idletasks()
        width, height = size
        try:
            x = self._parent.winfo_rootx() + (self._parent.winfo_width() - width) // 2
            y = self._parent.winfo_rooty() + (self._parent.winfo_height() - height) // 3
        except Exception:
            x = y = 100
        x = max(0, min(x, self.winfo_screenwidth() - width))
        y = max(0, min(y, self.winfo_screenheight() - height))
        self.geometry("{}x{}+{}+{}".format(width, height, int(x), int(y)))

    def show(self):
        """閉じられるまで待って結果を返す。"""
        self.update_idletasks()
        try:
            self.grab_set()
        except Exception:
            pass          # 環境によっては掴めないが、動作はする
        self.focus_force()
        self.wait_window()
        return self.result

    def _on_cancel(self) -> None:
        self.result = None
        self.destroy()


class PlaylistDialog(_ModalDialog):
    """フォルダ内の動画を「1 本の連続タイムライン」に並べるダイアログ。

    並び順を選ぶだけでなく、不要なファイルを外したり手動で入れ替えたり
    できる。決定すると並び順そのままのパス一覧を返す。
    """

    def __init__(self, parent, paths: Sequence[str], folder: str = "",
                 sort_mode: str = SORT_NAME,
                 stats: Optional[Dict[str, Tuple[int, float]]] = None) -> None:
        super().__init__(parent, "フォルダの動画を並べる", size=(820, 560))
        self._paths: List[str] = list(paths)
        # 走査時に集めたサイズ・更新日時 (無ければここで 1 回だけ調べる)。
        # 並べ替えや行の移動のたびに stat し直すと、外付け HDD や
        # ネットワークドライブで操作が引っかかる。
        self._stats = dict(stats) if stats else stat_files(self._paths)
        self.sort_var = ctk.StringVar(value=sort_mode)
        self.summary_var = ctk.StringVar(value="")

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        head = ctk.CTkFrame(self, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=PAD_SECTION, pady=(16, 4))
        head.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(head, text=os.path.basename(folder) or "選択したファイル",
                     font=font(16, "bold"), anchor="w").grid(
            row=0, column=0, sticky="w")
        ctk.CTkLabel(head, textvariable=self.summary_var, font=font(11, mono=True),
                     text_color=COLORS["text_dim"], anchor="e").grid(
            row=0, column=1, sticky="e")
        ctk.CTkLabel(
            self,
            text="上から順に 1 本の動画として扱います。分割されたドラレコ素材は"
                 "名前順、カメラをまたぐ場合は日時順が確実です。",
            font=font(11), text_color=COLORS["text_dim"], anchor="w",
            justify="left", wraplength=760).grid(
            row=1, column=0, sticky="ew", padx=PAD_SECTION, pady=(0, 8))

        body = ctk.CTkFrame(self, fg_color="transparent")
        body.grid(row=2, column=0, sticky="nsew", padx=PAD_SECTION)
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(0, weight=1)

        setup_ttk_styles(self)
        wrap = ctk.CTkFrame(body, fg_color=COLORS["field"], corner_radius=8)
        wrap.grid(row=0, column=0, sticky="nsew")
        wrap.grid_columnconfigure(0, weight=1)
        wrap.grid_rowconfigure(0, weight=1)

        columns = ("no", "name", "size", "time")
        self.tree = ttk.Treeview(wrap, columns=columns, show="headings",
                                 style="Split.Treeview", selectmode="browse")
        for key, title, width, anchor in (
                ("no", "#", 48, "center"),
                ("name", "ファイル名", 380, "w"),
                ("size", "サイズ", 110, "e"),
                ("time", "更新日時", 170, "center")):
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, anchor=anchor,
                             stretch=(key == "name"))
        self.tree.grid(row=0, column=0, sticky="nsew", padx=6, pady=6)
        scroll = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview,
                               style="Split.Vertical.TScrollbar")
        scroll.grid(row=0, column=1, sticky="ns", pady=6, padx=(0, 6))
        self.tree.configure(yscrollcommand=scroll.set)

        side = ctk.CTkFrame(body, fg_color="transparent")
        side.grid(row=0, column=1, sticky="n", padx=(PAD_ITEM * 2, 0))
        ctk.CTkLabel(side, text="並び順", font=font(11, "bold"),
                     text_color=COLORS["text_dim"]).pack(anchor="w")
        ctk.CTkOptionMenu(side, variable=self.sort_var, values=list(SORT_MODES),
                          width=124, height=32, font=font(12),
                          command=lambda _v: self._apply_sort(),
                          fg_color=COLORS["field"], button_color=COLORS["border"],
                          button_hover_color=COLORS["accent"]).pack(pady=(3, 12))
        for text, command in (("▲ 上へ", lambda: self._move(-1)),
                              ("▼ 下へ", lambda: self._move(1)),
                              ("この行を外す", self._remove)):
            ctk.CTkButton(side, text=text, width=124, height=32, font=font(12),
                          fg_color=COLORS["panel"], hover_color=COLORS["hover"],
                          text_color=COLORS["text"], command=command).pack(pady=3)

        foot = ctk.CTkFrame(self, fg_color="transparent")
        foot.grid(row=3, column=0, sticky="ew", padx=PAD_SECTION, pady=16)
        foot.grid_columnconfigure(0, weight=1)
        ctk.CTkButton(foot, text="キャンセル", width=110, height=38, font=font(13),
                      fg_color=COLORS["panel"], hover_color=COLORS["hover"],
                      text_color=COLORS["text"], command=self._on_cancel).grid(
            row=0, column=1, padx=(0, 9))
        ctk.CTkButton(foot, text="連続タイムラインとして読み込む", width=236,
                      height=38, font=font(13, "bold"),
                      command=self._on_accept).grid(row=0, column=2)

        self._apply_sort()

    # ------------------------------------------------------------------
    def _apply_sort(self) -> None:
        self._paths = sort_paths(self._paths, self.sort_var.get(), self._stats)
        self._refresh()

    def _refresh(self, select: Optional[int] = None) -> None:
        self.tree.delete(*self.tree.get_children())
        total = 0
        for index, path in enumerate(self._paths):
            size, mtime = self._stats.get(path, (0, 0.0))
            total += size
            self.tree.insert("", "end", iid=str(index), values=(
                index + 1, os.path.basename(path),
                "{:,.1f} MB".format(size / (1024 * 1024)),
                time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime)) if mtime else "-",
            ))
        self.summary_var.set("{} ファイル / {:,.1f} MB".format(
            len(self._paths), total / (1024 * 1024)))
        if select is not None and 0 <= select < len(self._paths):
            self.tree.selection_set(str(select))
            self.tree.see(str(select))

    def _selected(self) -> Optional[int]:
        selection = self.tree.selection()
        return int(selection[0]) if selection else None

    def _move(self, delta: int) -> None:
        index = self._selected()
        if index is None:
            return
        target = index + delta
        if not (0 <= target < len(self._paths)):
            return
        self._paths[index], self._paths[target] = self._paths[target], self._paths[index]
        self._refresh(select=target)

    def _remove(self) -> None:
        index = self._selected()
        if index is None or len(self._paths) <= 1:
            return
        del self._paths[index]
        self._refresh(select=min(index, len(self._paths) - 1))

    def _on_accept(self) -> None:
        if not self._paths:
            return
        self.result = (list(self._paths), self.sort_var.get())
        self.destroy()


class ProgressDialog(_ModalDialog):
    """重い処理をワーカースレッドで実行し、終わるまで進捗を表示する。

    work(report, cancel_event) を別スレッドで呼ぶ。report(見出し, 詳細,
    割合) はどのスレッドから呼んでもよく、割合を None にすると終わりの
    見えない処理として往復表示になる。表示中も Tk のイベントループは
    回り続けるので、メインウィンドウが「応答なし」にならない。

    run() は work の戻り値を返す。キャンセルされたら cancelled が True に
    なって None を返し、work が例外を出したらそれを UI スレッドで送出する。
    キャンセル後のワーカーは待たずに見捨てる (結果は捨てられ、外部
    プロセスは各自のタイムアウトで終わる)。
    """

    POLL_MS = 100

    def __init__(self, parent, title: str, heading: str,
                 stall_after: float = 30.0) -> None:
        super().__init__(parent, title, size=(520, 200))
        self.resizable(False, False)
        self.cancelled = False
        self._stall_after = stall_after
        self._cancel_event = threading.Event()
        self._lock = threading.Lock()
        self._state = (heading, "", None)      # (見出し, 詳細, 割合)
        self._touched = time.monotonic()
        self._began = time.monotonic()
        self._outcome: Optional[tuple] = None   # ("ok", 値) / ("error", 例外)
        self._mode = ""

        self.grid_columnconfigure(0, weight=1)
        self.heading_var = ctk.StringVar(value=heading)
        self.detail_var = ctk.StringVar(value="")
        self.elapsed_var = ctk.StringVar(value="")

        ctk.CTkLabel(self, textvariable=self.heading_var, font=font(15, "bold"),
                     anchor="w").grid(row=0, column=0, sticky="ew",
                                      padx=PAD_SECTION, pady=(20, 4))
        ctk.CTkLabel(self, textvariable=self.detail_var, font=font(11),
                     text_color=COLORS["text_dim"], anchor="w", justify="left",
                     wraplength=460).grid(row=1, column=0, sticky="ew",
                                          padx=PAD_SECTION)
        self.bar = ctk.CTkProgressBar(self, height=10)
        self.bar.grid(row=2, column=0, sticky="ew", padx=PAD_SECTION, pady=(14, 6))
        self.bar.set(0)

        foot = ctk.CTkFrame(self, fg_color="transparent")
        foot.grid(row=3, column=0, sticky="ew", padx=PAD_SECTION, pady=(6, 16))
        foot.grid_columnconfigure(0, weight=1)
        self.elapsed_label = ctk.CTkLabel(
            foot, textvariable=self.elapsed_var, font=font(11),
            text_color=COLORS["text_dim"], anchor="w", justify="left",
            wraplength=340)
        self.elapsed_label.grid(row=0, column=0, sticky="w")
        ctk.CTkButton(foot, text="キャンセル", width=110, height=34, font=font(12),
                      fg_color=COLORS["panel"], hover_color=COLORS["hover"],
                      text_color=COLORS["text"], command=self._on_cancel).grid(
            row=0, column=1)

    # ------------------------------------------------------------------
    def report(self, heading: str, detail: str = "",
               fraction: Optional[float] = None) -> None:
        """ワーカーから進捗を渡す (スレッドセーフ)。"""
        with self._lock:
            self._state = (heading, detail, fraction)
            self._touched = time.monotonic()

    def run(self, work: Callable[..., Any]) -> Any:
        def target() -> None:
            try:
                outcome = ("ok", work(self.report, self._cancel_event))
            except BaseException as exc:      # UI スレッドで扱い直す
                outcome = ("error", exc)
            with self._lock:
                self._outcome = outcome

        threading.Thread(target=target, name="split-progress", daemon=True).start()
        self.after(self.POLL_MS, self._poll)
        self.show()
        if self.cancelled:
            return None
        if self._outcome is None:
            return None
        kind, value = self._outcome
        if kind == "error":
            raise value
        return value

    def _poll(self) -> None:
        if self.cancelled or not self.winfo_exists():
            return
        with self._lock:
            heading, detail, fraction = self._state
            touched, outcome = self._touched, self._outcome
        if outcome is not None:
            self.destroy()
            return

        self.heading_var.set(heading)
        self.detail_var.set(detail)
        mode = "indeterminate" if fraction is None else "determinate"
        if mode != self._mode:
            self.bar.stop()
            self.bar.configure(mode=mode)
            if mode == "indeterminate":
                self.bar.start()
            self._mode = mode
        if fraction is not None:
            self.bar.set(max(0.0, min(1.0, fraction)))

        now = time.monotonic()
        text = "経過 {:.0f} 秒".format(now - self._began)
        stalled = now - touched >= self._stall_after
        if stalled:
            text += " — 応答に時間がかかっています。キャンセルできます。"
        self.elapsed_var.set(text)
        self.elapsed_label.configure(
            text_color=COLORS["danger"] if stalled else COLORS["text_dim"])
        self.after(self.POLL_MS, self._poll)

    def _on_cancel(self) -> None:
        self.cancelled = True
        self._cancel_event.set()
        try:
            self.bar.stop()
        except Exception:
            pass
        super()._on_cancel()


class ExportResultDialog(_ModalDialog):
    """書き出し結果のサマリを出し、そのまま後片付けまでできるダイアログ。"""

    def __init__(self, parent, title: str, summary_text: str, output_dir: str,
                 on_open: Optional[Callable[[], None]] = None,
                 failed: bool = False) -> None:
        super().__init__(parent, "書き出し結果", size=(720, 520))
        self._text = summary_text
        self._output_dir = output_dir
        self._on_open = on_open

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        ctk.CTkLabel(self, text=title, font=font(17, "bold"),
                     text_color=COLORS["danger"] if failed else COLORS["accent"],
                     anchor="w").grid(row=0, column=0, sticky="ew",
                                      padx=PAD_SECTION, pady=(18, 2))
        ctk.CTkLabel(self, text="出力先: {}".format(output_dir or "-"),
                     font=font(11, mono=True), text_color=COLORS["text_dim"],
                     anchor="w", wraplength=660, justify="left").grid(
            row=1, column=0, sticky="ew", padx=PAD_SECTION, pady=(0, 10))

        # 等幅 (Consolas) は日本語を代替フォントで描くため、環境によっては
        # 一部の漢字が欠ける。ログは UI フォントで出して取りこぼしを避ける。
        box = ctk.CTkTextbox(self, font=font(12), wrap="none",
                             fg_color=COLORS["field"], text_color=COLORS["text"])
        box.grid(row=2, column=0, sticky="nsew", padx=PAD_SECTION)
        box.insert("1.0", summary_text)
        box.configure(state="disabled")

        foot = ctk.CTkFrame(self, fg_color="transparent")
        foot.grid(row=3, column=0, sticky="ew", padx=PAD_SECTION, pady=16)
        foot.grid_columnconfigure(0, weight=1)
        ctk.CTkButton(foot, text="ログを保存…", width=120, height=38, font=font(12),
                      fg_color=COLORS["panel"], hover_color=COLORS["hover"],
                      text_color=COLORS["text"], command=self._save_log).grid(
            row=0, column=1, padx=(0, 9))
        self.open_button = ctk.CTkButton(
            foot, text="出力フォルダを開く", width=170, height=38,
            font=font(13, "bold"), command=self._open_folder)
        self.open_button.grid(row=0, column=2, padx=(0, 9))
        if not output_dir or not os.path.isdir(output_dir):
            self.open_button.configure(state="disabled")
        ctk.CTkButton(foot, text="閉じる", width=96, height=38, font=font(12),
                      fg_color=COLORS["panel"], hover_color=COLORS["hover"],
                      text_color=COLORS["text"], command=self._on_cancel).grid(
            row=0, column=3)

    def _open_folder(self) -> None:
        if self._on_open is not None:
            self._on_open()

    def _save_log(self) -> None:
        initial = "split_export_{}.txt".format(time.strftime("%Y%m%d_%H%M%S"))
        path = filedialog.asksaveasfilename(
            parent=self, title="書き出しログを保存", defaultextension=".txt",
            initialfile=initial, initialdir=self._output_dir or None,
            filetypes=[("テキスト", "*.txt"), ("すべてのファイル", "*.*")])
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(self._text)
        except OSError as exc:
            messagebox.showerror(APP_NAME, "ログを保存できませんでした。\n{}".format(exc),
                                 parent=self)
            return
        messagebox.showinfo(APP_NAME, "ログを保存しました。\n{}".format(path),
                            parent=self)


def open_with_system(path: str) -> bool:
    """ファイルやフォルダを OS の既定のアプリで開く。開けたら True。"""
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", path], stdin=subprocess.DEVNULL)
        elif sys.platform == "win32":
            os.startfile(path)  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", path], stdin=subprocess.DEVNULL)
        return True
    except OSError:
        return False


class CrashDialog(_ModalDialog):
    """予期しないエラーの案内。

    result は "continue" (続行) か "quit" (終了)。閉じるボタンは続行と同じ扱い。
    表示に使う部品はできるだけ少なくしてある (壊れかけた状態でも出せるように)。
    """

    def __init__(self, parent, info) -> None:
        super().__init__(parent, "{} - 予期しないエラー".format(APP_NAME), size=(600, 360))
        self.result = "continue"
        self._report = str(info.report_path) if info.report_path else ""

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)
        ctk.CTkLabel(self, text="予期しないエラーが発生しました", font=font(17, "bold"),
                     text_color=COLORS["danger"], anchor="w").grid(
            row=0, column=0, sticky="ew", padx=PAD_SECTION, pady=(18, 4))
        ctk.CTkLabel(
            self, font=font(12), text_color=COLORS["text"], anchor="w", justify="left",
            wraplength=560,
            text="作業はこのまま続けられます。動作がおかしいときは、プロジェクトを保存して"
                 "から {} を再起動してください。".format(APP_NAME)).grid(
            row=1, column=0, sticky="new", padx=PAD_SECTION, pady=(0, 8))

        detail = "{}\n\n発生場所: {}".format(info.summary, info.where)
        if self._report:
            detail += "\n詳細はクラッシュレポートに記録しました:\n{}".format(self._report)
        box = ctk.CTkTextbox(self, font=font(11), wrap="word",
                             fg_color=COLORS["field"], text_color=COLORS["text"])
        box.grid(row=2, column=0, sticky="nsew", padx=PAD_SECTION)
        box.insert("1.0", detail)
        box.configure(state="disabled")

        foot = ctk.CTkFrame(self, fg_color="transparent")
        foot.grid(row=3, column=0, sticky="ew", padx=PAD_SECTION, pady=16)
        foot.grid_columnconfigure(1, weight=1)
        report_button = ctk.CTkButton(
            foot, text="レポートを開く", width=128, height=36, font=font(12),
            fg_color=COLORS["panel"], hover_color=COLORS["hover"],
            text_color=COLORS["text"], command=self._open_report)
        report_button.grid(row=0, column=0)
        if not self._report or not os.path.isfile(self._report):
            report_button.configure(state="disabled")
        ctk.CTkButton(foot, text="{} を終了".format(APP_NAME), width=120, height=36,
                      font=font(12), fg_color=COLORS["danger"],
                      hover_color=COLORS["danger_hover"],
                      command=self._on_quit).grid(row=0, column=2, padx=(0, 9))
        ctk.CTkButton(foot, text="続行", width=96, height=36, font=font(13, "bold"),
                      command=self._on_continue).grid(row=0, column=3)
        self.bind("<Return>", lambda _e: self._on_continue())

    def _open_report(self) -> None:
        if not open_with_system(self._report):
            messagebox.showerror(APP_NAME, "レポートを開けませんでした。\n{}".format(self._report),
                                 parent=self)

    def _on_continue(self) -> None:
        self.result = "continue"
        self.destroy()

    def _on_quit(self) -> None:
        self.result = "quit"
        self.destroy()

    def _on_cancel(self) -> None:
        self.result = "continue"
        self.destroy()
