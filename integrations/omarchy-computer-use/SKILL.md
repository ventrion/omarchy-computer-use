---
name: omarchy-computer-use
description: Control this Omarchy Linux desktop — see the screen, click, type, use hotkeys, manage windows and workspaces, read the UI. Use whenever the user asks to operate apps or windows on this computer (steer the browser, click something, fill in a form, open or close a window, switch workspaces, change a setting) or to find out what is on screen. The tools come from the `desktop` MCP server.
---

# Computer use on this desktop

The `desktop` MCP server drives this machine (Omarchy: Hyprland on Wayland). Coordinates
are logical screen pixels with the origin at the top-left corner — the size
`desktop_state` reports in `layout`; never assume one. Tools are named bare here; the
harness may prefix them with the server's name (`mcp__desktop__click`).

## The loop

1. **Look.** `desktop_state` with `screenshot: true` gives the open windows and the
   picture. At `scale: 1` one image pixel is one screen pixel: click where things are in it.
2. **Act.** One step at a time, then look again before the next.
3. **Verify.** Apps here animate for about 200 ms, so `wait` 0.3–0.5 s, or better use
   `find_text` with `timeout_s` for the text you expect, before judging the result.
   Check `active_window`, the window list, or a fresh picture — never assume it worked.

## Choosing the tool

- **Windows and workspaces**: `focus_window`, `manage_window` (close is Omarchy's Super+Q;
  also minimize, fullscreen, move, resize…), `switch_workspace`. Prefer these to hotkeys:
  they report the state they produced.
- **Hotkeys**: `press_key` sends real keys, so Omarchy's and each app's own shortcuts work,
  written as `ctrl+l`, `super+s`, `ctrl+shift+t`.
- **Text**: `type_text` for short ASCII. `paste_text` for anything long or non-English — it
  is fast and puts the user's clipboard back.
- **Small text**: `read_text` or `find_text` (OCR) say what is written and where; for a
  closer look take a `screenshot` of a `window` or `region` at `scale: 2`.
- **Mouse**: `click` (`count: 2` is a double click, `modifiers` for ctrl+click), `drag`,
  `scroll`; `mouse_down` + `move_mouse` + `mouse_up` for a drag made in steps.
- **Omarchy itself**: `omarchy` runs the `omarchy` command line (themes, settings, layout).

## Keyboard focus

Keys go to the focused window. Name it with the `window` argument (class, a unique part of
the title, or its address) or call `focus_window` first, and read `active_window` in the
result to see where the keys went.

## Saving context with the vision agent

Pictures are the expensive part of using this desktop. For an overview, save a picture with
`screenshot` (`path`, e.g. `/tmp/screen.jpg`, and note the `scale` and
`covers_logical_rect` it reports) and hand the path to the `ui-vision` subagent with a
question such as "where is the Sign in button?" — in ZCode and Claude Code through the
Agent tool (`subagent_type` `ui-vision`), in Codex by spawning the agent `ui-vision`. It
answers in JSON with screen coordinates and costs a fraction of the main model. Use it to
find things; read a picture yourself only to judge details it cannot resolve, and prefer
`find_text` whenever the target has readable text. If this harness has no `ui-vision`
subagent, read the picture yourself at a small `scale` first.

## Care: this is the user's live session

- The user may be moving the mouse or typing at the same time. If something odd happens,
  look again before retrying.
- Do not close a window unless asked — it may hold unsaved work. Typing into a terminal
  runs commands; be as sure of them as if you ran them yourself.
- Omarchy keeps the browser on the scratchpad: `press_key` `super+s` shows it over
  whatever is on screen and hides it again. A window on `special:scratchpad` is on screen
  only while the scratchpad is shown; `desktop_state` says where each window is.
- Leave things as you found them: go back to the workspace you started on when you moved
  away, and always follow `mouse_down` with `mouse_up`.
- When a tool answers that input is refused, the screen is locked or input is paused
  (`~/.local/state/omarchy/computer-use.paused`). Tell the user; do not work around it.

## Command line

The same actions are available to the shell as `omarchy-computer-use <command>` — `state`,
`shot --out /tmp/s.png`, `click X Y`, `key ctrl+s`, `find TEXT`, `doctor` to check every
part.
