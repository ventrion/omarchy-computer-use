"""Reading the text that is on screen, with tesseract running over a sharp grim capture.

Omarchy sets NO_AT_BRIDGE=1, so there is no accessibility tree to ask what a
window contains. OCR over a native-resolution capture is the practical
alternative: it turns buttons, labels and editor text into words with logical
coordinates, which is what lets the agent click on "Sign in" instead of guessing
at pixels.
"""

from __future__ import annotations

import csv
import io
import os
import subprocess
from dataclasses import dataclass, replace

from .hypr import Rect
from .screen import CaptureError, capture

# tesseract page-segmentation modes, tried in order until one finds words. Sparse text
# suits scattered UI labels; automatic page segmentation catches a lone line of text
# that the sparse mode skips over, such as a single input field.
SEGMENTATION_MODES = (11, 3)


class OcrError(RuntimeError):
    """tesseract is missing or could not read the capture."""


@dataclass(frozen=True)
class TextBox:
    text: str
    rect: Rect  # logical coordinates
    confidence: float
    words: tuple["TextBox", ...] = ()  # only set on whole-line boxes
    start: int = 0  # character offset of a word inside its line
    end: int = 0

    @property
    def center(self) -> tuple[int, int]:
        return self.rect.x + self.rect.width // 2, self.rect.y + self.rect.height // 2

    def as_dict(self) -> dict:
        return {
            "text": self.text,
            "box": [self.rect.x, self.rect.y, self.rect.width, self.rect.height],
            "center": list(self.center),
            "confidence": round(self.confidence),
        }


def _rows(tsv: str):
    return csv.DictReader(io.StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE)


def _has_words(tsv: str) -> bool:
    return any(row.get("level") == "5" and (row.get("text") or "").strip() for row in _rows(tsv))


def read_text(rect: Rect | None = None, *, scale: int = 2) -> list[TextBox]:
    """OCR a logical region (the whole layout by default) into lines of text, top to bottom."""
    try:
        image = capture(rect, scale=scale, include_cursor=False)
    except CaptureError as exc:
        raise OcrError(str(exc)) from exc
    try:
        output = ""
        for mode in SEGMENTATION_MODES:
            try:
                proc = subprocess.run(
                    ["tesseract", image.path, "stdout", "--psm", str(mode), "tsv"],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
            except FileNotFoundError as exc:
                raise OcrError("tesseract is not installed") from exc
            except subprocess.TimeoutExpired as exc:
                raise OcrError("tesseract timed out") from exc
            if proc.returncode != 0:
                raise OcrError(f"tesseract failed: {proc.stderr.strip()}")
            output = proc.stdout
            if _has_words(output):
                break
    finally:
        os.unlink(image.path)

    def logical(left: str, top: str, width: str, height: str) -> Rect:
        return Rect(
            image.rect.x + int(left) // scale,
            image.rect.y + int(top) // scale,
            max(1, int(width) // scale),
            max(1, int(height) // scale),
        )

    lines: dict[tuple[int, int, int], list[TextBox]] = {}
    for row in _rows(output):
        if row.get("level") != "5" or not (row.get("text") or "").strip():
            continue
        confidence = float(row["conf"])
        word = TextBox(row["text"].strip(), logical(row["left"], row["top"], row["width"], row["height"]), confidence)
        lines.setdefault((int(row["block_num"]), int(row["par_num"]), int(row["line_num"])), []).append(word)

    boxes = []
    for key in sorted(lines):
        # Record where each word sits in the joined line so a match can be narrowed to words.
        words: list[TextBox] = []
        offset = 0
        for word in lines[key]:
            words.append(replace(word, start=offset, end=offset + len(word.text)))
            offset += len(word.text) + 1
        words = tuple(words)
        boxes.append(
            TextBox(
                " ".join(w.text for w in words),
                Rect(
                    min(w.rect.x for w in words),
                    min(w.rect.y for w in words),
                    max(w.rect.right for w in words) - min(w.rect.x for w in words),
                    max(w.rect.bottom for w in words) - min(w.rect.y for w in words),
                ),
                sum(w.confidence for w in words) / len(words),
                words,
            )
        )
    boxes.sort(key=lambda b: (b.rect.y, b.rect.x))
    return boxes


def find_text(query: str, rect: Rect | None = None, *, case_sensitive: bool = False) -> list[TextBox]:
    """Return one box per occurrence of `query` in the on-screen text, narrowed to the words it covers."""
    if not query:
        raise ValueError("query is empty")
    hits: list[TextBox] = []
    fold = (lambda s: s) if case_sensitive else str.casefold
    for line in read_text(rect):
        haystack = fold(line.text)
        start = 0
        while True:
            at = haystack.find(fold(query), start)
            if at < 0:
                break
            end = at + len(query)
            covered = [w for w in line.words if w.start < end and w.end > at]
            hits.append(
                TextBox(
                    line.text[at:end],
                    Rect(
                        min(w.rect.x for w in covered),
                        min(w.rect.y for w in covered),
                        max(w.rect.right for w in covered) - min(w.rect.x for w in covered),
                        max(w.rect.bottom for w in covered) - min(w.rect.y for w in covered),
                    ),
                    sum(w.confidence for w in covered) / len(covered),
                )
            )
            start = end
    return hits
