"""Session facts the input tools must respect, plus the small system services Omarchy already provides."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time

from . import PACKAGE_ROOT, hypr


def _state_dir() -> str:
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "omarchy")


# While this file exists every tool that moves the mouse or touches the keyboard refuses.
# It is the user's brake: bind a real key to `touch` it and the agent loses the mouse and
# keyboard no matter what it is doing, until the file is removed.
PAUSE_FILE = os.path.join(_state_dir(), "computer-use.paused")


def is_locked() -> bool:
    """Whether Omarchy's lock screen is up.

    Hyprland has no direct lock query, but an active ext-session-lock keeps LOCK in a
    monitor's solitaryBlockedBy list — the same signal omarchy-hyprland-session-locked reads.
    """
    return any("LOCK" in (m.get("solitaryBlockedBy") or []) for m in hypr.monitors())


def display_off() -> bool:
    return all(m.get("dpmsStatus") is False for m in hypr.monitors())


def input_paused() -> bool:
    return os.path.exists(PAUSE_FILE)


def pause_reason() -> str | None:
    if is_locked():
        return "the screen is locked"
    if input_paused():
        return f"input is paused ({PAUSE_FILE} exists)"
    return None


def ensure_input_allowed() -> None:
    reason = pause_reason()
    if reason:
        raise RuntimeError(f"refusing to send input: {reason}")


def _tool(name: str, *args: str, timeout: float = 10.0, **kwargs) -> subprocess.CompletedProcess:
    try:
        return subprocess.run([name, *args], capture_output=True, text=True, timeout=timeout, **kwargs)
    except FileNotFoundError as exc:
        raise RuntimeError(f"{name} is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{name} {' '.join(args[:2])} timed out after {timeout:g}s") from exc


# -- clipboard -------------------------------------------------------------------------
#
# Omarchy's shell watches the clipboard: it keeps a history of what is copied, and once
# the copying app is gone it re-offers the last entry. A copy that also offers the
# x-kde-passwordManagerHint type counts as sensitive there: it is kept out of the history
# and leaves nothing to re-offer. wl-copy cannot make such a copy (wl-clipboard 2.3 drops
# any unknown type once a text type is requested), so text this package puts on the
# clipboard for its own purposes (a paste, a restore) is served by clipboard_owner.py.

TEXT_TYPES = ("text/plain;charset=utf-8", "text/plain", "UTF8_STRING", "STRING", "TEXT")
SENSITIVE_TYPE = "x-kde-passwordManagerHint"

_owners: list[subprocess.Popen] = []  # live clipboard owner processes, reaped as they end


class ClipboardNotText(RuntimeError):
    """The clipboard holds something other than plain text (an image, files, rich content)."""

    def __init__(self, types: list[str]) -> None:
        super().__init__("the clipboard holds " + ", ".join(types) + " rather than plain text")
        self.types = types


def clipboard_types() -> list[str]:
    """MIME types the clipboard offers right now; empty when nothing is copied."""
    proc = _tool("wl-paste", "--list-types")
    if proc.returncode != 0:
        message = proc.stderr.strip() or proc.stdout.strip()
        if "nothing is copied" in message.lower() or "no selection" in message.lower():
            return []
        raise RuntimeError(f"could not read the clipboard: {message}")
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _is_plain_text(types: list[str]) -> bool:
    return bool(types) and all(t in TEXT_TYPES or t == SENSITIVE_TYPE for t in types)


def clipboard_get() -> str:
    """The clipboard's text: "" when nothing is copied.

    Raises ClipboardNotText when the clipboard holds something that is not plain text,
    so that callers can leave it alone instead of replacing it.
    """
    types = clipboard_types()
    if not types:
        return ""
    if not _is_plain_text(types):
        raise ClipboardNotText(types)
    proc = _tool("wl-paste", "--no-newline")
    if proc.returncode != 0:
        raise RuntimeError(f"could not read the clipboard: {(proc.stderr or proc.stdout).strip()}")
    return proc.stdout


def clipboard_text() -> str | None:
    """clipboard_get() as None instead of an error when the clipboard is not plain text."""
    try:
        return clipboard_get()
    except ClipboardNotText:
        return None


def clipboard_clear() -> None:
    subprocess.run(["wl-copy", "--clear"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=False)


def restore_clipboard(text: str) -> bool:
    """Put earlier clipboard text back; an empty `text` means the clipboard was empty before."""
    try:
        if text:
            clipboard_set(text, sensitive=True)
        else:
            clipboard_clear()
        time.sleep(0.05)
        return clipboard_get() == text
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return False


def backup_text(text: str) -> str | None:
    """Keep a copy of clipboard text on disk so it can be recovered if restoring it fails."""
    if not text:
        return None
    fd, path = tempfile.mkstemp(prefix="zcode-computer-use-clipboard-", suffix=".txt")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def clipboard_set(text: str, *, sensitive: bool = False) -> None:
    """Put text on the clipboard, offered with the MIME types applications paste from.

    `sensitive` keeps Omarchy's clipboard history from recording it.
    """
    if sensitive:
        _set_privately(text)
        return
    # wl-copy forks a background process to serve the selection and that process keeps
    # wl-copy's pipes open, so waiting on captured output never returns. Hand it the
    # text on stdin, send its output to /dev/null and only wait for the original process.
    try:
        proc = subprocess.Popen(
            ["wl-copy"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("wl-copy is not installed") from exc
    try:
        proc.communicate(text, timeout=5)
    except subprocess.TimeoutExpired as exc:
        proc.kill()
        raise RuntimeError("wl-copy did not accept the text") from exc
    if proc.returncode != 0:
        raise RuntimeError(f"could not set the clipboard: wl-copy exited with {proc.returncode}")


def _set_privately(text: str) -> None:
    """Hand the clipboard to a clipboard_owner process and wait until it has the selection."""
    for owner in list(_owners):
        if owner.poll() is not None:  # its selection was replaced some time ago
            _owners.remove(owner)
    fd, path = tempfile.mkstemp(prefix="zcode-computer-use-clipboard-", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        try:
            owner = subprocess.Popen(
                [sys.executable, "-m", "omarchy_computer_use.clipboard_owner", path],
                cwd=PACKAGE_ROOT,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                start_new_session=True,
            )
        except OSError as exc:
            raise RuntimeError(f"could not start the clipboard owner: {exc}") from exc
        try:
            line = owner.stdout.readline() if owner.stdout else ""
        finally:
            if owner.stdout:
                owner.stdout.close()
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    if line.strip() != "ok":
        raise RuntimeError("the compositor did not accept the clipboard selection")
    _owners.append(owner)


def notify(title: str, body: str = "", timeout_ms: int | None = None) -> str:
    args = ["notification", "send"]
    if timeout_ms is not None:
        args += ["-t", str(timeout_ms)]
    args.append(title)
    if body:
        args.append(body)
    proc = _tool("omarchy", *args, timeout=15)
    if proc.returncode != 0:
        raise RuntimeError(f"omarchy notification send failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout.strip()


def omarchy(command: str, timeout: float = 30.0) -> str:
    """Run any `omarchy ...` command line and return what it printed."""
    import shlex

    args = shlex.split(command)
    if not args:
        raise ValueError("empty omarchy command")
    proc = _tool("omarchy", *args, timeout=timeout)
    output = (proc.stdout + (f"\n{proc.stderr}" if proc.stderr.strip() else "")).strip()
    if proc.returncode != 0:
        raise RuntimeError(f"omarchy {' '.join(args)} exited with {proc.returncode}: {output}")
    return output
