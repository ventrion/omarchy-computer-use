"""Put the pieces where each agent harness finds them, so a new session of it can drive this desktop.

``harnesses.py`` knows what goes where; this module looks at every selected harness before
writing anything, so a configuration that cannot be read stops the whole run first, and then
applies only what differs from what this project ships. Running it again is harmless.
"""

from __future__ import annotations

import os

from . import harnesses as h

NOTE = "A harness started from now on connects the server; a session that is already open does not."


def install(selected: list[h.Harness], *, dry_run: bool = False, vision_models: dict[str, str] | None = None) -> dict:
    # Everything is looked at here, before the first write.
    plans = [(harness, harness.pieces((vision_models or {}).get(harness.name), installing=selected)) for harness in selected]
    blocked = [f"{harness.title}: {piece.detail}" for harness, pieces in plans for piece in pieces if piece.blocked]
    if blocked:
        raise RuntimeError("; ".join(blocked) + ". Nothing was changed")
    todo: dict[str, tuple[h.Harness, h.Piece]] = {}
    for harness, pieces in plans:
        for piece in pieces:
            if not piece.ok:
                todo.setdefault(piece.plan, (harness, piece))  # opencode's skill may be Claude Code's very file
    linked, where = h.link_status()
    result: dict = {"dry_run": dry_run, "harnesses": [harness.name for harness in selected], "changed": [], "unchanged": [], "note": NOTE}
    for harness, pieces in plans:
        in_place = [piece.label for piece in pieces if piece.ok]
        if in_place:
            result["unchanged"].append(f"{harness.title}: {', '.join(in_place)} already in place")
    if linked:
        result["unchanged"].append(f"{h.COMMAND_LINK} already points at {h.LAUNCHER}")
    elif dry_run:
        result["changed"].append(f"would link {h.COMMAND_LINK} to {h.LAUNCHER}")
    for harness in selected:
        if isinstance(harness, h.Generic):
            result["register_by_hand"] = {
                "command": harness.server_command(),
                "config": harness.snippet(),
                "skill": h.SKILL_SOURCE,
                "vision_agent": os.path.join(h.INTEGRATIONS, h.AGENT_NAME),
            }
    if dry_run:
        result["changed"] += [f"would {piece.plan}" for _, piece in todo.values()]
        return result

    changes: list[str] = result["changed"]
    try:
        if not linked:
            h.link(changes)
        for _, piece in todo.values():
            piece.apply(changes)
    except (RuntimeError, OSError) as exc:
        raise RuntimeError(f"{exc} Stopped there. Already done: {'; '.join(changes) or 'nothing'}") from None
    return result


def uninstall(selected: list[h.Harness], *, dry_run: bool = False) -> dict:
    """Take the pieces out of the selected harnesses; the launcher stays, the command line is still useful."""
    changes: list[str] = []
    untouched: list[str] = []
    removals: list[tuple[h.Harness, bool, list[str]]] = []
    for harness in selected:
        if isinstance(harness, h.Generic):
            untouched.append(f"{harness.title}: nothing was installed there")
            continue
        files = h.own_files(harness)
        problem = harness.server_problem()
        if problem:
            raise RuntimeError(f"{harness.title}: {problem}. Nothing was changed")
        registered = harness.registered()
        if not registered and not files:
            untouched.append(f"{harness.title}: nothing of this project is installed there")
            continue
        removals.append((harness, registered, files))
    problems: list[str] = []
    for harness, registered, files in removals:
        if dry_run:
            if registered:
                changes.append(f'would remove the MCP server "{h.SERVER_NAME}" from {harness.config()}')
            changes += [f"would remove {target}" for target in files]
            continue
        if registered:
            try:
                harness.unregister(changes)
            except (RuntimeError, OSError) as exc:
                # The harnesses do not depend on each other; the others are still taken out.
                problems.append(f"{harness.title}: {exc}")
                continue
        for target in files:
            os.unlink(target)
            try:
                os.rmdir(os.path.dirname(target))
            except OSError:
                pass
            changes.append(f"removed {target}")
    if problems:
        raise RuntimeError("not everything could be taken out — " + " | ".join(problems) + f". Done anyway: {'; '.join(changes) or 'nothing'}")
    return {
        "dry_run": dry_run,
        "harnesses": [harness.name for harness in selected],
        "changed": changes,
        "unchanged": untouched,
        "note": f"{h.COMMAND_LINK} is left in place",
    }


def status() -> list[tuple[str, bool, str]]:
    """What is and is not in place, for the doctor command."""
    linked, detail = h.link_status()
    rows = [("omarchy-computer-use command", linked, detail)]
    for harness in h.all_harnesses():
        if harness.detected() and not isinstance(harness, h.Generic):
            rows.append((f"{harness.title} integration", *harness.status()))
    return rows
