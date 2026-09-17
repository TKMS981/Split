"""書き出しの進捗を OS のタスクバー / Dock のアイコンに出す。

* Windows: ITaskbarList3 (SetProgressValue / SetProgressState) を ctypes の
  COM 呼び出しで使う。失敗時は赤いバー (TBPF_ERROR) にする。
* macOS: Dock のアイコン画像そのものを差し替える。Pillow でアイコンの下部に
  進捗バーを描き、NSApplication の applicationIconImage に設定する。
  NSDockTile に NSProgressIndicator を載せる方法は、Python からビューを
  作る手間が大きいので採らない。終わったら元のアイコンに戻す。

どちらも追加のライブラリは使わない。OS の API を呼べない環境 (Linux など)
では何もしない。表示は補助的な機能なので、呼び出しに失敗したら以後は
黙って無効にする (書き出しを止めない)。

いずれの呼び出しも Tk のメインスレッドから行うこと (macOS の AppKit と
Windows の COM アパートメントはスレッドに結び付くため)。
"""

from __future__ import annotations

import ctypes
import ctypes.util
import io
import logging
import sys
from typing import Optional

from ..config import asset_path

_log = logging.getLogger("split.taskbar")


class TaskbarProgress:
    """ウィンドウに紐付いた進捗表示。set() は 1% 単位に間引いて反映する。"""

    def __init__(self, window) -> None:
        self._window = window
        self._backend = None
        self._tried = False
        self._last: Optional[tuple] = None

    @property
    def backend_name(self) -> str:
        backend = self._get_backend()
        return backend.name if backend is not None else ""

    def set(self, fraction: float, error: bool = False) -> None:
        """進捗 (0.0-1.0) を表示する。error=True なら失敗の色にする。"""
        percent = int(max(0.0, min(1.0, fraction)) * 100)
        key = (percent, bool(error))
        if key == self._last:
            return
        self._call("set", percent, bool(error))
        self._last = key

    def clear(self) -> None:
        """表示を消して元に戻す。"""
        if self._last is None:
            return
        self._call("clear")
        self._last = None

    # ------------------------------------------------------------------
    def _get_backend(self):
        if not self._tried:
            self._tried = True
            try:
                if sys.platform == "win32":
                    self._backend = _WindowsTaskbar(self._window)
                elif sys.platform == "darwin":
                    self._backend = _MacDockIcon()
            except Exception as exc:
                _log.info("タスクバー/Dock の進捗表示は使えません: %s", exc)
                self._backend = None
        return self._backend

    def _call(self, method: str, *args) -> None:
        backend = self._get_backend()
        if backend is None:
            return
        try:
            getattr(backend, method)(*args)
        except Exception as exc:
            _log.warning("タスクバー/Dock の進捗表示を止めます: %s", exc)
            self._backend = None


# ---------------------------------------------------------------------------
# Windows: ITaskbarList3
# ---------------------------------------------------------------------------
_CLSID_TASKBAR_LIST = "{56FDF344-FD6D-11d0-958A-006097C9A090}"
_IID_ITASKBAR_LIST3 = "{EA1AFB91-9E28-4B86-90E9-9E9F8A5EEFAF}"
_CLSCTX_INPROC_SERVER = 0x1
_TBPF_NOPROGRESS = 0x0
_TBPF_NORMAL = 0x2
_TBPF_ERROR = 0x4
# vtable の位置: IUnknown (0-2) → ITaskbarList (HrInit=3 … SetActiveAlt=7)
# → ITaskbarList2 (MarkFullscreenWindow=8) → ITaskbarList3 (SetProgressValue=9, SetProgressState=10)
_VT_HR_INIT = 3
_VT_SET_PROGRESS_VALUE = 9
_VT_SET_PROGRESS_STATE = 10


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_ubyte * 8)]


class _WindowsTaskbar:
    name = "ITaskbarList3"

    def __init__(self, window) -> None:
        from ctypes import wintypes

        ole32 = ctypes.windll.ole32
        # Tk (tkdnd の OLE) が先に初期化済みなら S_FALSE / RPC_E_CHANGED_MODE が
        # 返るが、どちらでも COM は使えるので結果は見ない
        ole32.CoInitialize(None)

        clsid, iid = _GUID(), _GUID()
        ole32.CLSIDFromString(ctypes.c_wchar_p(_CLSID_TASKBAR_LIST), ctypes.byref(clsid))
        ole32.CLSIDFromString(ctypes.c_wchar_p(_IID_ITASKBAR_LIST3), ctypes.byref(iid))
        self._obj = ctypes.c_void_p()
        hr = ole32.CoCreateInstance(ctypes.byref(clsid), None, _CLSCTX_INPROC_SERVER,
                                    ctypes.byref(iid), ctypes.byref(self._obj))
        if hr != 0 or not self._obj:
            raise OSError("CoCreateInstance(TaskbarList) failed: 0x{:08X}".format(hr & 0xFFFFFFFF))

        vtable = ctypes.cast(self._obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        prototype = ctypes.WINFUNCTYPE
        self._hr_init = prototype(ctypes.c_long, ctypes.c_void_p)(vtable[_VT_HR_INIT])
        self._set_value = prototype(ctypes.c_long, ctypes.c_void_p, wintypes.HWND,
                                    ctypes.c_ulonglong, ctypes.c_ulonglong
                                    )(vtable[_VT_SET_PROGRESS_VALUE])
        self._set_state = prototype(ctypes.c_long, ctypes.c_void_p, wintypes.HWND,
                                    ctypes.c_int)(vtable[_VT_SET_PROGRESS_STATE])
        self._check(self._hr_init(self._obj), "HrInit")
        # タスクバーのボタンを持つのは Tk の外枠ウィンドウ
        self._hwnd = int(window.wm_frame(), 16)

    @staticmethod
    def _check(hr: int, what: str) -> None:
        if hr < 0:
            raise OSError("{} failed: 0x{:08X}".format(what, hr & 0xFFFFFFFF))

    def set(self, percent: int, error: bool) -> None:
        self._check(self._set_state(self._obj, self._hwnd,
                                    _TBPF_ERROR if error else _TBPF_NORMAL), "SetProgressState")
        self._check(self._set_value(self._obj, self._hwnd, percent, 100), "SetProgressValue")

    def clear(self) -> None:
        self._check(self._set_state(self._obj, self._hwnd, _TBPF_NOPROGRESS),
                    "SetProgressState")


# ---------------------------------------------------------------------------
# macOS: Dock アイコンの差し替え
# ---------------------------------------------------------------------------
class _ObjC:
    """objc_msgSend を型付きで呼ぶための最小限の橋渡し。

    objc_msgSend は可変長引数の関数として呼ぶと arm64 で引数が壊れるため、
    呼び出しごとに正確な関数型へキャストしてから使う。
    """

    def __init__(self) -> None:
        path = ctypes.util.find_library("objc")
        if not path:
            raise OSError("libobjc not found")
        lib = ctypes.cdll.LoadLibrary(path)
        lib.objc_getClass.restype = ctypes.c_void_p
        lib.objc_getClass.argtypes = [ctypes.c_char_p]
        lib.sel_registerName.restype = ctypes.c_void_p
        lib.sel_registerName.argtypes = [ctypes.c_char_p]
        self._lib = lib
        self._address = ctypes.cast(lib.objc_msgSend, ctypes.c_void_p).value
        self._prototypes: dict = {}

    def cls(self, name: str) -> int:
        value = self._lib.objc_getClass(name.encode("ascii"))
        if not value:
            raise OSError("Objective-C class {} not found".format(name))
        return value

    def send(self, receiver, selector: str, *args, restype=ctypes.c_void_p, argtypes=()):
        key = (restype, tuple(argtypes))
        function = self._prototypes.get(key)
        if function is None:
            function = ctypes.CFUNCTYPE(restype, ctypes.c_void_p, ctypes.c_void_p,
                                        *argtypes)(self._address)
            self._prototypes[key] = function
        return function(receiver, self._lib.sel_registerName(selector.encode("ascii")), *args)


class _MacDockIcon:
    name = "Dock"
    SIZE = 256

    def __init__(self) -> None:
        self._objc = _ObjC()
        # AppKit が読み込まれていない (Tk の前) なら例外にする
        self._app = self._objc.send(self._objc.cls("NSApplication"), "sharedApplication")
        if not self._app:
            raise OSError("NSApplication is not available")
        self._base = None           # 進捗を描く元のアイコン (PIL)
        self._original = None       # 進捗を出す前のアイコンの写し (NSImage)

    def _base_icon(self):
        if self._base is None:
            from PIL import Image

            path = asset_path("icon.png")
            if path is None:
                raise OSError("icon.png not found")
            self._base = Image.open(str(path)).convert("RGBA").resize(
                (self.SIZE, self.SIZE), Image.LANCZOS)
        return self._base

    def set(self, percent: int, error: bool) -> None:
        if self._original is None:
            self._original = self._snapshot_icon()
        self._apply(self._render(percent, error))

    def _snapshot_icon(self) -> int:
        """いまのアイコンを画像データとして写し取った NSImage (所有権つき)。

        アイコンを設定していないアプリの applicationIconImage は、「その時点の
        アプリアイコン」を動的に指す画像を返す。これを retain して戻しても
        進捗入りのアイコンを指したままで元に戻らない (copy しても同じだった。
        実測)。そのため画素データごと複製しておく。
        """
        objc = self._objc
        current = objc.send(self._app, "applicationIconImage")
        tiff = objc.send(current, "TIFFRepresentation") if current else None
        if not tiff:
            return 0
        return objc.send(objc.send(objc.cls("NSImage"), "alloc"), "initWithData:", tiff,
                         argtypes=(ctypes.c_void_p,)) or 0

    def clear(self) -> None:
        if self._original is None:
            return
        # 写し取れなかったときは nil を渡す (アプリ本来のアイコンに戻る)
        self._objc.send(self._app, "setApplicationIconImage:", self._original or None,
                        restype=None, argtypes=(ctypes.c_void_p,))
        if self._original:
            self._objc.send(self._original, "release", restype=None)
        self._original = None

    def _render(self, percent: int, error: bool) -> bytes:
        """アイコンの下部に進捗バーを描いた PNG。"""
        from PIL import ImageDraw

        image = self._base_icon().copy()
        draw = ImageDraw.Draw(image)
        size = self.SIZE
        left, right = int(size * 0.11), int(size * 0.89)
        top, bottom = int(size * 0.78), int(size * 0.88)
        radius = (bottom - top) // 2
        draw.rounded_rectangle((left, top, right, bottom), radius=radius,
                               fill=(28, 29, 35, 235))
        inset = 3
        width = (right - left - inset * 2) * percent / 100.0
        if width >= 1:
            # アイコン自体が青いので、進捗は白で塗って目立たせる (失敗は赤)
            tint = (255, 69, 58, 255) if error else (245, 246, 250, 255)
            draw.rounded_rectangle(
                (left + inset, top + inset, left + inset + max(width, radius), bottom - inset),
                radius=radius - inset, fill=tint)
        buffer = io.BytesIO()
        image.save(buffer, "PNG")
        return buffer.getvalue()

    def _apply(self, png: bytes) -> None:
        objc = self._objc
        data = objc.send(objc.cls("NSData"), "dataWithBytes:length:", png, len(png),
                         argtypes=(ctypes.c_char_p, ctypes.c_ulong))
        image = objc.send(objc.send(objc.cls("NSImage"), "alloc"), "initWithData:", data,
                          argtypes=(ctypes.c_void_p,))
        if not image:
            raise OSError("NSImage initWithData failed")
        try:
            objc.send(self._app, "setApplicationIconImage:", image,
                      restype=None, argtypes=(ctypes.c_void_p,))
        finally:
            objc.send(image, "release", restype=None)   # NSApp 側が retain している
