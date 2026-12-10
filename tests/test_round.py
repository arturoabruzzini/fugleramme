"""The round page: birds inside the inscribed circle on a transparent sheet, for
round screens such as a watch tile, which lay it over their own background."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from fugleramme.render.collage import render_collage


@pytest.fixture
def entries(tmp_path) -> list[tuple[str, Path]]:
    plates = []
    for n in range(8):
        art = tmp_path / f"bird{n}.png"
        Image.new("RGBA", (200 - 10 * n, 150), (40, 40, 40, 255)).save(art)
        plates.append((f"Genus species{n}", art))
    return plates


def _outside(size: int) -> np.ndarray:
    yy, xx = np.mgrid[0:size, 0:size]
    return np.hypot(xx + 0.5 - size / 2, yy + 0.5 - size / 2) > size / 2


@pytest.mark.parametrize("layout", ["spiral", "voids"])
def test_round_page_is_transparent_outside_the_circle(entries, layout):
    img = render_collage(entries, (400, 400), layout=layout, round_=True)
    assert img.mode == "RGBA" and img.size == (400, 400)
    alpha = np.asarray(img)[:, :, 3]
    assert alpha[_outside(400)].max() == 0
    assert alpha.max() == 255  # birds were drawn


def test_round_page_with_no_birds_is_fully_transparent():
    img = render_collage([], (400, 400), round_=True)
    assert img.mode == "RGBA"
    assert np.asarray(img)[:, :, 3].max() == 0


def test_a_square_page_is_unchanged_by_the_round_option_being_off(entries):
    assert render_collage(entries, (400, 300), show_names=False).mode == "RGB"


@pytest.mark.parametrize("layout", ["spiral", "voids"])
def test_a_round_page_centres_its_birds(entries, layout):
    """A watch face is symmetric, so a cluster off to one side reads as a mistake."""
    alpha = np.asarray(render_collage(entries[:4], (400, 400), layout=layout, round_=True))[:, :, 3]
    ys, xs = np.nonzero(alpha)
    assert abs((xs.min() + xs.max()) / 2 - 200) <= 12
    assert abs((ys.min() + ys.max()) / 2 - 200) <= 12
