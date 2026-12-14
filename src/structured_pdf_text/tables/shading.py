"""Shading-based table row detection (Ciclo B).

Detects tables whose rows are indicated by alternating background fill colors
(zebra striping) rather than visible borders. Operates purely on PathEvidence
objects that carry fill_color information extracted from PDF path objects.

This module does NOT perform text extraction or column detection — it only
returns the row boundary evidence (ShadingEvidence). Integration with the
table grid and text extraction happens in detector.py (Tier 1.5).
"""
from __future__ import annotations

from dataclasses import dataclass

from structured_pdf_text.document import PathEvidence


# Minimum number of alternating bands to confirm a shading table.
_MIN_BANDS = 3

# Band must cover at least this fraction of the page width.
_MIN_WIDTH_RATIO = 0.25

# Band width/height aspect ratio must exceed this (bands are wide, not square).
_MIN_ASPECT = 3.0

# Band area must exceed this fraction of total page area.
_MIN_AREA_RATIO = 0.01

# Two colors are considered "the same" when their RGB delta sum is < this.
_COLOR_TOLERANCE = 30

# Bands within this many points of each other in Y are merged.
_Y_MERGE_TOLERANCE = 2.0

# Fraction of page height defining the header/footer exclusion zone.
_EDGE_ZONE = 0.05


@dataclass
class ShadingBand:
    """One detected shading band (a filled horizontal stripe)."""

    y0: float
    y1: float
    color: tuple[int, int, int, int]


@dataclass
class ShadingEvidence:
    """Evidence for a shading-based table detected on a page."""

    bands: list[ShadingBand]
    x0: float
    x1: float
    color_a: tuple[int, int, int, int]
    color_b: tuple[int, int, int, int]


def _colors_similar(c1: tuple[int, int, int, int], c2: tuple[int, int, int, int]) -> bool:
    return abs(c1[0] - c2[0]) + abs(c1[1] - c2[1]) + abs(c1[2] - c2[2]) < _COLOR_TOLERANCE


def detect_shading_bands(
    paths: list[PathEvidence],
    page_width: float,
    page_height: float,
) -> ShadingEvidence | None:
    """Detect alternating-color shading bands from filled path objects.

    Returns a :class:`ShadingEvidence` when at least ``_MIN_BANDS`` bands with
    exactly two alternating fill colors are found in the content area of the
    page, or ``None`` when no such pattern is detected.

    The caller (detector.py Tier 1.5) uses the returned row boundaries to build
    the table grid together with text-track column detection.
    """
    page_area = page_width * page_height
    min_area = page_area * _MIN_AREA_RATIO
    min_width = page_width * _MIN_WIDTH_RATIO
    # Vertical bounds of the content area (exclude top/bottom 5%).
    y_content_top = page_height * _EDGE_ZONE
    y_content_bottom = page_height * (1.0 - _EDGE_ZONE)

    # Collect candidate filled bands from path objects.
    candidates: list[tuple[float, float, float, float, tuple[int, int, int, int]]] = []
    for path in paths:
        if not path.is_filled:
            continue
        if path.fill_color is None:
            continue
        if path.fill_color[3] == 0:  # fully transparent
            continue
        bbox = path.bbox
        if bbox is None:
            continue
        if bbox.area < min_area:
            continue
        if bbox.width < min_width:
            continue
        if bbox.width == 0 or bbox.height == 0:
            continue
        if bbox.width / bbox.height < _MIN_ASPECT:
            continue
        # Exclude header/footer zones.
        if bbox.y1 <= y_content_top or bbox.y0 >= y_content_bottom:
            continue
        candidates.append((bbox.x0, bbox.y0, bbox.x1, bbox.y1, path.fill_color))

    if not candidates:
        return None

    # Sort by y0 to group vertically overlapping paths.
    candidates.sort(key=lambda c: c[1])

    # Merge overlapping/adjacent bands (same y strip within tolerance).
    merged: list[ShadingBand] = []
    for x0, y0, x1, y1, color in candidates:
        if merged and abs(y0 - merged[-1].y1) <= _Y_MERGE_TOLERANCE and _colors_similar(color, merged[-1].color):
            last = merged[-1]
            merged[-1] = ShadingBand(
                y0=min(last.y0, y0),
                y1=max(last.y1, y1),
                color=last.color,
            )
        elif merged and y0 < merged[-1].y1 and _colors_similar(color, merged[-1].color):
            last = merged[-1]
            merged[-1] = ShadingBand(
                y0=min(last.y0, y0),
                y1=max(last.y1, y1),
                color=last.color,
            )
        else:
            merged.append(ShadingBand(y0=y0, y1=y1, color=color))

    if len(merged) < _MIN_BANDS:
        return None

    # Identify at most 2 distinct colors in the bands.
    distinct_colors: list[tuple[int, int, int, int]] = []
    color_map: dict[int, int] = {}  # band index → canonical color index
    for i, band in enumerate(merged):
        assigned = False
        for j, known in enumerate(distinct_colors):
            if _colors_similar(band.color, known):
                color_map[i] = j
                assigned = True
                break
        if not assigned:
            if len(distinct_colors) >= 2:
                # More than 2 distinct colors — not a simple zebra pattern.
                return None
            color_map[i] = len(distinct_colors)
            distinct_colors.append(band.color)

    if len(distinct_colors) != 2:
        return None

    # Verify strict alternation (no two consecutive bands of the same color).
    for i in range(1, len(merged)):
        if color_map[i] == color_map[i - 1]:
            return None

    # Gather x-extent across all merged bands.
    # (candidates holds the original x0/x1 before merging)
    x0_all = min(c[0] for c in candidates)
    x1_all = max(c[2] for c in candidates)

    return ShadingEvidence(
        bands=merged,
        x0=x0_all,
        x1=x1_all,
        color_a=distinct_colors[0],
        color_b=distinct_colors[1],
    )
