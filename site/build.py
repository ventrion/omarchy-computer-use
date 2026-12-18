#!/usr/bin/python3
"""Build the project page into ``site/dist/`` from ``site/content/`` and ``site/static/``.

Only the standard library is used. Everything on the page is written by hand except the
tool list, which is read from ``omarchy_computer_use.mcp_server`` at build time so that it
cannot drift from the server. A tool the server has but the groups below do not name fails
the build.

Run:  /usr/bin/python3 site/build.py
"""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITE = os.path.join(ROOT, "site")
CONTENT = os.path.join(SITE, "content", "index.html")
STATIC = os.path.join(SITE, "static")
DIST = os.path.join(SITE, "dist")

sys.path.insert(0, ROOT)
from omarchy_computer_use import __version__, mcp_server  # noqa: E402

#: The tools in the order the page shows them.
GROUPS = (
    ("Looking", ("desktop_state", "screenshot", "read_text", "find_text", "wait")),
    ("Pointer", ("move_mouse", "click", "drag", "scroll", "mouse_down", "mouse_up")),
    ("Keyboard and clipboard", ("type_text", "press_key", "paste_text", "clipboard")),
    ("Windows and workspaces", ("focus_window", "manage_window", "switch_workspace")),
    ("System", ("launch_app", "omarchy")),
)


def _kind(spec: dict) -> str:
    if "enum" in spec:
        values = [str(value) for value in spec["enum"]]
        # A long list of options gets spaces around the bars, so that the chip can wrap inside a card.
        return (" | " if len(values) > 4 else "|").join(values)
    if "oneOf" in spec:
        return "|".join(_kind(alternative) for alternative in spec["oneOf"])
    kind = spec.get("type")
    if kind == "array":
        return f"{(spec.get('items') or {}).get('type', 'any')}[]"
    return {"integer": "int", "boolean": "bool"}.get(kind, kind or "any")


def _param(name: str, spec: dict, required: bool) -> str:
    text = f"{name}: {_kind(spec)}"
    if "default" in spec:
        text += f" = {json.dumps(spec['default'])}"
    tip = html.escape(spec.get("description", ""), quote=True) + (" Required." if required else "")
    return f'<span class="p{" required" if required else ""}" title="{tip}">{html.escape(text)}</span>'


def _tool(tool: dict) -> str:
    schema = tool["inputSchema"]
    required = set(schema.get("required", []))
    params = "".join(_param(name, spec, name in required) for name, spec in schema["properties"].items())
    read_only = (tool.get("annotations") or {}).get("readOnlyHint")
    return (
        f'<article class="tool" id="tool-{tool["name"]}">'
        f'<div class="tool-head"><a class="tool-name" href="#tool-{tool["name"]}"><code>{tool["name"]}</code></a>'
        + ('<span class="badge">read-only</span>' if read_only else "")
        + "</div>"
        f"<p>{html.escape(tool['description'])}</p>"
        f'<p class="params">{params}</p>'
        "</article>"
    )


def tools_html() -> str:
    by_name = {tool["name"]: tool for tool in mcp_server.TOOLS}
    grouped = [name for _, names in GROUPS for name in names]
    if sorted(grouped) != sorted(by_name):
        ungrouped = sorted(set(by_name) - set(grouped))
        unknown = sorted(set(grouped) - set(by_name))
        raise SystemExit(f"site/build.py: tools not in GROUPS: {ungrouped}; named in GROUPS but not in the server: {unknown}")
    out = []
    for title, names in GROUPS:
        out.append(f'<div class="tool-group"><h3>{html.escape(title)}</h3><div class="tool-grid">')
        out += [_tool(by_name[name]) for name in names]
        out.append("</div></div>")
    return "\n".join(out)


def main() -> int:
    with open(CONTENT, encoding="utf-8") as f:
        page = f.read()
    for key, value in (("tools", tools_html()), ("tool_count", str(len(mcp_server.TOOLS))), ("version", html.escape(__version__))):
        page = page.replace("{{" + key + "}}", value)
    leftover = sorted(set(re.findall(r"\{\{[a-z_]+\}\}", page)))
    if leftover:
        raise SystemExit(f"site/build.py: no value for {', '.join(leftover)} in {CONTENT}")
    if os.path.isdir(DIST):
        shutil.rmtree(DIST)
    shutil.copytree(STATIC, DIST)
    with open(os.path.join(DIST, "index.html"), "w", encoding="utf-8") as f:
        f.write(page)
    files = sum(len(names) for _, _, names in os.walk(DIST))
    print(f"built {os.path.relpath(DIST, ROOT)}/ — {len(mcp_server.TOOLS)} tools, {files} files, {os.path.getsize(os.path.join(DIST, 'index.html')) // 1024} KiB of HTML")
    return 0


if __name__ == "__main__":
    sys.exit(main())
