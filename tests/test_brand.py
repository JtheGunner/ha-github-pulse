"""The brand images Home Assistant and the README show."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

BRAND = Path(__file__).parents[1] / "custom_components/github_pulse/brand"
IMAGES = [("icon.png", 256), ("icon@2x.png", 512)]
# Points on the 256-unit canvas of assets/logo.svg and the colour found there.
DESIGN_POINTS = {
    "trunk": ((96, 128), (0xE9, 0xF3, 0xF0)),
    "branch node ring": ((160, 79), (0x8F, 0xD3, 0xC1)),
    "trunk node centre": ((96, 64), (0x0D, 0x1A, 0x1D)),
    "contribution cell": ((224, 160), (0x2B, 0x53, 0x58)),
}


def _load(name: str) -> Image.Image:
    with Image.open(BRAND / name) as image:
        return image.convert("RGBA")


@pytest.mark.parametrize(("name", "size"), IMAGES)
def test_brand_image_has_the_expected_size(name: str, size: int) -> None:
    assert _load(name).size == (size, size)


@pytest.mark.parametrize(("name", "size"), IMAGES)
def test_brand_image_has_transparent_rounded_corners(name: str, size: int) -> None:
    image = _load(name)
    for corner in [(0, 0), (size - 1, 0), (0, size - 1), (size - 1, size - 1)]:
        assert image.getpixel(corner)[3] == 0


@pytest.mark.parametrize(("name", "size"), IMAGES)
@pytest.mark.parametrize("part", DESIGN_POINTS)
def test_brand_image_shows_the_logo_design(name: str, size: int, part: str) -> None:
    (x, y), colour = DESIGN_POINTS[part]
    scale = size // 256
    pixel = _load(name).getpixel((x * scale, y * scale))
    assert pixel == pytest.approx((*colour, 255), abs=3)
