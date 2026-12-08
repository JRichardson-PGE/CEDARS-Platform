"""Screenshots sent with requests: checking an image, removing the text a file can carry, keeping it and reading it back.

A screenshot is a PNG or a JPEG of at most CEDARS_FEEDBACK_SCREENSHOT_MB (releases/limits.py) and SCREENSHOT_MAX_SIDE pixels a side.
The browser makes a PNG when the sender takes the screenshot from the page and marks it up (feedback/annotate.js); without scripts
the sender chooses an image file instead. The file's own type is read from its first bytes, never from its name or the browser's
word for it, and its size in pixels from its header. Before it is kept, the parts of the file that carry text rather than the
picture (a camera's details and place, comments, dates: PNG text chunks, JPEG application segments other than JFIF and the color
profile) are dropped, so a photo sent from a phone does not carry where it was taken. The image itself is kept as sent.

The marks drawn on it arrive as a list (`clean_marks`): each mark's kind, color, corners and text, at most SCREENSHOT_MAX_MARKS,
so the request's pages can list what the sender wrote on it."""

from __future__ import annotations

import hashlib
import json
import struct
from dataclasses import dataclass

from django.conf import settings

from cedars.core import storage

SCREENSHOT_MAX_SIDE = 16384  # the widest canvas browsers draw
SCREENSHOT_MAX_PIXELS = 40_000_000
SCREENSHOT_MAX_MARKS = 200
MARK_KINDS = {
    "box": "Box",
    "arrow": "Arrow",
    "highlight": "Highlight",
    "hide": "Hidden area",
    "pen": "Freehand line",
    "text": "Text",
}
MARK_TEXT_CHARS = 200
COLORS = {"red": "red", "blue": "blue", "green": "green", "black": "black"}

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# The PNG chunks kept: the picture and how to show it. Text (tEXt, zTXt, iTXt), camera data (eXIf), dates (tIME) and anything else go.
PNG_KEEP = {b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS", b"gAMA", b"cHRM", b"sRGB", b"iCCP", b"sBIT", b"pHYs", b"bKGD"}


class ScreenshotRefused(ValueError):
    """The image is not taken; str(e) says why, as the page shows it."""


@dataclass(frozen=True)
class Image:
    data: bytes
    content_type: str
    width: int
    height: int

    @property
    def extension(self) -> str:
        return ".png" if self.content_type == "image/png" else ".jpg"


def max_bytes() -> int:
    return settings.CEDARS_FEEDBACK_SCREENSHOT_MB * 1024 * 1024


def read(file) -> bytes:
    """The bytes of an uploaded file, refused when it is empty or over the limit (read no further than the limit)."""
    if hasattr(file, "seek"):
        file.seek(0)
    data = file.read(max_bytes() + 1)
    if not data:
        raise ScreenshotRefused("The screenshot is empty. Take it again or choose another file.")
    if len(data) > max_bytes():
        raise ScreenshotRefused(
            f"The screenshot is larger than the {settings.CEDARS_FEEDBACK_SCREENSHOT_MB} MB one may be (see Limits, /limits/). "
            "Take it of a smaller part of the page, or choose a smaller file."
        )
    return data


def check(data: bytes) -> Image:
    """The image, with the text it carried removed; ScreenshotRefused when it is not a PNG or a JPEG, or is too large."""
    if data.startswith(PNG_SIGNATURE):
        image = _png(data)
    elif data.startswith(b"\xff\xd8\xff"):
        image = _jpeg(data)
    else:
        raise ScreenshotRefused("A screenshot must be a PNG or a JPEG image.")
    if not (0 < image.width <= SCREENSHOT_MAX_SIDE and 0 < image.height <= SCREENSHOT_MAX_SIDE) or (
        image.width * image.height > SCREENSHOT_MAX_PIXELS
    ):
        raise ScreenshotRefused(
            f"The screenshot is {image.width:,} by {image.height:,} pixels; it may be at most {SCREENSHOT_MAX_SIDE:,} pixels a side and "
            f"{SCREENSHOT_MAX_PIXELS // 1_000_000} million pixels in all."
        )
    return image


def _broken(kind: str) -> ScreenshotRefused:
    return ScreenshotRefused(f"The screenshot could not be read as a {kind} image. Take it again or choose another file.")


def _png(data: bytes) -> Image:
    out, pos, width, height, ended = [PNG_SIGNATURE], len(PNG_SIGNATURE), 0, 0, False
    while pos + 12 <= len(data):
        (length,) = struct.unpack(">I", data[pos : pos + 4])
        kind = data[pos + 4 : pos + 8]
        end = pos + 12 + length
        if end > len(data):
            raise _broken("PNG")
        if pos == len(PNG_SIGNATURE):
            if kind != b"IHDR" or length < 8:
                raise _broken("PNG")
            width, height = struct.unpack(">II", data[pos + 8 : pos + 16])
        if kind in PNG_KEEP:
            out.append(data[pos:end])
        pos = end
        if kind == b"IEND":
            ended = True
            break
    if not ended or not width:
        raise _broken("PNG")
    return Image(b"".join(out), "image/png", width, height)


# JPEG markers with no length after them; the frame headers (SOFn) that say the image's size.
_STANDALONE = {0x01, *range(0xD0, 0xD8)}
_FRAMES = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def _jpeg(data: bytes) -> Image:
    out, pos, width, height = [b"\xff\xd8"], 2, 0, 0
    while pos < len(data):
        if data[pos] != 0xFF:
            raise _broken("JPEG")
        while pos < len(data) and data[pos] == 0xFF:  # fill bytes
            pos += 1
        if pos >= len(data):
            raise _broken("JPEG")
        marker = data[pos]
        pos += 1
        if marker in _STANDALONE:
            out.append(bytes([0xFF, marker]))
            continue
        if marker == 0xD9:  # the end, with no picture data before it
            raise _broken("JPEG")
        if pos + 2 > len(data):
            raise _broken("JPEG")
        (length,) = struct.unpack(">H", data[pos : pos + 2])
        end = pos + length
        if length < 2 or end > len(data):
            raise _broken("JPEG")
        segment = data[pos:end]
        if marker in _FRAMES and length >= 7:
            height, width = struct.unpack(">HH", segment[3:7])
        if marker == 0xDA:  # start of scan: the picture itself, to the end of the file, kept as it is
            out.append(b"\xff\xda" + data[pos:])
            break
        keep = not (0xE1 <= marker <= 0xEF or marker == 0xFE) or (marker == 0xE2 and segment[2:14] == b"ICC_PROFILE\x00")
        if keep:
            out.append(bytes([0xFF, marker]) + segment)
        pos = end
    else:
        raise _broken("JPEG")
    if not width or not height:
        raise _broken("JPEG")
    return Image(b"".join(out), "image/jpeg", width, height)


def clean_marks(raw, width: int, height: int) -> list[dict]:
    """The marks the browser sent (a JSON list), kept to what the pages list: known kinds and colors, corners inside the image,
    text cut to MARK_TEXT_CHARS. Anything else is dropped rather than refused: the image is what was drawn."""
    try:
        marks = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return []
    if not isinstance(marks, list):
        return []

    def coord(v, most):
        try:
            return max(0, min(int(round(float(v))), most))
        except (TypeError, ValueError, OverflowError):
            return 0

    out = []
    for m in marks[:SCREENSHOT_MAX_MARKS]:
        if not isinstance(m, dict) or m.get("kind") not in MARK_KINDS:
            continue
        mark = {
            "kind": m["kind"],
            "color": m.get("color") if m.get("color") in COLORS else "",
            "x": coord(m.get("x"), width),
            "y": coord(m.get("y"), height),
            "x2": coord(m.get("x2", m.get("x")), width),
            "y2": coord(m.get("y2", m.get("y")), height),
        }
        if m["kind"] == "text":
            text = " ".join(str(m.get("text") or "").split())[:MARK_TEXT_CHARS]
            if not text:
                continue
            mark["text"] = text
        out.append(mark)
    return out


def describe(mark: dict, width: int, height: int) -> str:
    """One mark in words, where it is given as a share of the image's width and height ("Box, red, from 10% across and 5% down
    to 40% across and 20% down")."""

    def at(x, y):
        return f"{round(100 * x / width) if width else 0}% across and {round(100 * y / height) if height else 0}% down"

    what = MARK_KINDS.get(mark.get("kind"), "Mark")
    color = f", {mark['color']}" if mark.get("color") and mark.get("kind") not in ("highlight", "hide") else ""
    if mark.get("kind") == "text":
        return f'Text{color} at {at(mark["x"], mark["y"])}: "{mark.get("text", "")}"'
    if mark.get("kind") == "arrow":
        return f"Arrow{color} from {at(mark['x'], mark['y'])} pointing to {at(mark['x2'], mark['y2'])}"
    if mark.get("kind") == "pen":
        return f"Freehand line{color} around {at(min(mark['x'], mark['x2']), min(mark['y'], mark['y2']))}"
    x1, x2 = sorted((mark["x"], mark["x2"]))
    y1, y2 = sorted((mark["y"], mark["y2"]))
    return f"{what}{color} from {at(x1, y1)} to {at(x2, y2)}"


def keep(feedback_pk: int, image: Image) -> tuple[str, str]:
    """Keep the image in the uploads area; its key and SHA-256."""
    key = f"feedback/{feedback_pk}/screenshot{image.extension}"
    storage.store("uploads").put_bytes(key, image.data)
    return storage.clean_key(key), hashlib.sha256(image.data).hexdigest()


def load(key: str) -> bytes:
    return storage.store("uploads").get_bytes(key)


def remove(feedback_pk: int) -> None:
    """Delete a request's screenshot from storage (its row goes with the request)."""
    storage.store("uploads").delete_prefix(f"feedback/{feedback_pk}/")
