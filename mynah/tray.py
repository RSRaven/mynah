"""System-tray UI (Phase 2): a pystray icon whose colour reflects the live status
plus a menu for switching model/language, toggling sound, and opening config.

The tray is deliberately "dumb": it renders state and forwards clicks. All the real
work (loading models, persisting config, etc.) lives in `mynah.app.MynahApp`,
which this module talks to through a small, documented set of methods. Keeping the UI
this thin is what lets the same orchestration drive a future macOS menu-bar (pystray
already targets it) without rewriting the logic.

The icon is a per-state bird bundled under ``assets/`` (one colour per status, so the tray
doubles as the "visual cue"; ``scripts/make_icons.py`` draws them). Windows shows the bird
on a rounded tile (``tray-<state>.png``). The macOS menu bar shows the bare bird
(``bird-<state>.png``): idle is a template image, which macOS draws black or white to
match the menu bar like its own icons, and every other state keeps its colour. If an asset
is missing we fall back to a plain tile drawn with Pillow, so the app never lacks an icon.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Protocol

import pystray
from PIL import Image, ImageDraw

from .controller import IDLE, RECORDING, TRANSCRIBING

LOADING = "loading"
ERROR = "error"

_ASSETS = Path(__file__).parent / "assets"
_ICON_PX = 64  # tray icons are tiny; 64 is plenty and matches the drawn fallback
_MACOS = sys.platform == "darwin"

# State → (icon tint, short label shown in the tooltip).
_STATES = {
    IDLE: ((76, 110, 245), "idle"),
    RECORDING: ((225, 29, 72), "recording"),
    TRANSCRIBING: ((245, 158, 11), "transcribing"),
    LOADING: ((124, 58, 237), "loading model"),
    ERROR: ((153, 27, 27), "error"),
}


class AppFacade(Protocol):
    """What the tray needs from the app. `mynah.app.MynahApp` implements it.

    (Model/language/hotkey/sound are driven from the Settings window, not the tray, so
    they're not part of this surface.)
    """

    version: str

    def info_text(self) -> str: ...
    def is_capturing(self) -> bool: ...
    def cancel_hotkey_capture(self) -> None: ...
    def open_settings(self) -> None: ...
    def open_config(self) -> None: ...
    def open_config_dir(self) -> None: ...
    def quit(self) -> None: ...


def _fallback_image(color: tuple[int, int, int]) -> Image.Image:
    """A plain rounded tile in `color`, for a missing asset. Supersampled for clean edges."""
    s = _ICON_PX * 4
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    ImageDraw.Draw(img).rounded_rectangle([0, 0, s - 1, s - 1], radius=s // 5, fill=color + (255,))
    return img.resize((_ICON_PX, _ICON_PX), Image.LANCZOS)


def _asset_name(state: str, macos: bool = _MACOS) -> str:
    """The bundled icon for `state`: the bare bird in the macOS menu bar, else the tile."""
    return f"bird-{state}.png" if macos else f"tray-{state}.png"


def _state_image(state: str, color: tuple[int, int, int]) -> Image.Image:
    """The bundled bird icon for `state`, or a plain tile as a fallback."""
    path = _ASSETS / _asset_name(state)
    if path.is_file():
        try:
            return Image.open(path).convert("RGBA").resize((_ICON_PX, _ICON_PX), Image.LANCZOS)
        except Exception:
            pass
    return _fallback_image(color)


def _apply_template(icon, template: bool) -> None:
    """macOS: mark the menu-bar NSImage as a template image (or not) and show it again.

    pystray builds the NSImage in ``_assert_image`` and has no template option. A template
    image uses only the alpha channel, so the blue idle bird turns into a black or white
    bird that matches the menu bar. Any failure leaves pystray's plain colour image."""
    try:
        image = icon._icon_image
        if image is None:
            return
        image.setTemplate_(bool(template))
        icon._status_item.button().setImage_(image)
    except Exception:
        pass


def _icon_class():
    """pystray's Icon, plus template-image support on macOS."""
    if not _MACOS:
        return pystray.Icon

    class _MenuBarIcon(pystray.Icon):  # pragma: no cover - macOS only
        # pystray takes its "darwin_" option prefix from the class's module name.
        __module__ = pystray.Icon.__module__
        # The image to draw as a template (the idle bird; Tray sets it). The flag comes from
        # the image being shown, so two threads changing the status can't mismatch them.
        template_image = None

        def _assert_image(self):
            super()._assert_image()
            _apply_template(self, self.icon is self.template_image)

    return _MenuBarIcon


class Tray:
    def __init__(self, app: AppFacade) -> None:
        self.app = app
        self._images = {state: _state_image(state, color) for state, (color, _) in _STATES.items()}
        self._status = IDLE
        self._icon = _icon_class()(
            "mynah",
            icon=self._images[IDLE],
            title=self._title(IDLE),
            menu=self._build_menu(),
        )
        # macOS draws this one as a template image; elsewhere it's an unused attribute.
        self._icon.template_image = self._images[IDLE]

    # --- rendering ----------------------------------------------------------

    def _title(self, status: str) -> str:
        label = _STATES.get(status, _STATES[IDLE])[1]
        return f"Mynah {self.app.version} — {label}"

    def _build_menu(self) -> pystray.Menu:
        Item, Menu = pystray.MenuItem, pystray.Menu

        # The tray stays minimal: model/language/hotkey/sound all live in the Settings
        # window (a native tray menu closes after every click, which made changing
        # several things tedious). Left-click the icon opens Settings (the default item).
        return Menu(
            # Shown only while waiting for a new hotkey — a no-toast way to back out.
            Item(
                "Cancel hotkey change (or press Esc)",
                (lambda _i, _it: self.app.cancel_hotkey_capture()),
                visible=(lambda _it: self.app.is_capturing()),
            ),
            Menu.SEPARATOR,
            Item(lambda _it: self.app.info_text(), None, enabled=False),
            Menu.SEPARATOR,
            Item("Settings…", lambda _i, _it: self.app.open_settings(), default=True),
            Item("Open config file…", lambda _i, _it: self.app.open_config()),
            Item("Open config folder…", lambda _i, _it: self.app.open_config_dir()),
            Menu.SEPARATOR,
            Item("Quit", lambda _i, _it: self.app.quit()),
        )

    # --- live updates (safe to call from worker/control threads) ------------

    def set_status(self, status: str) -> None:
        self._status = status
        img = self._images.get(status, self._images[IDLE])
        try:
            self._icon.icon = img
            self._icon.title = self._title(status)
        except Exception:
            pass  # icon not running yet (or already stopped)

    def refresh_menu(self) -> None:
        """Re-render checkmarks/labels after a menu-driven change."""
        try:
            self._icon.update_menu()
        except Exception:
            pass

    def set_capturing(self, on: bool) -> None:
        """Show a 'press a combo' prompt while waiting for a new hotkey."""
        try:
            if on:
                self._icon.icon = self._images[LOADING]
                self._icon.title = f"Mynah {self.app.version} — press a hotkey… (Esc cancels)"
            else:
                self.set_status(self._status)  # restore whatever the live status is
        except Exception:
            pass

    def notify(self, message: str, title: str = "Mynah") -> None:
        """Show a transient OS notification (used for hotkey-capture feedback)."""
        try:
            self._icon.notify(message, title)
        except Exception:
            pass

    # --- lifecycle ----------------------------------------------------------

    def run(self) -> None:
        """Block on the tray event loop (must run on the main thread)."""
        self._icon.run()

    def stop(self) -> None:
        try:
            self._icon.stop()
        except Exception:
            pass


def tray_available() -> bool:
    """True if a tray backend looks usable (lets the app fall back to headless)."""
    if sys.platform not in ("win32", "darwin") and not _has_linux_tray():
        return False
    return True


def _has_linux_tray() -> bool:  # pragma: no cover - Linux only
    import os

    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
