"""A minimal Wayland client connection.

Just enough of the wire protocol to reach Hyprland's virtual input interfaces,
using nothing but the standard library. Everything that moves the mouse or
presses a key in this package goes through one of these connections.

Wire format (wayland "Wire Format" chapter of the protocol spec):

* a message is ``object_id:u32`` then ``opcode:u16 | size:u16`` and its arguments;
  ``size`` counts the 8-byte header. In little-endian byte order the opcode comes
  before the size because the second word is ``opcode | (size << 16)``.
* integers and object ids are 32-bit; a fixed is a signed 24.8; a string is a
  length (including the terminating NUL) followed by bytes padded to 4.
* a file descriptor argument leaves no gap in the message: it travels only in the
  SCM_RIGHTS control message of the sendmsg() that carries the request.
"""

from __future__ import annotations

import collections
import os
import re
import socket
import struct
import time
from typing import Callable

# Argument signatures of every event a client of this package can receive. Only
# objects created here ever send us events, so anything not listed is a bug.
# "h" is a file descriptor, which arrives in the ancillary data of that message.
_EVENTS = {
    "wl_display": {0: "uus", 1: "u"},  # error(object, code, message), delete_id
    "wl_registry": {0: "usu", 1: "u"},  # global(name, interface, version), global_remove
    "wl_callback": {0: "u"},  # done
    "wl_seat": {0: "u", 1: "s"},  # capabilities, name
    "wl_data_device": {0: "u", 1: "u"},  # data_offer(new id), selection(offer or null)
    "wl_data_offer": {0: "s", 1: "u", 2: "u", 3: "", 4: ""},  # offer(mime), source_actions, action, dnd_drop, dnd_finished
    # target(mime), send(mime, fd), cancelled, dnd_drop_performed, dnd_finished, action, dnd_action
    "wl_data_source": {0: "s", 1: "sh", 2: "", 3: "", 4: "", 5: "u", 6: "u"},
}

_MAX_FDS_PER_MESSAGE = 28


class WaylandError(RuntimeError):
    """The compositor is unreachable or refused something."""


class WaylandProtocolError(WaylandError):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"Wayland protocol error {code}: {message}")
        self.code = code
        self.wayland_message = message


def uint(value: int) -> bytes:
    return struct.pack("<I", value & 0xFFFFFFFF)


def sint(value: int) -> bytes:
    return struct.pack("<i", value)


def fixed(value: float) -> bytes:
    return sint(round(value * 256))


def string(value: str) -> bytes:
    raw = value.encode("utf-8") + b"\0"
    return uint(len(raw)) + raw + b"\0" * (-len(raw) % 4)


def request(object_id: int, opcode: int, payload: bytes = b"") -> bytes:
    return struct.pack("<IHH", object_id, opcode, 8 + len(payload)) + payload


def now_ms() -> int:
    return int(time.monotonic() * 1000) & 0xFFFFFFFF


def compositor_socket() -> str:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime_dir:
        raise WaylandError("not running inside a Wayland session (XDG_RUNTIME_DIR unset)")
    display = os.environ.get("WAYLAND_DISPLAY")
    if display:
        return display if os.path.isabs(display) else os.path.join(runtime_dir, display)
    # Started without WAYLAND_DISPLAY (an app that did not pass the session's variables on):
    # the newest wayland-N socket in the runtime directory is this session's compositor.
    sockets = [os.path.join(runtime_dir, name) for name in os.listdir(runtime_dir) if re.fullmatch(r"wayland-\d+", name)]
    if not sockets:
        raise WaylandError("no Wayland socket in the runtime directory; not running inside a Wayland session")
    return max(sockets, key=os.path.getmtime)


def _read_string(data: memoryview, offset: int) -> tuple[str, int]:
    (length,) = struct.unpack_from("<I", data, offset)
    if length == 0:
        return "", offset + 4
    end = offset + 4 + length
    return bytes(data[offset + 4 : end - 1]).decode("utf-8", "replace"), end + (-(length) % 4)


class Connection:
    """One connection to the compositor.

    Requests are queued with :meth:`send` and handed over by :meth:`flush`;
    :meth:`settle` additionally waits until the compositor has processed
    everything sent so far, which is also where protocol errors surface.
    """

    def __init__(self, socket_path: str | None = None) -> None:
        try:
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.connect(socket_path or compositor_socket())
        except OSError as exc:
            raise WaylandError(f"cannot connect to the compositor's Wayland socket: {exc}") from exc
        self._buffer = bytearray()
        self._out = bytearray()
        self._fds_in: collections.deque[int] = collections.deque()
        self._next_id = 2
        self._objects: dict[int, str] = {1: "wl_display"}
        self._pending_sync: set[int] = set()
        self.globals: dict[str, tuple[int, int]] = {}
        # Called as on_event(interface, opcode, args) for every event, after the ones handled here.
        self.on_event: Callable[[str, int, list], None] | None = None
        try:
            self.registry_id = self._alloc("wl_registry")
            self._queue(request(1, 1, uint(self.registry_id)))  # wl_display.get_registry
            self.settle()
        except BaseException:
            self.close()
            raise

    # -- lifecycle -----------------------------------------------------------------

    def close(self) -> None:
        try:
            if self._out:
                self.sock.sendall(bytes(self._out))
        except OSError:
            pass
        finally:
            self._out.clear()
            self.sock.close()
        for fd in self._fds_in:
            try:
                os.close(fd)
            except OSError:
                pass
        self._fds_in.clear()

    def __enter__(self) -> "Connection":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- requests ------------------------------------------------------------------

    def send(self, object_id: int, opcode: int, payload: bytes = b"") -> None:
        """Queue a request. Call flush() or settle() to hand it to the compositor."""
        self._queue(request(object_id, opcode, payload))

    def send_fd(self, object_id: int, opcode: int, payload: bytes, fd: int) -> None:
        """Queue a request that carries a file descriptor in the same sendmsg().

        The payload must not reserve anything for the fd: on the wire it is only
        ancillary data.
        """
        self.flush()
        try:
            self.sock.sendmsg([request(object_id, opcode, payload)], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, struct.pack("i", fd))])
        except OSError as exc:
            raise WaylandError(f"could not send a request with a file descriptor: {exc}") from exc

    def destroy(self, object_id: int, destructor_opcode: int) -> None:
        self.send(object_id, destructor_opcode)
        self._objects.pop(object_id, None)

    def bind(self, interface: str, version: int) -> int:
        """Bind a global the compositor advertises, at no more than `version`."""
        if interface not in self.globals:
            raise WaylandError(f"the compositor does not advertise {interface}")
        name, advertised = self.globals[interface]
        object_id = self._alloc(interface)
        self.send(
            self.registry_id,
            0,  # wl_registry.bind
            uint(name) + string(interface) + uint(min(version, advertised)) + uint(object_id),
        )
        return object_id

    def create(self, factory_id: int, opcode: int, args: bytes, interface: str, *, new_id_first: bool = False) -> int:
        """Send a constructor request for `interface`; its arguments go around the new object id.

        Where the id sits depends on the protocol XML: the virtual input protocols list it
        last, the core's wl_data_device_manager.get_data_device lists it first.
        """
        object_id = self._alloc(interface)
        payload = uint(object_id) + args if new_id_first else args + uint(object_id)
        self.send(factory_id, opcode, payload)
        return object_id

    def flush(self) -> None:
        if self._out:
            try:
                self.sock.sendall(bytes(self._out))
            except OSError as exc:
                raise WaylandError(f"the compositor closed the Wayland connection: {exc}") from exc
            self._out.clear()

    def settle(self, timeout: float = 2.0) -> None:
        """Flush and block until the compositor has processed everything sent so far."""
        self.flush()
        callback_id = self._alloc("wl_callback")
        self._pending_sync.add(callback_id)
        self.send(1, 0, uint(callback_id))  # wl_display.sync
        self.flush()
        deadline = time.monotonic() + timeout
        while callback_id in self._pending_sync:
            if not self._dispatch_one():
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not self._read(remaining):
                    raise TimeoutError("the compositor did not answer on the Wayland socket in time")

    def wait_event(self, timeout: float | None = None) -> bool:
        """Handle the next event, waiting up to `timeout` seconds; False if none arrived in time."""
        self.flush()
        while not self._dispatch_one():
            if not self._read(timeout):
                return False
        return True

    # -- internals -----------------------------------------------------------------

    def _alloc(self, interface: str) -> int:
        object_id = self._next_id
        self._next_id += 1
        self._objects[object_id] = interface
        return object_id

    def _queue(self, message: bytes) -> None:
        self._out += message

    def _read(self, timeout: float | None = None) -> bool:
        """Receive what the compositor sent, including any file descriptors; False on timeout."""
        self.sock.settimeout(timeout)
        try:
            chunk, ancillary, _flags, _ = self.sock.recvmsg(65536, socket.CMSG_SPACE(_MAX_FDS_PER_MESSAGE * 4))
        except socket.timeout:
            return False
        if not chunk:
            raise ConnectionError("the compositor closed the Wayland connection")
        self._buffer += chunk
        for level, kind, data in ancillary:
            if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                self._fds_in.extend(struct.unpack(f"{len(data) // 4}i", data))
        return True

    def _dispatch_one(self) -> bool:
        """Parse and handle one complete event; False when the buffer holds a partial message."""
        if len(self._buffer) < 8:
            return False
        object_id, opcode, size = struct.unpack_from("<IHH", self._buffer)
        if len(self._buffer) < size:
            return False
        data = memoryview(self._buffer[8:size])
        del self._buffer[:size]
        interface = self._objects.get(object_id)
        signature = _EVENTS.get(interface, {}).get(opcode) if interface else None
        if signature is None:
            raise WaylandError(f"unexpected Wayland event: object {object_id} ({interface}) opcode {opcode}")
        offset = 0
        args: list[object] = []
        for kind in signature:
            if kind == "u":
                (value,) = struct.unpack_from("<I", data, offset)
                offset += 4
            elif kind == "s":
                value, offset = _read_string(data, offset)
            elif kind == "h":
                if not self._fds_in:
                    raise WaylandError(f"event {interface}.{opcode} was to carry a file descriptor, but none arrived")
                value = self._fds_in.popleft()
            else:  # pragma: no cover - the table above only holds u, s and h
                raise WaylandError(f"unknown event argument kind {kind!r}")
            args.append(value)
        self._handle(object_id, interface, opcode, args)
        return True

    def _handle(self, object_id: int, interface: str, opcode: int, args: list[object]) -> None:
        if interface == "wl_display":
            if opcode == 0:  # error(object_id, code, message)
                raise WaylandProtocolError(int(args[1]), str(args[2]))
            self._objects.pop(int(args[0]), None)  # delete_id
        elif interface == "wl_registry" and opcode == 0:
            self.globals[str(args[1])] = (int(args[0]), int(args[2]))
        elif interface == "wl_callback":
            self._pending_sync.discard(object_id)
        elif interface == "wl_data_device" and opcode == 0:
            # Right after a data device is bound the compositor announces the current selection:
            # data_offer(new id), the offer's mime types, then selection(offer).
            self._objects[int(args[0])] = "wl_data_offer"
        if self.on_event is not None:
            self.on_event(interface, opcode, args)
