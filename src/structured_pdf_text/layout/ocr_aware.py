"""OCR-aware layout re-classification pass (§27).

After EasyOCR produces reconstructed text lines for a page, this module
performs a second layout pass using OCR evidence to improve region
classification.  It does not replace the primary layout engine; it refines
the output of the primary pass using signals that are only available after
OCR runs.

Entry point: :func:`reclassify_ocr_regions`.

Features analysed per region
-----------------------------
- TITLE detection: OCR line height ratio vs document body median.
- LIST detection: bullet/numbered prefix patterns (§32 complement).
- CAPTION detection: short text below/above a TABLE or FIGURE region.
- HEADER/FOOTER detection: a compact region wholly near the page top/bottom
  (complements existing header/footer logic; repetition is confirmed later
  per line, see ``assemble.repeated_regions``).
- Unknown → TEXT downgrade: regions that are still UNKNOWN but have
  OCR lines are promoted to TEXT so they participate in reading order.

Design constraints
------------------
- Never alters TABLE or FIGURE regions (those are anchor regions from the
  primary pass and have stable geometry).
- Never removes or reorders regions — only changes ``kind``.
- Operates on copies produced via dataclasses.replace(); the input list
  is not mutated.
- All heuristics are threshold-based with no external model dependencies.
"""
from __future__ import annotations

import dataclasses
import re
import statistics
from typing import TYPE_CHECKING

from structured_pdf_text.document import LayoutRegion, RegionKind, TextLine
from structured_pdf_text.geometry import BBox
from structured_pdf_text.ocr.reconstruct import LEVEL_TEXT_MAX_SLOPE, ocr_text_column_layout, text_column_bands

if TYPE_CHECKING:
    pass


# An OCR line at least this many times the body line height is title-sized.
OCR_TITLE_LINE_RATIO = 1.28
# T3-P06, level text only: a title-sized line whose gaps to the previous and
# next lines of the same flow are within this fraction of the body line height
# is a body line with a tall box, embedded in its paragraph.
_EMBEDDED_LINE_GAP_RATIO = 0.35


# ---------------------------------------------------------------------------
# Bullet / list prefix patterns (complement to §32 merge_ocr_bullet_markers)
# ---------------------------------------------------------------------------

_BULLET_RE = re.compile(
    r"^(?:"
    r"[•◦▪‣·●○■–—*-]\s+"          # symbol bullets and dashes
    r"|(?:\d+|[a-zA-Z])[.)]\s+"   # 1. 1) a. a)
    r"|(?:i{1,3}|iv|vi{0,3}|ix)[.)]\s+"  # roman numerals i. iv) etc.
    r")"
)


def _is_list_line(line: TextLine) -> bool:
    text = line.text.strip()
    return bool(_BULLET_RE.match(text))


def _list_ratio(lines: list[TextLine]) -> float:
    if not lines:
        return 0.0
    count = sum(1 for l in lines if _is_list_line(l))
    return count / len(lines)


# ---------------------------------------------------------------------------
# Caption detection
# ---------------------------------------------------------------------------

_CAPTION_RE = re.compile(
    r"^(?:figura|figure|fig\.?|tabela|table|tab\.?|quadro|gráfico|graph|chart)\b",
    re.IGNORECASE,
)
_CAPTION_MAX_LINES = 3
_CAPTION_MAX_CHARS = 200


def _is_caption(region: LayoutRegion) -> bool:
    lines = region.ocr_lines or region.native_lines
    if not lines or len(lines) > _CAPTION_MAX_LINES:
        return False
    text = " ".join(l.text for l in lines).strip()
    if len(text) > _CAPTION_MAX_CHARS:
        return False
    return bool(_CAPTION_RE.match(text))


# ---------------------------------------------------------------------------
# OCR line height helpers
# ---------------------------------------------------------------------------

def _ocr_line_heights(region: LayoutRegion) -> list[float]:
    return [l.bbox.height for l in region.ocr_lines if l.bbox.height > 0]


def _body_ocr_height_median(regions: list[LayoutRegion]) -> float | None:
    _prose_kinds = {RegionKind.TEXT, RegionKind.LIST, RegionKind.CAPTION, RegionKind.UNKNOWN}
    heights: list[float] = []
    for r in regions:
        if r.kind in _prose_kinds:
            heights.extend(_ocr_line_heights(r))
    return statistics.median(heights) if heights else None


def _region_height_ratio(region: LayoutRegion, body_median: float) -> float:
    heights = _ocr_line_heights(region)
    if not heights or body_median <= 0:
        return 1.0
    return statistics.median(heights) / body_median


# ---------------------------------------------------------------------------
# Per-region reclassification
# ---------------------------------------------------------------------------

_TITLE_HEIGHT_RATIO_THRESHOLD = 1.3   # OCR line height >= 1.3× body → title candidate
_LIST_RATIO_THRESHOLD = 0.5           # ≥50% of lines start with a bullet → list region
_HEADER_FOOTER_BAND = 0.10            # top/bottom 10% of page height
# Furniture is compact: the whole region must stay near its edge. A body region
# that merely starts (or ends) inside the band is not a header (or footer).
_HEADER_FOOTER_EXTENT = 0.15


def _reclassify_one(
    region: LayoutRegion,
    body_median: float | None,
    page_height: float,
) -> LayoutRegion:
    """Return a reclassified copy of ``region``, or the original if unchanged."""
    kind = region.kind

    # Never touch TABLE or FIGURE — those are anchor regions.
    if kind in (RegionKind.TABLE, RegionKind.FIGURE):
        return region

    lines = region.ocr_lines
    if not lines:
        return region

    # UNKNOWN → TEXT: promote if OCR lines are present so the region
    # participates in reading order and paragraph segmentation.
    if kind == RegionKind.UNKNOWN:
        kind = RegionKind.TEXT

    # CAPTION detection: short intro text near a table/figure.
    # Only upgrade TEXT/UNKNOWN to CAPTION (never downgrade TITLE).
    if kind == RegionKind.TEXT and _is_caption(region):
        kind = RegionKind.CAPTION

    # LIST detection: most lines start with a bullet/number.
    if kind == RegionKind.TEXT and _list_ratio(lines) >= _LIST_RATIO_THRESHOLD:
        kind = RegionKind.LIST

    # TITLE detection via OCR line height ratio (§28 complement).
    # Only upgrade TEXT to TITLE; do not re-classify LIST/CAPTION.
    if kind == RegionKind.TEXT and body_median is not None:
        ratio = _region_height_ratio(region, body_median)
        if ratio >= _TITLE_HEIGHT_RATIO_THRESHOLD:
            kind = RegionKind.TITLE

    # HEADER/FOOTER detection via position, for compact edge regions only.
    if kind == RegionKind.TEXT and page_height > 0:
        top_frac = region.bbox.y0 / page_height
        bot_frac = region.bbox.y1 / page_height
        if top_frac < _HEADER_FOOTER_BAND and bot_frac <= _HEADER_FOOTER_EXTENT:
            kind = RegionKind.HEADER
        elif bot_frac > (1.0 - _HEADER_FOOTER_BAND) and top_frac >= 1.0 - _HEADER_FOOTER_EXTENT:
            kind = RegionKind.FOOTER

    if kind == region.kind:
        return region
    return dataclasses.replace(region, kind=kind)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def reclassify_ocr_regions(
    regions: list[LayoutRegion],
    *,
    page_height: float = 0.0,
) -> list[LayoutRegion]:
    """Apply OCR-aware reclassification to a list of layout regions.

    Computes document-level OCR line height statistics, then iterates over each
    region and re-classifies it based on OCR evidence.  Returns a new list;
    the input is not mutated.

    Args:
        regions:     List of layout regions after primary layout pass and OCR.
        page_height: Height of the page in PDF units (for header/footer detection).

    Returns:
        New list of LayoutRegion instances; unchanged regions are the same
        objects as in the input list (no copy overhead).
    """
    if not regions:
        return regions

    body_median = _body_ocr_height_median(regions)
    return [_reclassify_one(r, body_median, page_height) for r in regions]


def reconstruct_ocr_layout(
    regions: list[LayoutRegion], page_bbox: BBox, *, page_index: int = 0, text_columns=None,
    line_order_policy=None,
) -> list[LayoutRegion]:
    """Split OCR-only text areas into semantic regions before page assembly.

    Layout detectors based on native PDF text cannot classify a scanned page.
    This pass uses normalized OCR line geometry to recover headings, lists,
    footnotes, and edge furniture while leaving table and figure anchors intact.
    Each input OCR line is assigned to exactly one output region. An engine's
    ``text_columns`` policy (``ocr.pipeline.text_columns``) may rebuild and
    order the lines of running-text columns; otherwise lines are ordered by
    their stable left edges.
    """
    if not regions:
        return regions
    output: list[LayoutRegion] = []
    for region in regions:
        if region.kind in {RegionKind.TABLE, RegionKind.FIGURE} or not region.ocr_lines:
            output.append(region)
            continue
        if region.native_lines:
            output.append(_reclassify_one(region, _body_ocr_height_median(regions), page_bbox.height))
            continue

        gutters, slope = ocr_text_column_layout(region.ocr_tokens, page_bbox)
        arranged = (text_columns.arrange(region.ocr_lines, region.ocr_tokens, page_index, page_bbox)
                    if text_columns is not None else None)
        if arranged is not None:
            lines = [line for flow in arranged for line in flow]
            flow_starts = {id(flow[0]) for flow in arranged}
            column_headings = {id(line) for flow in arranged for line in text_columns.column_heading(flow, page_bbox)}
        else:
            if gutters:
                lines = _order_ocr_lines_by_text_gutters(region.ocr_lines, gutters, slope)
            elif callable(line_order_policy):
                lines = line_order_policy(region.ocr_lines, page_bbox)
            else:
                lines = _order_ocr_lines_by_columns(region.ocr_lines, page_bbox)
            flow_starts = set()
            column_headings = set()
        heights = [line.bbox.height for line in lines if line.bbox.height > 0]
        body_height = statistics.median(heights) if heights else 1.0
        assigned: list[tuple[TextLine, RegionKind]] = []
        for index, line in enumerate(lines):
            text = line.text.strip()
            previous = lines[index - 1] if index else None
            same_flow = bool(
                previous
                and abs(previous.bbox.x0 - line.bbox.x0) <= page_bbox.width * 0.12
            )
            gap_above = (
                line.bbox.y0 - previous.bbox.y1
                if same_flow and previous
                else (line.bbox.y0 if previous is None else 0.0)
            )
            ratio = line.bbox.height / body_height if body_height else 1.0
            top = line.bbox.y0 <= page_bbox.height * 0.08
            bottom = line.bbox.y1 >= page_bbox.height * 0.84
            marker = _BULLET_RE.match(text)
            if marker and _is_dash_continuation(line, previous, same_flow, assigned, body_height):
                marker = None
            uppercase = sum(char.isupper() for char in text if char.isalpha())
            letters = sum(char.isalpha() for char in text)
            uppercase_ratio = uppercase / max(letters, 1)
            short_heading = 2 <= len(text) <= 120 and not text.endswith(('.', ',', ';'))
            centered = abs(line.bbox.cx - page_bbox.width / 2) <= page_bbox.width * 0.18
            numbered = bool(re.match(r"^(?:\d+(?:\.\d+)*\.?|cap[ií]tulo|se[cç][aã]o|anexo|ap[eê]ndice)\b", text, re.I))
            level_text = abs(slope) <= LEVEL_TEXT_MAX_SLOPE
            if id(line) in column_headings:
                kind = RegionKind.TITLE
            elif marker:
                kind = RegionKind.LIST
            elif (_CAPTION_RE.match(text) and len(text) <= _CAPTION_MAX_CHARS
                  and not (level_text and ratio >= OCR_TITLE_LINE_RATIO)):
                # A title-sized line is a heading even if it opens with a
                # caption word ("Quadro de acompanhamento | ...").
                kind = RegionKind.CAPTION
            elif bottom and ratio < 0.88:
                kind = RegionKind.FOOTNOTE
            elif (short_heading and _cell_gaps(line) < 2
                  and (ratio >= OCR_TITLE_LINE_RATIO or (gap_above > body_height * 2.5 and (centered or numbered or uppercase_ratio >= 0.65)))):
                kind = RegionKind.TITLE
            elif top and (centered or uppercase_ratio >= 0.75):
                kind = RegionKind.HEADER
            elif bottom and (len(text) < 100 or ratio < 1.0):
                kind = RegionKind.FOOTER
            else:
                kind = RegionKind.TEXT
            if (kind == RegionKind.TITLE and id(line) not in column_headings and level_text
                    and _is_embedded_in_paragraph(lines, index, assigned, page_bbox, body_height)):
                kind = RegionKind.TEXT
            # A line in another flow lying wholly above its predecessor starts
            # the next column: one region must never bridge the gutter. Lines
            # already ordered by validated line-identity gutters (Tesseract)
            # keep their single flow; splitting them lets region ordering
            # interleave the columns again.
            new_column = bool(not gutters and previous and not same_flow and line.bbox.y1 <= previous.bbox.y0)
            new_column = new_column or id(line) in flow_starts
            # The last lines of a text column near the page bottom continue
            # its paragraph; they are not page furniture.
            if (flow_starts and not new_column and assigned and assigned[-1][1] == RegionKind.TEXT
                    and kind in {RegionKind.FOOTER, RegionKind.FOOTNOTE}
                    and line.bbox.y0 - previous.bbox.y1 <= body_height * 1.5):
                kind = RegionKind.TEXT
            assigned.append((line, kind, new_column))

        groups: list[tuple[RegionKind, list[TextLine]]] = []
        level_region = abs(slope) <= LEVEL_TEXT_MAX_SLOPE
        for line, kind, new_column in assigned:
            if groups and groups[-1][0] == kind and not new_column and not (
                level_region and kind == RegionKind.TITLE and _starts_new_heading(groups[-1][1][-1], line)
            ):
                groups[-1][1].append(line)
            else:
                groups.append((kind, [line]))
        for group_index, (kind, group_lines) in enumerate(groups, start=1):
            bbox = BBox.union_all([line.bbox for line in group_lines])
            tokens = [
                token for token in region.ocr_tokens
                if token.bbox.cx >= bbox.x0 and token.bbox.cx <= bbox.x1
                and token.bbox.cy >= bbox.y0 and token.bbox.cy <= bbox.y1
            ]
            output.append(dataclasses.replace(
                region,
                region_id=f"{region.region_id}:ocr-{group_index}",
                kind=kind,
                bbox=bbox,
                native_lines=[],
                ocr_lines=list(group_lines),
                ocr_tokens=tokens,
                heading_level=None,
                ocr_flow=(region.region_id, group_index) if arranged is not None else None,
            ))
    return reclassify_ocr_regions(output, page_height=page_bbox.height)


def _cell_gaps(line: TextLine) -> int:
    """Gaps between the words of a line wider than twice its height.

    A table row has one at each cell boundary; the words of a heading are
    evenly spaced. A row starting with a number ("001 peças de reposição
    25/09/2026 …") otherwise passes the heading rule and leaves the table
    region as a Markdown heading (V9 p76, V10 p4). A line read as a single
    token has no measurable gap and is not affected.
    """
    words = sorted((token for token in line.tokens if token.text.strip()), key=lambda token: token.bbox.x0)
    height = line.bbox.height
    return sum(right.bbox.x0 - left.bbox.x1 > 2.0 * height for left, right in zip(words, words[1:]))


def _is_embedded_in_paragraph(
    lines: list[TextLine],
    index: int,
    assigned: list[tuple[TextLine, RegionKind]],
    page_bbox: BBox,
    body_height: float,
) -> bool:
    """Return True when ``lines[index]`` sits inside a paragraph (T3-P06).

    The previous line of the same flow is body text and the gaps above and
    below are within the paragraph's own line spacing: a box made tall by
    accents or descenders, not a heading. Such a line split out as a region
    also broke the paragraph and interleaved columns in the assembly.
    """
    line = lines[index]
    limit = body_height * _EMBEDDED_LINE_GAP_RATIO

    def same_flow(other: TextLine) -> bool:
        return abs(other.bbox.x0 - line.bbox.x0) <= page_bbox.width * 0.12

    if not index or not assigned or assigned[-1][1] != RegionKind.TEXT:
        return False
    previous = lines[index - 1]
    if not same_flow(previous) or line.bbox.y0 - previous.bbox.y1 > limit:
        return False
    if index + 1 >= len(lines):
        return False
    following = lines[index + 1]
    return same_flow(following) and following.bbox.y0 - line.bbox.y1 <= limit


def _starts_new_heading(previous: TextLine, line: TextLine) -> bool:
    """Heading lines are set tight: a title line separated from the previous
    title line by more than a line height is another heading (T3-P06), e.g. a
    page header, the page title and a metadata line one under the other."""
    return line.bbox.y0 - previous.bbox.y1 > max(previous.bbox.height, line.bbox.height)


_DASH_START_RE = re.compile(r"^[–—]\s+")


def _is_dash_continuation(
    line: TextLine,
    previous: TextLine | None,
    same_flow: bool,
    assigned: list[tuple[TextLine, RegionKind]],
    body_height: float,
) -> bool:
    """Whether a line opening with an en/em dash continues the line above.

    A wrapped title such as "Secretaria Regional de Controle — Extrato de
    tramitação" puts the dash at the start of its second line; it is not a
    list bullet. The line continues the previous one when both belong to the
    same text flow, sit one line apart, the previous line does not end a
    sentence or a clause and is not itself a list item. Hyphen and symbol
    bullets are unaffected.
    """
    if previous is None or not same_flow or not _DASH_START_RE.match(line.text.strip()):
        return False
    if assigned and assigned[-1][1] == RegionKind.LIST:
        return False
    previous_text = previous.text.strip()
    if not previous_text or previous_text.endswith((".", ":", ";", "!", "?")):
        return False
    return line.bbox.y0 - previous.bbox.y1 <= body_height


def _order_ocr_lines_by_text_gutters(
    lines: list[TextLine], gutters: list[tuple[float, float, float]], slope: float = 0.0,
) -> list[TextLine]:
    """Order OCR lines column by column inside each band of text columns.

    ``gutters`` are the running-text column gutters validated from the
    engine's own line segmentation (``ocr_text_column_gutters``, Tesseract
    only). Gutters sharing most of their vertical extent form one band, so a
    page with three columns above and two below reads the upper band column
    by column and then the lower one (T3-P10). Lines outside every band, or
    running across a band's gutter, keep their top-to-bottom position; a band
    is emitted where its first line appears in that order. Gutters and line
    positions are compared in the frame rectified by ``slope`` (see
    ``ocr_text_column_layout``), so a skewed scan orders its columns too.
    """
    def x_at(line: TextLine, x: float) -> float:
        return x + slope * line.bbox.cy

    def y_at(line: TextLine, y: float) -> float:
        return y - slope * line.bbox.cx

    visual_order = sorted(lines, key=lambda line: (y_at(line, line.bbox.y0), x_at(line, line.bbox.x0)))
    bands = text_column_bands(gutters)

    def band_of(line: TextLine) -> int | None:
        cy, x0, x1 = y_at(line, line.bbox.cy), x_at(line, line.bbox.x0), x_at(line, line.bbox.x1)
        for index, (top, bottom, mids) in enumerate(bands):
            if top <= cy <= bottom and not any(x0 < mid < x1 for mid in mids):
                return index
        return None

    members: dict[int, list[TextLine]] = {}
    assignment: dict[int, int | None] = {}
    for line in visual_order:
        band = band_of(line)
        assignment[id(line)] = band
        if band is not None:
            members.setdefault(band, []).append(line)
    result: list[TextLine] = []
    emitted: set[int] = set()
    for line in visual_order:
        band = assignment[id(line)]
        if band is None:
            result.append(line)
        elif band not in emitted:
            emitted.add(band)
            mids = bands[band][2]
            result.extend(sorted(
                members[band],
                key=lambda item: (sum(mid < x_at(item, item.bbox.cx) for mid in mids),
                                  y_at(item, item.bbox.y0), x_at(item, item.bbox.x0)),
            ))
    return result


def _order_ocr_lines_by_columns(lines: list[TextLine], page_bbox: BBox) -> list[TextLine]:
    """Detect stable OCR text columns and order each column top-to-bottom.

    The split uses persistent left-edge gaps between ordinary-width lines.
    Short headings, captions and full-width lines stay outside the column
    anchors and are placed before or after the column flow according to their
    vertical position.  When the geometry does not show a clear gutter, the
    original top-to-bottom order is retained.
    """
    # The line detector has already grouped and ordered these tokens in an
    # upright virtual frame. Their physical boxes still describe the rotated
    # source image, so a geometry sort here would undo the orientation choice.
    rotations = {
        token.rotation % 360
        for line in lines
        for token in line.tokens
        if token.text.strip() and token.rotation % 360
    }
    if len(rotations) == 1 and all(
        any(token.text.strip() and token.rotation % 360 for token in line.tokens)
        for line in lines
    ):
        return list(lines)

    visual_order = sorted(lines, key=lambda line: (line.bbox.y0, line.bbox.x0))
    page_width = page_bbox.width
    if page_width <= 0 or len(visual_order) < 4:
        return visual_order

    anchored = [line for line in visual_order if line.bbox.width <= page_width * 0.76]
    x_values = sorted(line.bbox.x0 for line in anchored)
    if len(x_values) < 4:
        return visual_order
    gaps = [x_values[index + 1] - x_values[index] for index in range(len(x_values) - 1)]
    # Choose a clear gutter; this avoids mistaking normal paragraph indents for
    # columns while still supporting two and three-column scans.
    split_indices = [index for index, gap in enumerate(gaps) if gap >= page_width * 0.16]
    if not split_indices:
        return visual_order
    groups: list[list[float]] = []
    start = 0
    for index in split_indices:
        groups.append(x_values[start : index + 1])
        start = index + 1
    groups.append(x_values[start:])
    groups = [group for group in groups if group]
    if len(groups) < 2 or any(
        sum(1 for line in anchored if group[0] <= line.bbox.x0 <= group[-1]) < 2
        for group in groups
    ):
        return visual_order

    anchors = [statistics.median(group) for group in groups]
    columns: list[list[TextLine]] = [[] for _ in anchors]
    spanning: list[TextLine] = []
    for line in visual_order:
        if line.bbox.width > page_width * 0.76:
            spanning.append(line)
            continue
        column = min(range(len(anchors)), key=lambda index: abs(line.bbox.x0 - anchors[index]))
        columns[column].append(line)
    nonempty = [column for column in columns if column]
    if len(nonempty) < 2:
        return visual_order
    first_column_y = min(line.bbox.y0 for column in nonempty for line in column)
    last_column_y = max(line.bbox.y1 for column in nonempty for line in column)
    median_height = statistics.median(line.bbox.height for column in nonempty for line in column)
    leading = sorted(
        (line for line in spanning if line.bbox.cy <= first_column_y + median_height * 2),
        key=lambda line: (line.bbox.y0, line.bbox.x0),
    )
    trailing = sorted(
        (line for line in spanning if line.bbox.cy >= last_column_y - median_height * 2),
        key=lambda line: (line.bbox.y0, line.bbox.x0),
    )
    middle = [
        line for line in spanning
        if line not in leading and line not in trailing
    ]
    # A full-width line in the middle usually introduces a subsection; put it
    # immediately before the next column flow rather than losing its position.
    result = list(leading)
    for column in nonempty:
        result.extend(sorted(column, key=lambda line: (line.bbox.y0, line.bbox.x0)))
        between = [line for line in middle if line.bbox.y0 <= max(item.bbox.y1 for item in column)]
        result.extend(line for line in sorted(between, key=lambda item: (item.bbox.y0, item.bbox.x0)) if line not in result)
    result.extend(line for line in middle if line not in result)
    result.extend(line for line in trailing if line not in result)
    return result
