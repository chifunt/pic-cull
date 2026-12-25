"""
Synthetic, disposable test images for PicCull.

Every image produced here is a plain-colored geometric shape generated on
the fly inside a caller-supplied temporary directory. Nothing here reads,
copies or references real user photos.
"""

import os
import struct
import zlib

from PIL import Image, ImageDraw

SHAPES = [
    ("red", (220, 50, 50), "circle"),
    ("green", (40, 170, 80), "square"),
    ("blue", (50, 90, 210), "triangle"),
    ("orange", (240, 150, 30), "diamond"),
    ("purple", (140, 60, 190), "circle"),
    ("teal", (30, 160, 160), "square"),
]


def draw_shape(color, shape, size=(320, 240), background=(245, 245, 245)):
    """Return a PIL image with one plain-colored shape on a flat background."""
    width, height = size
    img = Image.new("RGB", size, background)
    draw = ImageDraw.Draw(img)
    cx, cy = width // 2, height // 2
    r = min(width, height) // 3
    if shape == "circle":
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=color)
    elif shape == "square":
        draw.rectangle((cx - r, cy - r, cx + r, cy + r), fill=color)
    elif shape == "triangle":
        draw.polygon([(cx, cy - r), (cx - r, cy + r), (cx + r, cy + r)], fill=color)
    else:
        draw.polygon([(cx, cy - r), (cx + r, cy), (cx, cy + r), (cx - r, cy)], fill=color)
    return img


def make_set(directory, count=4, ext="png", size=(320, 240)):
    """Write `count` numbered shape images into `directory`; return paths."""
    os.makedirs(directory, exist_ok=True)
    paths = []
    for i in range(count):
        name, color, shape = SHAPES[i % len(SHAPES)]
        path = os.path.join(directory, f"{i + 1:02d}_{name}_{shape}.{ext}")
        draw_shape(color, shape, size).save(path)
        paths.append(path)
    return paths


def write_not_an_image(path):
    """A file with an image extension whose content is not an image."""
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("synthetic text, not an image\n")
    return path


def write_truncated_png(path, size=(320, 240)):
    """A PNG whose header is valid but whose pixel data is cut short."""
    draw_shape((200, 0, 0), "square", size).save(path)
    with open(path, "rb") as fh:
        data = fh.read()
    with open(path, "wb") as fh:
        fh.write(data[: len(data) // 2])
    return path


def write_huge_header_png(path, width=40000, height=40000):
    """
    A tiny file that declares enormous dimensions (1.6 gigapixels).

    Pillow refuses to open it (decompression-bomb guard) without allocating
    anything, so it exercises the "huge image" path cheaply.
    """
    def chunk(kind, payload):
        body = kind + payload
        return struct.pack(">I", len(payload)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00" * 16)
    with open(path, "wb") as fh:
        fh.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b""))
    return path


def write_rotated_jpeg(path, size=(320, 160)):
    """A landscape JPEG stored with EXIF orientation 6 (display rotated 90°)."""
    img = draw_shape((50, 90, 210), "triangle", size)
    exif = Image.Exif()
    exif[0x0112] = 6
    img.save(path, exif=exif.tobytes())
    return path
