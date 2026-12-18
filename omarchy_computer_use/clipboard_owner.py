"""Own the clipboard for a while, as a background process.

wl-copy is fine for an ordinary copy, but wl-clipboard 2.3 drops every MIME type it does
not know as soon as a text type is requested, and Omarchy's clipboard history skips only
a copy that offers x-kde-passwordManagerHint. So text this package puts on the clipboard
for its own purposes (a paste, a restore) is served by this process instead, which offers
exactly these types:

    x-kde-passwordManagerHint, text/plain;charset=utf-8, text/plain, UTF8_STRING, STRING, TEXT

Run as ``python3 -m omarchy_computer_use.clipboard_owner <text-file>``. It prints "ok"
once the compositor has accepted the selection, then answers paste requests until another
app takes the clipboard over, the compositor goes away, or an hour has passed.

Protocol facts (wayland.xml):

* ``wl_data_device_manager``: 0 create_data_source(id), 1 get_data_device(id, seat) — the
  new id comes first in this one, as the core protocol XML lists it
* ``wl_data_device``: 1 set_selection(source, serial); Hyprland accepts serial 0, which is
  what a client without an input event to point at uses
* ``wl_data_source``: request 0 offer(mime_type); events 0 target(mime), 1 send(mime, fd),
  2 cancelled
"""

from __future__ import annotations

import os
import select
import sys
import time

from .wayland import Connection, WaylandError, string, uint

HINT_MIME = "x-kde-passwordManagerHint"
TEXT_MIME_TYPES = ("text/plain;charset=utf-8", "text/plain", "UTF8_STRING", "STRING", "TEXT")

LIFETIME_S = 3600  # a stray owner must not sit on the clipboard forever
WRITE_TIMEOUT_S = 5.0  # a paste that nobody reads from the other end is dropped


class Cancelled(Exception):
    """Another app took the clipboard over, so this owner has nothing left to do."""


def _hand_over(fd: int, data: bytes) -> None:
    """Write the data to the pipe the pasting app is reading from, then close it."""
    try:
        view = memoryview(data)
        while view:
            if not select.select([], [fd], [], WRITE_TIMEOUT_S)[1]:
                break
            written = os.write(fd, view)
            view = view[written:]
    except OSError:
        pass  # the reader closed its end early; that is its decision
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def serve(data: bytes, ready) -> None:
    """Offer `data` as the clipboard selection until it is cancelled. Calls ready() once it is set."""
    with Connection() as connection:
        manager = connection.bind("wl_data_device_manager", 1)
        seat = connection.bind("wl_seat", 1)
        source = connection.create(manager, 0, b"", "wl_data_source")
        device = connection.create(manager, 1, uint(seat), "wl_data_device", new_id_first=True)  # get_data_device(id, seat)
        for mime in (HINT_MIME, *TEXT_MIME_TYPES):
            connection.send(source, 0, string(mime))

        def on_event(interface: str, opcode: int, args: list) -> None:
            if interface != "wl_data_source":
                return
            if opcode == 1:  # send(mime, fd)
                _hand_over(args[1], b"secret" if args[0] == HINT_MIME else data)
            elif opcode == 2:
                raise Cancelled

        connection.on_event = on_event
        connection.send(device, 1, uint(source) + uint(0))  # set_selection(source, serial 0)
        try:
            connection.settle()  # the selection is in place once the compositor has caught up
            ready()
            deadline = time.monotonic() + LIFETIME_S
            while connection.wait_event(timeout=max(0.0, deadline - time.monotonic())):
                pass
        finally:
            connection.on_event = None


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: python3 -m omarchy_computer_use.clipboard_owner <text-file>", file=sys.stderr)
        return 2
    with open(argv[1], "rb") as f:
        data = f.read()
    os.unlink(argv[1])  # the text lives on in memory only

    def ready() -> None:
        print("ok", flush=True)
        os.dup2(os.open(os.devnull, os.O_WRONLY), 1)  # stop holding the parent's pipe open

    try:
        serve(data, ready)
    except Cancelled:
        return 0
    except (WaylandError, ConnectionError, OSError) as exc:
        print(f"clipboard owner: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
