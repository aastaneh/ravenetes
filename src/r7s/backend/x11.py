"""A process's X11 windows: close them the way a window manager does, or
hide and show them.

r7s stops an App by asking its windows to close (WM_DELETE_WINDOW), so the
program can save its state, before resorting to signals. The tray hides an
App's windows rather than quitting it, so it keeps playing (docs/DESIGN.md,
App). ctypes and libX11 only: no new dependencies.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import logging

log = logging.getLogger(__name__)

Window = ctypes.c_ulong
Atom = ctypes.c_ulong
CLIENT_MESSAGE = 33
NO_EVENT_MASK = 0


class XClientMessageEvent(ctypes.Structure):
    _fields_ = [("type", ctypes.c_int), ("serial", ctypes.c_ulong), ("send_event", ctypes.c_int),
                ("display", ctypes.c_void_p), ("window", Window), ("message_type", Atom),
                ("format", ctypes.c_int), ("l", ctypes.c_long * 5)]


class XEvent(ctypes.Union):
    _fields_ = [("xclient", XClientMessageEvent), ("pad", ctypes.c_long * 24)]


_lib = None


def _x11():
    global _lib
    if _lib is None:
        name = ctypes.util.find_library("X11") or "libX11.so.6"
        lib = ctypes.CDLL(name)
        lib.XOpenDisplay.restype = ctypes.c_void_p
        lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        lib.XDefaultRootWindow.restype = Window
        lib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        lib.XInternAtom.restype = Atom
        lib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        lib.XGetWindowProperty.argtypes = [
            ctypes.c_void_p, Window, Atom, ctypes.c_long, ctypes.c_long, ctypes.c_int, Atom,
            ctypes.POINTER(Atom), ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_void_p)]
        lib.XQueryTree.argtypes = [ctypes.c_void_p, Window, ctypes.POINTER(Window), ctypes.POINTER(Window),
                                   ctypes.POINTER(ctypes.POINTER(Window)), ctypes.POINTER(ctypes.c_uint)]
        lib.XSendEvent.argtypes = [ctypes.c_void_p, Window, ctypes.c_int, ctypes.c_long, ctypes.POINTER(XEvent)]
        lib.XFree.argtypes = [ctypes.c_void_p]
        lib.XFlush.argtypes = [ctypes.c_void_p]
        lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
        lib.XDefaultScreen.argtypes = [ctypes.c_void_p]
        lib.XWithdrawWindow.argtypes = [ctypes.c_void_p, Window, ctypes.c_int]
        lib.XMapRaised.argtypes = [ctypes.c_void_p, Window]
        _lib = lib
    return _lib


def _cardinals(lib, dpy, win: int, prop: int) -> list[int]:
    actual_type, fmt = Atom(), ctypes.c_int()
    n, after, data = ctypes.c_ulong(), ctypes.c_ulong(), ctypes.c_void_p()
    if lib.XGetWindowProperty(dpy, win, prop, 0, 4096, 0, 0, ctypes.byref(actual_type), ctypes.byref(fmt),
                              ctypes.byref(n), ctypes.byref(after), ctypes.byref(data)) != 0 or not data:
        return []
    try:
        if fmt.value != 32:
            return []
        return list(ctypes.cast(data, ctypes.POINTER(ctypes.c_ulong))[: n.value])  # format 32: C longs
    finally:
        lib.XFree(data)


def _all_windows(lib, dpy, root: int) -> list[int]:
    out, stack = [], [root]
    while stack:
        w = stack.pop()
        r, parent, children, n = Window(), Window(), ctypes.POINTER(Window)(), ctypes.c_uint()
        if not lib.XQueryTree(dpy, w, ctypes.byref(r), ctypes.byref(parent), ctypes.byref(children), ctypes.byref(n)):
            continue
        kids = [children[i] for i in range(n.value)]
        if children:
            lib.XFree(children)
        out.extend(kids)
        stack.extend(kids)
    return out


class XResClientIdSpec(ctypes.Structure):
    _fields_ = [("client", ctypes.c_ulong), ("mask", ctypes.c_uint)]


class XResClientIdValue(ctypes.Structure):
    _fields_ = [("spec", XResClientIdSpec), ("length", ctypes.c_long), ("value", ctypes.c_void_p)]


XRES_CLIENT_ID_PID_MASK = 2
_xres = None


def _window_pid_xres(dpy, win: int) -> int | None:
    """The pid of the X client that owns `win`, from the X-Resource
    extension: works for windows that don't set _NET_WM_PID (minifb, many
    small toolkits)."""
    global _xres
    if _xres is None:
        try:
            lib = ctypes.CDLL(ctypes.util.find_library("XRes") or "libXRes.so.1")
        except OSError:
            _xres = False
            return None
        lib.XResQueryClientIds.argtypes = [ctypes.c_void_p, ctypes.c_long, ctypes.POINTER(XResClientIdSpec),
                                           ctypes.POINTER(ctypes.c_long),
                                           ctypes.POINTER(ctypes.POINTER(XResClientIdValue))]
        lib.XResGetClientPid.argtypes = [ctypes.POINTER(XResClientIdValue)]
        lib.XResGetClientPid.restype = ctypes.c_int
        lib.XResClientIdsDestroy.argtypes = [ctypes.c_long, ctypes.POINTER(XResClientIdValue)]
        _xres = lib
    if _xres is False:
        return None
    spec = XResClientIdSpec(win, XRES_CLIENT_ID_PID_MASK)
    n, ids = ctypes.c_long(), ctypes.POINTER(XResClientIdValue)()
    if _xres.XResQueryClientIds(dpy, 1, ctypes.byref(spec), ctypes.byref(n), ctypes.byref(ids)) != 0:
        return None
    try:
        for i in range(n.value):
            pid = _xres.XResGetClientPid(ctypes.byref(ids[i]))
            if pid > 0:
                return pid
        return None
    finally:
        _xres.XResClientIdsDestroy(n, ids)


def _open(display: str | None):
    try:
        lib = _x11()
    except OSError:
        return None, None
    dpy = lib.XOpenDisplay(display.encode() if display else None)
    return (lib, dpy) if dpy else (None, None)


def _top_levels(lib, dpy, pid: int) -> list[int]:
    """`pid`'s managed top-level windows: those the window manager lists
    (or, without a list, any) that are `pid`'s and take WM_DELETE_WINDOW."""
    atom = lambda name: lib.XInternAtom(dpy, name, 0)  # noqa: E731
    wm_pid, protocols, delete = atom(b"_NET_WM_PID"), atom(b"WM_PROTOCOLS"), atom(b"WM_DELETE_WINDOW")
    root = lib.XDefaultRootWindow(dpy)
    out = []
    for w in _cardinals(lib, dpy, root, atom(b"_NET_CLIENT_LIST")) or _all_windows(lib, dpy, root):
        owner = _cardinals(lib, dpy, w, wm_pid)[:1]
        if owner != [pid] and (owner or _window_pid_xres(dpy, w) != pid):
            continue
        if delete in _cardinals(lib, dpy, w, protocols):
            out.append(w)
    return out


def find_windows(pid: int, display: str | None = None) -> list[int]:
    """`pid`'s visible top-level windows; [] if X11 isn't reachable."""
    lib, dpy = _open(display)
    if dpy is None:
        return []
    try:
        return _top_levels(lib, dpy, pid)
    except Exception:  # noqa: BLE001
        log.exception("finding the windows of pid %s", pid)
        return []
    finally:
        lib.XCloseDisplay(dpy)


def set_visible(windows: list[int], visible: bool, display: str | None = None) -> bool:
    """Hide (withdraw: gone from the screen and the window manager, the
    program keeps running) or show again. False if X11 isn't reachable."""
    lib, dpy = _open(display)
    if dpy is None:
        return False
    try:
        screen = lib.XDefaultScreen(dpy)
        for w in windows:
            if visible:
                lib.XMapRaised(dpy, w)
            else:
                lib.XWithdrawWindow(dpy, w, screen)
        lib.XFlush(dpy)
        return True
    finally:
        lib.XCloseDisplay(dpy)


def close_windows(pid: int, display: str | None = None) -> int:
    """Send WM_DELETE_WINDOW to `pid`'s top-level windows. Returns how many
    were asked; 0 if X11 isn't reachable."""
    lib, dpy = _open(display)
    if dpy is None:
        return 0
    try:
        protocols = lib.XInternAtom(dpy, b"WM_PROTOCOLS", 0)
        delete = lib.XInternAtom(dpy, b"WM_DELETE_WINDOW", 0)
        asked = 0
        for w in _top_levels(lib, dpy, pid):
            ev = XEvent()
            ev.xclient.type = CLIENT_MESSAGE
            ev.xclient.window = w
            ev.xclient.message_type = protocols
            ev.xclient.format = 32
            ev.xclient.l[0] = delete
            ev.xclient.l[1] = 0  # CurrentTime
            lib.XSendEvent(dpy, w, 0, NO_EVENT_MASK, ctypes.byref(ev))
            asked += 1
        lib.XFlush(dpy)
        return asked
    except Exception:  # noqa: BLE001 - a failed polite close falls back to signals
        log.exception("closing the windows of pid %s", pid)
        return 0
    finally:
        lib.XCloseDisplay(dpy)
