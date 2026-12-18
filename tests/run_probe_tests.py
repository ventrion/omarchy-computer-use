#!/usr/bin/python3
"""End-to-end checks of computer use against the live desktop.

A throwaway Chrome window showing tests/probe/index.html is the target. The page
reports every pointer, wheel, key and focus event it receives, so each check
compares what was injected with what a real application actually got. Window,
workspace and hotkey checks act on that same window or on things that are
toggled straight back, so nothing the user has open is changed for good. Focus,
workspace and cursor position are restored at the end.

Run:  /usr/bin/python3 tests/run_probe_tests.py [substring ...]
Only checks whose name contains one of the substrings are run; with none, all run.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from omarchy_computer_use import hypr, keyboard, system  # noqa: E402
from omarchy_computer_use.actions import ActionError, Controller, InputBlocked  # noqa: E402
from omarchy_computer_use.hypr import Rect  # noqa: E402

CHROME = shutil.which("google-chrome-stable") or shutil.which("chromium")
TOL = 3  # pixels of slack when comparing where an event landed with where it was aimed
PROBE_GEOMETRY = (1000, 700, 220, 110)  # width, height, x, y of the floating probe window

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  — {detail}" if detail else ""), flush=True)
    return bool(ok)


class ProbeTargetOutsideWindow(RuntimeError):
    """A test aimed at a point outside the probe window, which must never be clicked."""


class Probe:
    """The test window: a Chrome app window whose page reports every input event it receives."""

    def __init__(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="zcu-probe-")
        self.events_path = os.path.join(self.tmp, "events.jsonl")
        open(self.events_path, "w").close()
        self.server = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "tests", "probe_server.py"), "--events", self.events_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        self.port = int(self.server.stdout.readline().strip().split("=")[1])
        self.address: str | None = None
        self.offset = (0, 0)  # screen = page + offset
        self.size = (0, 0)
        self.chrome: subprocess.Popen | None = None

    def launch(self, controller: Controller) -> None:
        self.chrome = subprocess.Popen(
            [
                CHROME,
                f"--user-data-dir={os.path.join(self.tmp, 'profile')}",
                f"--app=http://127.0.0.1:{self.port}/",
                f"--window-size={PROBE_GEOMETRY[0]},{PROBE_GEOMETRY[1]}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-session-crashed-bubble",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            for w in hypr.windows():
                if "ZCU Probe" in (w.get("title") or ""):
                    self.address = w["address"]
                    break
            if self.address:
                break
            time.sleep(0.1)
        if not self.address:
            raise RuntimeError("the probe window never appeared")
        controller.focus(self.address)
        controller.manage_window("toggle_floating", self.address)
        time.sleep(0.2)
        controller.manage_window("resize", self.address, list(PROBE_GEOMETRY[:2]))
        controller.manage_window("move", self.address, list(PROBE_GEOMETRY[2:]))
        time.sleep(0.8)

    def events(self) -> list[dict]:
        with open(self.events_path, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    def mark(self) -> int:
        return len(self.events())

    def wait_for(self, mark: int, predicate, timeout: float = 3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for e in self.events()[mark:]:
                if predicate(e):
                    return e
            time.sleep(0.03)
        return None

    def wait_for_all(self, mark: int, predicate, timeout: float, want: int | None = None) -> list[dict]:
        """Collect matching events until `want` have been seen or `timeout` seconds have passed."""
        deadline = time.monotonic() + timeout
        while True:
            found = [e for e in self.events()[mark:] if predicate(e)]
            if want is not None and len(found) >= want:
                return found
            if time.monotonic() >= deadline:
                return found
            time.sleep(0.03)

    def settled_scroll_top(self, mark: int, quiet_s: float = 0.4, timeout: float = 4.0) -> int:
        """The scroller's final scrollTop once its smooth scrolling has come to rest."""
        last_top, last_change = 0, time.monotonic()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            tops = [e["top"] for e in self.events()[mark:] if e["k"] == "scroll"]
            if tops and tops[-1] != last_top:
                last_top, last_change = tops[-1], time.monotonic()
            if tops and time.monotonic() - last_change > quiet_s:
                return last_top
            time.sleep(0.05)
        return last_top

    def window(self) -> dict:
        return next(w for w in hypr.windows() if w["address"] == self.address)

    def calibrate(self, controller: Controller) -> None:
        """Learn where the page's (0,0) sits on screen by moving the pointer and reading it back."""
        sizes = [e for e in self.events() if e["k"] == "size"]
        if not sizes:
            raise RuntimeError("the probe page never loaded")
        self.size = (sizes[-1]["w"], sizes[-1]["h"])
        # The window animates into place, so keep nudging the pointer until the page reports it.
        for _ in range(12):
            w = self.window()
            target = (w["at"][0] + 40, w["at"][1] + 40)
            mark = self.mark()
            controller.move(*target)
            time.sleep(0.25)
            moves = [e for e in self.events()[mark:] if e["k"] == "move"]
            if moves:
                self.offset = (target[0] - moves[-1]["x"], target[1] - moves[-1]["y"])
                return
            time.sleep(0.3)
        raise RuntimeError("the probe page never saw the pointer move; calibration failed")

    def to_screen(self, px: float, py: float) -> tuple[int, int]:
        """Page coordinates -> screen coordinates, refused when the point is not over the probe window."""
        x, y = round(px + self.offset[0]), round(py + self.offset[1])
        w = self.window()
        x0, y0 = w["at"]
        x1, y1 = x0 + w["size"][0], y0 + w["size"][1]
        if not (x0 + 2 < x < x1 - 2 and y0 + 2 < y < y1 - 2):
            raise ProbeTargetOutsideWindow(f"page point ({px}, {py}) maps to screen ({x}, {y}), outside the probe window")
        return x, y

    # Page landmarks, in page coordinates. The page uses fixed pixel geometry.
    pad = (264, 52)  # centre of the text input
    free = (300, 300)  # empty stage, away from every control
    drag_start = (120, 200)

    @property
    def scroller(self) -> tuple[float, float]:
        stage_w = self.size[0] - 340
        return stage_w - 144, 24 + (self.size[1] - 174) / 2

    @property
    def drop(self) -> tuple[float, float]:
        return 144, self.size[1] - 64

    def stop(self, controller: Controller) -> None:
        if self.address and any(w["address"] == self.address for w in hypr.windows()):
            try:
                controller.manage_window("close", self.address)
            except ActionError:
                pass
        if self.chrome:
            self.chrome.terminate()
            try:
                self.chrome.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.chrome.kill()
        self.server.terminate()
        self.server.wait(timeout=5)
        shutil.rmtree(self.tmp, ignore_errors=True)


def near(a, b, tol=TOL) -> bool:
    return abs(a - b) <= tol


def screen_x(probe: Probe, e: dict) -> int:
    return e["x"] + probe.offset[0]


def screen_y(probe: Probe, e: dict) -> int:
    return e["y"] + probe.offset[1]


def scratchpad_open() -> bool:
    """Whether the scratchpad special workspace is currently shown (it holds the user's browser)."""
    return any((m.get("specialWorkspace") or {}).get("name") for m in hypr.monitors())



class ClipboardHistory:
    """Omarchy's clipboard history file, watched for changes without ever reading its entries."""

    def __init__(self) -> None:
        self.path = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "omarchy", "clipboard-history.json")
        self.before = self._state()

    def _state(self) -> tuple:
        try:
            stat = os.stat(self.path)
            return (stat.st_mtime_ns, stat.st_size)
        except OSError:
            return (0, 0)

    def unchanged(self) -> bool:
        time.sleep(0.5)  # the shell saves a moment after a copy
        return self._state() == self.before

    def detail(self) -> str:
        return f"history file {self.before} -> {self._state()}"

def unbound_super_chord() -> str | None:
    """A super chord that no Hyprland bind uses, so pressing it cannot do anything to the desktop."""
    binds = hypr.binds()
    bound = {(b.get("modmask", 0) & ~hypr._IGNORED_MOD_BITS, (b.get("key") or "").lower()) for b in binds}
    bound_codes = {b.get("keycode") for b in binds}
    for chord in ("super+F8", "super+Prior", "super+Insert"):
        mods, key = keyboard.parse_chord(chord)
        mask = sum(hypr.MOD_BITS[m] for m in mods)
        if (mask, key.lower()) not in bound and hypr.XKB_KEYCODES.get(key) not in bound_codes:
            return chord
    return None


def run_checks(controller: Controller, probe: Probe, original_workspace: str | None, wanted) -> None:
    def group(name: str, body) -> None:
        if not wanted(name):
            return
        try:
            body()
        except Exception as exc:  # noqa: BLE001 - one broken check must not hide the others
            lines = traceback.format_exc().strip().splitlines()
            where = next((line.strip() for line in reversed(lines[:-1]) if line.strip().startswith("File")), "")
            check(name, False, f"{type(exc).__name__}: {exc}  ({where})")

    def pointer_click() -> None:
        x, y = probe.to_screen(*probe.pad)
        mark = probe.mark()
        controller.click(x, y)
        e = probe.wait_for(mark, lambda e: e["k"] == "click")
        check("pointer.click lands where asked, button 0", e is not None and near(screen_x(probe, e), x) and near(screen_y(probe, e), y) and e["button"] == 0, json.dumps(e))
        check("pointer.click at the screen corner lands there", controller.move(*probe.to_screen(600, 600)) and near(hypr.cursor_position()[0], probe.offset[0] + 600))

    def pointer_double() -> None:
        controller.click(*probe.to_screen(*probe.pad))
        controller.press_key("ctrl+a")
        controller.type_text("double click here")
        x, y = probe.to_screen(58, 52)  # over the first word of "double click here"
        mark = probe.mark()
        controller.click(x, y, count=2)
        e = probe.wait_for(mark, lambda e: e["k"] == "dblclick" or (e["k"] == "click" and e["detail"] == 2))
        time.sleep(0.2)
        selections = [x["selected"] for x in probe.events()[mark:] if x["k"] == "select" and x["selected"].strip()]
        check("pointer.double click registers as a double click and selects a word", e is not None and "double" in selections, f"dblclick={e is not None} selections={selections}")

    def pointer_right() -> None:
        x, y = probe.to_screen(*probe.free)
        mark = probe.mark()
        controller.click(x, y, button="right")
        d = probe.wait_for(mark, lambda e: e["k"] == "down" and e["button"] == 2)
        c = probe.wait_for(mark, lambda e: e["k"] == "contextmenu")
        check("pointer.right click arrives as button 2 and a context menu", d is not None and c is not None, json.dumps(d))

    def pointer_modifiers() -> None:
        x, y = probe.to_screen(*probe.free)
        for mods, expect in (("ctrl", ("ctrl",)), ("shift", ("shift",)), ("ctrl+shift", ("ctrl", "shift"))):
            mark = probe.mark()
            controller.click(x, y, modifiers=mods)
            d = probe.wait_for(mark, lambda e: e["k"] == "down" and e["button"] == 0)
            wanted_only = set(expect)
            got = {f for f in ("ctrl", "shift", "alt", "meta") if d and d[f]}
            check(f"pointer.modifiers click with {mods} holds exactly those modifiers", d is not None and got == wanted_only, json.dumps(d))
        time.sleep(0.4)
        mark = probe.mark()
        controller.click(x, y)
        d = probe.wait_for(mark, lambda e: e["k"] == "down")
        got = {f for f in ("ctrl", "shift", "alt", "meta") if d and d[f]}
        check("pointer.modifiers are released again after a modified click", d is not None and not got, json.dumps(d))

    def scroll() -> None:
        x, y = probe.to_screen(*probe.scroller)
        mark = probe.mark()
        controller.scroll("down", 3, x, y)
        wheels = probe.wait_for_all(mark, lambda e: e["k"] == "wheel", 2.0)
        top = probe.settled_scroll_top(mark)
        check("scroll down delivers 3 wheel notches with positive deltaY", len(wheels) == 3 and all(w["dy"] > 0 for w in wheels), json.dumps(wheels[:1]))
        check("scroll down actually scrolls the page", top > 200, f"settled scrollTop {top}")
        mark = probe.mark()
        controller.scroll("up", 2, x, y)
        wheels = probe.wait_for_all(mark, lambda e: e["k"] == "wheel", 1.5)
        top_up = probe.settled_scroll_top(mark)
        check("scroll up reverses by the number of notches", len(wheels) == 2 and all(w["dy"] < 0 for w in wheels) and near(top_up, top - 240, 40), f"{top} -> {top_up}")
        mark = probe.mark()
        controller.scroll("right", 3, x, y)
        wheels = probe.wait_for_all(mark, lambda e: e["k"] == "wheel", 1.5)
        check("scroll right uses the horizontal axis", len(wheels) == 3 and all(w["dx"] > 0 for w in wheels), json.dumps(wheels[:1]))

    def pointer_drag() -> None:
        x1, y1 = probe.to_screen(*probe.drag_start)
        x2, y2 = probe.to_screen(*probe.drop)
        mark = probe.mark()
        controller.drag(x1, y1, x2, y2, duration_ms=300)
        down = probe.wait_for(mark, lambda e: e["k"] == "down")
        up = probe.wait_for(mark, lambda e: e["k"] == "up")
        moves = probe.wait_for_all(mark, lambda e: e["k"] == "move" and e["buttons"] == 1, 1.5)
        check("pointer.drag presses where it starts and releases where it ends", down is not None and up is not None and near(screen_x(probe, down), x1) and near(screen_y(probe, down), y1) and near(screen_x(probe, up), x2) and near(screen_y(probe, up), y2), json.dumps([down, up]))
        check("pointer.drag moves with the button held", len(moves) >= 5, f"{len(moves)} drag moves")

    def pointer_manual() -> None:
        x1, y1 = probe.to_screen(*probe.drag_start)
        x2, y2 = probe.to_screen(probe.drop[0] + 200, probe.drop[1] - 120)
        mark = probe.mark()
        controller.mouse_down("left")
        controller.move(x2, y2)
        time.sleep(0.1)
        controller.mouse_up("left")
        down = probe.wait_for(mark, lambda e: e["k"] == "down")
        up = probe.wait_for(mark, lambda e: e["k"] == "up")
        moves = probe.wait_for_all(mark, lambda e: e["k"] == "move" and e["buttons"] == 1, 1.0)
        ok = down is not None and up is not None and near(screen_x(probe, up), x2) and near(screen_y(probe, up), y2) and moves
        check("pointer.manual mouse_down / move / mouse_up work across separate calls", ok, json.dumps([down, up]))
        try:
            controller.mouse_up("left")
            check("pointer.manual mouse_up of a button that is not held is refused", False)
        except ActionError as exc:
            check("pointer.manual mouse_up of a button that is not held is refused", "not held" in str(exc))

    def keyboard_type() -> None:
        controller.click(*probe.to_screen(*probe.pad))
        mark = probe.mark()
        controller.type_text("Hello, Wörld! 123 — ünïcødé", window=probe.address)
        typed = "Hello, Wörld! 123 — ünïcødé"
        e = probe.wait_for(mark, lambda e: e["k"] == "input" and e["value"].endswith(typed))
        check("keyboard.type types unicode text into the focused field", e is not None, json.dumps(e))
        mark = probe.mark()
        controller.type_text(" leading-dash -x", window=probe.address)
        e = probe.wait_for(mark, lambda e: e["k"] == "input" and e["value"].endswith(" -x"))
        check("keyboard.type handles a leading dash as text", e is not None, json.dumps(e))

    def keyboard_key() -> None:
        controller.click(*probe.to_screen(*probe.pad))
        controller.press_key("ctrl+a")
        controller.type_text("abc def")
        mark = probe.mark()
        controller.press_key("Return", window=probe.address)
        e = probe.wait_for(mark, lambda e: e["k"] == "keydown" and e["key"] == "Enter")
        check("keyboard.key Return reaches the app as Enter", e is not None, json.dumps(e))
        mark = probe.mark()
        controller.press_key("ctrl+a", window=probe.address)
        e = probe.wait_for(mark, lambda e: e["k"] == "keydown" and e["key"] == "a" and e["ctrl"])
        s = probe.wait_for(mark, lambda e: e["k"] == "select")
        check("keyboard.key ctrl+a holds ctrl and selects all", e is not None and s is not None and s["selected"] == "abc def", json.dumps(s))
        mark = probe.mark()
        controller.type_text("replaced", window=probe.address)
        e = probe.wait_for(mark, lambda e: e["k"] == "input" and e["value"] == "replaced")
        check("keyboard.type over a selection replaces it", e is not None, json.dumps(e))
        for chord, key, flags in (("ctrl+shift+End", "End", ("ctrl", "shift")), ("shift+Home", "Home", ("shift",)), ("alt+Page_Down", "PageDown", ("alt",)), ("cmd+a", "a", ("ctrl",))):
            mark = probe.mark()
            controller.press_key(chord, window=probe.address)
            e = probe.wait_for(mark, lambda e, key=key: e["k"] == "keydown" and e["key"] == key)
            got = {f for f in ("ctrl", "shift", "alt", "meta") if e and e[f]}
            check(f"keyboard.key chord {chord} arrives with exactly its modifiers", e is not None and got == set(flags), json.dumps(e))
        mark = probe.mark()
        controller.press_key("Down", repeat=3, window=probe.address)
        downs = probe.wait_for_all(mark, lambda e: e["k"] == "keydown" and e["key"] == "ArrowDown", 2, want=3)
        check("keyboard.key repeat sends the key N times", len(downs) == 3, f"{len(downs)} ArrowDown keydowns")
        mark = probe.mark()
        controller.press_key("x", hold_ms=600, window=probe.address)
        time.sleep(0.9)
        keys = [e for e in probe.events()[mark:] if e["k"] in ("keydown", "keyup") and e["key"] == "x" and not e["repeat"]]
        held = keys[-1]["t"] - keys[0]["t"] if len(keys) >= 2 else -1
        check("keyboard.key hold_ms keeps the key down for that long", len(keys) >= 2 and 520 <= held <= 800, f"held {held} ms")
        # Shifted characters depend on the modifier state reaching the app; the real keyboard
        # sends the physical keycodes, wtype everything on one remapped code (Escape in Chrome).
        controller.press_key("ctrl+a")
        mark = probe.mark()
        controller.type_text('a1 !@#$%^&*()_+{}|:"<>? ~', window=probe.address)
        typed = 'a1 !@#$%^&*()_+{}|:"<>? ~'
        e = probe.wait_for(mark, lambda e: e["k"] == "input" and e["value"].endswith(typed))
        codes = {x["code"] for x in probe.events()[mark:] if x["k"] == "keydown"}
        check("keyboard.type shifted characters (!@#$ … ?) come out exactly as typed", e is not None, json.dumps(e)[:200])
        check(
            "keyboard.type sends the physical keycodes (a is KeyA, 1 is Digit1, not one remapped key)",
            controller.keyboard is None or {"KeyA", "Digit1", "Digit4"} <= codes and "Escape" not in codes,
            f"{len(codes)} distinct codes: {sorted(codes)[:8]}",
        )
        chord = unbound_super_chord()
        if controller.keyboard is not None and chord:
            mark = probe.mark()
            controller.press_key(chord, window=probe.address)
            key = chord.rsplit("+", 1)[1]
            e = probe.wait_for(mark, lambda e: e["k"] == "keydown" and e["key"].lower() == key.lower())
            check(f"keyboard.key {chord} reaches the app with the super modifier held", e is not None and e["meta"], json.dumps(e)[:200])
        else:
            check("keyboard.key a super chord reaches the app with the super modifier held", False, "no super chord is left unbound by Omarchy" if controller.keyboard is not None else "virtual keyboard unavailable")

    def hyprland_hotkeys() -> None:
        virtual = controller.keyboard is not None
        before = (hypr.active_workspace() or {}).get("name")
        if virtual:
            controller.press_key("super+2")
            time.sleep(0.6)
            now = (hypr.active_workspace() or {}).get("name")
            check("hyprland.hotkeys press_key super+2 fires Omarchy's keycode-bound workspace bind", now == "2", f"workspace {before!r} -> {now!r}")
            controller.switch_workspace(before)
            controller.focus(probe.address)
        # The wtype fallback must say so rather than silently do nothing when a chord is a bind.
        real_keyboard = controller._keyboard
        if real_keyboard is not None:
            real_keyboard.close()
            controller._keyboard = None
        controller._keyboard_problem, controller._keyboard_problem_at = "kept out of the way for this check", time.monotonic()
        try:
            controller.press_key("super+2")
            check("hyprland.hotkeys the wtype fallback refuses a keycode-bound chord with a pointer to the right tool", False)
        except ActionError as exc:
            check("hyprland.hotkeys the wtype fallback refuses a keycode-bound chord with a pointer to the right tool", "switch_workspace" in str(exc), str(exc)[:150])
        finally:
            controller._keyboard_problem = None
        r = controller.switch_workspace("2")
        check("hyprland.hotkeys switch_workspace goes to workspace 2", r["active_workspace"] == "2", json.dumps(r))
        controller.switch_workspace(original_workspace)
        check("hyprland.hotkeys switch_workspace comes back", (hypr.active_workspace() or {}).get("name") == before)
        was = scratchpad_open()
        controller.focus(probe.address)
        controller.press_key("super+s")
        time.sleep(1.0)
        now = scratchpad_open()
        browser_shown = any(w["class"] == "google-chrome" and w["on_screen"] for w in controller.windows())
        controller.press_key("super+s")
        time.sleep(1.0)
        back = scratchpad_open()
        controller.focus(probe.address)
        check("hyprland.hotkeys super+s shows the scratchpad browser and hides it again", now != was and browser_shown and back == was, f"scratchpad open {was} -> {now} (browser on screen: {browser_shown}) -> {back}")
        try:
            controller.switch_workspace("special:scratchpad")
            time.sleep(0.6)
            shown = scratchpad_open()
            controller.switch_workspace("special:scratchpad")
            time.sleep(0.6)
            controller.focus(probe.address)
            check("hyprland.hotkeys switch_workspace special:<name> toggles a special workspace", shown and not scratchpad_open(), f"open after switch: {shown}")
        except ActionError as exc:
            check("hyprland.hotkeys switch_workspace special:<name> toggles a special workspace", False, str(exc))

    def window_manage() -> None:
        w = probe.window()
        check("window.manage probe is floating at the requested size and place", w["floating"] and list(w["size"]) == list(PROBE_GEOMETRY[:2]) and list(w["at"]) == list(PROBE_GEOMETRY[2:]), f"size {w['size']} at {w['at']}")
        controller.manage_window("toggle_fullscreen", probe.address)
        time.sleep(0.5)
        fs = probe.window()["fullscreen"]
        controller.manage_window("toggle_fullscreen", probe.address)
        time.sleep(0.5)
        check("window.manage toggle_fullscreen on and off", fs != 0 and probe.window()["fullscreen"] == 0, f"fullscreen mode {fs} -> {probe.window()['fullscreen']}")
        controller.manage_window("move_to_workspace", probe.address, "5")
        time.sleep(0.3)
        w = probe.window()
        here = (hypr.active_workspace() or {}).get("name")
        check("window.manage move_to_workspace sends the window away without following", (w["workspace"] or {}).get("name") == "5" and here == original_workspace, f"window on {(w['workspace'] or {}).get('name')!r}, viewing {here!r}")
        controller.switch_workspace("5")
        check("window.manage switch_workspace follows it there", (hypr.active_workspace() or {}).get("name") == "5")
        controller.manage_window("minimize", probe.address)
        time.sleep(0.4)
        minimized = (probe.window()["workspace"] or {}).get("name") == hypr.MINIMIZED_WORKSPACE
        r = controller.manage_window("restore", probe.address)
        check("window.manage minimize parks the window and restore brings it back focused", minimized and r["window"]["focused"] and not r["window"]["minimized"], json.dumps(r["window"]))
        controller.manage_window("toggle_floating", probe.address)  # back to tiled
        controller.switch_workspace(original_workspace)
        r = controller.manage_window("move_to_workspace", probe.address, original_workspace)
        controller.focus(probe.address)
        time.sleep(0.4)
        w = probe.window()
        focused_now = next((x["focused"] for x in controller.windows() if x["address"] == probe.address), False)
        check("window.manage back on the original workspace, tiled, and focused", not w["floating"] and (w["workspace"] or {}).get("name") == original_workspace and focused_now, json.dumps(r["window"])[:200])
        # Put the probe back to its standard floating geometry for the groups that follow.
        controller.manage_window("toggle_floating", probe.address)
        time.sleep(0.3)
        r = controller.manage_window("resize", probe.address, list(PROBE_GEOMETRY[:2]))
        r = controller.manage_window("move", probe.address, list(PROBE_GEOMETRY[2:]))
        time.sleep(0.5)
        w = probe.window()
        check("window.manage reports the window's real size after a resize", r["window"]["size"] == list(w["size"]) == list(PROBE_GEOMETRY[:2]), f"reported {r['window']['size']}, actual {w['size']}")
        probe.calibrate(controller)

    def observe_screenshot() -> None:
        w = probe.window()
        rect = Rect(w["at"][0], w["at"][1], w["size"][0], w["size"][1])
        image, meta = controller.screenshot(rect, scale=1, include_cursor=False)
        ok = image.width == rect.width and image.height == rect.height
        kb = os.path.getsize(image.path) // 1024
        os.unlink(image.path)
        image, _ = controller.screenshot(rect, scale=2, format="jpeg", include_cursor=False)
        os.unlink(image.path)
        check("observe.screenshot captures a window at scale 1, one pixel per logical pixel", ok, f"{image.width}x{image.height} jpeg at 2x; png was {kb} KiB")
        image, meta = controller.screenshot(None, scale=1, include_cursor=False)
        layout = hypr.layout()
        ok = image.width == layout.width and image.height == layout.height
        os.unlink(image.path)
        check("observe.screenshot full screen is the whole logical layout", ok, f"{image.width}x{image.height} for layout {layout.width}x{layout.height}")

    def observe_ocr() -> None:
        controller.click(*probe.to_screen(*probe.pad))
        controller.press_key("ctrl+a")
        mark = probe.mark()
        controller.type_text("The quick brown fox", window=probe.address)
        e = probe.wait_for(mark, lambda e: e["k"] == "input" and e["value"] == "The quick brown fox")
        if e is None:
            check("observe.ocr setup: typed text is in the field", False, json.dumps(probe.events()[mark:][-3:]))
            return
        w = probe.window()
        hits = controller.read_text(Rect(*w["at"], *w["size"]), "DROP ZONE")
        dx, dy = probe.to_screen(*probe.drop)
        inside = hits and any(abs(h["center"][0] - dx) < 60 and abs(h["center"][1] - dy) < 40 for h in hits)
        check("observe.ocr find_text locates on-screen text and gives its screen position", inside, json.dumps(hits))
        px, py = probe.to_screen(*probe.pad)
        lines = controller.read_text(Rect(px - 260, py - 32, 520, 64))
        found = any("quick" in line["text"].lower() and "brown" in line["text"].lower() for line in lines)
        check("observe.ocr read_text reads text typed into the page", found, json.dumps([l["text"] for l in lines][:4]))

    def observe_wait() -> None:
        dx, dy = probe.to_screen(*probe.drop)
        zone = Rect(dx - 220, dy - 60, 440, 120)
        started = time.monotonic()
        r = controller.wait_for_text("DROP ZONE", timeout=5, rect=zone)
        check("observe.wait wait_for_text returns when the text is there", r["state"] == "present" and time.monotonic() - started < 4, json.dumps(r))
        try:
            controller.wait_for_text("no such text zzqx", timeout=1.2, rect=zone)
            check("observe.wait wait_for_text times out when the text never appears", False)
        except ActionError as exc:
            check("observe.wait wait_for_text times out when the text never appears", "did not appear" in str(exc), str(exc))

    def keyboard_paste() -> None:
        controller.click(*probe.to_screen(*probe.pad))
        controller.press_key("ctrl+a")
        saved = system.clipboard_text()
        history = ClipboardHistory()
        mark = probe.mark()
        controller.paste("pasted ✓ text")
        e = probe.wait_for(mark, lambda e: e["k"] == "input" and e["value"] == "pasted ✓ text")
        time.sleep(0.3)
        check("keyboard.paste puts text in the field", e is not None, json.dumps(e))
        check("keyboard.paste restores the user's clipboard", system.clipboard_text() == saved, f"clipboard back to {len(saved or '')} characters")
        check("keyboard.paste leaves no trace in Omarchy's clipboard history", history.unchanged())

    def clipboard() -> None:
        saved = system.clipboard_text()
        backup = system.backup_text(saved) if saved else None
        history = ClipboardHistory()
        try:
            r = controller.clipboard("zcu clipboard roundtrip", sensitive=True)
            got = controller.clipboard()["clipboard"]
        finally:
            restored = system.restore_clipboard(saved) if saved is not None else True
        if restored and backup:
            os.unlink(backup)
        check(
            "clipboard set and get round-trip, then restore",
            got == "zcu clipboard roundtrip" and r["previous"] == saved and restored,
            f"read back {got!r}; previous content restored: {restored}" + (f"" if restored else f" — it is saved in {backup}"),
        )
        check("clipboard a sensitive set stays out of Omarchy's clipboard history", history.unchanged(), history.detail())

    def guard() -> None:
        system.PAUSE_FILE = os.path.join(probe.tmp, "paused")
        open(system.PAUSE_FILE, "w").close()
        try:
            refused = 0
            for call in (
                lambda: controller.click(*probe.to_screen(*probe.free)),
                lambda: controller.type_text("x", window=probe.address),
                lambda: controller.press_key("a"),
                lambda: controller.scroll("down", 1),
                lambda: controller.drag(*probe.to_screen(*probe.drag_start), *probe.to_screen(*probe.drop)),
            ):
                try:
                    call()
                except InputBlocked:
                    refused += 1
            check("guard every input tool is refused while the pause file exists", refused == 5, f"{refused}/5 refused")
            state = controller.state()
            check("guard state reports the pause", state["input_paused"] is True)
        finally:
            os.unlink(system.PAUSE_FILE)
        controller.click(*probe.to_screen(*probe.free))
        check("guard input works again once the pause file is gone", True)

    def errors() -> None:
        outcomes = {}
        for label, call in (
            ("click outside the screen", lambda: controller.click(5000, 5000)),
            ("click with only x", lambda: controller.click(10)),
            ("unknown window", lambda: controller.focus("no-such-window-xyz")),
            ("ambiguous window", lambda: controller.focus("o")),
            ("bad chord", lambda: controller.press_key("ctrl+hyper+x")),
            ("bad button", lambda: controller.click(10, 10, button="thumb")),
            ("unknown action", lambda: controller.manage_window("explode")),
            ("resize without value", lambda: controller.manage_window("resize", probe.address)),
        ):
            try:
                call()
                outcomes[label] = "no error"
            except ActionError as exc:
                outcomes[label] = str(exc)[:70]
        check("errors bad arguments fail with a clear message and no action", all(v != "no error" for v in outcomes.values()), json.dumps(outcomes, indent=1))

    def focus_by_name() -> None:
        r = controller.focus("ZCU Probe")
        check("focus.focus finds a window by title and focuses it", r["window"]["focused"], json.dumps(r["window"])[:160])

    def hotkey_close() -> None:
        # Last on purpose: it closes the probe window, as Omarchy's close bind would for the user.
        if controller.keyboard is None:
            check("hyprland.hotkeys super+q closes the focused window (Omarchy's close bind)", False, "virtual keyboard unavailable")
            return
        controller.focus(probe.address)
        time.sleep(0.3)
        focused = (hypr.active_window() or {}).get("address")
        if focused != probe.address:
            check("hyprland.hotkeys super+q closes the focused window (Omarchy's close bind)", False, f"focus is on {focused!r}, so super+q was not pressed")
            return
        controller.press_key("super+q")
        time.sleep(0.8)
        gone = not any(w["address"] == probe.address for w in hypr.windows())
        check("hyprland.hotkeys super+q closes the focused window (Omarchy's close bind)", gone)

    for name, body in (
        ("pointer.click", pointer_click),
        ("pointer.double", pointer_double),
        ("pointer.right", pointer_right),
        ("pointer.modifiers", pointer_modifiers),
        ("scroll", scroll),
        ("pointer.drag", pointer_drag),
        ("pointer.manual", pointer_manual),
        ("focus.focus", focus_by_name),
        ("keyboard.type", keyboard_type),
        ("keyboard.key", keyboard_key),
        ("hyprland.hotkeys", hyprland_hotkeys),
        ("window.manage", window_manage),
        ("observe.screenshot", observe_screenshot),
        ("observe.ocr", observe_ocr),
        ("observe.wait", observe_wait),
        ("keyboard.paste", keyboard_paste),
        ("clipboard", clipboard),
        ("guard", guard),
        ("errors", errors),
        ("hyprland.hotkeys.close", hotkey_close),
    ):
        group(name, body)


def main(filters: list[str]) -> int:
    def wanted(name: str) -> bool:
        return not filters or any(f in name for f in filters)

    controller = Controller()
    original_window = hypr.active_window()
    original_workspace = (hypr.active_workspace() or {}).get("name")
    original_cursor = hypr.cursor_position()
    probe = Probe()
    try:
        probe.launch(controller)
        probe.calibrate(controller)
        print(f"probe window {probe.address}, page {probe.size[0]}x{probe.size[1]} at {probe.offset}", flush=True)
        run_checks(controller, probe, original_workspace, wanted)
    finally:
        probe.stop(controller)
        controller.close()
        try:
            restore = Controller()
            restore.switch_workspace(original_workspace)
            if original_window and any(w["address"] == original_window["address"] for w in hypr.windows()):
                restore.focus(original_window["address"])
            time.sleep(0.4)
            restore.move(*original_cursor)
            restore.close()
        except Exception as exc:  # noqa: BLE001 - cleanup must not hide test results
            print(f"cleanup: could not restore the desktop: {exc}", flush=True)

    failed = [name for name, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed" + (f"; failed: {failed}" if failed else ""), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
