"""Desktop tray: the active rig's plugins, with their windows open or closed.

Run with `r7sctl tray`, which starts this module under the system's Python
(`/usr/bin/python3`) so it can use the system PyQt5 (docs/DESIGN.md,
Desktop tray). So this module imports only the standard library, PyQt5
(lazily, in `run`) and r7s's stdlib-only API client.

It changes only live window state, through r7sd's API; never the YAML.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
import sys
import tempfile
from dataclasses import dataclass

from .client import Client, DaemonUnavailable, default_socket

REFRESH_MS = 1500
PHASE_COLORS = {
    "Ready": "#2e9e44",
    "Progressing": "#e0a000",
    "Degraded": "#d03030",
}
IDLE_COLOR = "#8a8a8a"  # no active rig, or r7sd unreachable


@dataclass(frozen=True)
class Entry:
    plugin: str
    label: str
    checked: bool  # window open
    enabled: bool  # can be toggled
    note: str | None = None


@dataclass(frozen=True)
class Model:
    color: str
    tooltip: str
    header: str
    entries: tuple[Entry, ...] = ()
    web_url: str | None = None
    down: bool = False  # r7sd unreachable


def _short_note(p: dict) -> str | None:
    """A few words for a plugin whose window can't be toggled."""
    if p.get("state") != "Running":
        return (p.get("state") or "not running").lower()
    note = p.get("windowNote") or ""
    if "can't show plugin windows" in note:
        return f"headless: {p.get('host')}"
    if "display: never" in note:
        return "headless: display never"
    if "graphical session" in note:
        return "no display"
    if "no native window" in note:
        return "no window"
    return note or None


def menu_model(status: dict | None, error: str | None = None) -> Model:
    """What the tray shows, from r7sd's /v1/status (or why it can't)."""
    if status is None:
        return Model(IDLE_COLOR, f"r7s: {error or 'r7sd is not running'}", "r7sd is not running", down=True)
    rig = status.get("activeRig")
    url = (status.get("ui") or {}).get("url")
    if not rig:
        return Model(IDLE_COLOR, "r7s: no active rig", "No active rig", web_url=url)
    rs = (status.get("rigs") or {}).get(rig) or {}
    phase = rs.get("phase", "?")
    entries = []
    for pid, p in (rs.get("plugins") or {}).items():
        window = p.get("window")
        app = p.get("host") == "app"
        # An app's window is the program: a closed app can be started from here.
        live = p.get("state") == "Running" or (app and p.get("state") == "Closed")
        toggle = live and window in ("open", "closed")
        note = None if toggle else _short_note(p)
        if app and toggle:
            note = "app"
        label = pid if note is None else f"{pid}  ({note})"
        entries.append(Entry(pid, label, window == "open", toggle, note))
    xruns = rs.get("xruns", 0)
    tip = f"r7s: Rig/{rig} {phase}" + (f", {xruns} xrun{'s' if xruns != 1 else ''}" if xruns else "")
    return Model(PHASE_COLORS.get(phase, IDLE_COLOR), tip, f"Rig: {rig} ({phase})", tuple(entries), url)


def fetch(client: Client) -> Model:
    try:
        code, st = client.get("/v1/status")
    except DaemonUnavailable:
        return menu_model(None)
    except OSError as e:
        return menu_model(None, f"can't reach r7sd: {e}")
    if code != 200:
        return menu_model(None, st.get("error", f"HTTP {code}"))
    return menu_model(st)


def acquire_lock(socket_path: str):
    """One tray per r7sd socket. Returns the open lock file, or None if
    another tray already holds it."""
    runtime = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    tag = hashlib.sha1(os.path.abspath(socket_path).encode()).hexdigest()[:10]
    f = open(os.path.join(runtime, f"r7s-tray-{tag}.lock"), "w")  # noqa: SIM115 (held for the process's life)
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    return f


def run(socket_path: str) -> int:  # pragma: no cover - needs a desktop session
    from PyQt5.QtCore import Qt, QTimer, QUrl  # noqa: PLC0415
    from PyQt5.QtGui import QBrush, QColor, QDesktopServices, QIcon, QPainter, QPixmap  # noqa: PLC0415
    from PyQt5.QtWidgets import QAction, QApplication, QMenu, QSystemTrayIcon  # noqa: PLC0415

    app = QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("r7s tray")
    if not QSystemTrayIcon.isSystemTrayAvailable():
        print("r7s tray: this desktop has no system tray (for i3, enable i3bar's tray_output)", file=sys.stderr)
        return 1

    client = Client(socket_path, timeout=1.5)
    icons: dict[str, QIcon] = {}

    def icon(color: str, down: bool) -> QIcon:
        key = f"{color}{down}"
        if key not in icons:
            pm = QPixmap(64, 64)
            pm.fill(Qt.transparent)
            p = QPainter(pm)
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(Qt.NoPen)
            p.setBrush(QBrush(QColor(color)))
            p.drawEllipse(6, 6, 52, 52)
            p.setBrush(QBrush(QColor("white")))
            if down:
                p.drawRect(18, 28, 28, 8)  # a bar: r7sd is down
            else:
                p.drawEllipse(24, 24, 16, 16)
            p.end()
            icons[key] = QIcon(pm)
        return icons[key]

    tray = QSystemTrayIcon()
    menu = QMenu()
    tray.setContextMenu(menu)
    state: dict = {"model": None, "pending": None}

    def toggle(plugin: str, checked: bool) -> None:
        try:
            code, resp = client.post(f"/v1/plugins/{plugin}/window", {"open": checked, "source": "tray"})
        except (DaemonUnavailable, OSError) as e:
            code, resp = 0, {"error": str(e)}
        if code != 200:
            tray.showMessage("r7s", resp.get("error", f"HTTP {code}"), QSystemTrayIcon.Warning, 4000)
        state["model"] = None  # redraw from the daemon's answer, not the click
        refresh()

    def build(model: Model) -> None:
        menu.clear()
        header = menu.addAction(model.header)
        header.setEnabled(False)
        if model.entries:
            menu.addSeparator()
        for e in model.entries:
            a = QAction(e.label, menu)
            a.setCheckable(True)
            a.setChecked(e.checked)
            a.setEnabled(e.enabled)
            a.triggered.connect(lambda checked, pid=e.plugin: toggle(pid, checked))
            menu.addAction(a)
        menu.addSeparator()
        if model.web_url:
            menu.addAction("Open web UI").triggered.connect(
                lambda _=False, url=model.web_url: QDesktopServices.openUrl(QUrl(url)))
        menu.addAction("Quit tray").triggered.connect(app.quit)

    def apply(model: Model) -> None:
        if model == state["model"]:
            return
        if menu.isVisible():  # rebuilding an open menu closes it; wait
            state["pending"] = model
            return
        state["model"] = model
        tray.setIcon(icon(model.color, model.down))
        tray.setToolTip(model.tooltip)
        build(model)

    def refresh() -> None:
        apply(fetch(client))

    def on_hide() -> None:
        if state["pending"] is not None:
            model, state["pending"] = state["pending"], None
            apply(model)

    menu.aboutToHide.connect(on_hide)
    # A left click opens the menu too (i3bar and most trays send Trigger).
    tray.activated.connect(lambda reason: menu.popup(tray.geometry().center())
                           if reason == QSystemTrayIcon.Trigger else None)
    refresh()
    tray.show()
    timer = QTimer()
    timer.timeout.connect(refresh)
    timer.start(REFRESH_MS)
    return app.exec_()


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs a desktop session
    ap = argparse.ArgumentParser(prog="r7s-tray", description="r7s plugin-window tray")
    ap.add_argument("--socket", default=default_socket())
    args = ap.parse_args(argv)
    lock = acquire_lock(args.socket)
    if lock is None:
        print("r7s tray: already running for this r7sd", file=sys.stderr)
        return 0
    try:
        return run(args.socket)
    except ImportError as e:
        print(f"r7s tray: needs the system's PyQt5 ({e}); sudo apt install python3-pyqt5", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
