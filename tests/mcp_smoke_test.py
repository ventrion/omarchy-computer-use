#!/usr/bin/python3
"""Smoke test of the MCP server itself: the protocol layer a harness talks to.

Starts the server the way every harness starts it — the launcher with `mcp`, from an unrelated
working directory, once with this shell's environment and once with the bare one Codex hands an
MCP server — and checks the handshake, the tool list, a state call (including that the keymap is
built, which once silently depended on the working directory), a picture, error results and a
clean exit. Nothing on the desktop changes: the only input it sends moves the pointer to where
it already is.

Run:  /usr/bin/python3 tests/mcp_smoke_test.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LAUNCHER = os.path.join(ROOT, "bin", "omarchy-computer-use")

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  — {detail}" if detail else ""), flush=True)
    return bool(ok)


class Client:
    def __init__(self, env: dict | None = None) -> None:
        self.scratch = tempfile.TemporaryDirectory(prefix="omarchy-cu-smoke-cwd-")
        self.proc = subprocess.Popen(
            [sys.executable, LAUNCHER, "mcp"],
            cwd=self.scratch.name,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        self.next_id = 1

    def request(self, method: str, params: dict | None = None) -> dict:
        message_id = self.next_id
        self.next_id += 1
        return self._send({"jsonrpc": "2.0", "id": message_id, "method": method, "params": params or {}})

    def notify(self, method: str) -> None:
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method}) + "\n")
        self.proc.stdin.flush()

    def _send(self, message: dict) -> dict:
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()
        return json.loads(self.proc.stdout.readline())

    def call(self, name: str, **arguments) -> dict:
        result = self._send({"jsonrpc": "2.0", "id": self.next_id, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
        self.next_id += 1
        if "error" in result:
            raise AssertionError(f"{name}: protocol error {result['error']}")
        return result["result"]

    def finish(self) -> int:
        self.proc.stdin.close()
        try:
            code = self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            code = -1
        self.stderr = self.proc.stderr.read()
        self.scratch.cleanup()
        return code


def main() -> int:
    leftover_before = {name for name in os.listdir(tempfile.gettempdir()) if name.startswith("omarchy-cu-")}
    client = Client()
    try:
        init = client.request("initialize", {"protocolVersion": "2031-01-01", "capabilities": {}, "clientInfo": {"name": "smoke", "version": "0"}})["result"]
        check("initialize echoes the client's protocol version", init["protocolVersion"] == "2031-01-01", init["protocolVersion"])
        check("initialize names the server and explains itself", init["serverInfo"]["name"] == "omarchy-desktop" and len(init["instructions"]) > 100, f"v{init['serverInfo']['version']}")
        client.notify("notifications/initialized")
        tools = client.request("tools/list")["result"]["tools"]
        names = {tool["name"] for tool in tools}
        check(
            "tools/list offers every tool with a schema",
            {"desktop_state", "screenshot", "click", "press_key", "type_text", "manage_window", "switch_workspace", "find_text", "clipboard"} <= names
            and all(tool["inputSchema"]["type"] == "object" and tool["description"] for tool in tools),
            f"{len(tools)} tools",
        )
        check("ping answers", client.request("ping") == {"jsonrpc": "2.0", "id": client.next_id - 1, "result": {}})
        state = client.call("desktop_state")
        payload = json.loads(state["content"][0]["text"])
        check(
            "desktop_state reports the screen and its windows",
            not state.get("isError") and payload["layout"]["width"] > 0 and isinstance(payload["windows"], list) and "keyboard" in payload,
            f"layout {payload['layout']['width']}x{payload['layout']['height']}, {len(payload['windows'])} windows, keyboard: {payload['keyboard']}",
        )
        check(
            "started from another directory, it still builds the keymap (typing with real keycodes, hotkeys)",
            str(payload.get("keyboard", "")).startswith("real keycodes"),
            payload.get("keyboard", "missing"),
        )
        picture = client.call("screenshot", scale=0.25, quality=60)
        image = next((block for block in picture["content"] if block["type"] == "image"), None)
        description = json.loads(next(block["text"] for block in picture["content"] if block["type"] == "text"))
        check(
            "screenshot returns an image block and its geometry",
            image is not None and image["mimeType"] == "image/jpeg" and len(image["data"]) > 500 and description["image"]["width"] == round(payload["layout"]["width"] * 0.25),
            f"{description['image']['width']}x{description['image']['height']} {image['mimeType'] if image else 'no image'}, {len(image['data']) // 1024 if image else 0} KiB base64",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "saved.png")
            saved = client.call("screenshot", scale=0.25, format="png", path=path)
            check("screenshot can save a file for a vision model", os.path.exists(path) and os.path.getsize(path) > 100, f"{os.path.getsize(path) if os.path.exists(path) else 0} bytes")
        cursor = payload["cursor"]
        moved = client.call("move_mouse", x=cursor[0], y=cursor[1])
        check("a tool call returns a receipt", not moved.get("isError") and json.loads(moved["content"][0]["text"])["action"] == "mouse_move")
        failed = client.call("click", x=payload["layout"]["width"] + 500, y=0)
        check("a refused action is an isError result with an explanation, not a protocol error", failed.get("isError") is True and "outside the screen" in failed["content"][0]["text"], failed["content"][0]["text"][:90])
        unknown = client._send({"jsonrpc": "2.0", "id": 900, "method": "tools/call", "params": {"name": "no-such-tool", "arguments": {}}})
        check("an unknown tool is a JSON-RPC error (-32602)", unknown.get("error", {}).get("code") == -32602)
        garbage = client._send({"jsonrpc": "2.0", "id": 901, "method": "wibble"})
        check("an unknown method is a JSON-RPC error (-32601)", garbage.get("error", {}).get("code") == -32601)
    finally:
        code = client.finish()
    check("the server exits cleanly when stdin closes", code == 0, f"exit code {code}" + (f"; stderr: {client.stderr.strip()[:200]}" if client.stderr.strip() else ""))

    # Codex starts an MCP server with little more than HOME, PATH and USER: no XDG_RUNTIME_DIR, no Wayland or Hyprland
    # variables. The server has to find the session's sockets on its own then.
    bare = {name: os.environ[name] for name in ("HOME", "PATH", "LANG", "LOGNAME", "SHELL", "TERM", "USER") if name in os.environ}
    stripped = Client(bare)
    try:
        stripped.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "bare", "version": "0"}})
        stripped.notify("notifications/initialized")
        state = stripped.call("desktop_state")
        payload = json.loads(state["content"][0]["text"])
        check(
            "with a bare environment (as Codex starts it) the server still finds the session",
            not state.get("isError") and payload["layout"]["width"] > 0 and isinstance(payload.get("windows"), list),
            f"layout {payload.get('layout', {}).get('width')}x{payload.get('layout', {}).get('height')}" if not state.get("isError") else state["content"][0]["text"][:120],
        )
        picture = stripped.call("screenshot", scale=0.25, quality=60)
        check("and takes a picture", not picture.get("isError") and any(block["type"] == "image" for block in picture["content"]), picture["content"][-1]["text"][:100] if picture.get("isError") else "")
    finally:
        bare_code = stripped.finish()
    check("and that server exits cleanly too", bare_code == 0, f"exit code {bare_code}")
    leftover = {name for name in os.listdir(tempfile.gettempdir()) if name.startswith("omarchy-cu-")} - leftover_before
    check("no capture file is left behind", not leftover, f"{len(leftover)} files")
    failed = [name for name, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed" + (f"; failed: {failed}" if failed else ""), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
