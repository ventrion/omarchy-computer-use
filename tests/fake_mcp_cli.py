#!/usr/bin/python3
"""Stands in for `claude mcp …` and `codex mcp …` in install_test.py.

The same two operations on the same files as the real commands, and nothing else. With
FAKE_FAIL set in the environment it fails the way a broken CLI would.
"""

import json
import os
import sys

kind, *args = sys.argv[1:]
if os.environ.get("FAKE_FAIL"):
    print(f"fake {kind}: pretending the CLI is broken", file=sys.stderr)
    sys.exit(3)

name = "desktop"
if kind == "claude":
    # Claude Code's state file is ~/.claude.json, and moves into CLAUDE_CONFIG_DIR as soon as that variable is set.
    path = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.environ["HOME"], ".claude.json")
    data = json.load(open(path)) if os.path.exists(path) else {}
    if args[:2] == ["mcp", "add-json"]:
        assert args[2:5] == ["--scope", "user", name], args
        data.setdefault("mcpServers", {})[name] = json.loads(args[5])
    elif args[:2] == ["mcp", "remove"]:
        assert args[2:] == [name, "--scope", "user"], args
        data.get("mcpServers", {}).pop(name, None)
    else:
        sys.exit(f"fake claude: unexpected {args}")
    with open(path, "w") as f:
        json.dump(data, f, indent=4)
else:
    # Like Codex itself: CODEX_HOME when it is set, else ~/.codex.
    path = os.path.join(os.environ.get("CODEX_HOME") or os.path.join(os.environ["HOME"], ".codex"), "config.toml")
    text = open(path).read() if os.path.exists(path) else 'model = "test"\n'
    kept, skipping = [], False  # an older table of ours goes first: its header up to the next header
    for line in text.splitlines(keepends=True):
        if line.strip() == f"[mcp_servers.{name}]":
            skipping = True
            continue
        if skipping and line.lstrip().startswith("["):
            skipping = False
        if not skipping:
            kept.append(line)
    text = ("".join(kept).rstrip("\n") + "\n") if kept else 'model = "test"\n'
    if args[:2] == ["mcp", "add"]:
        assert args[2] == name and args[3] == "--", args
        command = args[4:]
        text = text.rstrip("\n") + f"\n\n[mcp_servers.{name}]\ncommand = {json.dumps(command[0])}\nargs = {json.dumps(command[1:])}\n"
    elif args[:2] == ["mcp", "remove"]:
        assert args[2] == name, args
    else:
        sys.exit(f"fake codex: unexpected {args}")
    with open(path, "w") as f:
        f.write(text)
