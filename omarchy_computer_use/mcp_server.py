"""Computer use for this Omarchy desktop, served to ZCode over MCP (stdio transport).

The protocol is JSON-RPC 2.0, one message per line: requests are read from stdin and
responses written to stdout, so nothing else may ever print to stdout. Everything the
server has to say about itself goes to stderr.

Methods: initialize, notifications/initialized, ping, tools/list, tools/call. A tool that
fails answers with isError and an explanation rather than a protocol error, because to an
MCP client a protocol error means the server is broken, while a failed tool call is just a
step that did not work and usually says what to do instead.

ZCode refuses an initialize whose protocolVersion it does not know, so the server echoes
whatever version the client asked for.
"""

from __future__ import annotations

import base64
import json
import signal
import sys
import traceback
from typing import Any, Callable

from . import __version__, hypr, system
from .actions import ActionError, Controller
from .hypr import Rect

SERVER_NAME = "omarchy-desktop"
DEFAULT_PROTOCOL_VERSION = "2025-06-18"

INSTRUCTIONS = """\
Controls the Omarchy (Hyprland, Wayland) desktop this server runs on. \
Coordinates are logical pixels of the whole screen with the origin at its top-left corner \
(desktop_state gives the size); the picture from desktop_state/screenshot at scale 1 has \
exactly those pixels, so click where things are in it. \
Start with desktop_state (screenshot=true) to see the screen and the open windows. \
Prefer the dedicated tools over hotkeys: switch_workspace, focus_window and manage_window \
do what Omarchy's Super+number, Super+Q and friends do, and they report the resulting state \
instead of leaving it to be checked. press_key sends real keys, so Omarchy hotkeys do work \
when an application has no tool of its own. \
Nothing is sent while the screen is locked or input is paused; the tool then says so.
"""

WINDOW_HELP = (
    "Which window: its address (0x…), class, pid, its number in desktop_state's window list, "
    "or a unique part of its title or class. Leave out for the focused window."
)
REGION_SCHEMA: dict[str, Any] = {
    "type": "array",
    "items": {"type": "number"},
    "minItems": 4,
    "maxItems": 4,
    "description": "Only this part of the screen: [x, y, width, height] in screen coordinates.",
}
MODIFIERS_SCHEMA: dict[str, Any] = {
    "type": "array",
    "items": {"type": "string", "enum": ["ctrl", "alt", "shift", "super"]},
    "description": "Modifier keys to hold during the action, e.g. [\"ctrl\"] for ctrl+click.",
}
BUTTON_SCHEMA: dict[str, Any] = {"type": "string", "enum": ["left", "middle", "right"], "default": "left"}
SCALE_SCHEMA: dict[str, Any] = {
    "type": "number",
    "minimum": 0.25,
    "maximum": 2,
    "default": 1,
    "description": "1 = one pixel per screen pixel. 2 shows twice the detail (for small text), 0.5 a cheaper overview.",
}


def _schema(properties: dict[str, Any], required: tuple[str, ...] = ()) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


def _point_schema() -> dict[str, Any]:
    return {
        "x": {"type": "number", "description": "Screen x coordinate, in pixels from the left."},
        "y": {"type": "number", "description": "Screen y coordinate, in pixels from the top."},
    }


def _picture_schema() -> dict[str, Any]:
    return {
        "format": {"type": "string", "enum": ["jpeg", "png"], "default": "jpeg", "description": "jpeg is much smaller; png is lossless."},
        "quality": {"type": "integer", "minimum": 30, "maximum": 100, "default": 85, "description": "jpeg quality."},
    }


TOOLS: list[dict[str, Any]] = [
    {
        "name": "desktop_state",
        "title": "Desktop state",
        "description": (
            "Snapshot of the desktop: screen size, monitors, workspaces, every open window (address, class, title, "
            "workspace, position, size, whether it is focused and on screen, minimized or fullscreen), the cursor, "
            "and whether the screen is locked or input is paused. With screenshot=true the picture is included too. "
            "Start here, and come back after an action that changes windows or workspaces."
        ),
        "inputSchema": _schema(
            {
                "screenshot": {"type": "boolean", "default": False, "description": "Include a picture of the whole screen."},
                "scale": SCALE_SCHEMA,
                **_picture_schema(),
            }
        ),
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "screenshot",
        "title": "Screenshot",
        "description": (
            "Take a picture of the whole screen, one window, or a region. At scale 1 its pixels are the screen "
            "coordinates the other tools use. With `path` the file is also saved there, for a vision model to read."
        ),
        "inputSchema": _schema(
            {
                "window": {"type": "string", "description": "Only this window. " + WINDOW_HELP},
                "region": REGION_SCHEMA,
                "scale": SCALE_SCHEMA,
                **_picture_schema(),
                "cursor": {"type": "boolean", "default": True, "description": "Draw the mouse pointer."},
                "path": {"type": "string", "description": "Also save the picture to this file path (ending in .jpg, .jpeg or .png)."},
            }
        ),
        # Not read-only: the optional `path` writes (and can overwrite) a file.
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "read_text",
        "title": "Read on-screen text",
        "description": (
            "OCR the screen, a window or a region. Returns each line of text with the box it occupies and the "
            "center to click for it. Cheaper than looking at a picture when only the words matter."
        ),
        "inputSchema": _schema({"window": {"type": "string", "description": WINDOW_HELP}, "region": REGION_SCHEMA}),
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "find_text",
        "title": "Find text on screen",
        "description": (
            "Find where a piece of text is shown (a button label, a menu entry, a status word) and get the point "
            "to click. With timeout_s it waits for the text to appear, or with gone=true to disappear."
        ),
        "inputSchema": _schema(
            {
                "text": {"type": "string", "description": "The text to look for. Case-insensitive; it may be part of a line."},
                "window": {"type": "string", "description": WINDOW_HELP},
                "region": REGION_SCHEMA,
                "timeout_s": {"type": "number", "minimum": 0, "maximum": 60, "default": 0, "description": "How long to keep looking. 0 = only once."},
                "gone": {"type": "boolean", "default": False, "description": "Wait until the text is no longer there."},
            },
            ("text",),
        ),
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "click",
        "title": "Click",
        "description": "Click at a screen position (or where the cursor is when x and y are left out). count 2 is a double click.",
        "inputSchema": _schema({**_point_schema(), "button": BUTTON_SCHEMA, "count": {"type": "integer", "minimum": 1, "maximum": 3, "default": 1}, "modifiers": MODIFIERS_SCHEMA}),
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
    },
    {
        "name": "move_mouse",
        "title": "Move the mouse",
        "description": "Move the pointer to a screen position without clicking.",
        "inputSchema": _schema(_point_schema(), ("x", "y")),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "drag",
        "title": "Drag",
        "description": "Press at one point, move to another with the button held, release.",
        "inputSchema": _schema(
            {
                **_point_schema(),
                "to_x": {"type": "number", "description": "Where to release: screen x."},
                "to_y": {"type": "number", "description": "Where to release: screen y."},
                "button": BUTTON_SCHEMA,
                "duration_ms": {"type": "integer", "minimum": 50, "maximum": 10000, "default": 350},
            },
            ("x", "y", "to_x", "to_y"),
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
    },
    {
        "name": "scroll",
        "title": "Scroll",
        "description": "Scroll by wheel notches at a position (or under the cursor). Positive amounts go in the given direction.",
        "inputSchema": _schema(
            {
                "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
                "amount": {"type": "integer", "minimum": 1, "maximum": 30, "default": 3, "description": "Number of wheel notches."},
                **_point_schema(),
            },
            ("direction",),
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
    },
    {
        "name": "mouse_down",
        "title": "Press and hold a mouse button",
        "description": "Hold a button down for a drag made step by step with move_mouse; release it with mouse_up.",
        "inputSchema": _schema({"button": BUTTON_SCHEMA}),
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
    },
    {
        "name": "mouse_up",
        "title": "Release a mouse button",
        "description": "Release a button held with mouse_down, for a drag made step by step with move_mouse.",
        "inputSchema": _schema({"button": BUTTON_SCHEMA}),
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
    },
    {
        "name": "type_text",
        "title": "Type text",
        "description": "Type text key by key into the focused window (or the window named). Slower than paste_text but leaves the clipboard alone.",
        "inputSchema": _schema(
            {"text": {"type": "string", "description": "What to type. \\n presses Enter and \\t presses Tab."}, "window": {"type": "string", "description": "Focus this window first. " + WINDOW_HELP}},
            ("text",),
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
    },
    {
        "name": "press_key",
        "title": "Press a key or hotkey",
        "description": (
            "Press a key or a chord, written with + between the parts: \"Return\", \"Escape\", \"ctrl+c\", "
            "\"ctrl+shift+t\", \"alt+Tab\", \"Page_Down\", \"super+q\". Modifiers: ctrl, alt, shift, super, altgr. "
            "Keys go to the focused window (or the one named). Hyprland keybinds fire from these keys, so an "
            "Omarchy hotkey works here too."
        ),
        "inputSchema": _schema(
            {
                "key": {"type": "string", "description": "The key or chord, e.g. \"ctrl+s\"."},
                "repeat": {"type": "integer", "minimum": 1, "maximum": 100, "default": 1},
                "hold_ms": {"type": "integer", "minimum": 0, "maximum": 10000, "default": 0, "description": "Keep the key down this long (for games and sliders)."},
                "window": {"type": "string", "description": "Focus this window first. " + WINDOW_HELP},
            },
            ("key",),
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
    },
    {
        "name": "paste_text",
        "title": "Paste text",
        "description": (
            "Put text into the focused window (or the window named) through the clipboard and ctrl+v: fast, and "
            "right for long or non-English text. The user's clipboard is put back afterwards; if it holds "
            "something that is not plain text, the text is typed instead."
        ),
        "inputSchema": _schema(
            {"text": {"type": "string"}, "window": {"type": "string", "description": "Focus this window first. " + WINDOW_HELP}},
            ("text",),
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
    },
    {
        "name": "focus_window",
        "title": "Focus a window",
        "description": "Bring a window to the front and give it keyboard focus.",
        "inputSchema": _schema({"window": {"type": "string", "description": WINDOW_HELP}}, ("window",)),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "manage_window",
        "title": "Act on a window",
        "description": (
            "close, minimize, restore, toggle_fullscreen, toggle_floating, pin, center, raise, "
            "move_to_workspace (value: workspace), move (value: [x, y]) or resize (value: [width, height]) "
            "a window, and report where that left it. close is Omarchy's Super+Q."
        ),
        "inputSchema": _schema(
            {
                "action": {
                    "type": "string",
                    "enum": [
                        "close", "minimize", "restore", "toggle_fullscreen", "toggle_floating", "pin", "center",
                        "raise", "move_to_workspace", "move", "resize",
                    ],
                },
                "window": {"type": "string", "description": WINDOW_HELP},
                "value": {
                    "oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2}],
                    "description": "The workspace for move_to_workspace, [x, y] for move, [width, height] for resize.",
                },
            },
            ("action",),
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    },
    {
        "name": "switch_workspace",
        "title": "Switch workspace",
        "description": "Go to a workspace by number or name; also \"next\", \"previous\", \"last\" and \"special:<name>\" for Omarchy's scratchpads.",
        "inputSchema": _schema({"workspace": {"type": "string", "description": "e.g. \"2\", \"next\" or \"special:scratchpad\"."}}, ("workspace",)),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "launch_app",
        "title": "Launch an application",
        "description": (
            "Open an app by name: an Omarchy launcher name (browser, terminal, editor, files, ...) or a desktop "
            "entry name; anything else is run as a shell command."
        ),
        "inputSchema": _schema({"app": {"type": "string", "description": "e.g. \"browser\", \"firefox\" or \"sleep 1; notify-send hi\"."}}, ("app",)),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
    },
    {
        "name": "omarchy",
        "title": "Run an omarchy command",
        "description": (
            "Run a command of the omarchy CLI and return its output: theme switching, window and layout commands, "
            "settings, anything `omarchy` offers. Use it for what no other tool covers."
        ),
        "inputSchema": _schema({"command": {"type": "string", "description": "Everything after `omarchy`, e.g. \"theme set\"."}, "timeout_s": {"type": "number", "minimum": 1, "maximum": 120, "default": 30}}, ("command",)),
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
    },
    {
        "name": "clipboard",
        "title": "Read or set the clipboard",
        "description": (
            "Read the clipboard's text, or replace it with new text and get what was there before. With "
            "sensitive=true the new text is kept out of Omarchy's clipboard history."
        ),
        "inputSchema": _schema(
            {
                "text": {"type": "string", "description": "Leave out to read the clipboard."},
                "sensitive": {"type": "boolean", "default": False, "description": "Keep the new text out of the clipboard history."},
            }
        ),
        # Not read-only: with `text` it replaces the clipboard.
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "wait",
        "title": "Wait",
        "description": "Wait a moment for an animation, a page load or an app to react before looking again.",
        "inputSchema": _schema({"seconds": {"type": "number", "minimum": 0, "maximum": 20, "default": 1}}, ()),
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
]

TOOL_BY_NAME = {tool["name"]: tool for tool in TOOLS}


# -- results ----------------------------------------------------------------------------


def _text(value: Any) -> dict[str, Any]:
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False)
    return {"type": "text", "text": value}


def _image_block(image) -> dict[str, Any]:
    return {"type": "image", "data": image.base64(), "mimeType": f"image/{image.format}"}


# -- the server -------------------------------------------------------------------------


class Server:
    """Answers MCP requests using one Controller, so the input devices are created once."""

    def __init__(self, controller: Controller | None = None) -> None:
        self.controller = controller or Controller()
        self.log: Callable[[str], None] = lambda message: None

    def close(self) -> None:
        self.controller.close()

    # -- protocol -------------------------------------------------------------------

    def handle(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """The response for one message, or None for a notification."""
        method = message.get("method")
        request_id = message.get("id")
        is_request = request_id is not None or (method is not None and "id" in message)
        try:
            if method == "initialize":
                result = self._initialize(message.get("params") or {})
            elif method == "notifications/initialized" or method == "notifications/cancelled":
                return None
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                result = self._call(message.get("params") or {})
            elif method is None and "result" in message or "error" in message:
                return None  # a reply to something we never send; nothing to do
            elif is_request:
                return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": f"unknown method {method!r}", "data": {"suggestions": ["initialize", "tools/list", "tools/call"]}}}
            else:
                return None
        except _InvalidParams as exc:
            if not is_request:
                return None
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": str(exc)}}
        if not is_request:
            return None
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        requested = params.get("protocolVersion")
        version = requested if isinstance(requested, str) and requested else DEFAULT_PROTOCOL_VERSION
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": __version__},
            "instructions": INSTRUCTIONS,
        }

    # -- tools ----------------------------------------------------------------------

    def _call(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        arguments = params.get("arguments") or {}
        tool = TOOL_BY_NAME.get(name)
        if tool is None:
            raise _InvalidParams(f"there is no tool named {name!r}; tools: {', '.join(TOOL_BY_NAME)}")
        if not isinstance(arguments, dict):
            raise _InvalidParams("arguments must be an object")
        try:
            return getattr(self, f"_tool_{name}")(arguments)
        except (ActionError, system.ClipboardNotText) as exc:
            self.log(f"{name}: {exc}")
            return {"content": [_text(str(exc))], "isError": True}
        except (TypeError, ValueError, KeyError, hypr.HyprlandError, RuntimeError) as exc:
            self.log(f"{name}: {type(exc).__name__}: {exc}")
            return {"content": [_text(f"{name} failed: {exc}")], "isError": True}
        except Exception as exc:  # noqa: BLE001 - a tool must never take the server down
            self.log(f"{name}: unexpected {type(exc).__name__}: {exc}\n{traceback.format_exc()}")
            self.controller.close()  # nothing may be left held
            return {"content": [_text(f"{name} failed unexpectedly ({type(exc).__name__}: {exc}); input devices were reset")], "isError": True}

    def _window_rect(self, arguments: dict[str, Any]) -> Rect | None:
        """The region asked for, or a named window's rectangle."""
        region = arguments.get("region")
        if region is not None:
            if not isinstance(region, list) or len(region) != 4 or not all(isinstance(v, (int, float)) for v in region):
                raise _InvalidParams("region must be [x, y, width, height]")
            return Rect(int(region[0]), int(region[1]), int(region[2]), int(region[3]))
        window = arguments.get("window")
        if window:
            try:
                found = hypr.resolve_window(window)
            except hypr.HyprlandError as exc:
                raise ActionError(str(exc)) from exc
            at, size = found.get("at") or (0, 0), found.get("size") or (0, 0)
            return Rect(int(at[0]), int(at[1]), int(size[0]), int(size[1]))
        return None

    @staticmethod
    def _opt(arguments: dict[str, Any], name: str, default):
        value = arguments.get(name, default)
        return default if value is None else value

    def _picture(self, arguments: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
        """Capture what was asked for. The picture's temporary file is gone by the time this returns."""
        format_ = self._opt(arguments, "format", "jpeg")
        if format_ not in ("jpeg", "png"):
            raise _InvalidParams("format must be jpeg or png")
        try:
            scale = float(self._opt(arguments, "scale", 1))
        except (TypeError, ValueError):
            raise _InvalidParams("scale must be a number") from None
        if not 0.25 <= scale <= 2:
            raise _InvalidParams("scale must be between 0.25 and 2")
        quality = int(self._opt(arguments, "quality", 85))
        path = arguments.get("path") or None
        if path is not None:
            wanted = "png" if path.lower().endswith(".png") else "jpeg"
            if not path.lower().endswith((".jpg", ".jpeg", ".png")):
                raise _InvalidParams("path must end in .jpg, .jpeg or .png")
            if format_ != wanted:
                raise _InvalidParams(f"path ends in .{wanted} but format is {format_}")
        rect = self._window_rect(arguments) if (arguments.get("region") or arguments.get("window")) else None
        image, description = self.controller.screenshot(
            rect, scale=scale, format=format_, quality=quality, include_cursor=bool(self._opt(arguments, "cursor", True))
        )
        try:
            content = [_image_block(image), _text(description)]
            if path:
                image.save_as(path)
                description["path"] = path
        finally:
            image.discard()
        return content

    def _tool_desktop_state(self, arguments: dict[str, Any]) -> dict[str, Any]:
        state = self.controller.state()
        state["windows"] = self.controller.windows()
        state["keyboard"] = "real keycodes (hotkeys work)" if self.controller.keyboard is not None else "fallback (wtype): no hotkeys"
        content = [_text(state)]
        if self._opt(arguments, "screenshot", False):
            content += self._picture(arguments)
        return {"content": content}

    def _tool_screenshot(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return {"content": self._picture(arguments)}

    def _tool_read_text(self, arguments: dict[str, Any]) -> dict[str, Any]:
        lines = self.controller.read_text(self._window_rect(arguments) if (arguments.get("region") or arguments.get("window")) else None)
        if not lines:
            return {"content": [_text({"lines": [], "note": "no text was recognised in that area"})]}
        return {"content": [_text({"lines": lines})]}

    def _tool_find_text(self, arguments: dict[str, Any]) -> dict[str, Any]:
        text = arguments.get("text")
        if not isinstance(text, str) or not text.strip():
            raise _InvalidParams("text is required")
        rect = self._window_rect(arguments) if (arguments.get("region") or arguments.get("window")) else None
        timeout = float(self._opt(arguments, "timeout_s", 0) or 0)
        if timeout > 0:
            result = self.controller.wait_for_text(text, gone=bool(arguments.get("gone", False)), timeout=timeout, rect=rect)
        else:
            result = {"text": text, "state": "present", "matches": self.controller.read_text(rect, query=text)}
            if not result["matches"]:
                result["state"] = "absent"
        return {"content": [_text(result)]}

    def _tool_click(self, arguments: dict[str, Any]) -> dict[str, Any]:
        x, y = arguments.get("x"), arguments.get("y")
        return {"content": [_text(self.controller.click(x, y, button=self._opt(arguments, "button", "left"), count=int(self._opt(arguments, "count", 1)), modifiers=self._opt(arguments, "modifiers", "")))]}

    def _tool_move_mouse(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return {"content": [_text(self.controller.move(arguments["x"], arguments["y"]))]}

    def _tool_drag(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return {
            "content": [
                _text(
                    self.controller.drag(
                        arguments["x"], arguments["y"], arguments["to_x"], arguments["to_y"],
                        button=self._opt(arguments, "button", "left"), duration_ms=int(self._opt(arguments, "duration_ms", 350)),
                    )
                )
            ]
        }

    def _tool_scroll(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return {"content": [_text(self.controller.scroll(arguments["direction"], amount=int(self._opt(arguments, "amount", 3)), x=arguments.get("x"), y=arguments.get("y")))]}

    def _tool_mouse_down(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return {"content": [_text(self.controller.mouse_down(self._opt(arguments, "button", "left")))]}

    def _tool_mouse_up(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return {"content": [_text(self.controller.mouse_up(self._opt(arguments, "button", "left")))]}

    def _tool_type_text(self, arguments: dict[str, Any]) -> dict[str, Any]:
        text = arguments.get("text")
        if not isinstance(text, str):
            raise _InvalidParams("text is required")
        return {"content": [_text(self.controller.type_text(text, window=arguments.get("window")))]}

    def _tool_paste_text(self, arguments: dict[str, Any]) -> dict[str, Any]:
        text = arguments.get("text")
        if not isinstance(text, str):
            raise _InvalidParams("text is required")
        return {"content": [_text(self.controller.paste(text, window=arguments.get("window")))]}

    def _tool_press_key(self, arguments: dict[str, Any]) -> dict[str, Any]:
        key = arguments.get("key")
        if not isinstance(key, str) or not key.strip():
            raise _InvalidParams("key is required")
        return {"content": [_text(self.controller.press_key(key, repeat=int(self._opt(arguments, "repeat", 1)), hold_ms=int(self._opt(arguments, "hold_ms", 0)), window=arguments.get("window")))]}

    def _tool_focus_window(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return {"content": [_text(self.controller.focus(arguments.get("window")))]}

    def _tool_manage_window(self, arguments: dict[str, Any]) -> dict[str, Any]:
        action = arguments.get("action")
        if action not in TOOL_BY_NAME["manage_window"]["inputSchema"]["properties"]["action"]["enum"]:
            raise _InvalidParams("action must be one of close, minimize, restore, toggle_fullscreen, toggle_floating, pin, center, raise, move_to_workspace, move, resize")
        return {"content": [_text(self.controller.manage_window(action, arguments.get("window"), arguments.get("value")))]}

    def _tool_switch_workspace(self, arguments: dict[str, Any]) -> dict[str, Any]:
        workspace = arguments.get("workspace")
        if not isinstance(workspace, str) or not workspace.strip():
            raise _InvalidParams("workspace is required")
        return {"content": [_text(self.controller.switch_workspace(workspace))]}

    def _tool_launch_app(self, arguments: dict[str, Any]) -> dict[str, Any]:
        app = arguments.get("app")
        if not isinstance(app, str) or not app.strip():
            raise _InvalidParams("app is required")
        return {"content": [_text(self.controller.launch(app))]}

    def _tool_omarchy(self, arguments: dict[str, Any]) -> dict[str, Any]:
        command = arguments.get("command")
        if not isinstance(command, str) or not command.strip():
            raise _InvalidParams("command is required")
        timeout = float(self._opt(arguments, "timeout_s", 30))
        return {"content": [_text(system.omarchy(command, timeout=timeout))]}

    def _tool_clipboard(self, arguments: dict[str, Any]) -> dict[str, Any]:
        text = arguments.get("text")
        if text is not None and not isinstance(text, str):
            raise _InvalidParams("text must be a string")
        return {"content": [_text(self.controller.clipboard(text, sensitive=bool(arguments.get("sensitive", False))))]}

    def _tool_wait(self, arguments: dict[str, Any]) -> dict[str, Any]:
        import time

        seconds = float(self._opt(arguments, "seconds", 1))
        if not 0 <= seconds <= 20:
            raise _InvalidParams("seconds must be between 0 and 20")
        time.sleep(seconds)
        return {"content": [_text({"waited_s": seconds})]}


class _InvalidParams(ValueError):
    """A request that does not match the tool's schema."""


def run(stdin=None, stdout=None, controller: Controller | None = None) -> int:
    """Serve MCP on the given streams until stdin ends. Returns a process exit code."""
    stdin = stdin or sys.stdin.buffer
    stdout = stdout or sys.stdout.buffer
    server = Server(controller)
    server.log = lambda message: print(f"[omarchy-desktop] {message}", file=sys.stderr, flush=True)

    def stop(signum, frame):  # noqa: ARG001
        server.close()
        raise SystemExit(0)

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            signal.signal(sig, stop)
        except (ValueError, OSError):  # not the main thread, or the platform lacks it
            pass

    try:
        for line in stdin:
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except ValueError as exc:
                response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"parse error: {exc}"}}
            else:
                if not isinstance(message, dict):
                    response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "each message must be a JSON object"}}
                else:
                    try:
                        response = server.handle(message)
                    except Exception as exc:  # noqa: BLE001 - one bad request must not end the session
                        server.log(f"handling {message.get('method')!r} failed: {type(exc).__name__}: {exc}\n{traceback.format_exc()}")
                        response = {"jsonrpc": "2.0", "id": message.get("id"), "error": {"code": -32603, "message": f"internal error: {exc}"}}
            if response is not None:
                stdout.write((json.dumps(response, ensure_ascii=False) + "\n").encode("utf-8"))
                stdout.flush()
    finally:
        server.close()
    return 0


def main() -> int:
    return run()


if __name__ == "__main__":
    sys.exit(main())
