"""TDD tests for Ciclo B: shading-based table detection.

Tests for detect_shading_bands() in tables/shading.py and
_detect_from_shading() integration in detector.py.
These are pure unit tests with mock PathEvidence objects.
No real PDF is required.
"""
from __future__ import annotations

import pytest

from structured_pdf_text.document import (
    AnnotationEvidence,
    NativeObjectEvidence,
    NativePageEvidence,
    PathEvidence,
    StructureTreeEvidence,
)
from structured_pdf_text.geometry import BBox
from structured_pdf_text.tables.shading import (
    ShadingBand,
    ShadingEvidence,
    detect_shading_bands,
)
from structured_pdf_text.tables.detector import _detect_from_shading


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _band_path(
    x0: float, y0: float, x1: float, y1: float,
    r: int, g: int, b: int, a: int = 255,
    page_index: int = 0,
    obj_index: int = 0,
) -> PathEvidence:
    """Build a filled PathEvidence rectangle simulating one shading band."""
    return PathEvidence(
        page_index=page_index,
        object_index=obj_index,
        bbox=BBox(x0, y0, x1, y1),
        fill_color=(r, g, b, a),
        is_filled=True,
    )


PAGE_W = 595.0
PAGE_H = 842.0


# ---------------------------------------------------------------------------
# test helpers
# ---------------------------------------------------------------------------

class TestShadingBand:
    def test_dataclass_fields(self):
        band = ShadingBand(y0=10.0, y1=25.0, color=(200, 200, 200, 255))
        assert band.y0 == 10.0
        assert band.y1 == 25.0
        assert band.color == (200, 200, 200, 255)


class TestShadingEvidence:
    def test_dataclass_fields(self):
        b1 = ShadingBand(y0=10.0, y1=25.0, color=(200, 200, 200, 255))
        b2 = ShadingBand(y0=25.0, y1=40.0, color=(255, 255, 255, 255))
        evidence = ShadingEvidence(
            bands=[b1, b2],
            x0=50.0,
            x1=545.0,
            color_a=(200, 200, 200, 255),
            color_b=(255, 255, 255, 255),
        )
        assert len(evidence.bands) == 2
        assert evidence.x0 == 50.0
        assert evidence.x1 == 545.0


# ---------------------------------------------------------------------------
# detect_shading_bands: empty / trivial cases
# ---------------------------------------------------------------------------

class TestDetectShadingBandsEmpty:
    def test_no_paths_returns_none(self):
        assert detect_shading_bands([], PAGE_W, PAGE_H) is None

    def test_unfilled_paths_ignored(self):
        paths = [
            PathEvidence(0, 0, BBox(50, 100, 545, 120), is_filled=False),
            PathEvidence(0, 1, BBox(50, 120, 545, 140), is_filled=False),
            PathEvidence(0, 2, BBox(50, 140, 545, 160), is_filled=False),
        ]
        assert detect_shading_bands(paths, PAGE_W, PAGE_H) is None

    def test_transparent_fills_ignored(self):
        """Alpha=0 means fully transparent — not a visible shading."""
        paths = [
            _band_path(50, 100, 545, 120, 200, 200, 200, a=0, obj_index=0),
            _band_path(50, 120, 545, 140, 255, 255, 255, a=0, obj_index=1),
            _band_path(50, 140, 545, 160, 200, 200, 200, a=0, obj_index=2),
        ]
        assert detect_shading_bands(paths, PAGE_W, PAGE_H) is None

    def test_too_few_bands_returns_none(self):
        """Need ≥ 3 alternating bands; 2 is not enough."""
        paths = [
            _band_path(50, 100, 545, 120, 200, 200, 200, obj_index=0),
            _band_path(50, 120, 545, 140, 255, 255, 255, obj_index=1),
        ]
        assert detect_shading_bands(paths, PAGE_W, PAGE_H) is None

    def test_narrow_paths_ignored(self):
        """Bands narrower than 25% page width are decorations, not table rows."""
        narrow_w = PAGE_W * 0.20  # 20% < 25% threshold
        paths = [
            _band_path(50, 100, 50 + narrow_w, 120, 200, 200, 200, obj_index=0),
            _band_path(50, 120, 50 + narrow_w, 140, 255, 255, 255, obj_index=1),
            _band_path(50, 140, 50 + narrow_w, 160, 200, 200, 200, obj_index=2),
        ]
        assert detect_shading_bands(paths, PAGE_W, PAGE_H) is None

    def test_square_paths_ignored(self):
        """Aspect ratio width/height < 3.0 means squares/icons, not bands."""
        # 50x50 square → aspect 1.0
        paths = [
            _band_path(50, 100, 100, 150, 200, 200, 200, obj_index=0),
            _band_path(50, 150, 100, 200, 255, 255, 255, obj_index=1),
            _band_path(50, 200, 100, 250, 200, 200, 200, obj_index=2),
        ]
        assert detect_shading_bands(paths, PAGE_W, PAGE_H) is None

    def test_small_area_paths_ignored(self):
        """Paths covering < 1% of page area are decorations."""
        # 1% page area = 0.01 * 595 * 842 ≈ 5010 pt²
        # This path: 200 * 10 = 2000 pt² → too small
        paths = [
            _band_path(50, 100, 250, 110, 200, 200, 200, obj_index=0),
            _band_path(50, 110, 250, 120, 255, 255, 255, obj_index=1),
            _band_path(50, 120, 250, 130, 200, 200, 200, obj_index=2),
        ]
        assert detect_shading_bands(paths, PAGE_W, PAGE_H) is None

    def test_non_alternating_colors_returns_none(self):
        """3 bands of same color is not alternating."""
        paths = [
            _band_path(50, 100, 545, 125, 200, 200, 200, obj_index=0),
            _band_path(50, 125, 545, 150, 200, 200, 200, obj_index=1),
            _band_path(50, 150, 545, 175, 200, 200, 200, obj_index=2),
        ]
        assert detect_shading_bands(paths, PAGE_W, PAGE_H) is None

    def test_three_distinct_colors_returns_none(self):
        """More than 2 distinct colors is not a simple zebra pattern."""
        paths = [
            _band_path(50, 100, 545, 125, 200, 200, 200, obj_index=0),
            _band_path(50, 125, 545, 150, 255, 255, 255, obj_index=1),
            _band_path(50, 150, 545, 175, 100, 100, 100, obj_index=2),
        ]
        assert detect_shading_bands(paths, PAGE_W, PAGE_H) is None


# ---------------------------------------------------------------------------
# detect_shading_bands: success cases
# ---------------------------------------------------------------------------

class TestDetectShadingBandsSuccess:
    def test_three_alternating_bands(self):
        """Minimal valid case: 3 bands, 2 alternating colors."""
        paths = [
            _band_path(50, 100, 545, 125, 200, 200, 200, obj_index=0),
            _band_path(50, 125, 545, 150, 255, 255, 255, obj_index=1),
            _band_path(50, 150, 545, 175, 200, 200, 200, obj_index=2),
        ]
        result = detect_shading_bands(paths, PAGE_W, PAGE_H)
        assert result is not None
        assert isinstance(result, ShadingEvidence)
        assert len(result.bands) == 3

    def test_five_alternating_bands(self):
        """5 bands: 3 gray + 2 white."""
        gray = (200, 200, 200, 255)
        white = (255, 255, 255, 255)
        y = 100.0
        height = 20.0
        paths = []
        colors = [gray, white, gray, white, gray]
        for i, color in enumerate(colors):
            paths.append(_band_path(50, y, 545, y + height, *color, obj_index=i))
            y += height
        result = detect_shading_bands(paths, PAGE_W, PAGE_H)
        assert result is not None
        assert len(result.bands) == 5

    def test_bands_sorted_by_y(self):
        """Bands should be ordered top→bottom (y0 ascending)."""
        paths = [
            _band_path(50, 150, 545, 175, 200, 200, 200, obj_index=2),  # bottom
            _band_path(50, 100, 545, 125, 200, 200, 200, obj_index=0),  # top
            _band_path(50, 125, 545, 150, 255, 255, 255, obj_index=1),  # middle
        ]
        result = detect_shading_bands(paths, PAGE_W, PAGE_H)
        assert result is not None
        y_positions = [b.y0 for b in result.bands]
        assert y_positions == sorted(y_positions)

    def test_x_extent_matches_bands(self):
        """x0 and x1 of evidence should cover the band extent."""
        paths = [
            _band_path(50, 100, 545, 125, 200, 200, 200, obj_index=0),
            _band_path(50, 125, 545, 150, 255, 255, 255, obj_index=1),
            _band_path(50, 150, 545, 175, 200, 200, 200, obj_index=2),
        ]
        result = detect_shading_bands(paths, PAGE_W, PAGE_H)
        assert result is not None
        assert result.x0 == pytest.approx(50.0, abs=1.0)
        assert result.x1 == pytest.approx(545.0, abs=1.0)

    def test_color_a_and_b_identified(self):
        """color_a and color_b should correspond to the two alternating colors."""
        gray = (200, 200, 200, 255)
        white = (255, 255, 255, 255)
        paths = [
            _band_path(50, 100, 545, 125, *gray, obj_index=0),
            _band_path(50, 125, 545, 150, *white, obj_index=1),
            _band_path(50, 150, 545, 175, *gray, obj_index=2),
        ]
        result = detect_shading_bands(paths, PAGE_W, PAGE_H)
        assert result is not None
        both = {result.color_a, result.color_b}
        assert gray in both
        assert white in both

    def test_color_tolerance_allows_slight_variation(self):
        """Colors with small delta (< 30) are treated as the same color."""
        # gray1 = (200, 200, 200) and gray2 = (202, 198, 201) — delta sum = 4 < 30
        gray1 = (200, 200, 200, 255)
        gray2 = (202, 198, 201, 255)
        white = (255, 255, 255, 255)
        paths = [
            _band_path(50, 100, 545, 125, *gray1, obj_index=0),
            _band_path(50, 125, 545, 150, *white, obj_index=1),
            _band_path(50, 150, 545, 175, *gray2, obj_index=2),
        ]
        result = detect_shading_bands(paths, PAGE_W, PAGE_H)
        assert result is not None, "Slight color variation should still be treated as alternating"

    def test_non_white_alternating_colors(self):
        """Blue and light-blue stripes — not white/gray."""
        blue = (100, 149, 237, 255)  # cornflower
        light = (173, 216, 230, 255)  # light blue
        paths = [
            _band_path(50, 100, 545, 125, *blue, obj_index=0),
            _band_path(50, 125, 545, 150, *light, obj_index=1),
            _band_path(50, 150, 545, 175, *blue, obj_index=2),
        ]
        result = detect_shading_bands(paths, PAGE_W, PAGE_H)
        assert result is not None

    def test_bands_in_header_footer_zone_filtered(self):
        """Bands in top/bottom 5% of page should be ignored (header/footer area)."""
        # y < 0.05 * 842 = 42.1 pt — header zone
        paths_header = [
            _band_path(50, 10, 545, 20, 200, 200, 200, obj_index=0),
            _band_path(50, 20, 545, 30, 255, 255, 255, obj_index=1),
            _band_path(50, 30, 545, 40, 200, 200, 200, obj_index=2),
        ]
        result = detect_shading_bands(paths_header, PAGE_W, PAGE_H)
        assert result is None, "Bands in top 5% of page should be filtered out"

    def test_mixed_valid_and_header_bands(self):
        """Content-area bands are detected even when header bands exist."""
        gray = (200, 200, 200, 255)
        white = (255, 255, 255, 255)
        # Header band (y < 42)
        header_path = _band_path(50, 5, 545, 20, *gray, obj_index=99)
        # Content bands
        content_paths = [
            _band_path(50, 200, 545, 225, *gray, obj_index=0),
            _band_path(50, 225, 545, 250, *white, obj_index=1),
            _band_path(50, 250, 545, 275, *gray, obj_index=2),
        ]
        result = detect_shading_bands(content_paths + [header_path], PAGE_W, PAGE_H)
        assert result is not None
        # All returned bands should be in the content area
        for band in result.bands:
            assert band.y0 >= PAGE_H * 0.05, f"Band at y0={band.y0} is in header zone"


# ---------------------------------------------------------------------------
# detect_shading_bands: edge cases
# ---------------------------------------------------------------------------

class TestDetectShadingBandsEdgeCases:
    def test_null_bbox_paths_ignored(self):
        """PathEvidence with bbox=None should be safely skipped."""
        gray = (200, 200, 200, 255)
        white = (255, 255, 255, 255)
        paths = [
            PathEvidence(0, 99, None, fill_color=gray, is_filled=True),  # None bbox
            _band_path(50, 100, 545, 125, *gray, obj_index=0),
            _band_path(50, 125, 545, 150, *white, obj_index=1),
            _band_path(50, 150, 545, 175, *gray, obj_index=2),
        ]
        result = detect_shading_bands(paths, PAGE_W, PAGE_H)
        assert result is not None

    def test_overlapping_paths_merged_into_one_band(self):
        """Two paths at same y should merge into one band, not be counted twice."""
        gray = (200, 200, 200, 255)
        white = (255, 255, 255, 255)
        # Row 1 is split into two overlapping paths (same y band)
        paths = [
            _band_path(50, 100, 300, 125, *gray, obj_index=0),
            _band_path(295, 100, 545, 125, *gray, obj_index=1),  # overlaps first
            _band_path(50, 125, 545, 150, *white, obj_index=2),
            _band_path(50, 150, 545, 175, *gray, obj_index=3),
        ]
        result = detect_shading_bands(paths, PAGE_W, PAGE_H)
        assert result is not None
        # Should merge the two gray paths into one band
        assert len(result.bands) == 3, f"Expected 3 merged bands, got {len(result.bands)}"

    def test_page_full_background_not_detected(self):
        """A single full-page background fill does not pass the ≥3 alternating test."""
        paths = [
            _band_path(0, 0, PAGE_W, PAGE_H, 240, 240, 240, obj_index=0),
        ]
        assert detect_shading_bands(paths, PAGE_W, PAGE_H) is None


# ---------------------------------------------------------------------------
# _detect_from_shading integration tests
# ---------------------------------------------------------------------------

def _make_page(paths: list[PathEvidence]) -> NativePageEvidence:
    """Build a minimal NativePageEvidence with the given path objects."""
    page_bbox = BBox(0, 0, PAGE_W, PAGE_H)
    objects = NativeObjectEvidence(
        images=(),
        paths=tuple(paths),
        annotations=(),
        structure_tree=StructureTreeEvidence(available=False),
        page_bbox=page_bbox,
        crop_bbox=page_bbox,
        rotation=0,
    )
    return NativePageEvidence(
        page_index=0,
        bbox=page_bbox,
        characters=(),
        objects=objects,
        extracted_text="",
    )


def _make_shading_evidence(n_bands: int = 3) -> ShadingEvidence:
    gray = (200, 200, 200, 255)
    white = (255, 255, 255, 255)
    bands = []
    y = 100.0
    for i in range(n_bands):
        color = gray if i % 2 == 0 else white
        bands.append(ShadingBand(y0=y, y1=y + 20.0, color=color))
        y += 20.0
    return ShadingEvidence(
        bands=bands,
        x0=50.0,
        x1=545.0,
        color_a=gray,
        color_b=white,
    )


class TestDetectFromShading:
    def test_no_regions_returns_none(self):
        """With no regions (no native lines), _detect_from_shading returns None."""
        page = _make_page([])
        shading = _make_shading_evidence()
        result = _detect_from_shading(page, shading, [], [])
        assert result is None

    def test_too_few_lines_returns_none(self):
        """With fewer than 3 lines in the shading area, detection returns None."""
        from structured_pdf_text.document import (
            LayoutRegion,
            RegionDecision,
            RegionKind,
            RegionQuality,
            TextLine,
            WritingDirection,
        )
        page = _make_page([])
        shading = _make_shading_evidence()

        def _line(y0: float) -> TextLine:
            return TextLine(
                tokens=[],
                bbox=BBox(50, y0, 545, y0 + 15),
                baseline=None,
                direction=WritingDirection.LEFT_TO_RIGHT,
                native_order_min=None,
                native_order_max=None,
            )

        region = LayoutRegion(
            region_id="r1",
            kind=RegionKind.TEXT,
            bbox=BBox(50, 100, 545, 160),
            layout_confidence=1.0,
            native_lines=[_line(100.0), _line(120.0)],  # only 2 lines
            ocr_tokens=[],
            quality=RegionQuality(decision=RegionDecision.KEEP_NATIVE),
        )
        result = _detect_from_shading(page, shading, [region], [])
        assert result is None

    def test_shading_area_covered_by_existing_table_returns_none(self):
        """If an existing table already covers the shading area, skip detection."""
        from structured_pdf_text.document import (
            StructuredTable,
            TableFragment,
            TableMethod,
        )
        page = _make_page([])
        shading = _make_shading_evidence()
        existing_table = StructuredTable(
            table_id="existing",
            page_fragments=[
                TableFragment(
                    page_index=0,
                    bbox=BBox(40, 90, 560, 180),  # covers shading area
                    row_start=0,
                    row_end=2,
                )
            ],
            cells=[],
            column_count=2,
            row_count=3,
            confidence=0.8,
            method=TableMethod.STRICT_GRID,
        )
        result = _detect_from_shading(page, shading, [], [existing_table])
        assert result is None
