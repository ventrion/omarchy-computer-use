# Omarchy Computer Use

[![M8ven Score](https://m8ven.ai/badge/mcp/ventrion-omarchy-computer-use-wxjmng?v=f589cfc070ed0a683f7a06297f6c5888)](https://m8ven.ai/mcp/ventrion-omarchy-computer-use-wxjmng?s=readme)

**[Project website](https://omarchy-computer-use.ventrion.dev)** ·
[How it works](#how-it-works) · [Install](#installing-it-into-harnesses) ·
[Tools](https://omarchy-computer-use.ventrion.dev#tools) · [Licence](#licence)

Lets an agent harness operate this computer: see the screen, click, type, use Omarchy's
hotkeys, manage windows and workspaces, read the UI, and drive applications. It is one MCP
server, and it installs itself into the harnesses on the machine — ZCode, Claude Code, Codex
and opencode here, anything else that speaks MCP by hand. Built for Omarchy 4.6 on Hyprland
0.57 (Wayland), with nothing beyond what Omarchy already ships.

The whole stack is Python from the standard library (`/usr/bin/python3`, 3.14). It talks to
Hyprland's Wayland socket directly for input, uses `hyprctl` for everything about windows,
and `grim` / `tesseract` / `wl-copy` for seeing and the clipboard.

## Status

| Part | State |
|---|---|
| Pointer: warp, click, double click, drag, wheel, modifiers | live-tested, exact |
| Keyboard: real keycodes, so Hyprland binds and Omarchy hotkeys fire (Super+2, Super+S, Super+Q) | live-tested |
| Windows and workspaces through Hyprland's Lua dispatcher | live-tested |
| Screen capture, OCR, find text, wait for text | live-tested |
| Clipboard: paste that restores the user's clipboard and stays out of Omarchy's history | live-tested |
| MCP server with 20 tools, CLI, doctor, installer and uninstaller | working |
| ZCode: `desktop` server, skill, `ui-vision` agent | verified from a session: the tools arrive, the vision agent answers correctly |
| Codex: server, skill, `ui-vision` agent | verified end to end: tools called, the picture reached the model, the agent ran on `gpt-6-luna` |
| opencode: server, skill | its service connects and lists all 20 tools; not driven with a model yet |
| Claude Code: server, skill, `ui-vision` agent | registered and listed by its own CLI; a run with its model is still to do |
| End-to-end suite against a throwaway browser window | 60/60 checks pass |
| MCP smoke test, installer test | 17/17 and 41/41 checks pass |

## Using it

**From a harness.** Ask for something on the desktop ("open the browser and …", "close that
window", "click Sign in"). A session started after installation has the tools of the `desktop`
MCP server (`desktop_state`, `screenshot`, `click`, `type_text`, `press_key`, `manage_window`,
`switch_workspace`, `find_text`, …), the skill `omarchy-computer-use` with the workflow, and —
where the harness has subagents — `ui-vision` for cheap looks at a saved picture. The harness
prefixes the tool names its own way (`mcp__desktop__click` in ZCode and Claude Code, for
instance). Whether a tool call asks first is the harness's decision: ZCode in an approval mode
asks before the first call to each new tool, Codex follows its `approval_policy`, Claude Code
its permission settings.

**From a shell.** `omarchy-computer-use <command>` prints one JSON document per call:

```sh
omarchy-computer-use state                         # screen, workspaces, windows, cursor
omarchy-computer-use shot --out /tmp/s.png         # a picture
omarchy-computer-use click 720 450
omarchy-computer-use key ctrl+shift+t
omarchy-computer-use type "hello" --window foot
omarchy-computer-use find "Sign in"                # where to click for that text
omarchy-computer-use manage close google-chrome
omarchy-computer-use workspace special:scratchpad
omarchy-computer-use doctor                        # check every part
```

**Emergency brake.** While `~/.local/state/omarchy/computer-use.paused` exists no input is
sent (`touch` it to stop the agent, remove it to continue). Nothing is sent while the screen
is locked either.

## Getting it

```sh
git clone https://github.com/ventrion/omarchy-computer-use.git
cd omarchy-computer-use
./bin/omarchy-computer-use doctor
```

It can live anywhere. What it needs is Omarchy (Hyprland 0.57 or later on Wayland) with the
tools Omarchy ships anyway (`hyprctl`, `grim`, `wtype`, `wl-clipboard`, `tesseract`) and the
system Python 3.11 or later. `doctor` says whether every part works on your machine before
anything is installed.

## Installing it into harnesses

```sh
./bin/omarchy-computer-use install                         # every harness installed on this machine
./bin/omarchy-computer-use install --harness codex        # or name them: zcode, claude-code, codex, opencode
./bin/omarchy-computer-use install --dry-run              # only show what would change
./bin/omarchy-computer-use install --vision-model claude-code=sonnet   # another model for the vision agent
./bin/omarchy-computer-use install --harness generic      # prints what to register by hand elsewhere
./bin/omarchy-computer-use harnesses                      # what is detected, and what is in place
./bin/omarchy-computer-use uninstall [--harness …]        # takes it out again; the launcher stays
```

Running `install` again is harmless: it looks at every selected harness first, writes only
what differs from what this project ships, and backs up each configuration file before it
rewrites one. A configuration that cannot be read stops the whole run before anything is
written.

## How it works

```
omarchy_computer_use/
  wayland.py        minimal Wayland client: the wire format, a connection, fd passing
  pointer.py        zwlr_virtual_pointer_v1: motion_absolute, button, axis, frame
  xkb.py            keymap tables from libxkbcommon (in a helper process)
  keyboard.py       zwp_virtual_keyboard_v1 with a real keymap; wtype as the fallback
  clipboard_owner.py  owns the clipboard with exact MIME types (a background process)
  hypr.py           hyprctl IPC, window and workspace queries, Lua dispatcher
  screen.py         grim captures (logical pixels; fractional scale)
  ocr.py            tesseract: lines, find, wait
  system.py         lock and pause guards, clipboard, omarchy CLI
  actions.py        Controller: the actions, with receipts and recovery
  mcp_server.py     MCP over stdio: initialize, tools/list, tools/call (20 tools)
  cli.py            one command per action, doctor
  harnesses.py      where each harness keeps its server list, skills and subagents
  install.py        install and uninstall across the selected harnesses
bin/omarchy-computer-use   launcher (linked into ~/.local/bin); every harness starts the server with it
integrations/
  omarchy-computer-use/SKILL.md   the skill, the same file for every harness
  ui-vision/body.md               the vision agent's instructions
  ui-vision/headers/              its frontmatter per harness, rendered around the body
tests/                     the live suite, the MCP smoke test, the installer test and the probe page
```

One coordinate system throughout: **logical layout pixels**, the numbers `hyprctl cursorpos`
prints. A `grim -s 1` picture is exactly that grid, so a point read off the picture is where
the click lands. `hyprctl monitors` reports *physical* pixels (2880×1800 on the machine this
was built on); divide by the scale to get the logical size.

### Input

**Why not the official plugin.** ZCode's `computer-use` plugin needs a product helper and a
native Linux addon that is not shipped, is X11-only, and has no pointer or keyboard injection
at all. On Omarchy it cannot work, so this project speaks to the compositor itself.

**Pointer.** Hyprland supports `zwlr_virtual_pointer_v1`. `motion_absolute` takes x/y in a
frame given by `x_extent`/`y_extent`; Hyprland maps that frame onto the whole logical layout,
so passing the layout size makes the coordinates screen pixels. Buttons and wheel are Linux
evdev codes; a wheel notch is `axis_discrete` 120.

**Keyboard.** wtype is installed on Omarchy but types every symbol on remapped keycodes of
its own keymap, so no Hyprland bind ever fires from it. This project uploads a genuine keymap
(the default US layout, dumped by libxkbcommon) to a `zwp_virtual_keyboard_v1` and sends the
keycodes the physical keyboard would send. Three facts make that work:

* An fd argument takes **no bytes** in a request; it travels only in the `SCM_RIGHTS`
  ancillary data. A placeholder for it makes the compositor read keymap size 0 and answer
  "no memory".
* The `key` argument is a **Linux evdev code**; the compositor adds 8 to get the xkb keycode.
* Hyprland updates a *real* keyboard's modifier state from its key events, but a *virtual*
  keyboard's only from the protocol's `modifiers` request (`CKeyboard` calls
  `updateXkbStateWithKey`, `CVirtualKeyboard` does not). Bind matching and the
  `wl_keyboard.modifiers` that apps receive both read that state, so modifiers are reported
  as xkb masks (shift 1, ctrl 4, alt 8, logo 64) instead of pressing modifier keys.

Requests of `zwp_virtual_keyboard_v1`: keymap 0, key 1, modifiers 2, destroy 3. The manager
has only `create_virtual_keyboard`. In the core protocol, `wl_data_device_manager.
get_data_device` lists its new id **first**; the virtual-input constructors list it last.
Check the XML for each constructor rather than assuming.

Text the layout lacks (ü, ✓, emoji) is typed by wtype, which is fine for text.

### Windows and workspaces

Everything goes through `hyprctl`. Hyprland 0.57 removed the string dispatchers, so actions
are Lua expressions: `hyprctl dispatch "hl.dsp.focus({ window = 'address:0x…' })"`. A dispatch
for a window that cannot be found is silently ignored, so every action re-reads the state and
reports what is actually true.

Useful details of the IPC data: `clients[].visible` is true for every mapped window (a window
is really on screen when its workspace is the monitor's active or special workspace);
`fullscreen` 2 means fullscreen; Omarchy's "minimize" moves a window to `special:minimized`
with a tag naming the workspace to return to; an active session lock shows up as `LOCK` in a
monitor's `solitaryBlockedBy`; Omarchy binds by keycode where it can (`code:11`, xkb codes) and
gives its binds a `description` ("Toggle scratchpad").

### Seeing

`grim -s 1` captures the logical layout, `-g "x,y wxh"` a region (logical), `-s 0.5` a cheap
overview and `-s 2` the native resolution for small text. OCR is tesseract on a 2× capture,
segmentation psm 11 with psm 3 as the fallback for a page with a single line on it.

### Clipboard, and Omarchy's clipboard history

Omarchy's shell watches the clipboard: it records every copy in a history and re-offers the
last entry once the copying app is gone. Two consequences shaped the design:

* Internal writes (a paste, the restore afterwards) offer the `x-kde-passwordManagerHint`
  type, which Omarchy treats as sensitive: nothing is recorded and nothing is re-offered.
  `wl-copy` cannot do that (wl-clipboard 2.3 drops any unknown type once a text type is
  asked for), so `clipboard_owner.py` owns the selection itself as a `wl_data_source`,
  offering exactly that hint plus `text/plain;charset=utf-8`, `text/plain`, `UTF8_STRING`,
  `STRING`, `TEXT`, and serving each paste request through the fd the compositor sends.
* A clipboard that holds an image or a file list is never replaced: text is typed instead.

`paste` backs the previous text up on disk and verifies the restore before deleting the
backup. Reading uses `wl-paste` with no type: `--type text` asks for a MIME type literally
called `text`, which only a `wl-copy --type text` ever offered.

### Harnesses

Every harness gets the same three things, in the form it reads:

| Harness | Server list | Skill | Vision agent | Default vision model |
|---|---|---|---|---|
| ZCode | `mcp.servers.desktop` in `~/.zcode/cli/config.json` | `~/.zcode/skills/` | `~/.zcode/agents/ui-vision.md` | `account:zai-individual-coding-plan/GLM-5.3-Flash` |
| Claude Code | `claude mcp add-json --scope user` → `mcpServers.desktop` in `~/.claude.json` | `~/.claude/skills/` | `~/.claude/agents/ui-vision.md` | `haiku` |
| Codex | `codex mcp add` → `[mcp_servers.desktop]` in `~/.codex/config.toml` | `~/.codex/skills/` | `~/.codex/agents/ui-vision.toml` | `gpt-6-luna`, low reasoning |
| opencode | `mcp.servers.desktop` in `~/.config/opencode/opencode.json` | Claude Code's copy (opencode reads it too) | — | — |
| anything else | `install --harness generic` prints the entry | copy `integrations/omarchy-computer-use/` | — | — |

* **One server command everywhere**: `~/.local/bin/omarchy-computer-use mcp`. It works from
  any working directory, so moving this project only breaks the one link.
* **One skill everywhere**; it names the tools bare and says that the harness may prefix them.
  It tells the agent to read the layout from `desktop_state` instead of assuming a screen
  size, and mentions the `ui-vision` subagent for each harness that has one.
* **The vision agent** is one instruction body with a small header per harness, rendered at
  install time. `--vision-model` picks another model per harness.
* **Omarchy agent accounts.** Omarchy's `claude` and `codex` are wrappers that start the CLI
  on the *selected account's* configuration home (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`). The
  installer resolves that home the way the wrapper does — the variable when it is set, else
  `omarchy-agent-account-home`, else the default — and puts everything in that home. It
  names the variable only when the wrapper would: Claude Code keeps its user-scope servers in
  `~/.claude.json`, and moves that file into `CLAUDE_CONFIG_DIR` as soon as the variable
  exists, so setting it to the default directory is not the same as leaving it alone.
* **Through their own commands.** Claude Code and Codex hold their configuration in memory
  while they run, so their `mcp add` / `mcp remove` commands are the supported way in; the
  installer backs the file up first and reads it back afterwards. ZCode and opencode get a
  careful edit of a JSON file.
* **The environment a harness passes.** Codex starts an MCP server with only `HOME`, `PATH`,
  `USER`, `SHELL`, `TERM` and the like — no `XDG_RUNTIME_DIR`, no Wayland or Hyprland
  variables. The server finds the session's sockets itself: in `/run/user/<uid>`, where the
  PAM session keeps them, then the single `wayland-N` socket and the single Hyprland
  instance. The helper processes it starts are launched from the package's own directory for
  the same reason.

The server echoes whatever `protocolVersion` the client asks for (ZCode rejects one it does
not know), answers a failed tool with `isError` and an explanation rather than a protocol
error, and carries the standard MCP `readOnlyHint` annotation on its looking tools, which a
harness can use to decide which calls need asking.

## Testing

```sh
/usr/bin/python3 tests/run_probe_tests.py            # everything, about 90 s
/usr/bin/python3 tests/run_probe_tests.py hotkeys    # checks whose name contains "hotkeys"
/usr/bin/python3 tests/mcp_smoke_test.py             # the MCP server as a harness starts it
/usr/bin/python3 tests/install_test.py               # the installer, on a make-believe machine
omarchy-computer-use doctor
```

The live suite opens a throwaway Chrome window on a page that reports every pointer, wheel,
key and focus event it receives, and compares what was injected with what the application
actually got. Window, workspace and hotkey checks act on that window or on things toggled
straight back; focus, workspace and the cursor are restored at the end, and the clipboard
checks verify that Omarchy's clipboard history file does not change.

The smoke test starts the server through the launcher from an unrelated directory, with this
shell's environment and with the bare one Codex hands it, and sends no input except moving
the pointer to where it already is. The installer test runs `install` and `uninstall` with a
fake home and stand-ins for `claude mcp` and `codex mcp` (`tests/fake_mcp_cli.py`), so it
never touches the real configuration files: what goes where, backups, running it again, a
harness command that fails, an unreadable configuration, second Omarchy accounts, taking it
all out again.

## Files outside this project

| Path | What |
|---|---|
| `~/.local/bin/omarchy-computer-use` | link to `bin/omarchy-computer-use` |
| `~/.zcode/cli/config.json` | `mcp.servers.desktop` |
| `~/.zcode/skills/omarchy-computer-use/`, `~/.zcode/agents/ui-vision.md` | skill and vision agent |
| `~/.claude.json` | `mcpServers.desktop` |
| `~/.claude/skills/omarchy-computer-use/`, `~/.claude/agents/ui-vision.md` | skill and vision agent |
| `~/.codex/config.toml` | `[mcp_servers.desktop]` |
| `~/.codex/skills/omarchy-computer-use/`, `~/.codex/agents/ui-vision.toml` | skill and vision agent |
| `~/.config/opencode/opencode.json` | `mcp.servers.desktop` |

Every configuration file is kept as `<file>.bak-<timestamp>` next to itself each time before
it is rewritten. `omarchy-computer-use uninstall` takes the pieces out of the harnesses it was
installed into; `uninstall --dry-run` lists them first.

## Limits worth knowing

* Each session of a harness runs its own server process with its own virtual devices. When
  the process ends the pointer goes back to where the physical mouse last was. A client that
  is already running keeps the server process it started; restart it to pick up a change to
  this project.
* The user may be using the desktop at the same time; the physical keyboard and mouse win
  ties, as they would for two people at one desk.
* On this keyboard layout, text is typed as US keys. Other scripts go through the clipboard
  or wtype.
* Written and tested on one machine: a single monitor at scale 2, Omarchy's default binds.
  Several monitors, scale 1 and other layouts or binds are untested; `doctor` reports the
  layout and the keys that toggle the scratchpad.
* Claude Code has no `view_image` of its own: its vision agent reads the picture with `Read`.
  Codex's agents inherit every tool the session has, so `ui-vision` there is kept to the
  picture by its instructions, not by a tool list.

## Project page

<https://omarchy-computer-use.ventrion.dev> is a single static page in `site/`, built by
`site/build.py` with nothing but the standard library. The tool list on it is read from
`omarchy_computer_use.mcp_server` at build time, so it cannot drift from the server.

```sh
/usr/bin/python3 site/build.py        # writes site/dist/
```

It is hosted on Cloudflare Pages as the project `omarchy-computer-use`, with
`omarchy-computer-use.ventrion.dev` as a custom domain, and deployed by direct upload:

```sh
npx wrangler pages project create omarchy-computer-use --production-branch main   # once
npx wrangler pages deploy site/dist --project-name omarchy-computer-use --branch main
```

The custom domain was attached with the Cloudflare CLI and a proxied `CNAME` in the
`ventrion.dev` zone, as for the other `*.ventrion.dev` sites:

```sh
cf pages domains create omarchy-computer-use --name omarchy-computer-use.ventrion.dev
cf dns records create --zone ventrion.dev --body '{"type":"CNAME","name":"omarchy-computer-use","content":"omarchy-computer-use.pages.dev","proxied":true,"ttl":1}'
```

`site/static/og.png`, the social preview card, is rendered from `site/og.svg` with
`rsvg-convert -w 1200 -h 630`.

## Licence

MIT, see [LICENSE](LICENSE).
