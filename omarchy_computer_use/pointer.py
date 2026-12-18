"""Mouse injection through the zwlr_virtual_pointer_v1 Wayland protocol.

Hyprland supports virtual pointers, which let an unprivileged client move the
cursor, press buttons and scroll exactly as a real mouse would. No such client
ships with Omarchy (wlrctl and ydotool are absent, and uinput is root-only), so
this module speaks the protocol to the compositor directly.

Protocol facts this module depends on (wlr-protocols, unstable/wlr-virtual-pointer-unstable-v1.xml):

* ``zwlr_virtual_pointer_manager_v1``: 0 create_virtual_pointer(seat, id), 1 destroy
* ``zwlr_virtual_pointer_v1``: 0 motion, 1 motion_absolute, 2 button, 3 axis,
  4 frame, 5 axis_source, 6 axis_stop, 7 axis_discrete, 8 destroy
* ``motion_absolute`` takes x/y as plain uints in the frame given by
  ``x_extent``/``y_extent`` — Hyprland maps that frame onto the whole output
  layout, in logical (not physical) pixels.
"""

from __future__ import annotations

from .wayland import Connection, WaylandError, fixed, now_ms, sint, uint

# Linux evdev button codes, which is what wl_pointer.button carries.
BUTTON_LEFT = 0x110
BUTTON_RIGHT = 0x111
BUTTON_MIDDLE = 0x112
BUTTON_SIDE = 0x113
BUTTON_EXTRA = 0x114
BUTTON_FORWARD = 0x115
BUTTON_BACK = 0x116

NAMED_BUTTONS = {
    "left": BUTTON_LEFT,
    "middle": BUTTON_MIDDLE,
    "right": BUTTON_RIGHT,
    "side": BUTTON_SIDE,
    "extra": BUTTON_EXTRA,
    "forward": BUTTON_FORWARD,
    "back": BUTTON_BACK,
}

AXIS_VERTICAL = 0
AXIS_HORIZONTAL = 1
AXIS_SOURCE_WHEEL = 0

_PRESSED = 1
_RELEASED = 0

_MANAGER = "zwlr_virtual_pointer_manager_v1"


class VirtualPointer:
    """A virtual mouse on an existing connection.

    Methods only queue requests. Call :meth:`flush` to hand them to the
    compositor, or :meth:`settle` to also wait until they have been handled.
    """

    def __init__(self, connection: Connection) -> None:
        self.connection = connection
        manager = connection.bind(_MANAGER, 2)
        # The seat is only a suggestion; null lets Hyprland pick its default seat,
        # which is the only seat on this machine.
        self.id = connection.create(manager, 0, uint(0), "zwlr_virtual_pointer_v1")
        connection.destroy(manager, 1)
        connection.settle()

    def close(self) -> None:
        self.connection.destroy(self.id, 8)
        try:
            self.connection.settle()
        except (WaylandError, TimeoutError, ConnectionError):
            pass

    # -- requests ------------------------------------------------------------------

    def move_to(self, x: int, y: int, width: int, height: int) -> None:
        """Warp the cursor to logical layout coordinates (x, y) of a width x height layout."""
        self.connection.send(self.id, 1, uint(now_ms()) + uint(round(x)) + uint(round(y)) + uint(width) + uint(height))

    def move_by(self, dx: float, dy: float) -> None:
        self.connection.send(self.id, 0, uint(now_ms()) + fixed(dx) + fixed(dy))

    def button(self, button: int, pressed: bool) -> None:
        self.connection.send(self.id, 2, uint(now_ms()) + uint(button) + uint(_PRESSED if pressed else _RELEASED))

    def wheel(self, axis: int, notches: float) -> None:
        """Send a discrete wheel scroll. One notch is what one physical wheel click produces."""
        value = 15 * notches
        self.connection.send(self.id, 5, uint(AXIS_SOURCE_WHEEL))  # axis_source
        self.connection.send(self.id, 7, uint(now_ms()) + uint(axis) + fixed(value) + sint(round(120 * notches)))  # axis_discrete
        self.connection.send(self.id, 3, uint(now_ms()) + uint(axis) + fixed(value))  # axis

    def frame(self) -> None:
        self.connection.send(self.id, 4)

    def flush(self) -> None:
        self.connection.flush()

    def settle(self, timeout: float = 2.0) -> None:
        self.connection.settle(timeout)

