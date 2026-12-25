"""Judging rendered images against the bot's own regression baselines."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

from PIL import Image, ImageChops

type Box = tuple[int, int, int, int]


def load(data: bytes | Path, kind: str = "PNG") -> Image.Image:
    """Decode every pixel, so that a truncated file fails too."""
    source = data if isinstance(data, Path) else BytesIO(data)
    image = Image.open(source)
    assert image.format == kind, f"a {image.format}, not a {kind}"
    image.load()
    return image


def difference(left: Image.Image, right: Image.Image, box: Box | None = None) -> float:
    """The share of pixels (0 to 1) that differ, optionally within a box."""
    assert left.size[0] == right.size[0], f"widths differ: {left.size}, {right.size}"
    if box is None:
        assert left.size == right.size, f"sizes differ: {left.size}, {right.size}"
        box = (0, 0, *left.size)
    a, b = (image.convert("RGB").crop(box) for image in (left, right))
    red, green, blue = ImageChops.difference(a, b).split()
    worst = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    return 1 - worst.histogram()[0] / (worst.width * worst.height)
