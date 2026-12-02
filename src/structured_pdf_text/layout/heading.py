"""Heading level assignment and multi-line heading fragment merging.

The public entry point :func:`assign_heading_levels` operates in two passes:

1. **Fragment merging** — adjacent ``TITLE`` regions that share font, size, and
   alignment are joined into a single region before scoring so that multi-line
   headings receive the correct level assignment.

2. **Level assignment** — surviving ``TITLE`` regions are scored against the
   document's body typography.  Scores below *HEADING_ACCEPTANCE_THRESHOLD* or
   without a clear size/weight signal are demoted to plain ``TEXT``.  Accepted
   headings are bucketed into up to three levels by clustering their size ratios
   relative to the median body font.

   When native font metrics (``font_size``, ``font_weight``) are absent — for
   example on fully-scanned pages processed via EasyOCR — heading detection
   falls back to OCR-aware features (§28):

   - **Box height ratio**: OCR line height relative to the document body-text
     median OCR height (computed from non-title regions that have ``ocr_lines``).
   - **Numbered prefix**: section numbering patterns (``1.``, ``1.1``, ``A.``).
   - **Page geometry**: proximity to the top third, centring, short text length.
   - **Vertical spacing**: larger-than-body gaps above a candidate suggest a
     paragraph break rather than a heading transition.

   The OCR path produces a level assignment consistent with the native path:
   clusters of size ratios are mapped to H1/H2/H3 identically.

   The path is chosen per region from its own provenance (T3-P06): a TITLE
   region recognized only by OCR (OCR lines, no native font size) is judged by
   :func:`_assign_ocr_title_levels` against the OCR body of its page, whatever
   the rest of the document contains.  Every other region keeps the typography
   pass unchanged.
"""
from __future__ import annotations

import dataclasses
import re
import statistics

from structured_pdf_text.document import LayoutRegion, RegionKind, StructuredPage
from structured_pdf_text.geometry import BBox
from structured_pdf_text.layout.ocr_aware import OCR_TITLE_LINE_RATIO
from structured_pdf_text.ocr.reconstruct import LEVEL_TEXT_MAX_SLOPE, ocr_text_column_layout


# A title prediction needs more than positional/short-text heuristics.  The
# contextual style check below keeps body-sized labels from becoming H1 while
# retaining clear typography.
HEADING_ACCEPTANCE_THRESHOLD = 1.0

# T3-P06: OCR-only titles.  A page needs this many OCR body lines to be its own
# height reference; otherwise the document OCR body median is used.
_OCR_PAGE_REFERENCE_MIN_LINES = 5
# A section number counts only when the text after it is mostly alphabetic: a
# record such as "001 V10-83617-00 21/09/2026 ..." is a table row, not a section.
_SECTION_PREFIX_MAX_DIGIT_SHARE = 0.2
# A lone capital letter is a section label only with "." or ")" ("A." but not
# the Portuguese articles "A"/"O"/"E" opening a sentence).
_SECTION_PREFIX_RE = re.compile(r"^(?:\d+(?:\.\d+)*[.)]?|[A-Z](?:\.\d+)*[.)])\s+")
_LOOSE_SECTION_PREFIX_RE = re.compile(r"^(?:\d+(?:\.\d+)*|[A-Z](?:\.\d+)*)[.)]?\s+")
_NUMBERED_PREFIX_SCORE = 0.45   # bonus given by _heading_candidate_score_ocr
_OCR_BODY_EXCLUDED_KINDS = frozenset({
    RegionKind.TITLE, RegionKind.HEADER, RegionKind.FOOTER, RegionKind.TABLE, RegionKind.DECORATIVE,
})


def assign_heading_levels(pages: list[StructuredPage]) -> list[StructuredPage]:
    """Assign up to three heading levels from document typography and geometry.

    Native path: uses ``font_size`` / ``font_weight`` from ``native_lines``.
    OCR fallback (§28): when native font metrics are absent, derives heading
    evidence from OCR line box heights, numbered prefixes, and page geometry.
    Both paths produce the same H1/H2/H3 clustering output.

    TITLE regions recognized only by OCR are judged first, from their own
    provenance (:func:`_assign_ocr_title_levels`); the typography pass then
    runs on the other regions exactly as before.
    """
    pages = [_merge_heading_fragments(page) for page in pages]
    ocr_levels = _assign_ocr_title_levels(pages)
    # Hide every OCR-only title from the typography pass: accepted ones are
    # restored below with their OCR level, rejected ones stay ordinary text.
    hidden = [
        dataclasses.replace(page, regions=[
            dataclasses.replace(region, kind=RegionKind.TEXT, heading_level=None)
            if region.kind == RegionKind.TITLE and _is_ocr_only(region) else region
            for region in page.regions
        ])
        for page in pages
    ]
    assigned = _assign_typography_levels(hidden)
    return [
        dataclasses.replace(page, regions=[
            dataclasses.replace(region, kind=RegionKind.TITLE, heading_level=ocr_levels[region.region_id])
            if region.region_id in ocr_levels else region
            for region in page.regions
        ])
        for page in assigned
    ]


def _has_native_font_evidence(region: LayoutRegion) -> bool:
    return any(
        token.font_size is not None and token.font_size > 0
        for line in region.native_lines for token in line.tokens
    )


def _is_ocr_only(region: LayoutRegion) -> bool:
    """Region text comes from OCR only: OCR lines and no native typography."""
    return bool(region.ocr_lines) and not _has_native_font_evidence(region)


def _assign_ocr_title_levels(pages: list[StructuredPage]) -> dict[str, int]:
    """Accept OCR-only TITLE regions on level text and cluster their levels (T3-P06).

    The reference is the OCR body line height of the region's own page (OCR
    heights depend on the page's scan and font, and are not comparable with
    native font sizes).  Skewed OCR text keeps the previous behaviour (no OCR
    title): its axis-aligned boxes are inflated by the tilt (T3-P35).
    """
    doc_heights = [
        height for page in pages for region in page.regions
        if region.kind not in _OCR_BODY_EXCLUDED_KINDS and _is_ocr_only(region)
        for height in _region_ocr_heights(region)
    ]
    doc_median = statistics.median(doc_heights) if doc_heights else None
    ratios: dict[str, float] = {}
    for page in pages:
        candidates = [
            region for region in page.regions
            if region.kind == RegionKind.TITLE and _is_ocr_only(region)
            and _region_has_alphanumeric_text(region)
        ]
        if not candidates:
            continue
        heights = [
            height for region in page.regions
            if region.kind not in _OCR_BODY_EXCLUDED_KINDS and _is_ocr_only(region)
            for height in _region_ocr_heights(region)
        ]
        reference = statistics.median(heights) if len(heights) >= _OCR_PAGE_REFERENCE_MIN_LINES else doc_median
        if not reference:
            continue
        tokens = [token for region in page.regions if _is_ocr_only(region) for token in region.ocr_tokens]
        slope = ocr_text_column_layout(tokens, page.bbox)[1] if tokens else 0.0
        if abs(slope) > LEVEL_TEXT_MAX_SLOPE:
            continue
        for region in candidates:
            score = _heading_candidate_score_ocr(region, body_ocr_height_median=reference, page_bbox=page.bbox)
            text = _ocr_region_text(region)
            if _LOOSE_SECTION_PREFIX_RE.match(text) and not _has_section_prefix(text):
                score = max(0.0, score - _NUMBERED_PREFIX_SCORE)
            if score < HEADING_ACCEPTANCE_THRESHOLD:
                continue
            ratio = _ocr_region_height(region) / reference
            if ratio >= OCR_TITLE_LINE_RATIO or _has_section_prefix(text) or score >= 2.0:
                ratios[region.region_id] = ratio
    clusters: list[float] = []
    for value in sorted({round(ratio, 6) for ratio in ratios.values()}, reverse=True):
        if not clusters or clusters[-1] - value > 0.12:
            clusters.append(value)
    clusters = clusters[:6]
    return {
        region_id: min(6, min(range(len(clusters)), key=lambda index: abs(clusters[index] - ratio)) + 1)
        for region_id, ratio in ratios.items()
    }


def _ocr_region_text(region: LayoutRegion) -> str:
    return " ".join(line.text for line in region.ocr_lines).strip()


def _has_section_prefix(text: str) -> bool:
    """A section number followed by mostly alphabetic text."""
    match = _SECTION_PREFIX_RE.match(text)
    if not match:
        return False
    rest = [character for character in text[match.end():] if not character.isspace()]
    return bool(rest) and sum(character.isdigit() for character in rest) / len(rest) < _SECTION_PREFIX_MAX_DIGIT_SHARE


def _assign_typography_levels(pages: list[StructuredPage]) -> list[StructuredPage]:
    """Typography pass (native font metrics, or the §28 OCR fallback when the
    document has no native font size at all) over already merged pages."""
    # Collect native and OCR sizes separately so the clustering always uses
    # consistent units.  Native font_size values are in PDF points; OCR bbox
    # heights come from rendered pixels back-converted to page coordinates and
    # may carry a different numeric scale.  Mixing them against a body_median
    # computed from native points would produce spurious large-ratio clusters
    # that push native headings to H6.
    title_font_sizes_native: list[tuple[int, str, float]] = []
    title_font_sizes_ocr: list[tuple[int, str, float]] = []
    body_sizes: list[float] = []
    # Collect OCR line heights for the OCR-aware fallback (§28).
    body_ocr_heights: list[float] = []

    for page in pages:
        for region in page.regions:
            sizes = [
                token.font_size
                for line in region.native_lines
                for token in line.tokens
                if token.font_size is not None and token.font_size > 0
            ]
            if region.kind == RegionKind.TITLE and _region_has_alphanumeric_text(region):
                if sizes:
                    title_font_sizes_native.append(
                        (page.page_index, region.region_id, statistics.median(sizes))
                    )
                else:
                    ocr_h = _ocr_region_height(region)
                    if ocr_h is not None and ocr_h > 0:
                        title_font_sizes_ocr.append(
                            (page.page_index, region.region_id, ocr_h)
                        )
            elif region.kind not in {
                RegionKind.HEADER,
                RegionKind.FOOTER,
                RegionKind.TABLE,
                RegionKind.DECORATIVE,
            }:
                body_sizes.extend(sizes)
                body_ocr_heights.extend(_region_ocr_heights(region))

    body_median = statistics.median(body_sizes) if body_sizes else None
    body_p75 = _percentile(body_sizes, 0.75) if body_sizes else None
    body_ocr_height_median = statistics.median(body_ocr_heights) if body_ocr_heights else None

    # OCR path (§28) is used only when there is no native font-size evidence at
    # all — neither from body regions nor from title regions.  When any native
    # font_size is present we always prefer the native path because it is more
    # accurate than the OCR-box-height heuristic.
    has_any_native_font_size = bool(body_sizes)
    if not has_any_native_font_size:
        # Also check title regions for native font evidence.
        for page in pages:
            for region in page.regions:
                if region.kind == RegionKind.TITLE:
                    title_native_sizes = [
                        token.font_size
                        for line in region.native_lines
                        for token in line.tokens
                        if token.font_size is not None and token.font_size > 0
                    ]
                    if title_native_sizes:
                        has_any_native_font_size = True
                        break
            if has_any_native_font_size:
                break

    use_ocr_path = not has_any_native_font_size and body_ocr_height_median is not None

    # Select the title size list that matches the active path's unit system.
    # Native path: use only native font sizes (points) to avoid mixing pixel-scale
    # OCR heights into the clustering against a point-scale body_median.
    # OCR path: use only OCR bbox heights (page-coord pixels) since no native
    # font metrics are available.
    title_font_sizes = title_font_sizes_ocr if use_ocr_path else title_font_sizes_native

    valid_scores: dict[str, float] = {}
    title_regions: dict[str, LayoutRegion] = {}
    for page in pages:
        for region in page.regions:
            if region.kind == RegionKind.TITLE and _region_has_alphanumeric_text(region):
                title_regions[region.region_id] = region
                if not use_ocr_path:
                    score = _heading_candidate_score(
                        region,
                        body_font_median=body_median,
                        body_font_p75=body_p75,
                        page_bbox=page.bbox,
                    )
                else:
                    # OCR-aware fallback (§28): no native font metrics available.
                    score = _heading_candidate_score_ocr(
                        region,
                        body_ocr_height_median=body_ocr_height_median,
                        page_bbox=page.bbox,
                    )
                valid_scores[region.region_id] = score

    # Effective body reference for native path; for OCR fallback it may be None.
    effective_body_median = body_median
    effective_body_p75 = body_p75

    # Convert punctuation-only and weak title predictions back to ordinary
    # text before assembly. This makes the rejection invariant independent of
    # the renderer.
    pages = [
        dataclasses.replace(
            page,
            regions=[
                dataclasses.replace(region, kind=RegionKind.TEXT, heading_level=None)
                if (
                    region.kind == RegionKind.TITLE
                    and (
                        not _region_has_alphanumeric_text(region)
                        or not (
                            _heading_is_accepted_ocr(
                                region,
                                valid_scores.get(region.region_id, 0.0),
                                body_ocr_height_median=body_ocr_height_median,
                            )
                            if use_ocr_path
                            else _heading_is_accepted(
                                region,
                                valid_scores.get(region.region_id, 0.0),
                                body_font_median=effective_body_median,
                                body_font_p75=effective_body_p75,
                            )
                        )
                    )
                )
                else region
                for region in page.regions
            ],
        )
        for page in pages
    ]
    if not title_font_sizes:
        return pages

    # For level clustering, normalize by body reference (native or OCR height).
    # VQ-18: expand to up to 6 clusters to support H1-H6 when sufficient
    # typographic distinction is present in the document.
    cluster_ref = effective_body_median if effective_body_median else body_ocr_height_median
    values = sorted((size / cluster_ref if cluster_ref else size for _, _, size in title_font_sizes), reverse=True)
    clusters: list[float] = []
    for value in values:
        if not clusters or clusters[-1] - value > 0.12:
            clusters.append(value)
    clusters = clusters[:6]

    level_map: dict[str, int] = {}
    for _, region_id, font_size in title_font_sizes:
        ratio = font_size / cluster_ref if cluster_ref else font_size
        region = title_regions.get(region_id)
        accepted = (
            _heading_is_accepted_ocr(
                region,
                valid_scores.get(region_id, 0.0),
                body_ocr_height_median=body_ocr_height_median,
            )
            if use_ocr_path
            else _heading_is_accepted(
                region,
                valid_scores.get(region_id, 0.0),
                body_font_median=effective_body_median,
                body_font_p75=effective_body_p75,
            )
        ) if region is not None else False
        if not accepted:
            continue
        cluster = min(range(len(clusters)), key=lambda index: abs(clusters[index] - ratio)) if clusters else 0
        level_map[region_id] = min(6, cluster + 1)

    # Override: headings that carry an explicit markdown prefix (e.g. "### Heading")
    # encode their level in the prefix count — use that directly instead of the
    # font-size cluster assignment, which cannot distinguish body-weight headings.
    for page in pages:
        for region in page.regions:
            if region.kind == RegionKind.TITLE:
                text = " ".join(line.text for line in region.native_lines).strip()
                m = re.match(r"^(#{1,6})\s+", text)
                if m:
                    level_map[region.region_id] = len(m.group(1))

    new_pages = []
    for page in pages:
        new_regions = [
            dataclasses.replace(region, heading_level=level_map.get(region.region_id))
            if region.kind == RegionKind.TITLE
            else region
            for region in page.regions
        ]
        new_pages.append(dataclasses.replace(page, regions=new_regions))
    return new_pages


def _region_has_alphanumeric_text(region: LayoutRegion) -> bool:
    return any(
        character.isalnum()
        for line in [*region.native_lines, *region.ocr_lines]
        for character in line.text
    )


def _percentile(values: list[float], fraction: float) -> float:
    """Return the value at *fraction* of the sorted *values* list.

    Uses nearest-rank interpolation.  Returns 0.0 for an empty list.
    *fraction* should be in [0, 1]; values outside that range are clamped by
    the index bounds.
    """
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * fraction))))
    return ordered[index]


def _heading_candidate_score(
    region: LayoutRegion,
    *,
    body_font_median: float | None = None,
    body_font_p75: float | None = None,
    page_bbox: BBox | None = None,
) -> float:
    """Score heading evidence without relying on uppercase or lexical names."""
    text = " ".join(line.text for line in region.native_lines).split()
    text = " ".join(text).strip()
    if not any(character.isalnum() for character in text):
        return 0.0
    tokens = [token for line in region.native_lines for token in line.tokens if token.text.strip()]
    sizes = [token.font_size for token in tokens if token.font_size and token.font_size > 0]
    median_size = statistics.median(sizes) if sizes else region.bbox.height
    score = 0.5
    if body_font_median and body_font_median > 0:
        ratio = median_size / body_font_median
        score += min(2.2, max(0.0, (ratio - 1.0) * 2.0))
    if body_font_p75 and median_size >= body_font_p75:
        score += 0.35
    if any((token.font_weight or 0) >= 600 or "bold" in (token.font_name or "").casefold() for token in tokens):
        score += 0.45
    line_heights = [line.bbox.height for line in region.native_lines if line.bbox.height > 0]
    if line_heights:
        score += min(0.35, max(line_heights) / max(region.bbox.height, 1.0))
    if page_bbox is not None:
        if abs(region.bbox.cx - page_bbox.cx) <= page_bbox.width * 0.16:
            score += 0.25
        if region.bbox.y0 <= page_bbox.y0 + page_bbox.height * 0.20:
            score += 0.15
        if region.bbox.y1 >= page_bbox.y1 - page_bbox.height * 0.15 and not any(
            (token.font_weight or 0) >= 600 or "bold" in (token.font_name or "").casefold()
            for token in tokens
        ):
            if not body_font_median or median_size <= body_font_median * 1.20:
                score -= 0.45
    if len(text) <= 90:
        score += 0.15
    if re.match(r"^(?:\d+(?:\.\d+)*|[A-Z](?:\.\d+)*)[.)]?\s+", text):
        score += 0.15
    # Capitalization is deliberately only a weak signal.
    if text[:1].isupper() and not text.isupper():
        score += 0.05
    if len(text) <= 40 and score < 2.0:
        score -= 0.25
    return max(0.0, score)


def _heading_is_accepted(
    region: LayoutRegion,
    score: float,
    *,
    body_font_median: float | None,
    body_font_p75: float | None,
) -> bool:
    """Return ``True`` when *region* should be kept as a heading.

    A region passes when:

    * Its *score* meets *HEADING_ACCEPTANCE_THRESHOLD*, **and**
    * At least one of the following independent signals is present:

      - Median font size is at least 1.15× the body median (or 1.10× the 75th
        percentile body size when available).
      - The region contains at least one bold token.
      - The region text begins with a numbered or lettered section prefix such
        as ``"1."`` or ``"A.1)``.

    When no body font reference is available the score threshold alone governs
    acceptance.
    """
    if score < HEADING_ACCEPTANCE_THRESHOLD:
        return False
    if body_font_median is None or body_font_median <= 0:
        return True

    tokens = [token for line in region.native_lines for token in line.tokens if token.text.strip()]
    sizes = [token.font_size for token in tokens if token.font_size and token.font_size > 0]
    median_size = statistics.median(sizes) if sizes else region.bbox.height
    is_bold = any(
        (token.font_weight or 0) >= 600 or "bold" in (token.font_name or "").casefold()
        for token in tokens
    )
    text = " ".join(line.text for line in region.native_lines).strip()
    has_numbered_prefix = bool(re.match(r"^(?:\d+(?:\.\d+)*|[A-Z](?:\.\d+)*)[.)]?\s+", text))
    has_markdown_prefix = bool(re.match(r"^#{1,6}\s+\S", text))
    size_signal = median_size >= body_font_median * 1.15
    if body_font_p75 is not None:
        size_signal = size_signal or median_size >= body_font_p75 * 1.10
    return size_signal or is_bold or has_numbered_prefix or has_markdown_prefix


def _merge_heading_fragments(page: StructuredPage) -> StructuredPage:
    """Join adjacent title lines when style and geometry prove one heading."""
    merged: list[LayoutRegion] = []
    for region in page.regions:
        if merged and _can_merge_heading_fragments(merged[-1], region):
            previous = merged[-1]
            merged[-1] = dataclasses.replace(
                previous,
                bbox=BBox.union_all([previous.bbox, region.bbox]),
                native_lines=[*previous.native_lines, *region.native_lines],
                ocr_tokens=[*previous.ocr_tokens, *region.ocr_tokens],
                # The assembly renders OCR regions from ``ocr_lines``: merging
                # OCR title fragments must keep the second fragment's lines.
                ocr_lines=[*previous.ocr_lines, *region.ocr_lines],
            )
        else:
            merged.append(region)
    return dataclasses.replace(page, regions=merged)


def _can_merge_heading_fragments(first: LayoutRegion, second: LayoutRegion) -> bool:
    """Return ``True`` when *first* and *second* should be joined into one heading.

    Both regions must be ``TITLE``-kind and contain alphanumeric text.  The
    merge is allowed only when all of the following hold:

    * The vertical gap between the bottom of *first* and the top of *second*
      does not exceed 75 % of the smaller region height (allowing for generous
      line spacing but rejecting paragraph breaks).
    * The left edges are within one line-height of each other (same column).
    * Median font sizes differ by no more than 18 % of the first region's size.
    * When both regions have a single consistent font name, those names must
      match.
    * Median font weights, when available, differ by no more than 150 units.
    """
    if first.kind != RegionKind.TITLE or second.kind != RegionKind.TITLE:
        return False
    if first.ocr_flow is not None and second.ocr_flow is not None and first.ocr_flow != second.ocr_flow:
        # Separate text flows of an engine's column policy (a column heading
        # never continues the page title or another column's heading).
        return False
    if not _region_has_alphanumeric_text(first) or not _region_has_alphanumeric_text(second):
        return False
    vertical_gap = second.bbox.y0 - first.bbox.y1
    horizontal_gap = second.bbox.x0 - first.bbox.x1
    min_height = min(first.bbox.height, second.bbox.height)
    # VQ-18: allow horizontal fragment merging when two TITLE regions are on the
    # same line (negligible vertical gap, second starts right of first).
    # "Same line" means the second bbox begins at or before the first ends vertically,
    # AND the second bbox starts to the right of the first (word fragments).
    same_line = (
        -min_height * 0.50 <= vertical_gap <= min_height * 0.20
        and horizontal_gap >= 0
    )
    if same_line:
        # On the same baseline, accept if horizontal gap is small relative to font size.
        if horizontal_gap > max(24.0, min_height * 2.0):
            return False
    else:
        if vertical_gap < -2.0 or vertical_gap > max(8.0, min_height * 0.75):
            return False
        if abs(first.bbox.x0 - second.bbox.x0) > max(12.0, min_height):
            return False
    first_style = _heading_style(first)
    second_style = _heading_style(second)
    if first_style[0] is not None and second_style[0] is not None:
        if abs(first_style[0] - second_style[0]) > max(2.0, first_style[0] * 0.18):
            return False
    if first_style[1] and second_style[1] and first_style[1] != second_style[1]:
        return False
    first_weight = _heading_weight(first)
    second_weight = _heading_weight(second)
    if first_weight is not None and second_weight is not None and abs(first_weight - second_weight) > 150:
        return False
    return True


def _heading_style(region: LayoutRegion) -> tuple[float | None, str | None]:
    tokens = [token for line in region.native_lines for token in line.tokens if token.text.strip()]
    sizes = [token.font_size for token in tokens if token.font_size and token.font_size > 0]
    fonts = [token.font_name for token in tokens if token.font_name]
    return (
        statistics.median(sizes) if sizes else None,
        fonts[0] if fonts and all(font == fonts[0] for font in fonts) else None,
    )


def _heading_weight(region: LayoutRegion) -> float | None:
    weights = [
        float(token.font_weight)
        for line in region.native_lines
        for token in line.tokens
        if token.font_weight is not None
    ]
    return statistics.median(weights) if weights else None


# ---------------------------------------------------------------------------
# §28 — OCR-aware heading detection helpers
# ---------------------------------------------------------------------------

def _ocr_region_height(region: LayoutRegion) -> float | None:
    """Return the median OCR line height for *region*, or ``None`` if unavailable."""
    heights = [
        line.bbox.height
        for line in region.ocr_lines
        if line.bbox.height > 0
    ]
    return statistics.median(heights) if heights else None


def _region_ocr_heights(region: LayoutRegion) -> list[float]:
    """Return all positive OCR line heights for body-median computation."""
    return [line.bbox.height for line in region.ocr_lines if line.bbox.height > 0]


def _heading_candidate_score_ocr(
    region: LayoutRegion,
    *,
    body_ocr_height_median: float | None,
    page_bbox: BBox | None = None,
) -> float:
    """Score a TITLE region using OCR line geometry when native font metrics are absent (§28).

    Features (all geometry-based, no font metadata required):

    - **Height ratio** — median OCR line height vs body median.  Lines taller
      than the body baseline score higher.  When no body reference exists the
      region bbox height is used as a self-referential proxy.
    - **Numbered prefix** — section numbering patterns add evidence
      (``1.``, ``1.1``, ``A.``, etc.).
    - **Page position** — proximity to the top third of the page adds a small
      bonus; proximity to the bottom third reduces score.
    - **Centering** — horizontally centred text is often a heading.
    - **Short text** — headings rarely exceed 90 characters.
    - **Vertical isolation** — regions with no direct neighbour above/below
      are more likely to be structural markers.
    """
    text = " ".join(line.text for line in region.ocr_lines).strip()
    if not text:
        text = " ".join(line.text for line in region.native_lines).strip()
    if not any(character.isalnum() for character in text):
        return 0.0

    ocr_height = _ocr_region_height(region)
    box_height = ocr_height if ocr_height is not None else region.bbox.height

    score = 0.5

    if body_ocr_height_median and body_ocr_height_median > 0:
        ratio = box_height / body_ocr_height_median
        score += min(2.2, max(0.0, (ratio - 1.0) * 2.0))
    else:
        # Self-referential: taller regions within the page are heading candidates.
        if page_bbox is not None and page_bbox.height > 0:
            relative_height = box_height / (page_bbox.height * 0.03)
            score += min(1.0, max(0.0, relative_height - 1.0) * 0.5)

    # Numbered section prefix is strong independent evidence.
    if re.match(r"^(?:\d+(?:\.\d+)*|[A-Z](?:\.\d+)*)[.)]?\s+", text):
        score += 0.45

    # ALL-CAPS short line is a weak heading signal (could be header leakage — keep small).
    if text.isupper() and len(text) <= 60:
        score += 0.10

    if page_bbox is not None:
        # Proximity to page top.
        if region.bbox.y0 <= page_bbox.y0 + page_bbox.height * 0.20:
            score += 0.15
        # Horizontal centering.
        if abs(region.bbox.cx - page_bbox.cx) <= page_bbox.width * 0.16:
            score += 0.20
        # Bottom proximity penalty (likely footer / caption).
        if region.bbox.y1 >= page_bbox.y1 - page_bbox.height * 0.12:
            score -= 0.40

    # Short text is a positive signal.
    if len(text) <= 90:
        score += 0.15
    # Very long text is unlikely to be a heading.
    if len(text) > 200:
        score -= 0.40

    return max(0.0, score)


def _heading_is_accepted_ocr(
    region: LayoutRegion,
    score: float,
    *,
    body_ocr_height_median: float | None,
) -> bool:
    """Return ``True`` when *region* should be kept as a heading in the OCR path (§28).

    Acceptance requires both a score above the threshold and at least one of:
    - OCR line height is at least 1.15× the body OCR median.
    - The text begins with a numbered section prefix.
    - Score is especially high (>= 2.0), suggesting unambiguous heading geometry.
    """
    if score < HEADING_ACCEPTANCE_THRESHOLD:
        return False
    if body_ocr_height_median is None or body_ocr_height_median <= 0:
        # No reference: accept on score alone (conservative fallback).
        return score >= HEADING_ACCEPTANCE_THRESHOLD

    ocr_height = _ocr_region_height(region)
    box_height = ocr_height if ocr_height is not None else region.bbox.height
    size_signal = box_height >= body_ocr_height_median * 1.15

    text = " ".join(line.text for line in region.ocr_lines).strip()
    if not text:
        text = " ".join(line.text for line in region.native_lines).strip()
    has_numbered_prefix = bool(re.match(r"^(?:\d+(?:\.\d+)*|[A-Z](?:\.\d+)*)[.)]?\s+", text))

    return size_signal or has_numbered_prefix or score >= 2.0
