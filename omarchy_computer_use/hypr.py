"""Hyprland IPC: what is on screen, and asking the compositor to change it.

Everything goes through ``hyprctl``, Hyprland's own command line client for its
IPC socket, so nothing here depends on private protocols. Coordinates are the
compositor's *logical* layout coordinates — the same numbers ``hyprctl
cursorpos`` prints and the same frame a scale-1 grim screenshot is in.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass


class HyprlandError(RuntimeError):
    """hyprctl is missing, not talking to a compositor, or refused a request."""


class WindowNotFound(HyprlandError):
    """No window, or more than one, matched a selector."""


def _runtime_dir() -> str | None:
    """The directory of this login session's sockets, or None when it cannot be told."""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        return runtime
    # Not every program that starts this code passes the session's variables on: Codex starts an MCP server with
    # little more than HOME, PATH and USER. The login session still has its sockets where the PAM session put them.
    guessed = f"/run/user/{os.getuid()}"
    return guessed if os.path.isdir(guessed) else None


def ensure_session_env() -> None:
    """Fill in the session variables that a program starting this code may not have passed on.

    hyprctl, grim and the clipboard tools all find the compositor through them. This
    machine's session has exactly one Hyprland and one Wayland socket, so when one is
    missing there is only one thing it can be.
    """
    runtime = _runtime_dir()
    if not runtime:
        return
    os.environ.setdefault("XDG_RUNTIME_DIR", runtime)
    if not os.environ.get("WAYLAND_DISPLAY"):
        sockets = [name for name in os.listdir(runtime) if re.fullmatch(r"wayland-\d+", name)]
        if len(sockets) == 1:
            os.environ["WAYLAND_DISPLAY"] = sockets[0]
    if not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and os.path.isdir(os.path.join(runtime, "hypr")):
        instances = [name for name in os.listdir(os.path.join(runtime, "hypr")) if os.path.exists(os.path.join(runtime, "hypr", name, ".socket.sock"))]
        if len(instances) == 1:
            os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = instances[0]


ensure_session_env()


def hyprctl(*args: str, timeout: float = 5.0) -> str:
    try:
        proc = subprocess.run(["hyprctl", *args], capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise HyprlandError("hyprctl is not installed; this tool only works on Hyprland") from exc
    except subprocess.TimeoutExpired as exc:
        raise HyprlandError(f"hyprctl {' '.join(args)} did not answer within {timeout:g}s") from exc
    out = proc.stdout.strip()
    # A refused dispatch prints "error: ..." on stdout with a zero exit status.
    if proc.returncode != 0 or out.startswith("error"):
        raise HyprlandError(f"hyprctl {' '.join(args)}: {out or proc.stderr.strip() or 'failed'}")
    return out


def hyprctl_json(*args: str, timeout: float = 5.0):
    """Run a ``hyprctl -j`` query. Returns None when Hyprland answers with prose instead of JSON
    (it prints "Invalid" for activewindow when nothing has focus, for instance)."""
    out = hyprctl("-j", *args, timeout=timeout)
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return None


def lua_dispatch(expression: str) -> str:
    """Run an `hl.dsp...` expression.

    Hyprland 0.57 removed the old string dispatchers ("hyprctl dispatch focuswindow
    address:0x…"); everything goes through the embedded Lua API now. Hyprland answers
    "ok" or "error: …", and an unknown `window` is silently ignored rather than refused,
    so callers confirm the effect by re-reading state instead of trusting the "ok".
    """
    return hyprctl("dispatch", expression)


def lua_window(address: str) -> str:
    """Quote a window address for a Lua dispatch expression."""
    address = str(address).strip()
    if address.lower().startswith("address:"):
        address = address[len("address:") :]
    if not re.fullmatch(r"0x[0-9a-fA-F]+", address):
        raise HyprlandError(f"{address!r} is not a window address (expected 0x…)")
    return f'"address:{address}"'


# Workspace ids and names are digits or plain words; anything else has no business
# inside a Lua expression, so refuse characters that could terminate the string.
_PLAIN_WORD = re.compile(r"[A-Za-z0-9_.:+-]+")


def lua_quote(value: str) -> str:
    """Quote a plain word for embedding in an `hl.dsp...` Lua dispatch expression."""
    value = str(value)
    if not _PLAIN_WORD.fullmatch(value):
        raise HyprlandError(f"{value!r} contains characters that are not allowed in a dispatch argument")
    return json.dumps(value)


# -- layout ---------------------------------------------------------------------


@dataclass(frozen=True)
class Rect:
    x: int
    y: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.x + self.width

    @property
    def bottom(self) -> int:
        return self.y + self.height

    def contains(self, x: float, y: float) -> bool:
        return self.x <= x < self.right and self.y <= y < self.bottom

    def as_grim_geometry(self) -> str:
        return f"{self.x},{self.y} {self.width}x{self.height}"


def monitors() -> list[dict]:
    return hyprctl_json("monitors") or []


def logical_size(monitor: dict) -> tuple[int, int]:
    """A monitor's size in layout coordinates.

    hyprctl reports width/height in physical pixels; windows, cursorpos and grim
    geometry all use the logical size, which is the pixel size divided by the scale.
    """
    scale = monitor.get("scale") or 1
    return round(monitor["width"] / scale), round(monitor["height"] / scale)


def layout() -> Rect:
    """Bounding box of every active monitor, in logical coordinates."""
    active = [m for m in monitors() if not m.get("disabled")]
    if not active:
        raise HyprlandError("Hyprland reports no active monitor")
    sizes = [logical_size(m) for m in active]
    left = min(m["x"] for m in active)
    top = min(m["y"] for m in active)
    right = max(m["x"] + size[0] for m, size in zip(active, sizes))
    bottom = max(m["y"] + size[1] for m, size in zip(active, sizes))
    return Rect(left, top, right - left, bottom - top)


# -- windows and workspaces -----------------------------------------------------


def windows() -> list[dict]:
    clients = hyprctl_json("clients") or []
    # focusHistoryID 0 is the focused window; lower numbers are more recently focused.
    return sorted(clients, key=lambda w: w.get("focusHistoryID") if w.get("focusHistoryID") is not None else 10**6)


def active_window() -> dict | None:
    return hyprctl_json("activewindow")


def workspaces() -> list[dict]:
    return hyprctl_json("workspaces") or []


def active_workspace() -> dict | None:
    return hyprctl_json("activeworkspace")


def cursor_position() -> tuple[int, int]:
    x, _, y = hyprctl("cursorpos").partition(",")
    return int(x), int(y)


MINIMIZED_WORKSPACE = "special:minimized"
MINIMIZED_FROM_TAG = "omarchy-minimized-from-"


def minimized_from(window: dict) -> str | None:
    """The workspace an Omarchy-minimized window came from, or None if it was not minimized."""
    for tag in window.get("tags") or []:
        if tag.startswith(MINIMIZED_FROM_TAG):
            return tag[len(MINIMIZED_FROM_TAG) :]
    return None


def on_screen(window: dict, monitors_list: list[dict] | None = None) -> bool:
    """Whether a window is displayed right now.

    hyprctl's `visible` field is true for every mapped window whatever workspace it is
    on, so the real test is whether its workspace is the active one — or the open
    special one, like the scratchpad — on the window's monitor.
    """
    if not window.get("mapped", True) or window.get("hidden"):
        return False
    name = (window.get("workspace") or {}).get("name")
    for m in (monitors() if monitors_list is None else monitors_list):
        if m.get("id") != window.get("monitor") or m.get("disabled"):
            continue
        return name in ((m.get("activeWorkspace") or {}).get("name"), (m.get("specialWorkspace") or {}).get("name"))
    return False


def summarize_window(w: dict, focused_address: str | None = None, monitors_list: list[dict] | None = None) -> dict:
    ws = w.get("workspace") or {}
    minimized = (ws.get("name") or "") == MINIMIZED_WORKSPACE
    return {
        "address": w.get("address"),
        "class": w.get("class"),
        "title": w.get("title"),
        "pid": w.get("pid"),
        "workspace": ws.get("name") or ws.get("id"),
        "monitor": w.get("monitor"),
        "position": list(w.get("at") or (0, 0)),
        "size": list(w.get("size") or (0, 0)),
        "focused": bool(focused_address) and w.get("address") == focused_address,
        "on_screen": on_screen(w, monitors_list),
        "floating": bool(w.get("floating")),
        "fullscreen_mode": w.get("fullscreen", 0),
        "minimized": minimized,
        "minimized_from": minimized_from(w) if minimized else None,
        "pinned": bool(w.get("pinned")),
        "xwayland": bool(w.get("xwayland")),
    }


def resolve_window(selector: str | int, candidates: list[dict] | None = None) -> dict:
    """Find one window by address, class, title, pid or its index in the current window list.

    Matching is exact first (address, class, pid, index) and then a case-insensitive substring of
    class or title. Several substring hits are an error rather than a silent first match, because
    acting on the wrong window is the expensive kind of mistake.
    """
    candidates = windows() if candidates is None else candidates
    if not candidates:
        raise WindowNotFound("there are no windows")
    text = str(selector).strip()
    lowered = text.lower()

    def address_of(w: dict) -> str:
        return str(w.get("address", "")).lower()

    if lowered.startswith("address:"):
        lowered = lowered[len("address:") :]
    for w in candidates:
        if address_of(w) == lowered or str(w.get("stableId") or "").lower() == lowered:
            return w
    for w in candidates:
        if str(w.get("class", "")).lower() == lowered or str(w.get("initialClass", "")).lower() == lowered:
            return w
    for w in candidates:
        if str(w.get("pid")) == text:
            return w
    if isinstance(selector, int) or text.isdigit():
        index = int(selector)
        if 0 <= index < len(candidates):
            return candidates[index]
    hits = [
        w
        for w in candidates
        if lowered in str(w.get("class", "")).lower() or lowered in str(w.get("title", "")).lower()
    ]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        listing = "; ".join(f"{w.get('class')} \"{str(w.get('title', ''))[:60]}\" ({w.get('address')})" for w in hits[:8])
        raise WindowNotFound(f'"{selector}" matches {len(hits)} windows: {listing}. Be more specific or use an address.')
    listing = "; ".join(f"{w.get('class')} ({w.get('address')})" for w in candidates[:12])
    raise WindowNotFound(f'"{selector}" matches no window. Open windows: {listing}')


def focus_window(window: dict, timeout: float = 1.5) -> dict:
    """Give a window keyboard focus, switching workspace if it lives on another one."""
    lua_dispatch(f"hl.dsp.focus({{ window = {lua_window(window['address'])} }})")
    address = str(window["address"]).lower()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        active = active_window()
        if active and str(active.get("address", "")).lower() == address:
            return active
        time.sleep(0.02)
    active = active_window()
    raise HyprlandError(
        f'could not focus {window.get("class")} ({window["address"]}); focus is still on '
        f'{active.get("class") if active else "nothing"}'
    )


# -- keybinds ---------------------------------------------------------------------

# wlr modifier bits as Hyprland reports them in a bind's modmask.
MOD_BITS = {"shift": 1, "capslock": 2, "ctrl": 4, "alt": 8, "logo": 64}
_IGNORED_MOD_BITS = 2 | 16 | 32 | 128  # caps lock and the mod2/mod3/mod5 states NumLock and friends occupy

# Keysym names of the default US layout in xkb keycode order, for the keys a bind is
# realistically made of. Hyprland's "code:" binds spell xkb keycodes (evdev + 8).
_EVDEV_US = (
    "1 2 3 4 5 6 7 8 9 0 minus equal BackSpace Tab q w e r t y u i o p bracketleft bracketright "
    "Return Control_L a s d f g h j k l semicolon apostrophe grave Shift_L backslash z x c v b n m "
    "comma period slash Shift_R KP_Multiply Alt_L space Caps_Lock F1 F2 F3 F4 F5 F6 F7 F8 F9 F10 F11 F12"
).split()
XKB_KEYCODES = {name: 10 + index for index, name in enumerate(_EVDEV_US)}

_binds_cache: tuple[float, list] = (0.0, [])


def binds() -> list[dict]:
    """Hyprland's keybinds, cached briefly: they only change when the config is reloaded."""
    global _binds_cache
    if time.monotonic() - _binds_cache[0] > 30:
        _binds_cache = (time.monotonic(), hyprctl_json("binds") or [])
    return _binds_cache[1]


def chord_bound(mods: list[str], key: str) -> dict | None:
    """The bind that matches `mods` + `key`, by keycode or by keysym name, if there is one.

    Omarchy binds by keycode ("code:11") where it can and by keysym name otherwise
    ("S", "RETURN", "comma", written in any case). The wtype fallback cannot trigger
    either: its keys are typed on remapped keycodes of its own keymap and its
    modifier state never counts for a bind.
    """
    mask = sum(MOD_BITS[m] for m in mods)
    keycode = XKB_KEYCODES.get(key)
    name = key.lower()
    for bind in binds():
        if bind.get("modmask", 0) & ~_IGNORED_MOD_BITS != mask:
            continue
        if (keycode is not None and bind.get("keycode") == keycode) or (not bind.get("keycode") and (bind.get("key") or "").lower() == name):
            return bind
    return None
