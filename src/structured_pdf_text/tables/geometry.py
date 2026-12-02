"""Path-based table geometry detection — Level 1: candidate localisation.

Responsibility
--------------
Analyse native PDF path objects to locate *regions of the page that are likely
to contain a ruled table*. The output is a list of ``TableGeometryCandidate``
bounding boxes — one per connected cluster of horizontal+vertical path
segments — that downstream consumers use as search windows.

This module does NOT reconstruct cell grids, classify rows/columns, or resolve
cell content. That is the responsibility of ``tables/detector.py``.

Division of labour
------------------
``tables/geometry.py``  (this file)
    Connected-component analysis of path segments → candidate BBoxes.
    Requires evidence on *both* axes (≥2 H segments + ≥2 V segments) to
    accept a component. Decorative rules and page-background paths are
    discarded before clustering.

``tables/detector.py``
    Takes a candidate region (or the full page bbox when no candidates were
    found) and reconstructs the logical grid inside it: clusters H/V edges,
    measures coherence, handles partial separators (rows without full vertical
    lines), assigns tokens to cells, and produces a ``StructuredTable``.
    The detector intentionally keeps its own edge-level logic so it can accept
    tables that have horizontal rules but incomplete vertical separators — a
    case that the stricter H+V requirement here would reject at the geometry
    stage.

When to integrate
-----------------
The two levels are deliberately separate. Merging them would risk reducing
recall for tables with partial borders. After real-document validation shows
that all accepted detector candidates originate from geometry candidates (or
vice-versa), it may make sense to expose a shared segment API. Until then,
treat them as two independent analyses at different levels of abstraction.
"""
from __future__ import annotations

from dataclasses import dataclass

from structured_pdf_text.document import NativePageEvidence
from structured_pdf_text.geometry import BBox


_MIN_VERTICAL_RULE = 15.0


@dataclass(frozen=True, slots=True)
class TableGeometryCandidate:
    bbox: BBox
    horizontal_segments: tuple[BBox, ...]
    vertical_segments: tuple[BBox, ...]
    confidence: float


def detect_path_table_candidates(
    page: NativePageEvidence,
) -> list[TableGeometryCandidate]:
    """Return one candidate per connected grid component found in native paths.

    Only segments with evidence on both axes are returned. Isolated lines and
    page-background paths are discarded.
    """
    paths = [
        path.bbox
        for path in page.objects.paths
        if path.bbox is not None and not _is_page_background(path.bbox, page.bbox)
    ]

    images = [image.bbox for image in page.objects.images if image.bbox is not None]
    candidates = _rectangle_cell_candidates(paths, page.bbox, images)

    horizontal = [
        p for p in paths
        if p.height <= 4.0 and p.width >= page.bbox.width * 0.20
    ]
    # Compact ruled frames (one or two rows) are tables too; the component
    # check still requires two rules on each axis to connect.
    vertical = [
        p for p in paths
        if p.width <= 4.0 and p.height >= min(page.bbox.height * 0.12, _MIN_VERTICAL_RULE)
    ]

    if len(horizontal) < 2 or len(vertical) < 2:
        return _deduplicate_candidates(candidates)

    components = _connected_components(horizontal, vertical)

    for h_segs, v_segs in components:
        if len(h_segs) < 2 or len(v_segs) < 2:
            continue
        all_in_component = list(h_segs) + list(v_segs)
        component_bbox = BBox.union_all(all_in_component)
        compact = all(segment.height < page.bbox.height * 0.12 for segment in v_segs)
        if compact and any(component_bbox.overlap_ratio(image) >= 0.30 for image in images):
            # Rules around a raster table: its cells are pixels, so the
            # visual table path owns it, not a text-less native grid.
            continue
        confidence = min(0.95, 0.60 + 0.05 * min(len(h_segs) + len(v_segs), 7))
        candidates.append(
            TableGeometryCandidate(
                bbox=component_bbox,
                horizontal_segments=tuple(h_segs),
                vertical_segments=tuple(v_segs),
                confidence=confidence,
            )
        )

    return _deduplicate_candidates(candidates)


# ---------------------------------------------------------------------------
# Rectangle-cell tables
# ---------------------------------------------------------------------------

# A path narrower than this on both axes is a rule, handled as a segment above.
_MIN_CELL_SIDE = 4.0
# Neighbouring stroked cells overlap by about the stroke width; an inner fill
# lies about that far inside its cell outline.
_CELL_EDGE_TOLERANCE = 3.0


def _rectangle_cell_candidates(paths: list[BBox], page_bbox: BBox, images: list[BBox]) -> list[TableGeometryCandidate]:
    """One candidate per grid of cell rectangles (one stroked box per cell).

    Some producers draw a table as one rectangle per cell instead of rules;
    PDFium then reports rectangles, not segments. Two rectangles belong to the
    same table when they share an edge (neighbouring cells) or when one is the
    other's fill (same outline within the stroke width). A frame around the
    table, a callout box or a column of check boxes shares no edge with the
    cells, so it neither joins nor forms a table. A component is accepted only
    when its rectangles tile a grid of at least two rows and two columns, by
    the same occupancy rule the detector applies to rectangular grids.
    """
    rects = [p for p in paths if p.width > _MIN_CELL_SIDE and p.height > _MIN_CELL_SIDE]
    if len(rects) < 4:
        return []
    parent = list(range(len(rects)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(rects)):
        for j in range(i + 1, len(rects)):
            if _cells_adjacent(rects[i], rects[j]):
                parent[find(i)] = find(j)
    components: dict[int, list[BBox]] = {}
    for i, rect in enumerate(rects):
        components.setdefault(find(i), []).append(rect)

    from structured_pdf_text.tables.detector import _detect_rectangular_grid

    candidates = []
    for component in components.values():
        grid = _detect_rectangular_grid(component, page_bbox, page_bbox.height)
        if grid is None or len(grid.x_edges) < 3 or len(grid.y_edges) < 3:
            continue
        if any(grid.bbox.overlap_ratio(image) >= 0.30 for image in images):
            # Cell boxes around a raster table: the visual table path owns it.
            continue
        candidates.append(TableGeometryCandidate(
            bbox=grid.bbox,
            horizontal_segments=(),
            vertical_segments=(),
            confidence=grid.coherence,
        ))
    return candidates


def _cells_adjacent(a: BBox, b: BBox, tolerance: float = _CELL_EDGE_TOLERANCE) -> bool:
    """True for two cells sharing an edge, or for a cell and its own fill."""
    if all(abs(p - q) <= tolerance for p, q in ((a.x0, b.x0), (a.y0, b.y0), (a.x1, b.x1), (a.y1, b.y1))):
        return True
    x_overlap = min(a.x1, b.x1) - max(a.x0, b.x0)
    y_overlap = min(a.y1, b.y1) - max(a.y0, b.y0)
    # Side by side: the shared band is the stroke width (wider for thick
    # strokes, never a fifth of the cell) and the edge is shared along most of
    # the shorter cell (a row-spanning cell shares its whole edge with each
    # cell of the rows it spans).
    x_band = max(tolerance, 0.2 * min(a.width, b.width))
    y_band = max(tolerance, 0.2 * min(a.height, b.height))
    if -tolerance <= x_overlap <= x_band and y_overlap >= 0.5 * min(a.height, b.height):
        return True
    # Stacked: a horizontal shared band, same columns or a column-spanning cell.
    if -tolerance <= y_overlap <= y_band and x_overlap >= 0.5 * min(a.width, b.width):
        return True
    return False


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _segments_connected(a: BBox, b: BBox, tolerance: float = 6.0) -> bool:
    """Return True when two segments touch, cross, or are within tolerance."""
    x_overlap = min(a.x1, b.x1) - max(a.x0, b.x0)
    y_overlap = min(a.y1, b.y1) - max(a.y0, b.y0)
    # They intersect if both overlaps are positive.
    if x_overlap >= -tolerance and y_overlap >= -tolerance:
        return True
    return False


def _connected_components(
    horizontal: list[BBox],
    vertical: list[BBox],
) -> list[tuple[list[BBox], list[BBox]]]:
    """Group h/v segments into connected components via union-find."""
    all_segs: list[BBox] = horizontal + vertical
    n = len(all_segs)
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[ri] = rj

    for i in range(n):
        for j in range(i + 1, n):
            if _segments_connected(all_segs[i], all_segs[j]):
                union(i, j)

    groups: dict[int, tuple[list[BBox], list[BBox]]] = {}
    n_h = len(horizontal)
    for i, seg in enumerate(all_segs):
        root = find(i)
        if root not in groups:
            groups[root] = ([], [])
        if i < n_h:
            groups[root][0].append(seg)
        else:
            groups[root][1].append(seg)

    return list(groups.values())


def _deduplicate_candidates(
    candidates: list[TableGeometryCandidate],
) -> list[TableGeometryCandidate]:
    """Remove candidates whose bbox is almost identical to a larger one."""
    result: list[TableGeometryCandidate] = []
    for candidate in sorted(candidates, key=lambda c: -c.bbox.area):
        if any(
            candidate.bbox.overlap_ratio(existing.bbox) >= 0.85
            or existing.bbox.overlap_ratio(candidate.bbox) >= 0.85
            for existing in result
        ):
            continue
        result.append(candidate)
    return result


def _is_page_background(box: BBox, page_bbox: BBox) -> bool:
    return box.overlap_ratio(page_bbox) >= 0.98 and box.area / max(page_bbox.area, 1.0) >= 0.90
