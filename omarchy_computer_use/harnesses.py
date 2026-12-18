"""The harnesses that can drive this desktop: where each one keeps its pieces, and how to register there.

A harness is anything that speaks MCP and runs tools for a model: ZCode, Claude Code, Codex,
opencode, or any other client (``generic`` only prints what to register). Each one gets

* the server — ``omarchy-computer-use mcp`` on stdio, registered through the harness's own
  command where it has one (``claude mcp add-json``, ``codex mcp add``), otherwise by an edit
  of its configuration file; the file is backed up first either way;
* the skill — one ``SKILL.md``; all four read that format (opencode also reads Claude Code's
  skills folder, so it gets its own copy only when Claude Code's is not there);
* the vision agent — the same instructions in each one's own subagent format, where the
  harness has subagents.

Omarchy's ``claude`` and ``codex`` are wrappers that start the CLI on the *selected account's*
configuration home, so that home is resolved the way the wrapper resolves it:
``CLAUDE_CONFIG_DIR`` / ``CODEX_HOME`` when set, else ``omarchy-agent-account-home``, else
the default. A CLI started through the wrapper finds the server only when it was registered
in the home the wrapper points it at.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time

try:
    import tomllib
except ImportError:  # Python 3.10
    tomllib = None  # type: ignore[assignment]

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LAUNCHER = os.path.join(ROOT, "bin", "omarchy-computer-use")
COMMAND_LINK = os.path.expanduser("~/.local/bin/omarchy-computer-use")

SERVER_NAME = "desktop"
SKILL_NAME = "omarchy-computer-use"
AGENT_NAME = "ui-vision"
INTEGRATIONS = os.path.join(ROOT, "integrations")
SKILL_SOURCE = os.path.join(INTEGRATIONS, SKILL_NAME, "SKILL.md")
AGENT_HEADERS = os.path.join(INTEGRATIONS, AGENT_NAME, "headers")
AGENT_BODY = os.path.join(INTEGRATIONS, AGENT_NAME, "body.md")

#: The cheap model with eyes that each harness can run the vision agent on.
DEFAULT_VISION_MODELS = {
    "zcode": "account:zai-individual-coding-plan/GLM-5.3-Flash",
    "claude-code": "haiku",
    "codex": "gpt-6-luna",
}


class Piece:
    """One thing a harness gets: whether it is in place, what would be done, and how.

    ``blocked`` means nothing can be done here (a configuration that cannot be read); the
    installer refuses to run at all while a selected harness has such a piece.
    """

    def __init__(self, label: str, ok: bool, detail: str, plan: str, apply, blocked: bool = False) -> None:
        self.label = label
        self.ok = ok
        self.detail = detail
        self.plan = plan
        self.apply = apply
        self.blocked = blocked


# -- small helpers ----------------------------------------------------------------------


def _account_home(provider: str) -> str:
    """The configuration home of the account Omarchy's ``claude``/``codex`` wrapper starts ("" = the default one)."""
    pinned = os.environ.get(f"OMARCHY_AGENT_{provider.upper()}_HOME")
    if pinned is not None:
        return pinned
    try:
        done = subprocess.run(["omarchy-agent-account-home", provider], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


_HOME_VARIABLES = {"claude": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME"}


def _pinned(provider: str) -> str:
    """The configuration directory the wrapper would point the CLI at with its home variable ("" = none: the CLI's default).

    The same decision ``omarchy-agent-account-exec`` makes: the variable when it is already set,
    else the selected account's home when that is not the main one.
    """
    return os.environ.get(_HOME_VARIABLES[provider]) or _account_home(provider)


def _read_text(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def _same_text(text: str, target: str) -> bool:
    return bool(text) and _read_text(target) == text


def _read_json(path: str) -> tuple[object, str]:
    """The parsed file and its raw text (None and "" when there is no file yet)."""
    try:
        with open(path, encoding="utf-8") as f:
            raw = f.read()
    except FileNotFoundError:
        return None, ""
    return json.loads(raw), raw


def _indent_of(raw: str) -> int:
    match = re.search(r"\n([ \t]+)", raw)
    return len(match.group(1).expandtabs()) if match else 2


def _table(data: object, path: tuple[str, ...]) -> object:
    for key in path:
        data = data.get(key) if isinstance(data, dict) else None
    return data


def _matches(entry: object, expected: dict) -> bool:
    """Whether the registered entry carries every setting this project installs (other keys are the user's)."""
    return isinstance(entry, dict) and all(entry.get(key) == value for key, value in expected.items())


def _json_problem(config: str, path: tuple[str, ...] = ()) -> str | None:
    """Why a JSON configuration cannot take the server, or None when it can."""
    try:
        data, _ = _read_json(config)
    except (OSError, ValueError) as exc:
        return f"{config} cannot be read: {exc}"
    if data is None:
        return None
    for depth in range(len(path) + 1):
        if not isinstance(data, dict):
            return f"{'.'.join(path[:depth]) or 'the top level'} in {config} is not an object"
        if depth < len(path):
            data = data.get(path[depth])
            if data is None:
                return None
    return None


def _backup(path: str, changes: list[str]) -> None:
    if not os.path.exists(path):
        return
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup, copy = f"{path}.bak-{stamp}", 2
    while os.path.exists(backup):  # two backups of one file within the same second must not overwrite each other
        backup = f"{path}.bak-{stamp}-{copy}"
        copy += 1
    shutil.copy2(path, backup)
    changes.append(f"backed up {path} to {backup}")


def _write_text(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _write_json(path: str, data: object, indent: int) -> None:
    _write_text(path, json.dumps(data, indent=indent, ensure_ascii=False) + "\n")


def _run_cli(argv: list[str], env: dict, what: str) -> None:
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=120, env=env, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"could not {what}: {exc}") from None
    if done.returncode != 0:
        raise RuntimeError(f"could not {what}: `{' '.join(argv[:3])}` exited with {done.returncode}: {(done.stderr or done.stdout).strip()[:400]}")


def _file_piece(label: str, text: str, target: str) -> Piece:
    """A piece that is a text shipped with this project, in its place."""
    exists = os.path.exists(target)
    ok = _same_text(text, target)

    def apply(changes: list[str]) -> None:
        _write_text(target, text)
        changes.append(f"{'updated' if exists else 'installed'} the {label} at {target}")

    verb = "update" if exists else "install"
    return Piece(label, ok, target if ok else f"missing or outdated: {target}", f"{verb} the {label} at {target}", apply)


# -- harnesses --------------------------------------------------------------------------


class Harness:
    name = ""
    title = ""
    vision = False  # the harness has subagents

    def detected(self) -> bool:
        """Installed on this machine."""
        return False

    def home(self) -> str | None:
        return None

    # -- the MCP server
    def config(self) -> str:
        """The file that holds the server list, when it is a file."""
        raise NotImplementedError

    def server_command(self) -> list[str]:
        return [COMMAND_LINK, "mcp"]

    def server_entry(self) -> dict:
        """The settings this project registers."""
        return {"type": "stdio", "command": COMMAND_LINK, "args": ["mcp"]}

    def server_problem(self) -> str | None:
        """Why nothing can be done about the server here — a configuration that cannot be read — or None."""
        return None

    def _registered_entry(self) -> object:
        """The server's entry as the harness holds it, or None."""
        raise NotImplementedError

    def registered(self) -> bool:
        """Whether the harness knows a server of this name at all, whatever its settings."""
        return self.server_problem() is None and self._registered_entry() is not None

    def server_status(self) -> tuple[bool, str]:
        problem = self.server_problem()
        if problem:
            return False, problem
        entry = self._registered_entry()
        if _matches(entry, self.server_entry()):
            return True, f"registered in {self.config()}"
        return False, "registered with other settings; run install again" if entry is not None else f"not registered in {self.config()}"

    def _server_piece(self) -> Piece:
        problem = self.server_problem()
        if problem:
            return Piece("MCP server", False, problem, "", None, blocked=True)
        ok, detail = self.server_status()
        return Piece("MCP server", ok, detail, f'register the MCP server "{SERVER_NAME}" in {self.config()}', self.register)

    def register(self, changes: list[str]) -> None:
        raise NotImplementedError

    def unregister(self, changes: list[str]) -> None:
        raise NotImplementedError

    def snippet(self) -> dict:
        """What to register by hand in any MCP client."""
        return {"mcpServers": {SERVER_NAME: self.server_entry()}}

    # -- skill and vision agent
    def skill_target(self, installing: list["Harness"] = ()) -> str | None:
        """Where the skill goes for this harness. ``installing`` is everything being installed in the same run."""
        home = self.home()
        return os.path.join(home, "skills", SKILL_NAME, "SKILL.md") if home else None

    def agent_target(self) -> str | None:
        return None

    def file_targets(self) -> list[str]:
        """Every place this harness may hold a skill or an agent of this project."""
        return [target for target in (self.skill_target(), self.agent_target()) if target]

    def agent_text(self, model: str) -> str:
        """The vision agent in this harness's format: its header around the shared instructions."""
        codex = self.name == "codex"
        with open(os.path.join(AGENT_HEADERS, self.name + (".toml" if codex else ".md")), encoding="utf-8") as f:
            header = f.read().replace("{{BODY}}\n", "{{BODY}}")  # the body brings its own last line break
        with open(AGENT_BODY, encoding="utf-8") as f:
            body = f.read()
        if codex:
            # A TOML basic string reads backslash escapes and ends at three quotes in a row; the body has neither.
            if "\\" in body or '"""' in body:
                raise RuntimeError(f"{AGENT_BODY} contains a backslash or three quotes in a row, which a Codex agent file cannot hold")
            model_block = f'model = "{model}"\nmodel_reasoning_effort = "low"\n' if model else ""
            return header.replace("{{MODEL}}\n", model_block).replace("{{BODY}}", body)
        if not model:
            raise RuntimeError(f"the {self.title} vision agent needs a model")
        return header.replace("{{MODEL}}", model).replace("{{BODY}}", body)

    def pieces(self, model: str | None = None, installing: list["Harness"] = ()) -> list[Piece]:
        """What this harness gets, and whether each part is in place."""
        pieces = [self._server_piece()]
        skill = self.skill_target(installing)
        if skill:
            pieces.append(_file_piece("skill", _read_text(SKILL_SOURCE), skill))
        agent = self.agent_target()
        if agent:
            pieces.append(_file_piece("vision agent", self.agent_text(model if model is not None else DEFAULT_VISION_MODELS.get(self.name, "")), agent))
        return pieces

    def status(self) -> tuple[bool, str]:
        """For the doctor: whether everything is in place."""
        pieces = self.pieces()
        missing = [piece.label for piece in pieces if not piece.ok]
        if missing:
            return False, f"missing or outdated: {', '.join(missing)}; run `install --harness {self.name}`"
        return True, ", ".join(piece.label for piece in pieces) + " in place"


class _JsonHarness(Harness):
    """A harness whose server list is an object inside a JSON configuration file."""

    def path(self) -> tuple[str, ...]:
        raise NotImplementedError

    def server_problem(self) -> str | None:
        return _json_problem(self.config(), self.path())

    def _registered_entry(self) -> object:
        return _table(_read_json(self.config())[0], self.path() + (SERVER_NAME,))

    def register(self, changes: list[str]) -> None:
        self._edit_server(changes, self.server_entry())

    def unregister(self, changes: list[str]) -> None:
        self._edit_server(changes, None)

    def _edit_server(self, changes: list[str], entry: dict | None) -> None:
        """Set the server's entry (remove it when ``entry`` is None), leaving everything else as it was."""
        config = self.config()
        data, raw = _read_json(config)
        if data is None:
            data = {}
        table: dict = data
        for key in self.path():
            table = table.setdefault(key, {})
        if entry is None:
            if SERVER_NAME not in table:
                return
            del table[SERVER_NAME]
        else:
            table[SERVER_NAME] = entry
        _backup(config, changes)
        _write_json(config, data, _indent_of(raw))
        changes.append(f'{"removed" if entry is None else "registered"} the MCP server "{SERVER_NAME}" {"from" if entry is None else "in"} {config}')


class ZCode(_JsonHarness):
    name = "zcode"
    title = "ZCode"
    vision = True

    def detected(self) -> bool:
        return os.path.isdir(self.home())

    def home(self) -> str:
        return os.path.expanduser("~/.zcode")

    def config(self) -> str:
        return os.path.join(self.home(), "cli", "config.json")

    def path(self) -> tuple[str, ...]:
        return ("mcp", "servers")

    def agent_target(self) -> str:
        return os.path.join(self.home(), "agents", AGENT_NAME + ".md")


class _CliHarness(Harness):
    """A harness with a command of its own for its server list.

    Claude Code and Codex both keep their configuration in memory while they run and rewrite
    it, so an edit of the file from outside can be lost; their ``mcp`` commands are the
    supported way in. The file is still backed up first, and read back afterwards.
    """

    provider = ""

    def home(self) -> str:
        return _pinned(self.provider) or os.path.expanduser(f"~/.{self.provider}")

    def _env(self) -> dict:
        # Only what Omarchy's wrapper would set. Naming the default directory explicitly is not the same thing:
        # Claude Code moves its state file into CLAUDE_CONFIG_DIR as soon as that variable exists.
        env = dict(os.environ)
        if not env.get(_HOME_VARIABLES[self.provider]) and _account_home(self.provider):
            env[_HOME_VARIABLES[self.provider]] = _account_home(self.provider)
        return env

    def _argv(self, *words: str) -> list[str]:
        return ["claude" if self.name == "claude-code" else self.name, "mcp", *words]

    def register(self, changes: list[str]) -> None:
        _backup(self.config(), changes)
        _run_cli(self._add_argv(), self._env(), f"register the MCP server with {self.title}")
        changes.append(f'registered the MCP server "{SERVER_NAME}" in {self.config()}')
        ok, detail = self.server_status()
        if not ok:
            raise RuntimeError(f"{self.title} accepted the server, but it is not registered as expected afterwards: {detail}")

    def unregister(self, changes: list[str]) -> None:
        _backup(self.config(), changes)
        _run_cli(self._remove_argv(), self._env(), f"remove the MCP server from {self.title}")
        changes.append(f'removed the MCP server "{SERVER_NAME}" from {self.config()}')

    def _add_argv(self) -> list[str]:
        raise NotImplementedError

    def _remove_argv(self) -> list[str]:
        return self._argv("remove", SERVER_NAME)


class ClaudeCode(_CliHarness):
    name = "claude-code"
    title = "Claude Code"
    vision = True
    provider = "claude"

    def detected(self) -> bool:
        return shutil.which("claude") is not None and os.path.isdir(self.home())

    def config(self) -> str:
        # User-scope MCP servers live in Claude Code's state file, ~/.claude.json. It moves into the configuration
        # directory only when CLAUDE_CONFIG_DIR is set, which Omarchy's wrapper does for an account other than Main.
        pinned = _pinned("claude")
        return os.path.join(pinned, ".claude.json") if pinned else os.path.expanduser("~/.claude.json")

    def server_problem(self) -> str | None:
        return _json_problem(self.config(), ("mcpServers",))

    def _registered_entry(self) -> object:
        return _table(_read_json(self.config())[0], ("mcpServers", SERVER_NAME))

    def _add_argv(self) -> list[str]:
        return self._argv("add-json", "--scope", "user", SERVER_NAME, json.dumps(self.server_entry()))

    def _remove_argv(self) -> list[str]:
        return self._argv("remove", SERVER_NAME, "--scope", "user")  # without a scope it removes from whichever has it

    def agent_target(self) -> str:
        return os.path.join(self.home(), "agents", AGENT_NAME + ".md")


class Codex(_CliHarness):
    name = "codex"
    title = "Codex"
    vision = True
    provider = "codex"

    def detected(self) -> bool:
        return shutil.which("codex") is not None and os.path.isdir(self.home())

    def config(self) -> str:
        return os.path.join(self.home(), "config.toml")

    def server_entry(self) -> dict:
        return {"command": COMMAND_LINK, "args": ["mcp"]}

    def server_problem(self) -> str | None:
        if tomllib is None:
            return "reading config.toml needs Python 3.11 or later"
        try:
            with open(self.config(), "rb") as f:
                tomllib.load(f)
        except FileNotFoundError:
            return None
        except (OSError, tomllib.TOMLDecodeError) as exc:
            return f"{self.config()} cannot be read: {exc}"
        return None

    def _registered_entry(self) -> object:
        try:
            with open(self.config(), "rb") as f:
                return _table(tomllib.load(f), ("mcp_servers", SERVER_NAME))
        except OSError:
            return None

    def _add_argv(self) -> list[str]:
        return self._argv("add", SERVER_NAME, "--", *self.server_command())

    def agent_target(self) -> str:
        return os.path.join(self.home(), "agents", AGENT_NAME + ".toml")


class OpenCode(_JsonHarness):
    name = "opencode"
    title = "opencode"

    def detected(self) -> bool:
        return shutil.which("opencode") is not None and os.path.isdir(self.home())

    def home(self) -> str:
        return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "opencode")

    def config(self) -> str:
        return os.path.join(self.home(), "opencode.json")

    def path(self) -> tuple[str, ...]:
        return ("mcp", "servers")

    def server_entry(self) -> dict:
        return {"type": "local", "command": self.server_command()}

    def server_problem(self) -> str | None:
        # opencode prefers opencode.jsonc when there is one, and it may hold comments; it is left to its owner.
        jsonc = os.path.join(self.home(), "opencode.jsonc")
        if os.path.exists(jsonc):
            return f"{jsonc} is edited by hand; add under mcp.servers: {json.dumps({SERVER_NAME: self.server_entry()})}"
        return super().server_problem()

    def _own_skill(self) -> str:
        return os.path.join(self.home(), "skills", SKILL_NAME, "SKILL.md")

    def skill_target(self, installing: list[Harness] = ()) -> str:
        # opencode reads Claude Code's global skills folder as well, so it needs no copy of its own as long as
        # that one is there — or is being installed in the same run, before opencode's turn comes.
        shared = os.path.join(os.path.expanduser("~/.claude"), "skills", SKILL_NAME, "SKILL.md")
        if os.path.exists(shared) or any(isinstance(harness, ClaudeCode) and harness.skill_target() == shared for harness in installing):
            return shared
        return self._own_skill()

    def file_targets(self) -> list[str]:
        targets = super().file_targets()
        own = self._own_skill()
        return targets if own in targets else [*targets, own]  # a copy from an earlier install, without Claude Code


class Generic(Harness):
    """Any other MCP client: nothing is written, the registration is only printed."""

    name = "generic"
    title = "Other MCP clients"

    def config(self) -> str:
        return "its own configuration"

    def server_status(self) -> tuple[bool, str]:
        return False, "registered by hand from what `install --harness generic` prints"

    def pieces(self, model: str | None = None, installing: list["Harness"] = ()) -> list[Piece]:
        return []


HARNESSES: dict[str, type[Harness]] = {cls.name: cls for cls in (ZCode, ClaudeCode, Codex, OpenCode, Generic)}
ALIASES = {"claude": "claude-code"}


def select(names: str | None) -> list[Harness]:
    """The harnesses named (comma-separated), ``detected`` for those installed here, ``all`` for every one."""
    wanted = names or "detected"
    if wanted == "all":
        chosen = list(HARNESSES)
    elif wanted == "detected":
        chosen = [name for name, cls in HARNESSES.items() if name != "generic" and cls().detected()]
    else:
        chosen = []
        for word in [part.strip() for part in wanted.split(",") if part.strip()]:
            name = ALIASES.get(word.lower(), word.lower())
            if name not in HARNESSES:
                raise RuntimeError(f"unknown harness {word!r}; choose from {', '.join(HARNESSES)}, 'detected' or 'all'")
            if name not in chosen:
                chosen.append(name)
    return [HARNESSES[name]() for name in chosen]


def all_harnesses() -> list[Harness]:
    return [cls() for cls in HARNESSES.values()]


def own_files(harness: Harness) -> list[str]:
    """The skill and agent files this harness has under its own home (opencode only *reads* Claude Code's skill)."""
    home = harness.home()
    if not home:
        return []
    home = os.path.abspath(home)
    own = []
    for target in harness.file_targets():
        try:
            under = target and os.path.lexists(target) and os.path.commonpath([os.path.abspath(target), home]) == home
        except ValueError:  # different drives
            under = False
        if under:
            own.append(target)
    return own


# -- the launcher command ----------------------------------------------------------------


def link_status() -> tuple[bool, str]:
    linked = os.path.islink(COMMAND_LINK) and os.path.realpath(os.readlink(COMMAND_LINK)) == os.path.realpath(LAUNCHER)
    return linked, COMMAND_LINK if linked else f"not linked into ~/.local/bin: {COMMAND_LINK}"


def link(changes: list[str]) -> None:
    """Make ``omarchy-computer-use`` available on PATH; every harness starts the server through it."""
    if os.path.lexists(COMMAND_LINK) and not (os.path.islink(COMMAND_LINK) and os.path.realpath(os.readlink(COMMAND_LINK)) == os.path.realpath(LAUNCHER)):
        raise RuntimeError(f"{COMMAND_LINK} exists and is not a link to this project's launcher; nothing was changed")
    os.chmod(LAUNCHER, 0o755)
    os.makedirs(os.path.dirname(COMMAND_LINK), exist_ok=True)
    if not os.path.lexists(COMMAND_LINK):
        os.symlink(LAUNCHER, COMMAND_LINK)
    changes.append(f"linked {COMMAND_LINK} to {LAUNCHER}")
