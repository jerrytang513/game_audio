"""Zero-dependency Win32 ctypes helpers for non-activating, click-through, capture-excluded game overlays.

All functions degrade cleanly to safe no-ops on non-Windows platforms so tests and
development work identically on Linux/macOS and Python 3.9+ on Windows 10/11.
"""

from __future__ import annotations

import ctypes
import sys
from typing import Any, Callable

# Win32 window style & message constants
GWL_EXSTYLE = -20
GWLP_WNDPROC = -4
GA_ROOT = 2

WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000

HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040

SW_HIDE = 0
SW_SHOWNOACTIVATE = 4

LWA_ALPHA = 0x00000002

# SetWindowDisplayAffinity constants
WDA_NONE = 0x00000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011  # Requires Windows 10 2004 (Build >= 19041)

# Windows 11 DWM rounded corner & border attributes (Build >= 22000)
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWA_BORDER_COLOR = 34
DWMWCP_ROUND = 2

MONITOR_DEFAULTTONEAREST = 2
MDT_EFFECTIVE_DPI = 0

WM_MOUSEWHEEL = 0x020A
WM_NCDESTROY = 0x0082


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def is_windows() -> bool:
    return sys.platform == "win32"


def get_windows_build() -> int:
    """Return the Windows OS build number (e.g. 19045, 22631), or 0 on non-Windows."""
    if not is_windows():
        return 0
    try:
        return int(sys.getwindowsversion().build)  # type: ignore[attr-defined]
    except Exception:
        return 0


def _get_user32() -> Any | None:
    if not is_windows():
        return None
    try:
        return ctypes.windll.user32  # type: ignore[attr-defined]
    except Exception:
        return None


def _get_long_ptr(user32: Any, hwnd: int, index: int) -> int:
    fn = getattr(user32, "GetWindowLongPtrW", None) or user32.GetWindowLongW
    fn.argtypes = [ctypes.c_void_p, ctypes.c_int]
    fn.restype = ctypes.c_ssize_t
    return int(fn(ctypes.c_void_p(hwnd), index))


def _set_long_ptr(user32: Any, hwnd: int, index: int, value: int) -> int:
    fn = getattr(user32, "SetWindowLongPtrW", None) or user32.SetWindowLongW
    fn.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
    fn.restype = ctypes.c_ssize_t
    return int(fn(ctypes.c_void_p(hwnd), index, value))


def get_top_level_hwnd(tk_window: Any) -> int:
    """Resolve the true Win32 top-level HWND for a Tk/CTk window (bypassing TkChild handles)."""
    if not is_windows():
        return 0
    try:
        tk_window.update_idletasks()
        raw_id = int(tk_window.winfo_id())
    except Exception:
        return 0
    if raw_id <= 0:
        return 0
    user32 = _get_user32()
    if user32 is None:
        return raw_id
    try:
        user32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        user32.GetAncestor.restype = ctypes.c_void_p
        root = user32.GetAncestor(ctypes.c_void_p(raw_id), GA_ROOT)
        return int(root) if root else raw_id
    except Exception:
        return raw_id


def apply_overlay_styles(hwnd: int, click_through: bool = False) -> bool:
    """Apply topmost, toolwindow, layered, and no-activate styles to an overlay HWND."""
    if not hwnd or not is_windows():
        return False
    user32 = _get_user32()
    if user32 is None:
        return False
    try:
        ex_style = _get_long_ptr(user32, hwnd, GWL_EXSTYLE)
        ex_style |= WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_LAYERED
        ex_style &= ~WS_EX_APPWINDOW
        if click_through:
            ex_style |= WS_EX_TRANSPARENT
        else:
            ex_style &= ~WS_EX_TRANSPARENT
        _set_long_ptr(user32, hwnd, GWL_EXSTYLE, ex_style)
        user32.SetWindowPos.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ssize_t,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        user32.SetWindowPos.restype = ctypes.c_int
        user32.SetWindowPos(
            ctypes.c_void_p(hwnd),
            HWND_TOPMOST,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )
        return True
    except Exception:
        return False


def set_click_through(hwnd: int, enabled: bool) -> bool:
    """Toggle WS_EX_TRANSPARENT on a layered overlay HWND without activating it."""
    if not hwnd or not is_windows():
        return False
    user32 = _get_user32()
    if user32 is None:
        return False
    try:
        ex_style = _get_long_ptr(user32, hwnd, GWL_EXSTYLE)
        ex_style |= WS_EX_LAYERED | WS_EX_NOACTIVATE
        if enabled:
            ex_style |= WS_EX_TRANSPARENT
        else:
            ex_style &= ~WS_EX_TRANSPARENT
        _set_long_ptr(user32, hwnd, GWL_EXSTYLE, ex_style)
        return True
    except Exception:
        return False


def set_window_alpha(hwnd: int, alpha: float) -> bool:
    """Set whole-window opacity (0.0..1.0) via SetLayeredWindowAttributes (LWA_ALPHA)."""
    if not hwnd or not is_windows():
        return False
    user32 = _get_user32()
    if user32 is None:
        return False
    try:
        clamped = max(0.0, min(1.0, float(alpha)))
        byte_val = int(round(clamped * 255))
        user32.SetLayeredWindowAttributes.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_ubyte,
            ctypes.c_uint,
        ]
        user32.SetLayeredWindowAttributes.restype = ctypes.c_int
        return bool(
            user32.SetLayeredWindowAttributes(
                ctypes.c_void_p(hwnd),
                0,
                byte_val,
                LWA_ALPHA,
            )
        )
    except Exception:
        return False


def set_exclude_from_capture(hwnd: int, enable: bool = True) -> bool:
    """Hide overlay HWND from screen capture (`mss` / OBS) on Windows 10 2004+ (Build >= 19041).

    Critically guards against Windows builds < 19041 where passing `WDA_EXCLUDEFROMCAPTURE`
    silently degrades to `WDA_MONITOR` and renders a solid black box in screenshots.
    Returns True only when capture exclusion is confirmed active.
    """
    if not hwnd or not is_windows():
        return False
    if enable and get_windows_build() < 19041:
        return False
    user32 = _get_user32()
    if user32 is None:
        return False
    try:
        user32.SetWindowDisplayAffinity.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        user32.SetWindowDisplayAffinity.restype = ctypes.c_int
        affinity = WDA_EXCLUDEFROMCAPTURE if enable else WDA_NONE
        res = user32.SetWindowDisplayAffinity(ctypes.c_void_p(hwnd), affinity)
        return bool(res)
    except Exception:
        return False


def apply_win11_rounded_corners(hwnd: int, border_color_bgr: int | None = 0x00473B2E) -> bool:
    """Enable native Windows 11 DWM rounded corners & subtle border (no jagged colorkey)."""
    if not hwnd or not is_windows() or get_windows_build() < 22000:
        return False
    try:
        dwmapi = ctypes.windll.dwmapi  # type: ignore[attr-defined]
        dwmapi.DwmSetWindowAttribute.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.c_uint,
        ]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
        pref = ctypes.c_int(DWMWCP_ROUND)
        hr = dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(hwnd),
            DWMWA_WINDOW_CORNER_PREFERENCE,
            ctypes.byref(pref),
            ctypes.sizeof(pref),
        )
        if border_color_bgr is not None:
            col = ctypes.c_uint(int(border_color_bgr))
            dwmapi.DwmSetWindowAttribute(
                ctypes.c_void_p(hwnd),
                DWMWA_BORDER_COLOR,
                ctypes.byref(col),
                ctypes.sizeof(col),
            )
        return hr == 0
    except Exception:
        return False


def dwm_flush() -> None:
    """Wait one DWM composition frame (used only by the <19041 screenshot hide fallback)."""
    if not is_windows():
        return
    try:
        dwmapi = ctypes.windll.dwmapi  # type: ignore[attr-defined]
        dwmapi.DwmFlush()
    except Exception:
        pass


def show_window_noactivate(hwnd: int) -> bool:
    """Show overlay HWND topmost without activating it or stealing game keyboard focus."""
    if not hwnd or not is_windows():
        return False
    user32 = _get_user32()
    if user32 is None:
        return False
    try:
        user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.ShowWindow.restype = ctypes.c_int
        user32.ShowWindow(ctypes.c_void_p(hwnd), SW_SHOWNOACTIVATE)
        user32.SetWindowPos.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ssize_t,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        user32.SetWindowPos.restype = ctypes.c_int
        user32.SetWindowPos(
            ctypes.c_void_p(hwnd),
            HWND_TOPMOST,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
        )
        return True
    except Exception:
        return False


def hide_window(hwnd: int) -> bool:
    """Hide overlay HWND completely (`SW_HIDE`, 0px footprint)."""
    if not hwnd or not is_windows():
        return False
    user32 = _get_user32()
    if user32 is None:
        return False
    try:
        user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.ShowWindow.restype = ctypes.c_int
        user32.ShowWindow(ctypes.c_void_p(hwnd), SW_HIDE)
        return True
    except Exception:
        return False


def set_window_pos_physical(
    hwnd: int,
    x: int,
    y: int,
    w: int | None = None,
    h: int | None = None,
    *,
    topmost: bool = True,
    show: bool = False,
) -> bool:
    """Position (and optionally resize) an overlay HWND in signed physical screen pixels."""
    if not hwnd or not is_windows():
        return False
    user32 = _get_user32()
    if user32 is None:
        return False
    try:
        flags = SWP_NOACTIVATE
        if w is None or h is None:
            flags |= SWP_NOSIZE
            width = 0
            height = 0
        else:
            width = max(1, int(w))
            height = max(1, int(h))
        if not topmost:
            flags |= SWP_NOZORDER
        if show:
            flags |= SWP_SHOWWINDOW

        user32.SetWindowPos.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ssize_t,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        user32.SetWindowPos.restype = ctypes.c_int
        return bool(
            user32.SetWindowPos(
                ctypes.c_void_p(hwnd),
                HWND_TOPMOST if topmost else 0,
                int(x),
                int(y),
                width,
                height,
                flags,
            )
        )
    except Exception:
        return False


def get_monitor_dpi_scale(x: int, y: int) -> float:
    """Query the effective DPI scale (e.g. 1.0, 1.25, 1.5) of the monitor containing `(x, y)`."""
    if not is_windows():
        return 1.0
    user32 = _get_user32()
    if user32 is None:
        return 1.0
    try:
        user32.MonitorFromPoint.argtypes = [_POINT, ctypes.c_uint]
        user32.MonitorFromPoint.restype = ctypes.c_void_p
        hmon = user32.MonitorFromPoint(_POINT(int(x), int(y)), MONITOR_DEFAULTTONEAREST)
        if not hmon:
            return 1.0
        shcore = ctypes.windll.shcore  # type: ignore[attr-defined]
        shcore.GetDpiForMonitor.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_uint),
            ctypes.POINTER(ctypes.c_uint),
        ]
        shcore.GetDpiForMonitor.restype = ctypes.c_long
        dpi_x = ctypes.c_uint(96)
        dpi_y = ctypes.c_uint(96)
        hr = shcore.GetDpiForMonitor(
            ctypes.c_void_p(hmon),
            MDT_EFFECTIVE_DPI,
            ctypes.byref(dpi_x),
            ctypes.byref(dpi_y),
        )
        if hr == 0 and dpi_x.value >= 72:
            return max(0.75, min(4.0, dpi_x.value / 96.0))
    except Exception:
        pass
    return 1.0


def get_cursor_pos() -> tuple[int, int] | None:
    """Return current global mouse cursor position in physical screen pixels."""
    if not is_windows():
        return None
    user32 = _get_user32()
    if user32 is None:
        return None
    try:
        pt = _POINT()
        user32.GetCursorPos.argtypes = [ctypes.POINTER(_POINT)]
        user32.GetCursorPos.restype = ctypes.c_int
        if user32.GetCursorPos(ctypes.byref(pt)):
            return (int(pt.x), int(pt.y))
    except Exception:
        pass
    return None


class NoActivateMouseWheelHook:
    """Subclasses a Win32 overlay HWND to handle WM_MOUSEWHEEL even when not focused.

    In Python 3.9 / Tk 8.6.9, `overrideredirect` + `WS_EX_NOACTIVATE` windows often
    do not receive Tk `<MouseWheel>` events. Intercepting `WM_MOUSEWHEEL` directly lets
    the user scroll long replies on hover without stealing focus or zooming the game map.
    """

    def __init__(self, hwnd: int, on_wheel: Callable[[int], bool]) -> None:
        self.hwnd = int(hwnd)
        self._on_wheel = on_wheel
        self._old_wndproc: int = 0
        self._wndproc_ref: Any = None
        self._installed = False

    def install(self) -> bool:
        if self._installed or not self.hwnd or not is_windows():
            return False
        user32 = _get_user32()
        if user32 is None:
            return False
        try:
            wndproc_factory = ctypes.WINFUNCTYPE(  # type: ignore[attr-defined]
                ctypes.c_ssize_t,
                ctypes.c_void_p,
                ctypes.c_uint,
                ctypes.c_size_t,
                ctypes.c_ssize_t,
            )
            user32.CallWindowProcW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_uint,
                ctypes.c_size_t,
                ctypes.c_ssize_t,
            ]
            user32.CallWindowProcW.restype = ctypes.c_ssize_t

            def _proc(hwnd_ptr: Any, msg: int, wparam: int, lparam: int) -> int:
                if msg == WM_MOUSEWHEEL:
                    try:
                        delta = ctypes.c_short((int(wparam) >> 16) & 0xFFFF).value
                        if delta and self._on_wheel(int(delta)):
                            return 0
                    except Exception:
                        pass
                elif msg == WM_NCDESTROY:
                    old = self._old_wndproc
                    self.uninstall()
                    if old:
                        return int(
                            user32.CallWindowProcW(
                                ctypes.c_void_p(old),
                                hwnd_ptr,
                                msg,
                                wparam,
                                lparam,
                            )
                        )
                    return 0

                if self._old_wndproc:
                    return int(
                        user32.CallWindowProcW(
                            ctypes.c_void_p(self._old_wndproc),
                            hwnd_ptr,
                            msg,
                            wparam,
                            lparam,
                        )
                    )
                return 0

            self._wndproc_ref = wndproc_factory(_proc)
            proc_addr = ctypes.cast(self._wndproc_ref, ctypes.c_void_p).value
            if not proc_addr:
                self._wndproc_ref = None
                return False
            self._old_wndproc = _set_long_ptr(user32, self.hwnd, GWLP_WNDPROC, int(proc_addr))
            self._installed = True
            return True
        except Exception:
            self._wndproc_ref = None
            self._old_wndproc = 0
            self._installed = False
            return False

    def uninstall(self) -> None:
        if not self._installed:
            return
        self._installed = False
        user32 = _get_user32()
        if user32 is not None and self.hwnd and self._old_wndproc:
            try:
                _set_long_ptr(user32, self.hwnd, GWLP_WNDPROC, self._old_wndproc)
            except Exception:
                pass
        self._old_wndproc = 0
        self._wndproc_ref = None
