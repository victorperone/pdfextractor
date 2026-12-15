"""Ruled and borderless table detection — Level 2: grid reconstruction.

Responsibility
--------------
Given a search region (a ``TableGeometryCandidate`` bbox or the full page bbox),
reconstruct the logical cell grid: cluster horizontal and vertical edges, assess
coherence, handle partial separators, assign tokens to cells, and produce a
``StructuredTable``.

This module operates inside a *known search window*. It does NOT perform
connected-component analysis of path segments across the whole page — that is
the role of ``tables/geometry.py``.

Division of labour
------------------
``tables/geometry.py``
    Connected-component analysis → candidate bounding boxes (Level 1).
    Used by ``layout/engine.py`` to label TABLE regions before detection.

``tables/detector.py``  (this file)
    Grid reconstruction inside a region or full page (Level 2).
    Three tiers, attempted in order:

    1. ``_detect_strict_grid`` — full H/V grid with coherence score ≥ 0.65.
       Deliberately uses its own edge-level logic (independent from
       geometry.py) so it can accept tables where vertical separators are
       partial or absent for some rows. Merging with geometry.py's stricter
       H+V requirement would reduce recall for these cases.

    2. ``detect_relaxed_table`` — fallback when strict coherence fails.

    3. ``detect_borderless_table`` — alignment-track detection for tables
       with no path-based borders at all.

When to integrate
-----------------
See ``tables/geometry.py`` docstring. Shared segment APIs should be considered
only after real-document validation confirms the two levels are fully redundant.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from statistics import median

from structured_pdf_text.document import (
    LayoutRegion,
    NativePageEvidence,
    RegionDecision,
    RegionKind,
    RegionQuality,
    StructuredTable,
    StructureTreeEvidence,
    TableCell,
    TableFragment,
    TableMethod,
    TextLine,
    WritingDirection,
)
from structured_pdf_text.geometry import BBox
from structured_pdf_text.tables.headers import infer_header_rows
from structured_pdf_text.tables.text_join import (
    join_native_cell_tokens,
    join_table_tokens,
    recover_cell_text,
)
from structured_pdf_text.tables.cells import tokens_in_cell
from structured_pdf_text.tables.relaxed import detect_relaxed_table
from structured_pdf_text.tables.shading import ShadingEvidence, detect_shading_bands
from structured_pdf_text.tables.text_tracks import complete_borderless_cells, detect_borderless_table


@dataclass(frozen=True, slots=True)
class _Grid:
    x_edges: tuple[float, ...]
    y_edges: tuple[float, ...]
    bbox: BBox
    coherence: float
    rectangular_cells: tuple[tuple[int, int, int, int], ...] = ()


def _group_short_regions(
    regions: list[LayoutRegion],
    *,
    max_lines: int = 2,
    y_gap_threshold: float = 20.0,
    x_overlap_min_fraction: float = 0.3,
) -> list[list[LayoutRegion]]:
    """Group adjacent short regions into composite candidates for borderless detection.

    Tesseract assigns each table row its own paragraph block, so each row becomes
    a separate LayoutRegion with 1–2 native_lines. The ``_candidates()`` function
    in text_tracks requires ≥ 3 lines and returns [] for each individual region.
    By merging y-adjacent, x-overlapping short regions, we reconstruct the logical
    table block so that _candidates() can see the full row sequence.
    """
    short = [r for r in regions if len(r.native_lines) <= max_lines]
    if len(short) < 2:
        return []
    short = sorted(short, key=lambda r: (r.bbox.y0, r.bbox.x0))
    groups: list[list[LayoutRegion]] = []
    current: list[LayoutRegion] = [short[0]]
    for region in short[1:]:
        prev = current[-1]
        y_gap = region.bbox.y0 - prev.bbox.y1
        overlap_width = min(region.bbox.x1, prev.bbox.x1) - max(region.bbox.x0, prev.bbox.x0)
        ref_width = max(region.bbox.width, prev.bbox.width, 1.0)
        x_ok = (overlap_width / ref_width) >= x_overlap_min_fraction
        if y_gap <= y_gap_threshold and x_ok:
            current.append(region)
        else:
            if len(current) >= 2:
                groups.append(current)
            current = [region]
    if len(current) >= 2:
        groups.append(current)
    return groups


def detect_tables_native(
    page: NativePageEvidence,
    regions: list[LayoutRegion] | None = None,
    *,
    allow_textpage_recovery: bool = True,
) -> list[StructuredTable]:
    """Run strict, relaxed and borderless deterministic table tiers."""
    candidates = [region for region in (regions or []) if region.kind == RegionKind.TABLE]
    tables: list[StructuredTable] = []
    if not candidates:
        grid = _detect_strict_grid(page, page.bbox)
        if grid is not None:
            lines = [line for region in (regions or []) for line in region.native_lines]
            tables.append(
                _table_from_grid(
                    page,
                    f"page-{page.page_index + 1}:native-grid",
                    grid,
                    lines,
                )
            )
    else:
        for region in candidates:
            grid = _detect_strict_grid(page, region.bbox, allow_single_cell=_scalar_identifier_region(region))
            if grid is None:
                relaxed = detect_relaxed_table(page, region)
                if relaxed is not None:
                    tables.append(relaxed)
                continue
            lines = [
                line
                for line in region.native_lines
                if line.bbox.overlap_ratio(grid.bbox) > 0.10
            ]
            tables.append(_table_from_grid(page, region.region_id, grid, lines))

    # Tier 1.5: shading-based detection (Ciclo B).
    # Runs when alternating fill-color bands are found on the page. Creates a
    # synthetic region from all native lines within the shading extent and
    # delegates column detection to the existing borderless text-track tier.
    # Only activates when no existing table already covers the shading area.
    shading = detect_shading_bands(
        list(page.objects.paths),
        page.bbox.width,
        page.bbox.height,
    )
    if shading is not None:
        shading_table = _detect_from_shading(page, shading, regions or [], tables)
        if shading_table is not None:
            tables.append(shading_table)

    # A borderless table has no path-derived TABLE region. Search only
    # text-bearing region kinds and reject candidates through recurrent-track
    # and prose-continuity evidence before accepting them.
    eligible_kinds = {
        RegionKind.TEXT,
        RegionKind.LIST,
        RegionKind.UNKNOWN,
        RegionKind.TABLE,
    }
    for index, region in enumerate(
        [region for region in (regions or []) if region.kind in eligible_kinds],
        start=1,
    ):
        if any(_region_overlaps_table(region, table) for table in tables):
            continue
        borderless = detect_borderless_table(
            page,
            region,
            table_id=f"page-{page.page_index + 1}:borderless-{index}",
        )
        if borderless is not None:
            tables.append(borderless)

    # Pass 2 — merge adjacent short regions (1–2 lines each) and retry borderless
    # detection on the composite.  Tesseract assigns each table row its own
    # paragraph block; _candidates() requires ≥ 3 lines per region so individual
    # rows are always rejected.  Grouping them reconstructs the logical block.
    eligible_regions = [r for r in (regions or []) if r.kind in eligible_kinds]
    for g_index, group in enumerate(_group_short_regions(eligible_regions), start=1):
        composite_bbox = BBox(
            min(r.bbox.x0 for r in group),
            min(r.bbox.y0 for r in group),
            max(r.bbox.x1 for r in group),
            max(r.bbox.y1 for r in group),
        )
        composite = replace(
            group[0],
            region_id=f"page-{page.page_index + 1}:composite-{g_index}",
            bbox=composite_bbox,
            native_lines=[line for r in group for line in r.native_lines],
        )
        if any(_region_overlaps_table(composite, table) for table in tables):
            continue
        borderless = detect_borderless_table(
            page,
            composite,
            table_id=f"page-{page.page_index + 1}:composite-borderless-{g_index}",
        )
        if borderless is not None:
            tables.append(borderless)

    complete_borderless_cells(tables, regions or [])
    if allow_textpage_recovery:
        for table in tables:
            for cell in table.cells:
                cell.text = recover_cell_text(cell.text, page.extracted_text)
    return tables


def _region_overlaps_table(region: LayoutRegion, table: StructuredTable) -> bool:
    boxes = [fragment.bbox for fragment in table.page_fragments if fragment.bbox is not None]
    return any(
        region.bbox.overlap_ratio(box) >= 0.50
        or box.overlap_ratio(region.bbox) >= 0.50
        for box in boxes
    )


def _bbox_overlaps_table(bbox: BBox, table: StructuredTable) -> bool:
    boxes = [fragment.bbox for fragment in table.page_fragments if fragment.bbox is not None]
    return any(
        bbox.overlap_ratio(box) >= 0.40
        or box.overlap_ratio(bbox) >= 0.40
        for box in boxes
    )


def _detect_from_shading(
    page: NativePageEvidence,
    shading: ShadingEvidence,
    regions: list[LayoutRegion],
    existing_tables: list[StructuredTable],
) -> StructuredTable | None:
    """Build a table candidate from shading band evidence (Tier 1.5).

    Collects all native lines from *regions* that fall within the shading
    extent and creates a synthetic LayoutRegion. Delegates to
    :func:`detect_borderless_table` for column detection and cell assembly.
    Returns ``None`` when the shading area is already covered by a detected
    table or when the text alignment is insufficient to build a table.
    """
    if not shading.bands:
        return None
    shading_bbox = BBox(
        shading.x0,
        shading.bands[0].y0,
        shading.x1,
        shading.bands[-1].y1,
    )
    if any(_bbox_overlaps_table(shading_bbox, table) for table in existing_tables):
        return None

    eligible_kinds = {
        RegionKind.TEXT,
        RegionKind.LIST,
        RegionKind.UNKNOWN,
        RegionKind.TABLE,
    }
    lines: list[TextLine] = []
    for region in regions:
        if region.kind not in eligible_kinds:
            continue
        if shading_bbox.overlap_ratio(region.bbox) > 0.05 or region.bbox.overlap_ratio(shading_bbox) > 0.05:
            lines.extend(region.native_lines)
    if len(lines) < 3:
        return None

    all_bboxes = [line.bbox for line in lines if line.bbox is not None]
    if not all_bboxes:
        return None
    region_bbox = BBox(
        min(b.x0 for b in all_bboxes),
        min(b.y0 for b in all_bboxes),
        max(b.x1 for b in all_bboxes),
        max(b.y1 for b in all_bboxes),
    )

    synthetic = LayoutRegion(
        region_id=f"page-{page.page_index + 1}:shading",
        kind=RegionKind.TABLE,
        bbox=region_bbox,
        layout_confidence=0.75,
        native_lines=lines,
        ocr_tokens=[],
        quality=RegionQuality(decision=RegionDecision.KEEP_NATIVE),
    )
    return detect_borderless_table(
        page,
        synthetic,
        table_id=f"page-{page.page_index + 1}:shading-table",
    )


def _scalar_identifier_region(region: LayoutRegion) -> bool:
    """A boxed scalar value (identifier or status word) is not a callout/code.

    This does not classify a frame on its own: the strict detector still
    requires all four connected rules around the native value.
    """
    lines = [line for line in region.native_lines if line.text.strip()]
    if len(lines) != 1:
        return False
    text = lines[0].text.strip()
    if len(text) > 80 or not all(c.isalnum() or c in "-_./" for c in text):
        return False
    # An identifier (letters and digits) or a single status word such as
    # "Autorizado"; sentences, code and notes carry spaces or punctuation.
    return any(c.isalpha() for c in text) and (any(c.isdigit() for c in text) or len(text) >= 3)


def _detect_strict_grid(page: NativePageEvidence, limit: BBox, *, allow_single_cell: bool = False) -> _Grid | None:
    """Attempt to reconstruct a ruled table grid from path objects inside *limit*.

    Paths are separated into horizontal candidates (height <= *thickness*,
    width >= 45 % of the region) and vertical candidates (width <= *thickness*,
    height >= 50 % of the grid height).  Both sets are edge-clustered and the
    resulting grid is accepted only when the combined coverage coherence is at
    least 0.65.

    Falls back to :func:`_detect_rectangular_grid` when horizontal lines are
    absent or when the coherence threshold is not met.

    Returns ``None`` when no grid with sufficient evidence can be formed.
    """
    paths = [path.bbox for path in page.objects.paths if path.bbox is not None]
    paths = [path for path in paths if path.overlap_ratio(limit) > 0.50 and not _is_background(path, page.bbox)]
    if not paths:
        return None
    median_stroke = median(
        [min(path.width, path.height) for path in paths if min(path.width, path.height) > 0]
        or [2.0]
    )
    if median_stroke > 8.0:
        return _detect_rectangular_grid(paths, limit, page.bbox.height)
    thickness = max(4.0, median_stroke * 2.5)
    # Candidate horizontal lines: thin, wide enough to span most of the limit.
    horizontal = [
        path
        for path in paths
        if path.height <= thickness and path.width >= max(40.0, limit.width * 0.45)
    ]
    if not horizontal:
        return _detect_rectangular_grid(paths, limit, page.bbox.height)
    # Derive grid height for vertical line filtering. Using all horizontal
    # lines inflates the estimate when header/footer rules are present. Instead
    # use any short-height vertical line candidates (height >= 30 pt) to anchor
    # the actual table extent. Fall back to the horizontal span if none exist.
    vertical_seeds = [
        path for path in paths if path.width <= thickness and path.height >= 30.0
    ]
    if vertical_seeds:
        v_y0 = min(path.y0 for path in vertical_seeds)
        v_y1 = max(path.y1 for path in vertical_seeds)
        grid_height = max(v_y1 - v_y0, 1.0)
        # Exclude horizontal rules that lie outside the vertical grid extent;
        # page-level header/footer rules would inflate the grid otherwise.
        horizontal = [
            path for path in horizontal if v_y0 - thickness <= path.cy <= v_y1 + thickness
        ]
    else:
        h_y0 = min(path.cy for path in horizontal)
        h_y1 = max(path.cy for path in horizontal)
        grid_height = max(h_y1 - h_y0, 1.0)
    # A single-row table is shorter than the usual 30 pt separator minimum;
    # without taller separators its own ruled height sets the minimum.
    minimum_vertical = 30.0 if vertical_seeds else max(8.0, min(30.0, grid_height * 0.90))
    vertical = [
        path
        for path in paths
        if path.width <= thickness and path.height >= max(minimum_vertical, grid_height * 0.50)
    ]
    x_edges = _cluster_edges([path.cx for path in vertical], tolerance=max(2.0, thickness))
    y_edges = _cluster_edges([path.cy for path in horizontal], tolerance=max(2.0, thickness))
    if len(x_edges) < 2 or len(y_edges) < 2:
        return _detect_rectangular_grid(paths, limit, page.bbox.height)
    if (not allow_single_cell and len(x_edges) == 2 and len(y_edges) == 2
            and max(y_edges) - min(y_edges) < page.bbox.height * 0.12):
        # One short ruled box is a frame (callout, boxed note) as often as a
        # table; compact multi-cell grids are kept.
        return _detect_rectangular_grid(paths, limit, page.bbox.height)
    x0 = min(path.x0 for path in horizontal + vertical)
    y0 = min(path.y0 for path in horizontal + vertical)
    x1 = max(path.x1 for path in horizontal + vertical)
    y1 = max(path.y1 for path in horizontal + vertical)
    if x1 <= x0 or y1 <= y0:
        return _detect_rectangular_grid(paths, limit, page.bbox.height)
    table_width = x1 - x0
    table_height = y1 - y0
    # Coherence: each horizontal line should span the full table width, and
    # each vertical line should span the full table height.
    horizontal_coverage = sum(path.width for path in horizontal) / max(table_width * len(horizontal), 1.0)
    if vertical:
        vertical_coverage = sum(path.height for path in vertical) / max(table_height * len(vertical), 1.0)
    else:
        # Tables with only horizontal rules (no vertical separators) are
        # still valid — treat missing verticals as partial evidence.
        vertical_coverage = 0.70
    coherence = min(1.0, max(0.0, (horizontal_coverage + vertical_coverage) / 2.0))
    if coherence < 0.65:
        return _detect_rectangular_grid(paths, limit, page.bbox.height)
    return _Grid(
        x_edges=tuple(x_edges),
        y_edges=tuple(y_edges),
        bbox=BBox(x0, y0, x1, y1),
        coherence=coherence,
    )


def _detect_rectangular_grid(paths: list[BBox], limit: BBox, page_height: float | None = None) -> _Grid | None:
    """Infer a grid from repeated rectangular cell outlines.

    Some producers draw each cell as a filled/stroked rectangle rather than
    emitting thin horizontal and vertical path segments.  PDFium exposes the
    rectangle bounds in that case, so the edge coordinates still provide a
    reliable grid signal even though the segment-based detector cannot use
    them directly.

    The occupancy requirement is deliberately strict enough to avoid treating
    a handful of unrelated rectangles as a table.  Merged cells are accepted
    because one rectangle may span more than one adjacent edge pair.
    """

    paths = _without_cell_content(paths)
    if len(paths) < 4:
        return None
    # Neighbouring cell outlines overlap by the stroke width, so one boundary
    # is reported as two close edges (the bottom of a cell, the top of the
    # next). The tolerance merges them: 2.5 pt, or a fifth of the typical cell
    # side for thicker strokes; distinct boundaries are a whole cell apart.
    sides = [min(path.width, path.height) for path in paths if min(path.width, path.height) > 4.0]
    tolerance = max(2.5, 0.2 * median(sides)) if sides else 2.5
    x_edges = _cluster_edges(
        [value for path in paths for value in (path.x0, path.x1)],
        tolerance=tolerance,
    )
    y_edges = _cluster_edges(
        [value for path in paths for value in (path.y0, path.y1)],
        tolerance=tolerance,
    )
    if len(x_edges) < 3 or len(y_edges) < 3:
        return None

    cells: set[tuple[int, int, int, int]] = set()
    for path in paths:
        left = _nearest_edge(path.x0, x_edges, tolerance)
        right = _nearest_edge(path.x1, x_edges, tolerance)
        top = _nearest_edge(path.y0, y_edges, tolerance)
        bottom = _nearest_edge(path.y1, y_edges, tolerance)
        if None in {left, right, top, bottom}:
            continue
        if right > left and bottom > top:
            cells.add((top, left, bottom, right))

    possible_cells = max((len(x_edges) - 1) * (len(y_edges) - 1), 1)
    occupancy = len(cells) / possible_cells
    if len(cells) < 4 or occupancy < 0.55:
        return None

    # Page header/footer rules snap to edges but are wider than the table and
    # enclose no cell. Kept, they stretch the grid over the prose between them
    # and the table. An outer edge stays only when a path lying across the
    # cells uses it and it is contiguous with them, which keeps body rows drawn
    # as thin separators below rectangular header cells.
    first_col, last_col = min(cell[1] for cell in cells), max(cell[3] for cell in cells)
    x_low, x_high = x_edges[first_col] - tolerance, x_edges[last_col] + tolerance
    across = [path for path in paths if path.x0 >= x_low and path.x1 <= x_high]
    first_row, last_row = _contiguous_span(
        y_edges, min(cell[0] for cell in cells), max(cell[2] for cell in cells),
        {_nearest_edge(value, y_edges, tolerance) for path in across for value in (path.y0, path.y1)},
    )
    y_low, y_high = y_edges[first_row] - tolerance, y_edges[last_row] + tolerance
    along = [path for path in paths if path.y0 >= y_low and path.y1 <= y_high]
    first_col, last_col = _contiguous_span(
        x_edges, first_col, last_col,
        {_nearest_edge(value, x_edges, tolerance) for path in along for value in (path.x0, path.x1)},
    )
    x_low, x_high = x_edges[first_col] - tolerance, x_edges[last_col] + tolerance
    x_edges = x_edges[first_col:last_col + 1]
    y_edges = y_edges[first_row:last_row + 1]
    cells = {
        (top - first_row, left - first_col, bottom - first_row, right - first_col)
        for top, left, bottom, right in cells
    }
    paths = [
        path for path in paths
        if path.x0 >= x_low and path.x1 <= x_high and path.y0 >= y_low and path.y1 <= y_high
    ]

    x0 = min(path.x0 for path in paths)
    y0 = min(path.y0 for path in paths)
    x1 = max(path.x1 for path in paths)
    y1 = max(path.y1 for path in paths)
    if not (x0 < x1 and y0 < y1):
        return None
    if not BBox(x0, y0, x1, y1).overlap_ratio(limit) > 0.50:
        return None
    # A rectangular-cell grid covering nearly the entire page height is almost
    # always a form frame (page border + decorative rectangles), not a data
    # table. Real tables occupy a subsection of the page. The threshold rejects
    # grids taller than 85 % of the page to suppress full-page false positives
    # observed in V9 form documents (p042, p047, p057, p068, p077, p090, p094).
    # It is measured against the page, not the search window: a table region
    # fits its table closely, so any table would exceed 85 % of it.
    if y1 - y0 > (page_height if page_height is not None else limit.height) * 0.85:
        return None
    return _Grid(
        x_edges=tuple(x_edges),
        y_edges=tuple(y_edges),
        bbox=BBox(x0, y0, x1, y1),
        coherence=min(1.0, 0.65 + 0.35 * occupancy),
        rectangular_cells=tuple(sorted(cells)),
    )


def _without_cell_content(paths: list[BBox]) -> list[BBox]:
    """Drop the boxes drawn inside a cell (a vector check box and its tick, an icon).

    Their edges are not grid boundaries: the check boxes of a 6×4 table made
    it fall below the occupancy threshold (V11 p54). Such a box is much
    smaller than the box that most closely contains it, and that container
    holds only a few boxes (a cell with its check box, a check box with the
    strokes of its tick). The cells of a table drawn inside a larger panel are
    small inside the panel too, but the panel holds the whole table, so they
    are kept; so is a cell's own fill, which is nearly its size.
    """
    def inside(path: BBox, other: BBox) -> bool:
        return (other.x0 - 0.5 <= path.x0 and path.x1 <= other.x1 + 0.5
                and other.y0 - 0.5 <= path.y0 and path.y1 <= other.y1 + 0.5)

    def content(path: BBox) -> bool:
        containers = [other for other in paths
                      if other is not path and path.area < 0.25 * other.area and inside(path, other)]
        if not containers:
            return False
        innermost = min(containers, key=lambda box: box.area)
        held = sum(other is not innermost and inside(other, innermost) for other in paths)
        return held < 4

    return [path for path in paths if not content(path)]


def _nearest_edge(value: float, edges: list[float], tolerance: float) -> int | None:
    index = min(range(len(edges)), key=lambda item: abs(edges[item] - value))
    return index if abs(edges[index] - value) <= tolerance else None


def _contiguous_span(edges: list[float], first: int, last: int, used: set[int | None]) -> tuple[int, int]:
    """Widen ``edges[first:last + 1]`` over *used* neighbours no farther than 1.5 grid steps."""
    step = max(edges[index + 1] - edges[index] for index in range(first, last))
    while first > 0 and first - 1 in used and edges[first] - edges[first - 1] <= 1.5 * step:
        first -= 1
    while last < len(edges) - 1 and last + 1 in used and edges[last + 1] - edges[last] <= 1.5 * step:
        last += 1
    return first, last


def _table_from_grid(
    page: NativePageEvidence,
    region_id: str,
    grid: _Grid,
    lines: list[TextLine],
) -> StructuredTable:
    """Build a :class:`~structured_pdf_text.document.StructuredTable` from a validated *grid*.

    Cell bounding boxes are derived from consecutive edge pairs.  For grids
    produced by :func:`_detect_rectangular_grid`, span information is taken
    directly from the rectangle geometry.  For segment-derived grids, missing
    internal separators are detected by checking whether a path segment exists
    at each candidate boundary, and colspan / rowspan values are computed
    accordingly.  Tokens are assigned to cells via
    :func:`~structured_pdf_text.tables.cells.tokens_in_cell`.
    """
    # Derive the same thickness used by _detect_strict_grid so span checks
    # use consistent tolerances. Filter paths to the grid bbox to avoid
    # inflating median_stroke with decorative borders outside the table.
    grid_bbox = BBox(
        min(grid.x_edges),
        min(grid.y_edges),
        max(grid.x_edges),
        max(grid.y_edges),
    )
    region_paths = [
        p for p in page.objects.paths
        if p.bbox is not None and p.bbox.overlap_ratio(grid_bbox) > 0.30
    ]
    median_stroke = median(
        [min(p.bbox.width, p.bbox.height) for p in region_paths
         if min(p.bbox.width, p.bbox.height) > 0] or [2.0]
    )
    thickness = max(4.0, median_stroke * 2.5)
    region_path_bboxes: list[BBox] = [p.bbox for p in region_paths]

    n_rows = len(grid.y_edges) - 1
    n_cols = len(grid.x_edges) - 1

    # Detect span extents for each grid cell. A cell is "covered" when it falls
    # inside the bounding box of a previously computed merged cell. Rectangular
    # path producers already expose these spans directly; use them instead of
    # treating every thick rectangle as a segment crossing all rows/columns.
    covered: set[tuple[int, int]] = set()
    span_map: dict[tuple[int, int], tuple[int, int]] = {}  # (row,col) -> (rs, cs)

    if grid.rectangular_cells:
        for row, col, row_end, col_end in grid.rectangular_cells:
            if 0 <= row < n_rows and 0 <= col < n_cols and row_end <= n_rows and col_end <= n_cols:
                span_map[(row, col)] = (row_end - row, col_end - col)
    else:
        for row in range(n_rows):
            for col in range(n_cols):
                if (row, col) in covered:
                    continue
                # Colspan: extend right while the internal vertical separator at the
                # next x_edge is absent for this row band.
                cs = 1
                while col + cs < n_cols:
                    x_inner = grid.x_edges[col + cs]
                    if _segment_exists_at_x(
                        region_path_bboxes, x_inner,
                        grid.y_edges[row], grid.y_edges[row + 1],
                        thickness,
                    ):
                        break
                    cs += 1
                # Rowspan: extend down while the internal horizontal separator at the
                # next y_edge is absent for this (possibly merged) column band.
                rs = 1
                while row + rs < n_rows:
                    y_inner = grid.y_edges[row + rs]
                    if _segment_exists_at_y(
                        region_path_bboxes, y_inner,
                        grid.x_edges[col], grid.x_edges[col + cs],
                        thickness,
                    ):
                        break
                    rs += 1
                span_map[(row, col)] = (rs, cs)

    # M4: override geometric spans with structural ColSpan/RowSpan data.
    # Requires M2 (accurate MCIDs) + M4A (attribute extraction in raw_summary).
    struct_tree = getattr(getattr(page, "objects", None), "structure_tree", None)
    struct_index = _extract_structural_spans(struct_tree)
    if struct_index:
        # Build per-cell MCID sets from already-known token positions (fast: O(tokens))
        # We use the grid edges as a quick spatial filter instead of running
        # tokens_in_cell twice — the lines are already sorted by y0.
        cell_mcids: dict[tuple[int, int], set[int]] = {}
        for line in lines:
            for token in line.tokens:
                if token.bbox.area == 0:
                    continue
                for row in range(n_rows):
                    for col in range(n_cols):
                        x0, y0 = grid.x_edges[col], grid.y_edges[row]
                        x1, y1 = grid.x_edges[col + 1], grid.y_edges[row + 1]
                        if (x0 <= token.bbox.cx <= x1 and y0 <= token.bbox.cy <= y1):
                            mcid = getattr(token, "marked_content_id", None)
                            if mcid is not None and mcid >= 0:
                                cell_mcids.setdefault((row, col), set()).add(mcid)
        span_map = _apply_structural_span_override(span_map, struct_index, cell_mcids)

    for (row, col), (rs, cs) in span_map.items():
        for r in range(row, row + rs):
            for c in range(col, col + cs):
                if r != row or c != col:
                    covered.add((r, c))

    cells: list[TableCell] = []
    for row in range(n_rows):
        for col in range(n_cols):
            if (row, col) in covered:
                continue
            rs, cs = span_map.get((row, col), (1, 1))
            bbox = BBox(
                grid.x_edges[col],
                grid.y_edges[row],
                grid.x_edges[col + cs],
                grid.y_edges[row + rs],
            )
            tokens = tokens_in_cell(lines, bbox)
            cells.append(
                TableCell(
                    row=row,
                    col=col,
                    rowspan=rs,
                    colspan=cs,
                    bbox=bbox,
                    text=_cell_text_preserving_vertical_lines(lines, tokens, bbox),
                    tokens=tokens,
                    confidence=0.95 if tokens else 0.85,
                )
            )
    _reattach_unclaimed_tokens(cells, lines, grid_bbox)
    return StructuredTable(
        table_id=region_id,
        page_fragments=[
            TableFragment(
                page_index=page.page_index,
                bbox=grid.bbox,
                row_start=0,
                row_end=n_rows - 1,
            )
        ],
        cells=cells,
        column_count=n_cols,
        row_count=n_rows,
        confidence=grid.coherence,
        method=TableMethod.STRICT_GRID,
        header_rows=infer_header_rows(cells),
    )


def _reattach_unclaimed_tokens(
    cells: list[TableCell],
    lines: list[TextLine],
    table_bbox: BBox,
    max_overflow: float = 15.0,
) -> None:
    """Reattach tokens that overflowed past a column's detected right edge.

    When the grid detector sets a column right edge slightly narrower than the
    actual cell content, tokens whose center falls just beyond cell.bbox.x1 are
    excluded by tokens_in_cell. This pass finds those orphaned tokens and
    appends them to the nearest cell in the same row.
    """
    claimed_ids: set[int] = {id(t) for cell in cells for t in cell.tokens}

    unclaimed = [
        token
        for line in lines
        for token in line.tokens
        if (
            id(token) not in claimed_ids
            and token.bbox.area > 0
            and token.text.strip()
            and table_bbox.y0 <= token.bbox.cy <= table_bbox.y1
            and table_bbox.x0 <= token.bbox.cx <= table_bbox.x1 + max_overflow
        )
    ]
    if not unclaimed:
        return

    target: dict[int, list] = {}
    for token in unclaimed:
        best_cell: TableCell | None = None
        best_dist = max_overflow + 1.0
        for cell in cells:
            if cell.bbox is None:
                continue
            if not (cell.bbox.y0 <= token.bbox.cy <= cell.bbox.y1):
                continue
            if token.bbox.cx <= cell.bbox.x1:
                continue
            dist = token.bbox.cx - cell.bbox.x1
            if dist < best_dist:
                best_dist = dist
                best_cell = cell
        if best_cell is not None:
            target.setdefault(id(best_cell), []).append(token)

    for cell in cells:
        extra = target.get(id(cell))
        if extra:
            cell.tokens.extend(extra)
            cell.text = _cell_text_preserving_vertical_lines(
                lines, cell.tokens, cell.bbox
            )


def _cell_text_preserving_vertical_lines(
    lines: list[TextLine],
    tokens: list,
    cell_bbox: BBox,
) -> str:
    """Keep narrow, vertically stacked glyph runs legible in table output.

    Cell assignment is still entirely geometry based. This only changes how
    an already-assigned column of glyphs is serialized, using explicit line
    breaks so it is not flattened into an ordinary horizontal word.
    """
    visible = [token for token in tokens if token.text.strip()]
    single_glyphs = [token for token in visible if len(token.text.strip()) == 1]
    visible_ids = {id(token) for token in visible}
    # Rotated text (glyphs turned 90/270 degrees) is one vertical line whose
    # token order already follows the reading direction; only upright
    # letters stacked one per line are serialized as a glyph column.
    rotated_line = any(
        line.direction == WritingDirection.TOP_TO_BOTTOM
        and sum(id(token) in visible_ids for token in line.tokens) >= 0.7 * len(visible)
        for line in lines
    )
    if len(single_glyphs) >= 5 and not rotated_line:
        median_width = median(token.bbox.width for token in single_glyphs)
        median_height = median(token.bbox.height for token in single_glyphs)
        centers_x = [token.bbox.cx for token in single_glyphs]
        centers_y = [token.bbox.cy for token in single_glyphs]
        vertical_span = max(centers_y) - min(centers_y)
        narrow_column = max(centers_x) - min(centers_x) <= max(4.0, median_width * 2.5)
        vertically_spaced = vertical_span >= median_height * 4.0
        if narrow_column and vertically_spaced and len(single_glyphs) >= len(visible) * 0.7:
            ordered = sorted(single_glyphs, key=lambda token: (token.bbox.cy, token.bbox.cx))
            # Line breaks are content; the renderer owns their Markdown form.
            return "\n".join(token.text.strip() for token in ordered)
    token_ids = {id(token) for token in tokens}
    if not token_ids:
        return ""
    # Each entry: (text, x_left, x_right) — geometry used to detect word-wrap.
    frag_data: list[tuple[str, float, float]] = []
    assigned_ids: set[int] = set()
    raised = _raised_mark_lines(lines, token_ids)
    for line in sorted(lines, key=lambda item: (item.bbox.y0, item.bbox.x0)):
        if id(line) in raised.marks:
            continue
        line_tokens = [token for token in line.tokens if id(token) in token_ids]
        if not line_tokens:
            continue
        assigned_ids.update(id(token) for token in line_tokens)
        extra = raised.attached.get(id(line), [])
        if extra:
            # Backticks, quotes and degree signs sit above the x-height and
            # were split into their own line; put them back in x order.
            assigned_ids.update(id(token) for token in extra)
            merged = sorted([*line_tokens, *extra], key=lambda token: token.bbox.x0)
            fragment = (join_native_cell_tokens(merged)
                        if all(len(token.text.strip()) <= 1 for token in merged)
                        else join_table_tokens(merged))
        else:
            visible_line_ids = {id(token) for token in line.tokens if token.text.strip()}
            selected_visible_ids = {id(token) for token in line_tokens if token.text.strip()}
            if (visible_line_ids and visible_line_ids.issubset(selected_visible_ids)
                    and _same_glyphs(line.text, line.tokens)):
                # PDFium's line assembly already preserves punctuation placement,
                # baseline offsets and intra-word spacing. Keep that source text
                # when the cell owns the complete line and the text is exactly
                # those glyphs (textpage reconciliation can span other columns).
                fragment = line.text.strip()
            else:
                ordered_line_tokens = sorted(line_tokens, key=lambda token: token.bbox.x0)
                if all(len(token.text.strip()) <= 1 for token in ordered_line_tokens):
                    # Character glyphs on one native baseline belong together;
                    # their natural advance can exceed the tiny gap threshold used
                    # for word-token OCR, and punctuation often has a lower top.
                    fragment = join_native_cell_tokens(ordered_line_tokens)
                else:
                    fragment = join_table_tokens(ordered_line_tokens)
        if fragment:
            x_l = min(t.bbox.x0 for t in line_tokens)
            x_r = max(t.bbox.x1 for t in line_tokens)
            frag_data.append((fragment, x_l, x_r))
    unassigned = [token for token in tokens if id(token) not in assigned_ids]
    unassigned_text = join_table_tokens(unassigned) if unassigned else ""
    if not frag_data:
        return unassigned_text
    # Decide separator per consecutive pair: if the two fragments would fit side
    # by side within the column they were probably word-wrapped — use a space.
    # If their combined width exceeds the column an intentional line break is the
    # only way they could appear on separate lines — keep the newline.
    # word_gap = 3 pt is a conservative minimum inter-word space.
    cell_w = cell_bbox.width
    parts: list[str] = [frag_data[0][0]]
    for i in range(1, len(frag_data)):
        text_i, left_i, right_i = frag_data[i]
        _, left_p, right_p     = frag_data[i - 1]
        combined = (right_p - left_p) + 3.0 + (right_i - left_i)
        sep = "\n" if combined <= cell_w * 1.05 else " "
        parts.append(sep + text_i)
    if unassigned_text:
        parts.append(" " + unassigned_text)
    return "".join(parts).strip()


_RAISED_MARKS = frozenset("`'\"´^~°ºª’‘“”")


@dataclass
class _RaisedMarks:
    marks: set[int]
    attached: dict[int, list]


def _raised_mark_lines(lines: list[TextLine], token_ids: set[int]) -> _RaisedMarks:
    """Lines made only of raised marks, attached to the line right below.

    The native line builder groups glyphs by vertical overlap; a backtick or
    quote drawn above the x-height can end up as its own short line, which a
    top-to-bottom join would move in front of the whole word it encloses.
    """
    owned = [(line, [token for token in line.tokens if id(token) in token_ids]) for line in lines]
    owned = [(line, tokens) for line, tokens in owned if tokens]
    result = _RaisedMarks(set(), {})
    for line, tokens in owned:
        visible = [token for token in tokens if token.text.strip()]
        if not visible or not all(token.text.strip() in _RAISED_MARKS for token in visible):
            continue
        targets = [
            other for other, other_tokens in owned
            if other is not line and other_tokens
            and not all(token.text.strip() in _RAISED_MARKS for token in other_tokens if token.text.strip())
            and line.bbox.height <= 0.6 * max(other.bbox.height, 1.0)
            and min(line.bbox.x1, other.bbox.x1) - max(line.bbox.x0, other.bbox.x0) > 0
            and -2.0 <= other.bbox.y0 - line.bbox.y0 <= 0.8 * other.bbox.height
        ]
        if not targets:
            continue
        target = min(targets, key=lambda other: abs(other.bbox.y0 - line.bbox.y0))
        result.marks.add(id(line))
        result.attached.setdefault(id(target), []).extend(visible)
    return result


def _same_glyphs(text: str, tokens: list) -> bool:
    return "".join(text.split()) == "".join("".join(token.text for token in tokens).split())


def _segment_exists_at_x(
    paths: list[BBox],
    x_center: float,
    y0: float,
    y1: float,
    thickness: float,
) -> bool:
    """Return True if a vertical path segment exists at x≈x_center covering [y0, y1]."""
    for p in paths:
        if (
            p.width <= thickness
            and abs(p.cx - x_center) <= thickness
            and p.y0 <= y0 + thickness
            and p.y1 >= y1 - thickness
        ):
            return True
    return False


def _segment_exists_at_y(
    paths: list[BBox],
    y_center: float,
    x0: float,
    x1: float,
    thickness: float,
) -> bool:
    """Return True if a horizontal path segment exists at y≈y_center covering [x0, x1]."""
    for p in paths:
        if (
            p.height <= thickness
            and abs(p.cy - y_center) <= thickness
            and p.x0 <= x0 + thickness
            and p.x1 >= x1 - thickness
        ):
            return True
    return False


def _cluster_edges(values: list[float], tolerance: float) -> list[float]:
    """Cluster a list of coordinate *values* into representative edge positions.

    Values are sorted and grouped so that members within *tolerance* of the
    running group median remain in the same cluster.  Returns the median of
    each cluster, giving a stable representative coordinate even when
    individual line endpoints vary slightly.
    """
    clusters: list[list[float]] = []
    for value in sorted(values):
        if not clusters or abs(value - median(clusters[-1])) > tolerance:
            clusters.append([value])
        else:
            clusters[-1].append(value)
    return [float(median(cluster)) for cluster in clusters]


def _is_background(box: BBox, page_bbox: BBox) -> bool:
    return box.overlap_ratio(page_bbox) >= 0.98 and box.area / max(page_bbox.area, 1.0) >= 0.90


# ---------------------------------------------------------------------------
# M4: structural span extraction and override
# ---------------------------------------------------------------------------

def _extract_structural_spans(
    structure_tree: StructureTreeEvidence | None,
) -> dict[int, tuple[int, int]]:
    """Return {mcid: (rowspan, colspan)} for every TD/TH with span > 1.

    Reads the ``colspan`` / ``rowspan`` keys that :func:`~structured_pdf_text
    .native.pdfium_source._structure_element_summary` stores for table cell
    elements. Only cells with at least one span > 1 are indexed, since default
    (1, 1) needs no override.
    """
    if structure_tree is None or not structure_tree.available or not structure_tree.raw_summary:
        return {}
    index: dict[int, tuple[int, int]] = {}
    _walk_structural_spans(structure_tree.raw_summary.get("elements", []), index)
    return index


def _walk_structural_spans(
    elements: list[dict],
    index: dict[int, tuple[int, int]],
) -> None:
    for node in elements:
        typ = (node.get("type") or "").upper()
        if typ in ("TD", "TH"):
            rs = node.get("rowspan", 1)
            cs = node.get("colspan", 1)
            if rs > 1 or cs > 1:
                for mcid in node.get("marked_content_ids", []):
                    if mcid >= 0:
                        index[mcid] = (rs, cs)
                legacy = node.get("marked_content_id")
                if isinstance(legacy, int) and legacy >= 0:
                    index.setdefault(legacy, (rs, cs))
        _walk_structural_spans(node.get("children", []), index)


def _apply_structural_span_override(
    span_map: dict[tuple[int, int], tuple[int, int]],
    struct_index: dict[int, tuple[int, int]],
    cell_mcids: dict[tuple[int, int], set[int]],
) -> dict[tuple[int, int], tuple[int, int]]:
    """Override geometric spans with structural data where available.

    For each cell ``(row, col)`` in *span_map*, look up its MCIDs in
    *cell_mcids* and check whether any of them appear in *struct_index*. If a
    structural span is found **and it is strictly larger** than the geometric
    one (by area: rs×cs), replace the entry. Smaller structural spans are
    ignored — the geometric detector may see merged cells that the structure
    tree misrepresents for partially tagged documents.
    """
    if not struct_index:
        return span_map
    result = dict(span_map)
    for (row, col), (geo_rs, geo_cs) in span_map.items():
        mcids = cell_mcids.get((row, col), set())
        for mcid in mcids:
            if mcid in struct_index:
                str_rs, str_cs = struct_index[mcid]
                if str_rs * str_cs > geo_rs * geo_cs:
                    result[(row, col)] = (str_rs, str_cs)
                break
    return result
