"""Command line for computer use on this desktop: one command per action, JSON out.

    omarchy-computer-use state                    what is on the screen right now
    omarchy-computer-use shot --out /tmp/s.png    a picture
    omarchy-computer-use click 720 450            act
    omarchy-computer-use key ctrl+shift+t
    omarchy-computer-use mcp                      serve it all over MCP on stdin/stdout (what a harness starts)
    omarchy-computer-use install --harness codex  register the server in a harness, install skill and vision agent
    omarchy-computer-use doctor                   check that every part works

Every command prints one JSON document and exits 0, or prints the problem to stderr and
exits 1. A new Controller is made per command, so each one connects to Hyprland, acts, and
lets go of everything it held.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time

from . import __version__, hypr, keyboard, screen, system
from .actions import ActionError, Controller

PROGRAM = "omarchy-computer-use"


def _emit(value) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=1))


def _region(value: str | None):
    if value is None:
        return None
    parts = value.replace(",", " ").replace("x", " ").split()
    if len(parts) != 4:
        raise argparse.ArgumentTypeError("region is X Y W H (also x, commas or 100x200+…)")
    return hypr.Rect(*(int(round(float(p))) for p in parts))


def _controller() -> Controller:
    return Controller()


def _run(action) -> int:
    try:
        _emit(action())
    except (ActionError, system.ClipboardNotText, screen.CaptureError) as exc:
        print(f"{PROGRAM}: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


def _run_admin(action) -> int:
    """Like ``_run``, for the commands that edit the harnesses' files."""
    try:
        _emit(action())
    except (RuntimeError, OSError) as exc:
        print(f"{PROGRAM}: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


# -- commands ---------------------------------------------------------------------------


def cmd_state(args) -> int:
    def action():
        with_c = _controller()
        try:
            state = with_c.state()
            if not args.no_windows:
                state["windows"] = with_c.windows()
            if args.screenshot:
                image, description = with_c.screenshot(scale=args.scale, format="jpeg", quality=args.quality)
                try:
                    description["base64"] = image.base64()
                    state["screenshot"] = description
                finally:
                    image.discard()
            return state
        finally:
            with_c.close()

    return _run(action)


def cmd_shot(args) -> int:
    def action():
        c = _controller()
        try:
            rect = _region(args.region) if args.region else None
            if args.window:
                found = hypr.resolve_window(args.window)
                rect = hypr.Rect(found["at"][0], found["at"][1], found["size"][0], found["size"][1])
            image, description = c.screenshot(rect, scale=args.scale, format=args.format, quality=args.quality)
            try:
                description["base64"] = image.base64()
                if args.out:
                    image.save_as(args.out)
                    description["path"] = args.out
                return description
            finally:
                image.discard()
        finally:
            c.close()

    return _run(action)


def cmd_text(args) -> int:
    def action():
        c = _controller()
        try:
            return {"lines": c.read_text(_region(args.region))}
        finally:
            c.close()

    return _run(action)


def cmd_find(args) -> int:
    def action():
        c = _controller()
        try:
            if args.timeout:
                return c.wait_for_text(args.text, timeout=args.timeout, gone=args.gone, rect=_region(args.region))
            matches = c.read_text(_region(args.region), query=args.text)
            return {"text": args.text, "state": "present" if matches else "absent", "matches": matches}
        finally:
            c.close()

    return _run(action)


def _single(method, *values, **options):
    def action():
        c = _controller()
        try:
            return getattr(c, method)(*values, **options)
        finally:
            c.close()

    return _run(action)


def cmd_clipboard(args) -> int:
    return _single("clipboard", args.text, sensitive=args.sensitive)


def cmd_manage(args) -> int:
    value = args.value
    if value is not None and args.action in ("move", "resize"):
        value = [float(v) for v in value.replace(",", " ").replace("x", " ").split()]
    return _single("manage_window", args.action, args.window, value)


def cmd_mcp(args) -> int:
    from . import mcp_server

    return mcp_server.run(controller=Controller())


# -- doctor -----------------------------------------------------------------------------


def _tool_path(name: str) -> str | None:
    return shutil.which(name)


def _chord_of(bind: dict) -> str:
    words = ["super" if name == "logo" else name for name, bit in hypr.MOD_BITS.items() if name != "capslock" and bind.get("modmask", 0) & bit]
    return "+".join([*words, bind.get("key") or f"code {bind.get('keycode')}"]).lower()


def doctor() -> tuple[list[dict], bool]:
    """Check every part, least invasive first. Returns (rows, every required part works)."""
    rows: list[dict] = []

    def row(name: str, ok, detail: str, *, required: bool = True) -> None:
        rows.append({"name": name, "ok": bool(ok), "required": required, "detail": detail})

    def stop_if_broken() -> bool:
        return not rows[-1]["ok"] if rows else True

    row("python", sys.version_info >= (3, 10), f"{sys.executable} ({sys.version.split()[0]})")
    try:
        version = hypr.hyprctl("version").splitlines()[0].strip()
        row("Hyprland", True, version)
        # Every window and workspace action is a Lua expression; the embedded dispatcher arrived in 0.57.
        hypr.hyprctl("eval", "return type(hl.dsp) == 'table' and 1 or error('no hl.dsp')")
        row("Hyprland Lua dispatcher", True, "hl.dsp answers")
    except hypr.HyprlandError as exc:
        row("Hyprland Lua dispatcher", False, f"{exc} (needs Hyprland 0.57 or later)")
        return rows, False

    for tool, why in (
        ("grim", "pictures"), ("wtype", "typing text the keyboard layout lacks"), ("wl-copy", "clipboard"), ("wl-paste", "clipboard"),
        ("tesseract", "reading text"), ("omarchy", "Omarchy commands"),
    ):
        path = _tool_path(tool)
        row(f"tool {tool}", path is not None, why if path is not None else f"not installed; needed for {why}")

    try:
        layout = hypr.layout()
        monitors = [m for m in hypr.monitors() if not m.get("disabled")]
        row(
            "screen",
            bool(monitors),
            f"layout {layout.width}x{layout.height} logical pixels; "
            + "; ".join(f"{m['name']} {m['width']}x{m['height']} at scale {m['scale']}" for m in monitors),
        )
        reason = system.pause_reason()
        row("session", reason is None, reason or "unlocked, input allowed", required=False)
    except hypr.HyprlandError as exc:
        row("screen", False, str(exc))
        return rows, False

    # The skill tells the agent that Super+S shows Omarchy's scratchpad, where the browser lives.
    try:
        toggles = [bind for bind in hypr.binds() if "(toggle_special)" in bind.get("dispatcher", "")]
        row(
            "Omarchy scratchpad",
            bool(toggles),
            "; ".join(f"{_chord_of(bind)} ({bind.get('description') or 'no description'})" for bind in toggles)
            or "no key toggles a special workspace; the skill's Super+S hint does not hold on this setup",
            required=False,
        )
    except hypr.HyprlandError as exc:
        row("Omarchy scratchpad", False, str(exc), required=False)

    try:
        from .wayland import Connection

        with Connection() as connection:
            globals_ = connection.globals
        needed = ("zwlr_virtual_pointer_manager_v1", "zwp_virtual_keyboard_manager_v1", "wl_data_device_manager")
        row(
            "Wayland protocols",
            all(name in globals_ for name in needed),
            ", ".join(f"{name} v{globals_[name][1]}" for name in needed if name in globals_),
        )
    except Exception as exc:  # noqa: BLE001
        row("Wayland connection", False, f"{type(exc).__name__}: {exc}")
        return rows, False

    try:
        started = time.monotonic()
        keymap = keyboard.default_keymap()
        row("keymap", True, f"{len(keymap.keys)} symbols, modifier masks {keymap.mod_masks}, built in {int((time.monotonic() - started) * 1000)} ms")
    except keyboard.KeyboardError as exc:
        row("keymap", False, str(exc))

    try:
        c = Controller()
        try:
            pointer = c.pointer
            here = hypr.cursor_position()
            pointer.move_to(here[0], here[1], c.bounds.width, c.bounds.height)
            pointer.frame()
            pointer.settle()
            row("virtual pointer", True, "Hyprland accepted the pointer")
            kb = c.keyboard
            row(
                "virtual keyboard",
                kb is not None,
                "Hyprland accepted the keymap; keys carry real keycodes, so hotkeys work"
                if kb is not None
                else f"not available ({c._keyboard_problem}); typing falls back to wtype and no hotkey fires",
            )
        finally:
            c.close()
    except Exception as exc:  # noqa: BLE001
        row("virtual pointer", False, f"{type(exc).__name__}: {exc}")

    try:
        text = system.clipboard_text()
        state = "empty" if text == "" else f"{len(text)} characters" if text is not None else "holds something other than text"
        row("clipboard", True, f"readable ({state})")
    except Exception as exc:  # noqa: BLE001
        row("clipboard", False, f"{type(exc).__name__}: {exc}")

    history = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "omarchy", "clipboard-history.json")
    row("Omarchy clipboard history", True, f"found at {history}" if os.path.exists(history) else "no history file; private copies still work", required=False)

    from .install import status

    for name, ok, detail in status():
        row(name, ok, detail, required=False)

    return rows, all(r["ok"] for r in rows if r["required"])


def cmd_doctor(args) -> int:
    rows, ok = doctor()
    if args.json:
        _emit({"ok": ok, "checks": rows})
    else:
        width = max(len(row["name"]) for row in rows)
        for row in rows:
            mark = "ok  " if row["ok"] else ("--  " if not row["required"] else "FAIL")
            print(f"{mark} {row['name'].ljust(width)}  {row['detail']}")
        print("\n" + ("Every required part works." if ok else "Some required part does not work; see FAIL above."))
    return 0 if ok else 1


def _vision_models(values: list[str], selected: list) -> dict[str, str]:
    """``[HARNESS=]MODEL`` options → a model per harness (a bare MODEL is for every selected harness)."""
    models: dict[str, str] = {}
    names = [harness.name for harness in selected]
    for value in values:
        harness, _, model = value.rpartition("=")
        if not harness:
            harness, model = ",".join(names), value
        if model == "" and harness != "codex":
            raise RuntimeError("only the Codex vision agent can run without a model of its own (--vision-model codex=)")
        for name in harness.split(","):
            if name not in names:
                raise RuntimeError(f"--vision-model names {harness!r}, which is not among the harnesses being installed")
            models[name] = model
    return models


def cmd_install(args) -> int:
    from . import harnesses
    from .install import install

    def action():
        selected = harnesses.select(args.harness)
        return install(selected, dry_run=args.dry_run, vision_models=_vision_models(args.vision_model, selected))

    return _run_admin(action)


def cmd_uninstall(args) -> int:
    from . import harnesses
    from .install import uninstall

    def action():
        return uninstall(harnesses.select(args.harness), dry_run=args.dry_run)

    return _run_admin(action)


def cmd_harnesses(args) -> int:
    from . import harnesses

    def action():
        rows = []
        for cls in harnesses.HARNESSES.values():
            harness = cls()
            rows.append(
                {
                    "name": harness.name,
                    "title": harness.title,
                    "detected": harness.detected(),
                    "home": harness.home(),
                    "pieces": {piece.label: piece.ok for piece in harness.pieces()},
                    "vision_model": harnesses.DEFAULT_VISION_MODELS.get(harness.name),
                }
            )
        return {"harnesses": rows}

    return _run(action)


# -- entry point ------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=PROGRAM, description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", action="version", version=f"{PROGRAM} {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    state = commands.add_parser("state", help="screen, workspaces, windows, cursor")
    state.add_argument("--no-windows", action="store_true", help="skip the window list")
    state.add_argument("--screenshot", action="store_true", help="include a picture as base64")
    state.add_argument("--scale", type=float, default=1)
    state.add_argument("--quality", type=int, default=85)
    state.set_defaults(run=cmd_state)

    shot = commands.add_parser("shot", help="a picture, printed as base64 and optionally saved")
    shot.add_argument("--out", help="also save it to this path (.png, .jpg or .jpeg)")
    shot.add_argument("--window", help="only this window: address, class, or part of its title")
    shot.add_argument("--region", help="only this region: X Y W H")
    shot.add_argument("--scale", type=float, default=1, help="1 = one pixel per screen pixel (default), 2 = native, 0.5 = overview")
    shot.add_argument("--format", choices=("jpeg", "png"), default="jpeg")
    shot.add_argument("--quality", type=int, default=85)
    shot.add_argument("--no-cursor", action="store_true")
    shot.set_defaults(run=cmd_shot)

    text = commands.add_parser("text", help="read on-screen text (OCR)")
    text.add_argument("--region", help="only this region: X Y W H")
    text.set_defaults(run=cmd_text)

    find = commands.add_parser("find", help="find text on screen and where to click for it")
    find.add_argument("text")
    find.add_argument("--region", help="only this region: X Y W H")
    find.add_argument("--timeout", type=float, default=0, help="wait up to this many seconds for it")
    find.add_argument("--gone", action="store_true", help="wait until it is no longer there")
    find.set_defaults(run=cmd_find)

    def points(command, names):
        for name in names:
            command.add_argument(name, type=float)

    click = commands.add_parser("click", help="click at X Y (omit both to click where the cursor is)")
    points(click, ("x", "y"))
    click.add_argument("--button", choices=("left", "middle", "right"), default="left")
    click.add_argument("--count", type=int, default=1, help="2 = double click, 3 = triple click")
    click.add_argument("--modifiers", default="", help="e.g. ctrl or ctrl,shift")
    click.set_defaults(run=lambda a: _single("click", a.x, a.y, button=a.button, count=a.count, modifiers=a.modifiers))

    move = commands.add_parser("move", help="move the mouse to X Y")
    points(move, ("x", "y"))
    move.set_defaults(run=lambda a: _single("move", a.x, a.y))

    drag = commands.add_parser("drag", help="drag from X Y to TO_X TO_Y")
    points(drag, ("x", "y", "to_x", "to_y"))
    drag.add_argument("--button", choices=("left", "middle", "right"), default="left")
    drag.add_argument("--duration-ms", type=int, default=350)
    drag.set_defaults(run=lambda a: _single("drag", a.x, a.y, a.to_x, a.to_y, button=a.button, duration_ms=a.duration_ms))

    scroll = commands.add_parser("scroll", help="scroll up/down/left/right")
    scroll.add_argument("direction", choices=("up", "down", "left", "right"))
    scroll.add_argument("--amount", type=int, default=3, help="wheel notches")
    scroll.add_argument("--at", nargs=2, type=float, metavar=("X", "Y"), help="scroll here instead of under the cursor")
    scroll.set_defaults(run=lambda a: _single("scroll", a.direction, amount=a.amount, x=a.at[0] if a.at else None, y=a.at[1] if a.at else None))

    for name in ("mouse-down", "mouse-up"):
        button = commands.add_parser(name, help=f"{'hold' if name == 'mouse-down' else 'release'} a mouse button")
        button.add_argument("--button", choices=("left", "middle", "right"), default="left")
        button.set_defaults(run=lambda a, method=name.replace("-", "_"): _single(method, a.button))

    for name, method, text_help in (("type", "type_text", "typed key by key"), ("paste", "paste_text", "pasted through the clipboard")):
        typing = commands.add_parser(name, help=f"enter TEXT, {text_help}")
        typing.add_argument("text")
        typing.add_argument("--window", help="focus this window first")
        typing.set_defaults(run=lambda a, method=method: _single(method, a.text, window=a.window))

    key = commands.add_parser("key", help='press a key or chord, e.g. Return, ctrl+s, super+q')
    key.add_argument("chord")
    key.add_argument("--repeat", type=int, default=1)
    key.add_argument("--hold-ms", type=int, default=0)
    key.add_argument("--window", help="focus this window first")
    key.set_defaults(run=lambda a: _single("press_key", a.chord, repeat=a.repeat, hold_ms=a.hold_ms, window=a.window))

    focus = commands.add_parser("focus", help="give a window focus")
    focus.add_argument("window")
    focus.set_defaults(run=lambda a: _single("focus", a.window))

    manage = commands.add_parser("manage", help="close, minimize, restore, toggle_fullscreen, toggle_floating, pin, center, raise, move_to_workspace, move, resize")
    manage.add_argument("action")
    manage.add_argument("window", nargs="?", help="the window (default: the focused one)")
    manage.add_argument("value", nargs="?", help="a workspace, or X Y / WxH")
    manage.set_defaults(run=cmd_manage)

    workspace = commands.add_parser("workspace", help="go to a workspace: 2, next, special:scratchpad, …")
    workspace.add_argument("workspace")
    workspace.set_defaults(run=lambda a: _single("switch_workspace", a.workspace))

    launch = commands.add_parser("launch", help="open an app or run a command")
    launch.add_argument("app")
    launch.set_defaults(run=lambda a: _single("launch", a.app))

    clip = commands.add_parser("clipboard", help="read the clipboard, or replace its text")
    clip.add_argument("text", nargs="?")
    clip.add_argument("--sensitive", action="store_true", help="keep the new text out of Omarchy's clipboard history")
    clip.set_defaults(run=cmd_clipboard)

    mcp = commands.add_parser("mcp", help="serve every tool over MCP on stdin/stdout (what a harness starts)")
    mcp.set_defaults(run=cmd_mcp)

    check = commands.add_parser("doctor", help="check that every part works")
    check.add_argument("--json", action="store_true")
    check.set_defaults(run=cmd_doctor)

    harnesses_ = commands.add_parser("harnesses", help="list the agent harnesses on this machine and what is installed in each")
    harnesses_.set_defaults(run=cmd_harnesses)

    HARNESS_HELP = "detected (default: every harness installed here), all, or a list: zcode, claude-code, codex, opencode, generic"

    def harness_option(command):
        command.add_argument("--harness", metavar="WHICH", help=HARNESS_HELP)

    install = commands.add_parser("install", help="register the MCP server in each harness and install the skill and the vision agent")
    install.add_argument("--dry-run", action="store_true", help="only show what would change")
    harness_option(install)
    install.add_argument(
        "--vision-model",
        action="append",
        default=[],
        metavar="[HARNESS=]MODEL",
        help="run the vision agent on this model (repeatable; a bare MODEL is for every harness being installed). "
        "`harnesses` lists the default of each one",
    )
    install.set_defaults(run=cmd_install)

    uninstall = commands.add_parser("uninstall", help="take the server, the skill and the vision agent out of the harnesses")
    uninstall.add_argument("--dry-run", action="store_true", help="only show what would be removed")
    harness_option(uninstall)
    uninstall.set_defaults(run=cmd_uninstall)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
