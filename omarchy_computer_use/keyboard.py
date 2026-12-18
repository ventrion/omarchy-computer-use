"""Keyboard input: a virtual keyboard that sends real keycodes, with wtype as the fallback.

Why not just wtype: wtype types every symbol by remapping one keycode, so what
the compositor sees is never a real key. Omarchy's hotkeys are Hyprland binds,
and binds match on keycodes and real modifier state — Super pressed through
wtype never registers as Super, so no Omarchy hotkey can fire from it.

This module instead uploads a genuine keymap (the default evdev US layout, built
by :mod:`omarchy_computer_use.xkb`) to a ``zwp_virtual_keyboard_v1`` and sends
the same keycodes the physical keyboard would: Super_L is 125, Q is 16, and so
on (Linux evdev codes). Hyprland decodes them exactly as it decodes the real
keyboard, so binds fire and applications see correct ``code`` values.

Modifiers are the exception. Hyprland keeps a real keyboard's modifier state
current from its key events, but a virtual keyboard's only from the protocol's
``modifiers`` request (see CVirtualKeyboard in Hyprland's src/devices). So
holding a modifier here reports its xkb mask, it does not press the modifier key.

Keys are named the way xdotool and the X keysym database name them ("Return",
"Prior", "XF86AudioMute") and chords are "+"-joined with modifiers first
("ctrl+shift+t").

Protocol facts (wayland-protocols, unstable/virtual-keyboard/virtual-keyboard-unstable-v1.xml):

* ``zwp_virtual_keyboard_manager_v1``: 0 create_virtual_keyboard(seat, id). The
  manager has no other request (Hyprland answers "invalid method 1"), so it is
  simply left to end with the connection.
* ``zwp_virtual_keyboard_v1``: 0 keymap(format, fd, size), 1 key(time, key, state),
  2 modifiers(depressed, latched, locked, group), 3 destroy.
* An fd argument takes no space in the message body; it only travels in the
  ancillary data. So keymap carries two uints, format and size. With a placeholder
  in the fd's place Hyprland reads size 0, and its mmap fails with "no memory".
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time

from . import PACKAGE_ROOT
from .wayland import Connection, WaylandError, uint, now_ms

WTYPE = "wtype"

MOD_TAP_S = 0.02  # a modifier is down this long before the key and after it
KEY_TAP_S = 0.015  # press -> release of a plain key
CHAR_DELAY_S = 0.002

# What the model may write for a modifier -> the name used inside this package.
# "cmd" is how macOS-flavoured models spell the primary shortcut modifier; on Linux that is ctrl.
MODIFIERS = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "alt": "alt",
    "option": "alt",
    "shift": "shift",
    "super": "logo",
    "win": "logo",
    "logo": "logo",
    "meta": "logo",
    "cmd": "ctrl",
    "altgr": "altgr",
    "capslock": "capslock",
}
_MODIFIER_ORDER = ["shift", "ctrl", "alt", "altgr", "logo"]

# Common spellings -> xkb keysym names. Anything absent from this table is passed
# through untouched, so keysyms like "F5", "XF86AudioRaiseVolume" or "Print" work as-is.
KEYS = {
    "enter": "Return",
    "return": "Return",
    "esc": "Escape",
    "escape": "Escape",
    "tab": "Tab",
    "space": "space",
    "backspace": "BackSpace",
    "delete": "Delete",
    "del": "Delete",
    "insert": "Insert",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "home": "Home",
    "end": "End",
    "pageup": "Prior",
    "page_up": "Prior",
    "prior": "Prior",
    "pagedown": "Next",
    "page_down": "Next",
    "next": "Next",
    "print": "Print",
    "sysrq": "Print",
    "pause": "Pause",
    "break": "Break",
    "menu": "Menu",
    "apps": "Menu",
    "super": "Super_L",
    "win": "Super_L",
    "plus": "plus",
    "minus": "minus",
    "equal": "equal",
    "comma": "comma",
    "period": "period",
    "dot": "period",
    "slash": "slash",
    "backslash": "backslash",
    "semicolon": "semicolon",
    "quote": "apostrophe",
    "apostrophe": "apostrophe",
    "grave": "grave",
    "backtick": "grave",
    "bracketleft": "bracketleft",
    "bracketright": "bracketright",
}


class KeyboardError(RuntimeError):
    """Keys could not be delivered, or the key or chord is not understood."""


# -- names and chords -----------------------------------------------------------------


def normalize_key(name: str) -> str:
    key = name.strip()
    if not key:
        raise ValueError("empty key name")
    if len(key) == 1:
        return key  # a single character is typed as that character
    lowered = key.lower()
    if lowered in KEYS:
        return KEYS[lowered]
    function_key = re.fullmatch(r"f(\d{1,2})", lowered)
    if function_key:
        return f"F{function_key.group(1)}"
    return key  # already a keysym name such as Return, Prior or XF86AudioMute


def parse_chord(chord: str) -> tuple[list[str], str]:
    """Split "ctrl+shift+Prior" into (["ctrl", "shift"], "Prior").

    The key itself may be "+", written as a trailing "++" ("ctrl++"), or by name ("plus").
    """
    tokens = chord.strip().split("+")
    if len(tokens) >= 2 and tokens[-2:] == ["", ""]:
        tokens[-2:] = ["+"]
    tokens = [t.strip() for t in tokens]
    if not tokens or any(t == "" for t in tokens):
        raise ValueError(f'"{chord}" is not a key chord')
    if len(tokens) == 1:
        return [], normalize_key(tokens[0])
    *mods, key = tokens
    unknown = [m for m in mods if m.lower() not in MODIFIERS]
    if unknown:
        raise ValueError(
            f'unknown modifier {unknown[0]!r} in "{chord}"; use ctrl, alt, shift, super, altgr or capslock'
        )
    return [MODIFIERS[m.lower()] for m in mods], normalize_key(key)


# -- the keymap -----------------------------------------------------------------------


def keysym_for_char(char: str) -> int:
    """Unicode code point -> keysym, the way xkb_utf32_to_keysym does it."""
    code = ord(char)
    if 0x20 <= code <= 0x7E or 0xA0 <= code <= 0xFF:
        return code
    return 0x01000000 | code


class Keymap:
    """The default US layout as a lookup table, built once by the xkb helper process."""

    def __init__(self, document: dict) -> None:
        self.text: str = document["keymap"]
        self.keys: dict[int, tuple[int, list[str]]] = {
            int(keysym): (entry[0], entry[2]) for keysym, entry in document["keys"].items()
        }
        self.names: dict[str, int] = document["names"]
        self.mods: dict[str, int] = document["mods"]
        self.mod_masks: dict[str, int] = document["mod_masks"]
        self._lower_names = {name.lower(): keysym for name, keysym in self.names.items()}

    @classmethod
    def load(cls) -> "Keymap":
        # The helper is a separate process so that its native calls can never take down the caller. It is started
        # from the package's own directory, wherever the server itself was started from.
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "omarchy_computer_use.xkb"],
                cwd=PACKAGE_ROOT,
                capture_output=True,
                text=True,
                timeout=20,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise KeyboardError(f"could not build the keymap: {exc}") from exc
        if proc.returncode != 0:
            raise KeyboardError(f"could not build the keymap: {(proc.stderr or proc.stdout).strip()[:200]}")
        try:
            return cls(json.loads(proc.stdout))
        except (ValueError, KeyError, TypeError) as exc:
            raise KeyboardError(f"the keymap helper returned something unexpected: {exc}") from exc

    def keysym(self, name: str) -> int | None:
        if name in self.names:
            return self.names[name]
        return self._lower_names.get(name.lower())

    def binding(self, keysym: int) -> tuple[int, list[str]] | None:
        """(keycode, modifier keys) that type `keysym`, or None when the layout has no key for it."""
        return self.keys.get(keysym)

    def can_type(self, text: str) -> bool:
        return all(ch in "\n\t" or self.binding(keysym_for_char(ch)) for ch in text)


_keymap: Keymap | None = None


def default_keymap() -> Keymap:
    global _keymap
    if _keymap is None:
        _keymap = Keymap.load()
    return _keymap


# -- the virtual keyboard ---------------------------------------------------------------

_MANAGER = "zwp_virtual_keyboard_manager_v1"
_KEYBOARD = "zwp_virtual_keyboard_v1"

_DESTROY, _KEYMAP, _KEY, _MODIFIERS = 3, 0, 1, 2


class VirtualKeyboard:
    """A keyboard on an existing connection that types with real keycodes.

    Methods send their requests straight away; Hyprland processes them in order,
    so no explicit synchronisation is needed beyond the flushes done here.
    """

    def __init__(self, connection: Connection, keymap: Keymap | None = None) -> None:
        self.connection = connection
        self.keymap = keymap or default_keymap()
        self._down: set[int] = set()
        self._mods = 0  # the xkb modifier mask last reported to the compositor
        self._closed = True  # until the compositor has accepted the keymap
        seat = connection.bind("wl_seat", 1)
        manager = connection.bind(_MANAGER, 1)
        self.id = connection.create(manager, 0, uint(seat), _KEYBOARD)
        data = self.keymap.text.encode("ascii")
        fd = os.memfd_create("xkb_keymap", os.MFD_CLOEXEC)
        try:
            os.write(fd, data)
            # keymap(format = xkb_v1, fd, size): the fd is not part of the bytes, it travels
            # in the ancillary data of this very message.
            connection.send_fd(self.id, _KEYMAP, uint(1) + uint(len(data)), fd)
        except OSError as exc:
            raise KeyboardError(f"could not prepare the keymap: {exc}") from exc
        finally:
            os.close(fd)
        connection.settle()
        self._closed = False

    def close(self) -> None:
        """Let go of every modifier and key, then destroy the keyboard."""
        try:
            self.release_all()
        except (WaylandError, OSError):
            pass
        if not self._closed:
            self._closed = True
            self.connection.destroy(self.id, _DESTROY)
            try:
                self.connection.settle()
            except (WaylandError, TimeoutError, ConnectionError):
                pass

    def release_all(self) -> None:
        if self._mods:
            self._report_modifiers(0)
        for keycode in list(self._down):
            self.key_up(keycode)

    # -- raw keys ------------------------------------------------------------------

    def key_down(self, keycode: int) -> None:
        if self._closed or keycode in self._down:
            return
        self.connection.send(self.id, _KEY, uint(now_ms()) + uint(keycode) + uint(1))
        self._down.add(keycode)
        self.connection.flush()

    def key_up(self, keycode: int) -> None:
        if self._closed:
            return
        self.connection.send(self.id, _KEY, uint(now_ms()) + uint(keycode) + uint(0))
        self._down.discard(keycode)
        self.connection.flush()

    def tap(self, keycode: int, hold_s: float = KEY_TAP_S) -> None:
        self.key_down(keycode)
        time.sleep(hold_s)
        self.key_up(keycode)

    # -- modifiers -----------------------------------------------------------------

    def modifier_down(self, modifier: str) -> None:
        self._report_modifiers(self._mods | self.keymap.mod_masks[modifier])

    def modifier_up(self, modifier: str) -> None:
        self._report_modifiers(self._mods & ~self.keymap.mod_masks[modifier])

    def _report_modifiers(self, mask: int) -> None:
        """modifiers(depressed, latched, locked, group)."""
        if self._closed or mask == self._mods:
            return
        self.connection.send(self.id, _MODIFIERS, uint(mask) + uint(0) + uint(0) + uint(0))
        self._mods = mask
        self.connection.flush()

    # -- chords and text -----------------------------------------------------------

    def binding(self, name: str) -> tuple[int, list[str]]:
        """(keycode, modifier keys) for a keysym name; raises for a key the layout lacks."""
        keysym = self.keymap.keysym(name)
        binding = self.keymap.binding(keysym) if keysym is not None else None
        if binding is None:
            raise KeyboardError(f'"{name}" is not a key on this keyboard layout')
        return binding

    def press(self, mods: list[str], key: str, hold_s: float = 0.0) -> None:
        """Press a key with modifiers held. The modifiers a shifted level needs are added."""
        keycode, level_mods = self.binding(key)
        held = list(level_mods)
        for modifier in sorted(mods, key=_MODIFIER_ORDER.index):
            if modifier not in held:
                held.append(modifier)
        try:
            for modifier in held:
                self.modifier_down(modifier)
            if held:
                time.sleep(MOD_TAP_S)  # let the modifier settle before the key
            self.tap(keycode, hold_s or KEY_TAP_S)
            if held:
                time.sleep(MOD_TAP_S)  # and let the key land before it is let go
        finally:
            for modifier in reversed(held):
                self.modifier_up(modifier)
        self.connection.settle()

    def type_text(self, text: str, delay_s: float = CHAR_DELAY_S) -> None:
        """Type text key by key. Every character must be on the layout (see Keymap.can_type)."""
        held: list[str] = []
        try:
            for char in text:
                if char == "\n":
                    keycode, level_mods = self.binding("Return")
                elif char == "\t":
                    keycode, level_mods = self.binding("Tab")
                else:
                    keycode, level_mods = self.binding_by_keysym(keysym_for_char(char))
                if level_mods != held:
                    for modifier in reversed(held):
                        self.modifier_up(modifier)
                    held = level_mods
                    for modifier in held:
                        self.modifier_down(modifier)
                    if held:
                        time.sleep(MOD_TAP_S)
                self.tap(keycode)
                time.sleep(delay_s)
        finally:
            for modifier in reversed(held):
                self.modifier_up(modifier)
        self.connection.settle()

    def binding_by_keysym(self, keysym: int) -> tuple[int, list[str]]:
        binding = self.keymap.binding(keysym)
        if binding is None:
            raise KeyboardError(f"U+{keysym:04X} has no key on this keyboard layout")
        return binding


# -- wtype fallback --------------------------------------------------------------------


def _wtype(args: list[str], text: str | None = None, timeout: float = 10.0) -> None:
    try:
        proc = subprocess.run([WTYPE, *args], input=text, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise KeyboardError("wtype is not installed; it is the fallback for keyboard input") from exc
    except subprocess.TimeoutExpired as exc:
        raise KeyboardError(
            f"wtype {' '.join(args)} did not finish within {timeout:g}s; no window may accept keyboard input "
            "(the screen could be locked, or a menu is grabbing the keyboard)"
        ) from exc
    if proc.returncode != 0:
        raise KeyboardError(f"wtype failed: {(proc.stderr or proc.stdout).strip()}")


def wtype_press_key(chord: str, repeat: int = 1, hold_ms: int = 0) -> None:
    """Press a chord through wtype. It reaches apps, but never triggers a Hyprland keybind."""
    mods, key = parse_chord(chord)
    args: list[str] = []
    for mod in mods:
        args += ["-M", mod]
    if hold_ms > 0:
        args += ["-P", key, "-s", str(hold_ms), "-p", key]
    else:
        for _ in range(max(1, repeat)):
            args += ["-k", key]
    for mod in reversed(mods):
        args += ["-m", mod]
    _wtype(args)


def wtype_type_text(text: str, delay_ms: int = 2) -> None:
    """Type literal text through wtype. Newlines and tabs become Return and Tab presses.

    Each text run gets its own wtype invocation, passed after "--" so a leading dash
    is text and not an option; the control characters are explicit key presses between runs.
    """
    for part in re.split(r"([\n\t])", text):
        if part == "\n":
            _wtype(["-k", "Return"], timeout=30)
        elif part == "\t":
            _wtype(["-k", "Tab"], timeout=30)
        elif part:
            _wtype(["-d", str(delay_ms), "--", part], timeout=60)


def wtype_hold_modifiers(mods: list[str], ms: int):
    """Start a wtype process that holds the modifiers for roughly `ms`; returns its Popen.

    wtype releases its modifiers when it exits, so the process has to outlive the
    click it modifies. It has to be -M/-m: -P Control_L delivers a Control keydown
    but does not keep the modifier state a pointer event is reported with.
    """
    args: list[str] = []
    for mod in mods:
        args += ["-M", mod]
    args += ["-s", str(ms)]
    for mod in reversed(mods):
        args += ["-m", mod]
    return subprocess.Popen([WTYPE, *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
