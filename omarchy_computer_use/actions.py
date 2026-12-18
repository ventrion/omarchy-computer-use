"""Everything the tools can do on this desktop, composed from Hyprland IPC, the
virtual pointer, wtype and grim.

One Controller belongs to a process (the MCP server). It keeps a single virtual
pointer alive for that process and remembers which mouse buttons it is holding,
so a drag can be spread over several tool calls without losing track of a
pressed button.
"""

from __future__ import annotations

import functools
import os
import re
import shutil
import subprocess
import time

from . import hypr, keyboard, ocr, system
from .hypr import Rect, summarize_window
from .pointer import AXIS_HORIZONTAL, AXIS_VERTICAL, NAMED_BUTTONS, VirtualPointer
from .screen import CaptureError, capture
from .wayland import Connection, WaylandError

HOVER_SETTLE_S = 0.04  # let the app see the pointer arrive before a button goes down
BUTTON_HOLD_S = 0.05  # press -> release
CLICK_GAP_S = 0.09  # between the clicks of a double or triple click
MODIFIER_LEAD_S = 0.06  # modifiers are down for this long before the click starts
SCROLL_NOTCH_S = 0.03
DRAG_SETTLE_S = 0.08  # after button down before moving, and after moving before button up
FOCUS_SETTLE_S = 0.08  # after focusing a window before keys are sent

SCROLL_AXES = {
    "up": (AXIS_VERTICAL, -1),
    "down": (AXIS_VERTICAL, 1),
    "left": (AXIS_HORIZONTAL, -1),
    "right": (AXIS_HORIZONTAL, 1),
}


class ActionError(RuntimeError):
    """The action could not be carried out; the message says why in plain words."""


class InputBlocked(ActionError):
    """Input is refused because the screen is locked or the user paused the agent."""


# What a failed trip to the compositor raises: its protocol errors, a dropped or
# refused connection, or a compositor that stopped answering.
WAYLAND_FAILURES = (WaylandError, TimeoutError, ConnectionError, BrokenPipeError)


def _reconnect_on_failure(method):
    """Turn a failed Wayland trip into an ActionError and drop the connection it went over.

    After a protocol error Hyprland closes the socket, and nothing else can go over it.
    The next action opens a fresh one, with a fresh virtual pointer and keyboard.
    """

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except WAYLAND_FAILURES as exc:
            self._drop_wayland()
            raise ActionError(f"the input connection to Hyprland failed ({exc}); it was reset, so the action can be retried") from exc

    return wrapper


class Controller:
    def __init__(self) -> None:
        self._connection: Connection | None = None
        self._pointer: VirtualPointer | None = None
        self._keyboard: keyboard.VirtualKeyboard | None = None
        self._keyboard_problem: str | None = None
        self._keyboard_problem_at = 0.0
        self._pressed: set[int] = set()

    # -- lifecycle -----------------------------------------------------------------

    @property
    def connection(self) -> Connection:
        if self._connection is None:
            try:
                self._connection = Connection()
            except (WaylandError, OSError) as exc:
                raise ActionError(f"cannot reach Hyprland's Wayland socket: {exc}") from exc
        return self._connection

    @property
    def pointer(self) -> VirtualPointer:
        if self._pointer is None:
            try:
                self._pointer = VirtualPointer(self.connection)
            except (WaylandError, OSError) as exc:
                raise ActionError(f"Hyprland did not accept a virtual pointer: {exc}") from exc
        return self._pointer

    @property
    def keyboard(self) -> keyboard.VirtualKeyboard | None:
        """The virtual keyboard, or None when it cannot be created — wtype stands in then."""
        if self._keyboard_problem is not None and time.monotonic() - self._keyboard_problem_at > 60:
            self._keyboard_problem = None  # give the real keyboard another chance after a while
        if self._keyboard is None and self._keyboard_problem is None:
            try:
                self._keyboard = keyboard.VirtualKeyboard(self.connection)
            except (keyboard.KeyboardError, OSError, TimeoutError) as exc:
                # A keymap or helper problem is not going to fix itself in this process.
                self._keyboard_problem, self._keyboard_problem_at = str(exc), time.monotonic()
            except WaylandError as exc:
                # A refused connection is: forget this one and try again with the next.
                self._keyboard_problem, self._keyboard_problem_at = str(exc), time.monotonic()
                self._drop_wayland()
        return self._keyboard

    def close(self) -> None:
        """Release anything that is held and close the connection. Never raises."""
        try:
            for button in list(self._pressed):
                self._raw_button(button, False)
        except Exception:  # noqa: BLE001 - closing must never mask a real result
            pass
        self._pressed.clear()
        if self._keyboard is not None:
            self._keyboard.close()
            self._keyboard = None
        if self._pointer is not None:
            self._pointer.close()
            self._pointer = None
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    def _drop_wayland(self) -> None:
        """Forget a connection that failed; its devices are gone, so nothing is held anymore."""
        self._pressed.clear()
        self._keyboard = None
        self._pointer = None
        connection, self._connection = self._connection, None
        if connection is not None:
            try:
                connection.sock.close()
            except OSError:
                pass

    # -- observing -----------------------------------------------------------------

    def state(self) -> dict:
        active_ws = hypr.active_workspace() or {}
        active = hypr.active_window()
        monitors = hypr.monitors()
        return {
            "layout": {
                "width": self.bounds.width,
                "height": self.bounds.height,
                "origin": [self.bounds.x, self.bounds.y],
            },
            "monitors": [
                {
                    "name": m["name"],
                    "position": [m["x"], m["y"]],
                    "size": list(hypr.logical_size(m)),
                    "scale": m["scale"],
                    "focused": m.get("focused", False),
                    "dpms": m.get("dpmsStatus", True),
                }
                for m in monitors
                if not m.get("disabled")
            ],
            "active_workspace": active_ws.get("name"),
            "workspaces": [
                {
                    "id": w.get("id"),
                    "name": w.get("name"),
                    "monitor": w.get("monitor"),
                    "windows": w.get("windows", 0),
                    "active": w.get("name") == active_ws.get("name"),
                }
                for w in sorted(hypr.workspaces(), key=lambda w: (str(w.get("name"))))
            ],
            "active_window": summarize_window(active, active.get("address"), monitors) if active else None,
            "cursor": list(hypr.cursor_position()),
            "locked": system.is_locked(),
            "input_paused": system.input_paused(),
        }

    def windows(self) -> list[dict]:
        active, monitors = hypr.active_window(), hypr.monitors()
        return [summarize_window(w, active.get("address") if active else None, monitors) for w in hypr.windows()]

    def screenshot(
        self, rect: Rect | None = None, *, scale: float = 1, format: str = "png", quality: int = 90, include_cursor: bool = True
    ):
        try:
            image = capture(rect, scale=scale, format=format, quality=quality, include_cursor=include_cursor)
        except CaptureError as exc:
            raise ActionError(str(exc)) from exc
        active = hypr.active_window()
        return image, image.describe(
            cursor=list(hypr.cursor_position()),
            active_window={"class": active.get("class"), "title": active.get("title")} if active else None,
            coordinate_note=(
                "Coordinates are image pixels of this picture; they map 1:1 to the logical screen "
                "at scale 1. Click where things are in this image."
                if scale == 1
                else f"Coordinates are image pixels of this picture at scale {scale}; "
                f"the screen point is (pixel / {scale}) + covers_logical_rect origin."
            ),
        )

    def read_text(self, rect: Rect | None = None, query: str | None = None) -> list[dict]:
        try:
            boxes = ocr.find_text(query, rect) if query else ocr.read_text(rect)
        except (ocr.OcrError, ValueError) as exc:
            raise ActionError(str(exc)) from exc
        return [b.as_dict() for b in boxes]

    def wait_for_text(self, text: str, *, gone: bool = False, timeout: float = 10.0, rect: Rect | None = None) -> dict:
        """Poll the screen until `text` shows up (or, with gone=True, is no longer there)."""
        deadline = time.monotonic() + timeout
        seen = None
        while True:
            try:
                seen = ocr.find_text(text, rect)
            except ocr.OcrError as exc:
                raise ActionError(str(exc)) from exc
            present = len(seen) > 0
            if present != gone:
                return {
                    "text": text,
                    "state": "gone" if gone else "present",
                    "matches": [b.as_dict() for b in seen],
                    "waited_ms": int((timeout - (deadline - time.monotonic())) * 1000),
                }
            if time.monotonic() >= deadline:
                raise ActionError(
                    f'"{text}" is still on screen' if gone else f'"{text}" did not appear within {timeout:g}s'
                )
            time.sleep(0.35)

    # -- mouse ---------------------------------------------------------------------

    @_reconnect_on_failure
    def move(self, x: float, y: float) -> dict:
        self._require_input()
        self._warp(x, y)
        return self._receipt("mouse_move")

    @_reconnect_on_failure
    def click(
        self,
        x: float | None = None,
        y: float | None = None,
        *,
        button: str = "left",
        count: int = 1,
        modifiers: str | list[str] = "",
    ) -> dict:
        self._require_input()
        code = self._button_code(button)
        if not 1 <= count <= 3:
            raise ActionError("count must be 1 (click), 2 (double click) or 3 (triple click)")
        if (x is None) != (y is None):
            raise ActionError("give both x and y, or neither to click where the cursor is")
        if x is not None:
            self._warp(x, y)
        time.sleep(HOVER_SETTLE_S)

        mods = self._modifiers(modifiers)
        if mods and self.keyboard is not None:
            self._with_modifiers(mods, lambda: self._click_sequence(code, count))
        elif mods:
            holder = keyboard.wtype_hold_modifiers(mods, int(1000 * (MODIFIER_LEAD_S + count * (BUTTON_HOLD_S + CLICK_GAP_S) + 0.15)))
            time.sleep(MODIFIER_LEAD_S)
            try:
                self._click_sequence(code, count)
            finally:
                holder.wait(timeout=5)
        else:
            self._click_sequence(code, count)
        return self._receipt("click", button=button, count=count, modifiers=mods or None)

    def _click_sequence(self, code: int, count: int) -> None:
        for index in range(count):
            self._raw_button(code, True)
            time.sleep(BUTTON_HOLD_S)
            self._raw_button(code, False)
            if index < count - 1:
                time.sleep(CLICK_GAP_S)

    def _with_modifiers(self, mods: list[str], action) -> None:
        kb = self.keyboard
        assert kb is not None
        for modifier in mods:
            kb.modifier_down(modifier)
            time.sleep(MODIFIER_LEAD_S)
        try:
            action()
            time.sleep(MODIFIER_LEAD_S)
        finally:
            for modifier in reversed(mods):
                kb.modifier_up(modifier)

    @_reconnect_on_failure
    def drag(self, x: float, y: float, to_x: float, to_y: float, *, button: str = "left", duration_ms: int = 350) -> dict:
        self._require_input()
        code = self._button_code(button)
        duration_ms = max(50, min(int(duration_ms), 10000))
        self._warp(x, y)
        time.sleep(HOVER_SETTLE_S)
        pointer = self.pointer
        bounds = self.bounds
        self._raw_button(code, True)
        try:
            time.sleep(DRAG_SETTLE_S)
            steps = max(6, duration_ms // 16)
            for step in range(1, steps + 1):
                fraction = step / steps
                pointer.move_to(
                    round(x + (to_x - x) * fraction),
                    round(y + (to_y - y) * fraction),
                    bounds.width,
                    bounds.height,
                )
                pointer.frame()
                pointer.flush()
                time.sleep(duration_ms / 1000 / steps)
            pointer.settle()
            time.sleep(DRAG_SETTLE_S)
        finally:
            self._raw_button(code, False)
        return self._receipt("drag", button=button, **{"from": [x, y], "to": [to_x, to_y]})

    @_reconnect_on_failure
    def scroll(
        self,
        direction: str,
        amount: int = 3,
        x: float | None = None,
        y: float | None = None,
    ) -> dict:
        self._require_input()
        if direction not in SCROLL_AXES:
            raise ActionError("direction must be up, down, left or right")
        amount = max(1, min(int(amount), 30))
        if (x is None) != (y is None):
            raise ActionError("give both x and y, or neither to scroll under the cursor")
        if x is not None:
            self._warp(x, y)
            time.sleep(HOVER_SETTLE_S)
        axis, sign = SCROLL_AXES[direction]
        pointer = self.pointer
        for _ in range(amount):
            pointer.wheel(axis, sign)
            pointer.frame()
            pointer.settle()
            time.sleep(SCROLL_NOTCH_S)
        return self._receipt("scroll", direction=direction, amount=amount)

    @_reconnect_on_failure
    def mouse_down(self, button: str = "left") -> dict:
        self._require_input()
        code = self._button_code(button)
        if code in self._pressed:
            raise ActionError(f"the {button} button is already held down")
        self._raw_button(code, True)
        time.sleep(BUTTON_HOLD_S)
        return self._receipt("mouse_down", button=button, held=self._held())

    @_reconnect_on_failure
    def mouse_up(self, button: str = "left") -> dict:
        self._require_input()
        code = self._button_code(button)
        if code not in self._pressed:
            raise ActionError(f"the {button} button is not held down")
        self._raw_button(code, False)
        return self._receipt("mouse_up", button=button, held=self._held())

    def _held(self) -> list[str]:
        return [name for name, code in NAMED_BUTTONS.items() if code in self._pressed]

    # -- keyboard ------------------------------------------------------------------

    @_reconnect_on_failure
    def type_text(self, text: str, *, window=None) -> dict:
        self._require_input()
        target = self._prepare_keyboard(window)
        kb = self.keyboard
        try:
            # wtype handles what the US layout has no key for (ü, é, emoji, …); it types
            # by keysym, which is fine for text and only unsuitable for chords and hotkeys.
            if kb is not None and kb.keymap.can_type(text):
                kb.type_text(text)
            else:
                keyboard.wtype_type_text(text)
        except keyboard.KeyboardError as exc:
            raise ActionError(str(exc)) from exc
        return self._receipt("type", window_ref=target, characters=len(text))

    @_reconnect_on_failure
    def press_key(self, chord: str, *, repeat: int = 1, hold_ms: int = 0, window=None) -> dict:
        """Press a key or chord. With the real-keycode keyboard, Hyprland keybinds fire from it."""
        self._require_input()
        try:
            mods, key = keyboard.parse_chord(chord)
        except ValueError as exc:
            raise ActionError(str(exc)) from exc
        repeat = max(1, min(int(repeat), 100))
        # A hotkey is the compositor's business, so a chord does not need a focused window.
        target = self._prepare_keyboard(window, allow_unfocused=True)
        kb = self.keyboard
        try:
            if kb is not None:
                for _ in range(1 if hold_ms > 0 else repeat):
                    kb.press(mods, key, max(0, int(hold_ms)) / 1000)
            else:
                # The wtype fallback cannot reach a bind; say so instead of silently doing nothing.
                bound = hypr.chord_bound(mods, key)
                if bound:
                    description = bound.get("description") or "that key"
                    raise keyboard.KeyboardError(
                        f'"{chord}" is a Hyprland keybind ({description}) and this fallback keyboard cannot trigger '
                        "binds. Use switch_workspace or manage_window for that action instead, or try again in a minute "
                        "when the real keyboard has had another chance."
                    )
                keyboard.wtype_press_key(chord, repeat=repeat, hold_ms=max(0, int(hold_ms)))
        except (keyboard.KeyboardError, hypr.HyprlandError) as exc:
            raise ActionError(str(exc)) from exc
        return self._receipt("key", key=chord, repeat=repeat, window_ref=target)

    @_reconnect_on_failure
    def paste(self, text: str, *, window=None) -> dict:
        """Get text into the focused field through the clipboard, then put the user's clipboard back.

        When the clipboard holds something that is not plain text (an image, a file list),
        it is left exactly as it is and the text is typed instead.
        """
        self._require_input()
        target = self._prepare_keyboard(window)
        previous = system.clipboard_text()
        if previous is None:
            self.type_text(text, window=window)
            return self._receipt("type", window_ref=target, characters=len(text), note="typed: the clipboard holds something other than text")
        # The clipboard is the user's. Keep a copy on disk until it is verified back in place.
        backup = system.backup_text(previous) if previous else None
        try:
            system.clipboard_set(text, sensitive=True)
            self._wait_for_clipboard(text)
            self.press_key("ctrl+v")
            time.sleep(0.25)
        except (RuntimeError, ActionError, keyboard.KeyboardError) as exc:
            raise ActionError(str(exc)) from exc
        finally:
            restored = system.restore_clipboard(previous)
        result = self._receipt("paste", window_ref=target, characters=len(text))
        if restored is False:
            result["warning"] = f"the previous clipboard could not be restored; it is saved in {backup}"
        elif backup:
            os.unlink(backup)
        return result

    @staticmethod
    def _wait_for_clipboard(text: str, timeout: float = 2.0) -> None:
        """Give the new clipboard owner a moment to take over before an app pastes from it."""
        deadline = time.monotonic() + timeout
        while system.clipboard_text() != text:
            if time.monotonic() > deadline:
                raise ActionError("the clipboard did not take the text")
            time.sleep(0.02)

    def clipboard(self, text: str | None = None, *, sensitive: bool = False) -> dict:
        """Read the clipboard, or replace its text (returning what was there before).

        `sensitive` keeps the new text out of Omarchy's clipboard history.
        """
        if text is None:
            try:
                return {"clipboard": system.clipboard_get()}
            except RuntimeError as exc:
                raise ActionError(str(exc)) from exc
        try:
            previous = system.clipboard_text()
            system.clipboard_set(text, sensitive=sensitive)
        except RuntimeError as exc:
            raise ActionError(str(exc)) from exc
        return {"action": "set_clipboard", "previous": previous}

    # -- windows, workspaces, apps ---------------------------------------------------

    def focus(self, selector) -> dict:
        try:
            window = hypr.resolve_window(selector)
            active = hypr.focus_window(window)
        except hypr.HyprlandError as exc:
            raise ActionError(str(exc)) from exc
        time.sleep(FOCUS_SETTLE_S)
        return self._receipt("focus", window=summarize_window(active, active.get("address"), hypr.monitors()))

    def manage_window(self, action: str, selector=None, value=None) -> dict:
        """Act on one window (the focused one when no selector is given) and report its resulting state.

        Actions: close, minimize, restore, toggle_fullscreen, toggle_floating, pin, center,
        move_to_workspace (value: workspace), move (value: [x, y]), resize (value: [width, height]).
        """
        try:
            window = hypr.resolve_window(selector) if selector is not None else hypr.active_window()
            if window is None:
                raise ActionError("no window is focused; name a window")
            address = window["address"]
            target = hypr.lua_window(address)
            lua = hypr.lua_dispatch
            if action == "close":
                lua(f"hl.dsp.window.close({{ window = {target} }})")
            elif action == "minimize":
                minimize = shutil.which("omarchy-hyprland-window-minimize")
                if not minimize:
                    raise ActionError("minimize needs omarchy-hyprland-window-minimize, which is not installed")
                subprocess.run([minimize, address], check=True, timeout=10, capture_output=True)
            elif action == "restore":
                origin = hypr.minimized_from(window) or (hypr.active_workspace() or {}).get("name") or "1"
                lua(f"hl.dsp.window.move({{ workspace = {hypr.lua_quote(str(origin))}, window = {target} }})")
                hypr.focus_window(window)
            elif action == "toggle_fullscreen":
                lua(f"hl.dsp.window.fullscreen({{ mode = 'fullscreen', action = 'toggle', window = {target} }})")
            elif action == "toggle_floating":
                state = "off" if window.get("floating") else "on"
                lua(f"hl.dsp.window.float({{ action = '{state}', window = {target} }})")
            elif action == "pin":
                lua(f"hl.dsp.window.pin({{ window = {target} }})")
            elif action == "center":
                lua(f"hl.dsp.window.center({{ window = {target} }})")
            elif action == "raise":
                lua(f"hl.dsp.window.alter_zorder({{ mode = 'top', window = {target} }})")
            elif action == "move_to_workspace":
                if value is None:
                    raise ActionError("move_to_workspace needs value: the workspace id or name")
                lua(f"hl.dsp.window.move({{ workspace = {hypr.lua_quote(str(value))}, follow = false, window = {target} }})")
            elif action == "resize":
                width, height = _pair(value, "resize", "width and height")
                lua(f"hl.dsp.window.resize({{ x = {width}, y = {height}, window = {target} }})")
            elif action == "move":
                x, y = _pair(value, "move", "x and y")
                lua(f"hl.dsp.window.move({{ x = {x}, y = {y}, window = {target} }})")
            else:
                raise ActionError(f"unknown window action {action!r}")
        except hypr.HyprlandError as exc:
            raise ActionError(str(exc)) from exc
        except subprocess.CalledProcessError as exc:
            detail = exc.stderr.decode(errors="replace").strip() if exc.stderr else ""
            raise ActionError(f"{action} failed: {detail or exc}") from exc
        except (TypeError, ValueError) as exc:
            raise ActionError(str(exc)) from exc
        if action == "close":
            return {"action": action, "window": summarize_window(window, None, hypr.monitors())}
        time.sleep(0.12)
        # Hyprland ignores a dispatch for a window it cannot find, so report what is actually true now.
        fresh = next((w for w in hypr.windows() if w["address"] == address), None)
        active = hypr.active_window()
        return {"action": action, "window": summarize_window(fresh or window, active.get("address") if active else None, hypr.monitors())}

    def switch_workspace(self, workspace) -> dict:
        """Go to a workspace by id or name; also "next", "previous", "last" and "special:<name>"."""
        name = str(workspace).strip()
        aliases = {"next": "r+1", "prev": "r-1", "previous": "r-1", "last": "previous_per_monitor"}
        try:
            if name.lower().startswith("special:"):
                hypr.lua_dispatch(f"hl.dsp.workspace.toggle_special({hypr.lua_quote(name[len('special:') :])})")
            else:
                hypr.lua_dispatch(f"hl.dsp.focus({{ workspace = {hypr.lua_quote(aliases.get(name.lower(), name))} }})")
        except hypr.HyprlandError as exc:
            raise ActionError(str(exc)) from exc
        time.sleep(0.15)
        active = hypr.active_workspace() or {}
        return {"action": "switch_workspace", "active_workspace": active.get("name")}

    def launch(self, app: str) -> dict:
        words = app.strip().split()
        if not words:
            raise ActionError("name an app to launch")
        if words[0] in OMARCHY_LAUNCH:
            command = ["omarchy", "launch", *words]
        else:
            desktop_id = _desktop_entry(words[0]) if len(words) == 1 else None
            command = ["gtk-launch", desktop_id] if desktop_id else ["sh", "-c", app]
        try:
            subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            raise ActionError(f"could not launch {app!r}: {exc}") from exc
        return {"action": "launch", "app": app, "via": " ".join(command[:2])}

    # -- internals -------------------------------------------------------------------

    @property
    def bounds(self) -> Rect:
        try:
            return hypr.layout()
        except hypr.HyprlandError as exc:
            raise ActionError(str(exc)) from exc

    def _require_input(self) -> None:
        try:
            reason = system.pause_reason()
        except hypr.HyprlandError as exc:
            raise ActionError(str(exc)) from exc
        if reason:
            raise InputBlocked(reason)

    def _check_point(self, x: float, y: float) -> None:
        if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            raise ActionError("x and y must be numbers")
        bounds = self.bounds
        if not bounds.contains(int(x), int(y)):
            raise ActionError(
                f"({x}, {y}) is outside the screen; x must be within {bounds.x}..{bounds.right - 1} "
                f"and y within {bounds.y}..{bounds.bottom - 1}"
            )

    def _warp(self, x: float, y: float) -> None:
        self._check_point(x, y)
        pointer = self.pointer
        bounds = self.bounds
        pointer.move_to(int(x), int(y), bounds.width, bounds.height)
        pointer.frame()
        pointer.settle()

    def _raw_button(self, code: int, pressed: bool) -> None:
        pointer = self.pointer
        pointer.button(code, pressed)
        pointer.frame()
        pointer.settle()
        if pressed:
            self._pressed.add(code)
        else:
            self._pressed.discard(code)

    def _button_code(self, button: str) -> int:
        code = NAMED_BUTTONS.get(button.lower())
        if code is None:
            raise ActionError("button must be left, right or middle")
        return code

    def _modifiers(self, modifiers: str | list[str]) -> list[str]:
        if isinstance(modifiers, str):
            modifiers = [m for m in modifiers.replace("+", " ").split() if m]
        mods = []
        for mod in modifiers:
            name = keyboard.MODIFIERS.get(mod.lower())
            if name is None:
                raise ActionError(f"unknown modifier {mod!r}; use ctrl, alt, shift or super")
            if name not in mods:
                mods.append(name)
        return mods

    def _prepare_keyboard(self, window, allow_unfocused: bool = False) -> dict | None:
        """Focus the requested window, or make sure some window has focus, before keys are sent."""
        if window is not None:
            try:
                target = hypr.resolve_window(window)
                hypr.focus_window(target)
            except hypr.HyprlandError as exc:
                raise ActionError(str(exc)) from exc
            time.sleep(FOCUS_SETTLE_S)
            return summarize_window(target)
        active = hypr.active_window()
        if not active:
            if allow_unfocused:
                return None
            raise ActionError("no window has keyboard focus, so there is nowhere to type")
        return summarize_window(active)

    def _receipt(self, action: str, **extra) -> dict:
        active = hypr.active_window()
        return {
            "action": action,
            "cursor": list(hypr.cursor_position()),
            "active_window": {"class": active.get("class"), "title": active.get("title")} if active else None,
            **extra,
        }


def _pair(value, action: str, what: str) -> tuple[int, int]:
    """Accept [1000, 700], "1000x700", "1000,700" or "1000 700" for a move/resize target."""
    if isinstance(value, str):
        value = re.split(r"[x, ]+", value.strip())
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError(f"{action} needs two numbers for {what}")
    try:
        return int(round(float(value[0]))), int(round(float(value[1])))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{action} needs two numbers for {what}, got {value!r}") from exc


OMARCHY_LAUNCH = {
    "browser",
    "terminal",
    "editor",
    "files",
    "manual",
    "webapp",
    "or",
    "tui",
    "floating",
    "screensaver",
    "signal",
    "spotify",
    "discord",
    "about",
    "1password",
    "battlenet",
    "openclaw",
    "versions",
}


def _desktop_entry(name: str) -> str | None:
    """The desktop-entry id for `name` (file stem or Name=), so it can be started with gtk-launch."""
    lowered = name.lower()
    roots = [
        os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"),
        *(os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":"),
        "/usr/share/omarchy",  # Omarchy's own launcher entries (web apps, Activity Monitor, ...)
    ]
    seen: set[str] = set()
    for root in roots:
        folder = os.path.join(root, "applications")
        if folder in seen or not os.path.isdir(folder):
            continue
        seen.add(folder)
        for dirpath, _dirs, files in os.walk(folder):
            for file in files:
                if not file.endswith(".desktop"):
                    continue
                stem = file[: -len(".desktop")]
                if stem.lower() == lowered:
                    return stem
                try:
                    with open(os.path.join(dirpath, file), encoding="utf-8", errors="replace") as handle:
                        for line in handle:
                            if line.startswith("Name=") and line[5:].strip().lower() == name.lower():
                                return stem
                            if line.startswith("Exec="):
                                break
                except OSError:
                    continue
    return None
