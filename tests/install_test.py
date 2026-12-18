#!/usr/bin/python3
"""The installer, tried out on a make-believe machine.

Runs `omarchy-computer-use install` and `uninstall` as subprocesses with a fake HOME, a fake
XDG_CONFIG_HOME and stand-ins for `claude mcp` and `codex mcp` on PATH (tests/fake_mcp_cli.py),
so the real configuration files of this machine's harnesses are never touched. It checks what
goes where, that nothing is written before everything has been looked at, backups, running it
again, the vision model options, a harness command that fails, taking it all out again, and
that a second Omarchy agent account gets its own files.

Run:  /usr/bin/python3 tests/install_test.py
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LAUNCHER = os.path.join(ROOT, "bin", "omarchy-computer-use")

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  — {detail}" if detail else ""), flush=True)
    return bool(ok)


class Machine:
    """The make-believe machine: its home, its harnesses and their fake commands."""

    def __init__(self, sandbox: str) -> None:
        self.home = os.path.join(sandbox, "home")
        self.bin = os.path.join(sandbox, "bin")
        self.xdg_config = os.path.join(sandbox, "xdg-config")
        self.accounts = os.path.join(sandbox, "accounts")  # a second Omarchy agent account's homes, one per provider
        for directory in (self.bin, self.xdg_config, os.path.join(self.home, ".zcode"), os.path.join(self.home, ".claude"), os.path.join(self.home, ".codex"), os.path.join(self.xdg_config, "opencode")):
            os.makedirs(directory)
        fake = os.path.join(ROOT, "tests", "fake_mcp_cli.py")
        for name in ("claude", "codex"):
            self._script(os.path.join(self.bin, name), f'#!/bin/sh\nexec /usr/bin/python3 "{fake}" {name} "$@"\n')
        self._script(os.path.join(self.bin, "opencode"), "#!/bin/sh\nexit 0\n")
        # What Omarchy's `claude`/`codex` wrappers ask for the selected account's home: nothing = the default home.
        self._script(os.path.join(self.bin, "omarchy-agent-account-home"), '#!/bin/sh\n[ -z "${FAKE_ACCOUNT_HOME:-}" ] || printf "%s/%s" "$FAKE_ACCOUNT_HOME" "$1"\n')
        self.env = {**os.environ, "HOME": self.home, "XDG_CONFIG_HOME": self.xdg_config, "PATH": f"{self.bin}:{os.environ['PATH']}"}
        for variable in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "OMARCHY_AGENT_CLAUDE_HOME", "OMARCHY_AGENT_CODEX_HOME"):
            self.env.pop(variable, None)

    @staticmethod
    def _script(path: str, text: str) -> None:
        with open(path, "w") as f:
            f.write(text)
        os.chmod(path, 0o755)

    def path(self, relative: str) -> str:
        return os.path.join(self.home, relative)

    def run(self, *args: str, **extra_env):
        done = subprocess.run([sys.executable, LAUNCHER, *args], capture_output=True, text=True, env={**self.env, **extra_env}, cwd="/")
        try:
            output = json.loads(done.stdout) if done.stdout.strip() else None
        except ValueError:
            output = None
        return done.returncode, output, done.stderr.strip()

    @staticmethod
    def write(path: str, text: str) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    @staticmethod
    def read(path: str) -> str:
        with open(path, encoding="utf-8") as f:
            return f.read()

    def files(self, *bases: str) -> set[str]:
        """Every file under the given directories (by default the home and the XDG config), as relative paths."""
        found = set()
        for base in bases or (self.home, self.xdg_config):  # the accounts' homes are not walked: nothing default points there
            for directory, _, names in os.walk(base):
                found |= {os.path.relpath(os.path.join(directory, name), base) for name in names}
        return found


def main() -> int:
    sandbox = tempfile.mkdtemp(prefix="omarchy-cu-install-test-")
    machine = Machine(sandbox)
    link = machine.path(".local/bin/omarchy-computer-use")
    zcode_config = machine.path(".zcode/cli/config.json")
    claude_config = machine.path(".claude.json")
    codex_config = machine.path(".codex/config.toml")
    opencode_config = os.path.join(machine.xdg_config, "opencode", "opencode.json")
    command = [link, "mcp"]
    zcode_skill = machine.path(".zcode/skills/omarchy-computer-use/SKILL.md")
    claude_skill = machine.path(".claude/skills/omarchy-computer-use/SKILL.md")
    zcode_agent_path, claude_agent_path, codex_agent_path = (machine.path(p) for p in (".zcode/agents/ui-vision.md", ".claude/agents/ui-vision.md", ".codex/agents/ui-vision.toml"))
    try:
        code, listed, err = machine.run("harnesses")
        by_name = {row["name"]: row for row in listed["harnesses"]} if listed else {}
        check(
            "harnesses lists every harness, detecting the four installed on this machine",
            code == 0 and set(by_name) == {"zcode", "claude-code", "codex", "opencode", "generic"} and all(by_name[n]["detected"] for n in ("zcode", "claude-code", "codex", "opencode")) and not by_name["generic"]["detected"],
            err or f"{sum(row['detected'] for row in by_name.values())} detected",
        )
        check("nothing is installed yet", listed is not None and not any(any(row["pieces"].values()) for row in listed["harnesses"]))

        before = machine.files()
        code, planned, err = machine.run("install", "--dry-run")
        planned_lines = planned["changed"] if planned else []
        counts = {word: len([line for line in planned_lines if word in line]) for word in ("link ", "MCP server", "the skill", "vision agent")}
        check(
            "install --dry-run plans the launcher, four servers, three skills and three vision agents",
            code == 0 and counts == {"link ": 1, "MCP server": 4, "the skill": 3, "vision agent": 3},
            err or f"{len(planned_lines)} planned: {counts}",
        )
        check("and writes nothing", machine.files() == before and not os.path.lexists(link))

        machine.write(link, "someone else's script\n")
        code, _, err = machine.run("install")
        check("a file of the user's own where the launcher goes is not replaced", code == 1 and "is not a link" in err and machine.read(link) == "someone else's script\n", err[:120])
        os.unlink(link)

        machine.write(zcode_config, json.dumps({"theme": "catppuccin", "mcp": {"servers": {"other": {"command": "other"}}}}, indent=4) + "\n")
        code, done, err = machine.run("install")
        check("install succeeds", code == 0 and done is not None and not done.get("dry_run"), err or f"{len(done['changed'])} changes: " + "; ".join(done["changed"])[:200] if done else err)

        zcode = json.loads(machine.read(zcode_config))
        check("the launcher is linked from ~/.local/bin", os.path.islink(link) and os.path.realpath(link) == os.path.realpath(LAUNCHER), link)
        check(
            "ZCode's config gets the entry, keeps its other settings, and is backed up",
            zcode["theme"] == "catppuccin" and zcode["mcp"]["servers"]["other"] == {"command": "other"} and zcode["mcp"]["servers"]["desktop"] == {"type": "stdio", "command": link, "args": ["mcp"]}
            and any(name.startswith("config.json.bak-") for name in os.listdir(os.path.dirname(zcode_config))),
        )
        claude = json.loads(machine.read(claude_config))
        check(
            "Claude Code's server list gets the entry through its own command, in ~/.claude.json where the Main account reads it",
            claude["mcpServers"]["desktop"] == {"type": "stdio", "command": link, "args": ["mcp"]} and not os.path.exists(machine.path(".claude/.claude.json")),
        )
        codex = tomllib.loads(machine.read(codex_config))
        check("Codex's config.toml gets the table through its own command", codex["mcp_servers"]["desktop"] == {"command": link, "args": ["mcp"]} and codex["model"] == "test")
        opencode = json.loads(machine.read(opencode_config))
        check("opencode.json gets a local server", opencode["mcp"]["servers"]["desktop"] == {"type": "local", "command": command})

        skill = machine.read(os.path.join(ROOT, "integrations", "omarchy-computer-use", "SKILL.md"))
        check("the same skill goes to ZCode and Claude Code", machine.read(zcode_skill) == skill and machine.read(claude_skill) == skill)
        check(
            "and not a second time to opencode, which reads Claude Code's folder",
            not os.path.exists(os.path.join(machine.xdg_config, "opencode", "skills", "omarchy-computer-use")),
        )

        body = machine.read(os.path.join(ROOT, "integrations", "ui-vision", "body.md"))
        zcode_agent, claude_agent = machine.read(zcode_agent_path), machine.read(claude_agent_path)
        check(
            "the vision agent is rendered for ZCode and Claude Code with their default models",
            zcode_agent.startswith("---\nname: ui-vision\n") and "\nmodel: account:zai-individual-coding-plan/GLM-5.3-Flash\nthoughtLevel: low\ntools: [Read]\n---\n" in zcode_agent
            and "\nmodel: haiku\n" in claude_agent and "\ntools: Read\n" in claude_agent and zcode_agent.endswith(body) and claude_agent.endswith(body),
        )
        codex_agent = tomllib.loads(machine.read(codex_agent_path))
        check(
            "and for Codex as a TOML agent file on the cheap model with low reasoning",
            codex_agent["name"] == "ui-vision" and codex_agent["model"] == "gpt-6-luna" and codex_agent["model_reasoning_effort"] == "low"
            and codex_agent["developer_instructions"].strip() == body.strip() and "view_image" in codex_agent["developer_instructions"],
        )

        code, again, err = machine.run("install")
        check("install again changes nothing", code == 0 and again is not None and again["changed"] == [] and len(again["unchanged"]) == 5, err or f"{len(again['changed']) if again else '?'} changes")
        check("and now sees opencode's skill where Claude Code's is", again is not None and "opencode: MCP server, skill already in place" in again["unchanged"], "")
        code, again, err = machine.run("harnesses")
        check("and harnesses reports every piece in place", code == 0 and all(all(row["pieces"].values()) for row in again["harnesses"] if row["name"] != "generic"), err)

        code, changed, err = machine.run("install", "--harness", "zcode,codex", "--vision-model", "zcode=account:other/Fast", "--vision-model", "codex=")
        codex_agent = tomllib.loads(machine.read(codex_agent_path))
        check(
            "--vision-model picks the model per harness; Codex can inherit the session's",
            code == 0 and changed is not None and "\nmodel: account:other/Fast\n" in machine.read(zcode_agent_path) and "model" not in codex_agent and "model_reasoning_effort" not in codex_agent and len(changed["changed"]) == 2,
            err or "; ".join(changed["changed"]) if changed else err,
        )
        check("the other harnesses were not touched", "\nmodel: haiku\n" in machine.read(claude_agent_path))

        machine.write(claude_skill, "edited by hand\n")
        code, repaired, err = machine.run("install", "--harness", "claude")
        check("a skill edited by hand is put back", code == 0 and machine.read(claude_skill) == skill and any("updated the skill" in line for line in repaired["changed"]), err)

        machine.write(claude_skill, "edited by hand again\n")
        machine.write(zcode_config, "{not json")
        files_before = machine.files()
        code, _, err = machine.run("install", "--harness", "claude-code,zcode")
        check(
            "a config that cannot be read stops the run before any harness is written",
            code == 1 and "cannot be read" in err and "Nothing was changed" in err and machine.files() == files_before and machine.read(claude_skill) == "edited by hand again\n",
            err[:130],
        )
        code, _, err = machine.run("uninstall", "--harness", "zcode")
        check("and stops uninstalling the same way", code == 1 and "cannot be read" in err and "Nothing was changed" in err, err[:110])
        machine.write(zcode_config, json.dumps(zcode, indent=4) + "\n")  # mended by hand, as the user would

        os.unlink(claude_config)
        code, _, err = machine.run("install", "--harness", "claude-code", FAKE_FAIL="1")
        check("a harness command that fails is reported with its output", code == 1 and "exited with 3" in err and "pretending the CLI is broken" in err and not os.path.exists(claude_config), err[:150])
        machine.write(claude_config, json.dumps(claude, indent=4))

        os.remove(codex_config)
        for provider in ("codex", "claude"):
            os.makedirs(os.path.join(machine.accounts, provider))
        alt_config = os.path.join(machine.accounts, "codex", "config.toml")
        code, moved, err = machine.run("install", "--harness", "codex", FAKE_ACCOUNT_HOME=machine.accounts)
        check(
            "a second Omarchy agent account gets the server and the agent in its own home",
            code == 0 and moved is not None and os.path.exists(alt_config) and os.path.exists(os.path.join(machine.accounts, "codex", "agents", "ui-vision.toml")) and not os.path.exists(codex_config)
            and any(line.endswith(f"in {alt_config}") for line in moved["changed"]),
            err or "; ".join(moved["changed"]) if moved else err,
        )
        code, _, err = machine.run("install", "--harness", "codex", FAKE_ACCOUNT_HOME="")
        check("and the main account's home is served when it is the selected one", code == 0 and os.path.exists(codex_config), err)
        code, moved, err = machine.run("install", "--harness", "claude-code", FAKE_ACCOUNT_HOME=machine.accounts)
        check(
            "for Claude Code the wrapper sets CLAUDE_CONFIG_DIR, so the state file moves into the account's directory",
            code == 0 and moved is not None and os.path.exists(os.path.join(machine.accounts, "claude", ".claude.json")) and os.path.exists(os.path.join(machine.accounts, "claude", "agents", "ui-vision.md"))
            and moved["changed"][0].endswith(f"in {os.path.join(machine.accounts, 'claude', '.claude.json')}"),
            err or "; ".join(moved["changed"]) if moved else err,
        )

        code, snippet, err = machine.run("install", "--harness", "generic")
        check(
            "the generic harness only prints what to register by hand",
            code == 0 and snippet is not None and snippet["register_by_hand"]["config"] == {"mcpServers": {"desktop": {"type": "stdio", "command": link, "args": ["mcp"]}}}
            and snippet["register_by_hand"]["command"] == command and snippet["changed"] == [] and os.path.exists(snippet["register_by_hand"]["skill"]),
            err,
        )
        code, _, err = machine.run("install", "--harness", "nope")
        check("an unknown harness is refused", code == 1 and "unknown harness" in err, err[:90])
        code, _, err = machine.run("install", "--harness", "codex", "--vision-model", "zcode=a/b")
        check("a vision model for a harness that is not being installed is refused", code == 1 and "not among" in err, err[:110])

        code, planned, err = machine.run("uninstall", "--dry-run")
        planned_lines = planned["changed"] if planned else []
        skill_lines = [line for line in planned_lines if line.endswith("SKILL.md")]
        agent_lines = [line for line in planned_lines if line.endswith(("ui-vision.md", "ui-vision.toml"))]
        check(
            "uninstall --dry-run names four servers, three skills (opencode only shares Claude Code's) and three agents",
            code == 0 and len([line for line in planned_lines if "MCP server" in line]) == 4 and len(skill_lines) == 3 and len(agent_lines) == 3,
            err or f"{len(planned_lines)} planned removals: " + " | ".join(("server:" + line.rsplit("/", 1)[-1]) if "MCP server" in line else line.rsplit("/", 1)[-1] for line in planned_lines) + f" | untouched: {planned['unchanged'] if planned else None}",
        )
        check("and removes nothing yet", len(agent_lines) == 3 and all(os.path.exists(path) for path in (zcode_skill, claude_skill, zcode_agent_path, claude_agent_path, codex_agent_path)))

        code, removed, err = machine.run("uninstall")
        check("uninstall succeeds", code == 0 and removed is not None and not removed["dry_run"], err)
        zcode = json.loads(machine.read(zcode_config))
        check(
            "the servers are gone and everything else in the configs stays",
            "desktop" not in zcode.get("mcp", {}).get("servers", {}) and zcode["theme"] == "catppuccin" and "desktop" not in json.loads(machine.read(claude_config)).get("mcpServers", {})
            and "desktop" not in tomllib.loads(machine.read(codex_config)).get("mcp_servers", {}) and "desktop" not in json.loads(machine.read(opencode_config))["mcp"].get("servers", {}),
        )
        left = sorted(path for path in machine.files() if path.endswith(("SKILL.md", "ui-vision.md", "ui-vision.toml")))
        check(
            "the skills and agents are gone, with their folders",
            not left and not os.path.exists(os.path.dirname(claude_skill)) and not os.path.exists(os.path.dirname(codex_agent_path)),
            ", ".join(left),
        )
        check(
            "the second account's files are left alone",
            os.path.exists(alt_config) and os.path.exists(os.path.join(machine.accounts, "claude", ".claude.json")),
            "that account was not selected",
        )
        check("the launcher stays, the command line is still useful", os.path.islink(link))

        code, again, err = machine.run("uninstall")
        check("uninstall again finds nothing to do", code == 0 and again is not None and again["changed"] == [] and len(again["unchanged"]) == 4, err)

        code, _, err = machine.run("install", "--harness", "all")
        code2, _, err2 = machine.run("uninstall", "--harness", "zcode,claude-code,codex,opencode")
        backups = machine.files()
        counts = {
            "config.json.bak-": len([path for path in backups if "config.json.bak-" in path]),
            ".claude.json.bak-": len([path for path in backups if ".claude.json.bak-" in path]),
            "config.toml.bak-": len([path for path in backups if "config.toml.bak-" in path]),
            "opencode.json.bak-": len([path for path in backups if "opencode.json.bak-" in path]),
        }
        check(
            "every rewritten configuration was backed up first, each time",
            code == 0 and code2 == 0 and counts["config.json.bak-"] >= 3 and counts[".claude.json.bak-"] >= 3 and counts["config.toml.bak-"] >= 3 and counts["opencode.json.bak-"] >= 2,
            f"{counts}",
        )

        machine.run("install", "--harness", "all")
        code, _, err = machine.run("uninstall", FAKE_FAIL="1")
        zcode = json.loads(machine.read(zcode_config))
        check(
            "when one harness's command fails, the others are still taken out and the failure reported",
            code == 1 and "not everything could be taken out" in err and "Claude Code" in err and "desktop" not in zcode.get("mcp", {}).get("servers", {}) and not os.path.exists(zcode_agent_path)
            and os.path.exists(claude_skill) and os.path.exists(claude_agent_path) and "desktop" in json.loads(machine.read(claude_config)).get("mcpServers", {}),
            err[:150],
        )
        code, rest, err = machine.run("uninstall")
        check("and the next uninstall finishes the job", code == 0 and rest is not None and "removed the MCP server" in " ".join(rest["changed"]) and not os.path.exists(claude_skill), err)
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)

    failed = [name for name, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed" + (f"; failed: {failed}" if failed else ""), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
