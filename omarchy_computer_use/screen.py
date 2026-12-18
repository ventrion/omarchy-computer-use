"""Screen capture through grim, Hyprland's screenshot tool.

One coordinate system everywhere: logical layout pixels. A scale-1 capture is
exactly one image pixel per logical pixel, so a coordinate the model reads off
the picture is where a click lands. Scale 2 renders at this display's native
resolution, which is what makes small text readable in a zoomed crop and gives
tesseract a clean input. Fractions are allowed too: scale 0.5 is a quarter of
the pixels, a cheap overview for a vision model that only needs the layout.
"""

from __future__ import annotations

import base64
import os
import struct
import subprocess
import tempfile
from dataclasses import dataclass

from .hypr import Rect, layout

MIME_TYPES = {"png": "image/png", "jpeg": "image/jpeg", "ppm": "image/x-portable-pixmap"}


class CaptureError(RuntimeError):
    """grim could not produce an image."""


@dataclass(frozen=True)
class Capture:
    path: str
    path: str  # a temporary file; discard() it once its bytes have been used
    rect: Rect  # the logical region this image covers
    scale: float
    width: int
    height: int
    format: str

    @property
    def mime_type(self) -> str:
        return MIME_TYPES[self.format]

    def to_logical(self, x: float, y: float) -> tuple[int, int]:
        """Image pixel -> logical layout coordinate."""
        return self.rect.x + x / self.scale, self.rect.y + y / self.scale

    def to_image(self, x: float, y: float) -> tuple[float, float]:
        """Logical layout coordinate -> image pixel."""
        return (x - self.rect.x) * self.scale, (y - self.rect.y) * self.scale

    def read_bytes(self) -> bytes:
        with open(self.path, "rb") as f:
            return f.read()

    def base64(self) -> str:
        return base64.b64encode(self.read_bytes()).decode("ascii")

    def save_as(self, path: str) -> None:
        """Keep the picture as a file of its own format (the extension must match)."""
        with open(path, "wb") as f:
            f.write(self.read_bytes())

    def discard(self) -> None:
        try:
            os.unlink(self.path)
        except OSError:
            pass

    def describe(self, **extra) -> dict:
        return {
            "image": {"width": self.width, "height": self.height, "format": self.format, "scale": self.scale},
            "covers_logical_rect": [self.rect.x, self.rect.y, self.rect.width, self.rect.height],
            **extra,
        }


def capture(
    rect: Rect | None = None,
    *,
    scale: float = 1,
    format: str = "png",
    quality: int = 90,
    include_cursor: bool = True,
    directory: str | None = None,
    timeout: float = 15.0,
) -> Capture:
    """Capture a logical region — the whole layout when rect is None — into a temporary file
    and report its geometry together with the file."""
    if not 0.25 <= scale <= 2:
        raise CaptureError("scale must be between 0.25 and 2 (1 is one pixel per logical pixel, 2 the native resolution)")
    if format not in MIME_TYPES:
        raise CaptureError(f"unsupported image format {format!r}")
    if rect is None:
        rect = layout()
    fd, path = tempfile.mkstemp(prefix="omarchy-cu-", suffix=f".{format}", dir=directory)
    os.close(fd)
    args = ["grim", "-g", rect.as_grim_geometry(), "-s", f"{float(scale):g}", "-t", format]
    if format == "jpeg":
        args += ["-q", str(quality)]
    if include_cursor:
        args.append("-c")
    args.append(path)
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise CaptureError("grim is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        os.unlink(path)
        raise CaptureError("grim timed out; the display may be asleep or the session locked") from exc
    if proc.returncode != 0:
        os.unlink(path)
        raise CaptureError(f"grim failed: {(proc.stderr or proc.stdout).strip()}")
    width, height = round(rect.width * scale), round(rect.height * scale)
    if format == "png":
        width, height = _png_size(path)
    return Capture(path, rect, scale, width, height, format)


def _png_size(path: str) -> tuple[int, int]:
    with open(path, "rb") as f:
        header = f.read(24)
    if header[:8] != b"\x89PNG\r\n\x1a\n":
        raise CaptureError("grim did not write a PNG")
    return struct.unpack(">II", header[16:24])
