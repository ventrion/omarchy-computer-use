"""Computer Use for an Omarchy (Hyprland/Wayland) desktop, served to agent harnesses over MCP.

Everything here is built on what the desktop already provides: the Hyprland IPC
socket, the wlr virtual-pointer and virtual-keyboard Wayland protocols, grim,
wtype and tesseract. No root, no uinput, no third-party Python packages.
"""

import os

__version__ = "0.1.0"

#: The directory the package sits in. A harness starts the server from any working directory, so the
#: helper processes the package runs with ``python -m`` are started from here to find it.
PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
