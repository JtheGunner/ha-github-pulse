"""The brand images Home Assistant, the README and link previews show."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).parents[1]
BRAND = ROOT / "custom_components/github_pulse/brand"
SOCIAL_PREVIEW = ROOT / "assets/social-preview.png"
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


def test_social_preview_has_the_size_github_recommends() -> None:
    with Image.open(SOCIAL_PREVIEW) as image:
        assert image.size == (1280, 640)
    # GitHub rejects larger uploads.
    assert SOCIAL_PREVIEW.stat().st_size < 1_000_000


def test_social_preview_shows_the_logo_beside_the_title() -> None:
    with Image.open(SOCIAL_PREVIEW) as image:
        preview = image.convert("RGB")
    trunk, branch_node = preview.getpixel((297, 320)), preview.getpixel((369, 265))
    assert trunk == pytest.approx((0xE9, 0xF3, 0xF0), abs=3)
    assert branch_node == pytest.approx((0x8F, 0xD3, 0xC1), abs=3)
    # The title right of the logo is set in the light colour.
    title_colours = preview.crop((540, 240, 1100, 340)).getcolors(maxcolors=100_000)
    assert (0xE9, 0xF3, 0xF0) in [colour for _, colour in title_colours]
