"""A scanned page can hold several ruled tables.

The raster grid search returns the strongest ruling network of the image, so
on a scanned page (one image object) only one table was found and the cells
of the others became loose text (V9 p8, p45, p92; V11 p60, p96). Hiding each
table found and searching again recovers the others, each still subject to
the same container and text-support checks.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from structured_pdf_text.document import TextToken
from structured_pdf_text.geometry import BBox
from structured_pdf_text.tables.visual import detect_remaining_visual_tables, detect_visual_table


def _grid(draw, tokens, x0, y0, widths, rows, height=40, prefix=""):
    xs = [x0]
    for width in widths:
        xs.append(xs[-1] + width)
    ys = [y0 + i * height for i in range(len(rows) + 1)]
    for x in xs:
        draw.line((x, ys[0], x, ys[-1]), fill="black", width=3)
    for y in ys:
        draw.line((xs[0], y, xs[-1], y), fill="black", width=3)
    for r, row in enumerate(rows):
        for c, text in enumerate(row):
            x, y = xs[c] + 10, ys[r] + 14
            draw.text((x, y), text, fill="black")
            tokens.append(TextToken(text, BBox(x, y, x + len(text) * 6, y + 12), [], .99, text,
                                    evidence_id=f"{prefix}r{r}c{c}"))


def _page(width, height):
    bbox = BBox(0, 0, width, height)
    return SimpleNamespace(page_index=0, bbox=bbox, extracted_text="",
                           objects=SimpleNamespace(rotation=0, images=[SimpleNamespace(bbox=bbox)]))


_FIRST = [["Item", "Qtde", "Valor"], ["001", "12", "R$ 9,00"], ["002", "4", "R$ 7,50"], ["003", "8", "R$ 1,20"]]
_SECOND = [["Lote", "Status"], ["A-1", "Pago"], ["A-2", "Aberto"]]


def _two_tables():
    image = Image.new("RGB", (900, 1000), "white")
    draw = ImageDraw.Draw(image)
    tokens: list = []
    _grid(draw, tokens, 60, 80, [260, 200, 260], _FIRST, prefix="a")
    draw.text((60, 400), "Texto corrido entre as duas tabelas da mesma página.", fill="black")
    _grid(draw, tokens, 60, 600, [300, 300], _SECOND, prefix="b")
    return image, tokens


def _texts(table):
    cells = {(cell.row, cell.col): cell.text for cell in table.cells}
    return [[cells[(r, c)] for c in range(table.column_count)] for r in range(table.row_count)]


def test_second_ruled_table_on_the_same_raster_is_found() -> None:
    pytest.importorskip("cv2")
    image, tokens = _two_tables()
    page = _page(*image.size)
    first = detect_visual_table(page, image, tokens=tokens)
    assert first is not None
    others = detect_remaining_visual_tables(page, image, [first], tokens=tokens)
    assert len(others) == 1
    found = sorted([first, *others], key=lambda t: t.page_fragments[0].bbox.y0)
    assert [_texts(t) for t in found] == [_FIRST, _SECOND]


def test_a_single_table_page_gives_no_further_table() -> None:
    pytest.importorskip("cv2")
    image = Image.new("RGB", (900, 1000), "white")
    tokens: list = []
    _grid(ImageDraw.Draw(image), tokens, 60, 80, [260, 200, 260], _FIRST)
    page = _page(*image.size)
    first = detect_visual_table(page, image, tokens=tokens)
    assert first is not None
    assert detect_remaining_visual_tables(page, image, [first], tokens=tokens) == []


def test_without_a_table_found_first_nothing_is_searched() -> None:
    pytest.importorskip("cv2")
    image, tokens = _two_tables()
    assert detect_remaining_visual_tables(_page(*image.size), image, [], tokens=tokens) == []


def test_a_table_in_another_image_is_left_to_the_per_image_search() -> None:
    """V8 p4: each raster table is its own image object; the per-image crop
    search reads it as before. Only tables sharing an image with a table
    already found are this search's concern."""
    pytest.importorskip("cv2")
    image, tokens = _two_tables()
    width, height = image.size
    page = _page(width, height)
    page.objects.images = [SimpleNamespace(bbox=BBox(0, 0, width, 500)), SimpleNamespace(bbox=BBox(0, 500, width, height))]
    first = detect_visual_table(page, image.crop((0, 0, width, 500)).resize((width, 500)), tokens=tokens,
                                image_bbox=BBox(0, 0, width, 500))
    assert first is not None
    assert detect_remaining_visual_tables(page, image, [first], tokens=tokens) == []


# --------------------------------------------------------------------------- uneven illumination


def _shadowed(image: Image.Image, width: int = 260) -> Image.Image:
    """A dark gradient over the left edge, like the "shadow" scans (V4 p160/p168)."""
    import numpy as np

    array = np.asarray(image.convert("L"), dtype=np.float32)
    ramp = np.ones(array.shape[1], dtype=np.float32)
    ramp[:width] = np.linspace(0.30, 1.0, width)
    shaded = np.clip(array * ramp[None, :], 0, 255).astype(np.uint8)
    return Image.fromarray(shaded).convert("RGB")


def test_a_shadow_over_the_first_column_does_not_hide_its_rule() -> None:
    pytest.importorskip("cv2")
    image = Image.new("RGB", (900, 600), "white")
    tokens: list = []
    _grid(ImageDraw.Draw(image), tokens, 60, 80, [260, 260, 260], _FIRST)
    table = detect_visual_table(_page(*image.size), _shadowed(image), tokens=tokens)
    assert table is not None
    assert (table.row_count, table.column_count) == (4, 3)
    assert _texts(table) == _FIRST


def test_an_evenly_lit_raster_keeps_the_grid_found_without_flattening(monkeypatch) -> None:
    """Flattening the illumination is a second look, not a replacement: when it
    finds no richer grid, the grid of the original raster stands (V3 p113,
    V9 p23/p24 lost a row or a column to it; V8 p4 a re-read identifier)."""
    pytest.importorskip("cv2")
    import numpy as np
    import structured_pdf_text.tables.visual as visual

    image = Image.new("RGB", (900, 600), "white")
    _grid(ImageDraw.Draw(image), [], 60, 80, [260, 260, 260], _FIRST)
    original = visual.detect_visual_grid(np.asarray(image))
    poorer = visual.VisualGrid(original.x_edges[:-1], original.y_edges, original.confidence)
    real_best = visual._best_grid
    monkeypatch.setattr(visual, "_best_grid", lambda array: poorer if array.ndim == 2 else real_best(array))
    assert visual.detect_visual_grid(np.asarray(image)).x_edges == original.x_edges


def test_doubled_rules_do_not_make_a_grid_richer() -> None:
    """JPEG ringing reports each rule twice, a few points apart (V4 p165 after
    flattening): ten x edges for three columns. Slots far narrower than the
    widest one are not columns when two grids are compared."""
    import structured_pdf_text.tables.visual as visual

    regular = visual.VisualGrid((6.0, 715.0, 1422.0, 2130.0), (0.0, 100.0, 200.0, 300.0, 400.0), 0.87)
    doubled = visual.VisualGrid((128.0, 156.0, 831.0, 857.0, 878.0, 950.0, 1546.0, 1616.0, 2226.0, 2251.0),
                                (0.0, 150.0, 300.0), 0.99)
    assert visual._robust_cell_count(regular) > visual._robust_cell_count(doubled)
    assert visual._robust_cell_count(regular) == 3 * 4


def test_a_flattened_raster_still_mostly_ink_is_not_searched_for_rules(monkeypatch) -> None:
    """Dense text on a dark JPEG background (V4 p139, no table): dividing by the
    background leaves about 37 % of the pixels below the rule threshold, and the
    morphological search chains glyphs and compression noise into 51 "rules"
    (a 25 x 26 grid, an invented table of paragraph fragments, five times the
    page time). A raster whose flattening does not separate rules from the
    field is not looked at a second time; the original reading stands."""
    pytest.importorskip("cv2")
    import numpy as np
    import structured_pdf_text.tables.visual as visual

    rng = np.random.default_rng(7)
    page = np.full((300, 400), 182, dtype=np.uint8)
    page[rng.random(page.shape) < 0.40] = 20
    image = np.stack([page] * 3, axis=-1)
    fake = visual.VisualGrid((10.0, 200.0, 390.0), (10.0, 150.0, 290.0), 0.9)
    searched: list = []

    def best_grid(array):
        searched.append(array.ndim)
        return fake if array.ndim == 2 else None

    monkeypatch.setattr(visual, "_best_grid", best_grid)
    assert visual.detect_visual_grid(image) is None
    assert searched == [3]


def test_a_shadowed_raster_is_still_searched_after_flattening(monkeypatch) -> None:
    """The density guard leaves the shadow case alone: a ruled table under a
    dark gradient flattens to a mostly white field and its grid is kept."""
    pytest.importorskip("cv2")
    import numpy as np
    import structured_pdf_text.tables.visual as visual

    image = Image.new("RGB", (900, 600), "white")
    _grid(ImageDraw.Draw(image), [], 60, 80, [260, 260, 260], _FIRST)
    shadowed = np.asarray(_shadowed(image))
    fake = visual.VisualGrid((60.0, 320.0, 580.0, 840.0), (80.0, 120.0, 160.0, 200.0, 240.0), 0.9)
    monkeypatch.setattr(visual, "_best_grid", lambda array: fake if array.ndim == 2 else None)
    assert visual.detect_visual_grid(shadowed) is fake


def test_an_evenly_lit_raster_is_searched_for_rules_once(monkeypatch) -> None:
    """The flattened second look exists for uneven lighting. On an evenly lit
    raster the background is one gray level and flattening cannot reveal a
    rule; running the whole grid search again there cost every scanned page
    of the run (+18 % to +90 % extraction time, RUN 016) for nothing."""
    pytest.importorskip("cv2")
    import numpy as np
    import structured_pdf_text.tables.visual as visual

    image = Image.new("RGB", (900, 600), "white")
    _grid(ImageDraw.Draw(image), [], 60, 80, [260, 260, 260], _FIRST)
    calls: list = []
    real_best = visual._best_grid

    def counting(array):
        calls.append(np.asarray(array).ndim)
        return real_best(array)

    monkeypatch.setattr(visual, "_best_grid", counting)
    grid = visual.detect_visual_grid(np.asarray(image))
    assert grid is not None and (len(grid.x_edges), len(grid.y_edges)) == (4, 5)
    assert calls == [3]


def test_a_shadowed_raster_is_searched_a_second_time(monkeypatch) -> None:
    pytest.importorskip("cv2")
    import numpy as np
    import structured_pdf_text.tables.visual as visual

    image = Image.new("RGB", (900, 600), "white")
    _grid(ImageDraw.Draw(image), [], 60, 80, [260, 260, 260], _FIRST)
    calls: list = []
    monkeypatch.setattr(visual, "_best_grid", lambda array: calls.append(np.asarray(array).ndim))
    visual.detect_visual_grid(np.asarray(_shadowed(image)))
    assert calls == [3, 2]
