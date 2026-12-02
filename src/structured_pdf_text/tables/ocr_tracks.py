"""Structure from accepted OCR observations, without another OCR request."""
from dataclasses import replace

from structured_pdf_text.document import LayoutRegion, RegionDecision, RegionKind, RegionQuality, TableMethod
from structured_pdf_text.ocr.pipeline.text_columns import crosses_gutter
from structured_pdf_text.ocr.reconstruct import ocr_text_column_layout, reconstruct_ocr_lines
from .headers import infer_visual_header_rows
from .text_tracks import detect_borderless_tables


def detect_ocr_track_tables(page, regions, image, claimed_tables, text_columns=None, *, structure_engine=None,
                            page_tokens=()):
    """Reuse recurrent-track classification within a composed raster scope.

    The native detector normally sees only native lines. This adapter admits
    already integrated regional OCR to the same classifier; geometry and text
    remain the original evidence. Ruled/merged candidates take precedence.
    An engine's ``text_columns`` policy (``ocr.pipeline.text_columns``) vetoes
    candidates crossed by a gutter between columns of running text.

    ``page_tokens`` is the page OCR. On a scan whose page OCR is not the
    primary text, no region carries it yet, and a table without vertical
    rules (which the raster grid search cannot see) was never classified
    (V9 p76). Page tokens that no region carries are offered to the same
    classifier per image, under the same checks.
    """
    from structured_pdf_text.ocr.image_views import canonicalize_page_image

    image_boxes = [item.bbox for item in page.objects.images if item.bbox is not None]
    if not image_boxes:
        return []
    claimed = [f.bbox for table in claimed_tables for f in table.page_fragments
               if f.bbox is not None and f.page_index == page.page_index]
    output = []
    carried = {id(token) for region in regions for token in (region.ocr_tokens or ())}
    loose = [token for token in page_tokens if id(token) not in carried and token.text.strip()]
    views = list(regions)
    for index, image_box in enumerate(image_boxes, start=1):
        inside = [token for token in loose
                  if image_box.x0 <= token.bbox.cx <= image_box.x1 and image_box.y0 <= token.bbox.cy <= image_box.y1]
        if inside:
            views.append(LayoutRegion(
                region_id=f"page-{page.page_index + 1}:page-ocr-{index}", kind=RegionKind.TEXT, bbox=image_box,
                layout_confidence=1.0, native_lines=[], ocr_tokens=inside,
                quality=RegionQuality(RegionDecision.KEEP_NATIVE), ocr_lines=[],
            ))
    raster = canonicalize_page_image(image, page.objects.rotation)
    try:
        for region in views:
            if region.kind in {RegionKind.HEADER, RegionKind.FOOTER, RegionKind.DECORATIVE} or not region.ocr_tokens:
                continue
            lines = reconstruct_ocr_lines(region.ocr_tokens, page.page_index, page.bbox,
                                          dehyphenate=False, page_rotation=page.objects.rotation)
            view = replace(region, native_lines=lines)
            # One gutter source per engine: the Paddle text-column policy, or
            # the engine line identity (Tesseract); never both.
            # The facade always hands a policy (the legacy one is disabled);
            # only an enabled engine policy replaces the line-identity gutters.
            engine_columns = text_columns is not None and getattr(text_columns, "enabled", False)
            gutters, slope = (text_columns.layout(region.ocr_tokens, page.bbox) if engine_columns
                              else ocr_text_column_layout(region.ocr_tokens, page.bbox, page.objects.rotation))
            for table in detect_borderless_tables(page, view, f"{region.region_id}:ocr-tracks"):
                box = table.page_fragments[0].bbox
                if (crosses_gutter if engine_columns else _crosses_text_column_gutter)(box, gutters, slope):
                    # Prose columns recur on the same x tracks as a borderless
                    # table; the engine's line observations show text flows
                    # (Paddle policy or Tesseract line identity, T3-P17).
                    continue
                if not any(image_box.x0-3 <= box.x0 and image_box.y0-3 <= box.y0
                           and box.x1 <= image_box.x1+3 and box.y1 <= image_box.y1+3
                           for image_box in image_boxes):
                    continue
                if any(box.overlap_ratio(existing) >= .5 or existing.overlap_ratio(box) >= .5
                       for existing in claimed):
                    continue
                texts = [c.text for c in table.cells if c.text.strip()]
                if not any(any(ch.isalpha() for ch in text) and (
                        sum(ch.isalpha() for ch in text) >= 3 or any(ch.isdigit() for ch in text))
                           for text in texts):
                    # Recurrent circles/ticks alone cannot establish a table.
                    continue
                admission = getattr(structure_engine, "accept_ocr_tracks", None)
                if callable(admission) and not admission(table):
                    continue
                if _illegible(table):
                    continue
                table.method = TableMethod.VISUAL_MODEL
                table.header_rows = infer_visual_header_rows(table.cells, raster, page.bbox)
                output.append(table)
                claimed.append(box)
    finally:
        if raster is not image and hasattr(raster, "close"):
            raster.close()
    return output


def _crosses_text_column_gutter(box, gutters, slope: float = 0.0) -> bool:
    """Whether a validated running-text gutter runs through most of *box*.

    Gutters are expressed in the frame rectified by ``slope`` (see
    ``ocr_text_column_layout``); the box corners are mapped to it.
    """
    corners = [(x, y) for x in (box.x0, box.x1) for y in (box.y0, box.y1)]
    xs = [x + slope * y for x, y in corners]
    ys = [y - slope * x for x, y in corners]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    for mid, top, bottom in gutters:
        overlap = min(y1, bottom) - max(y0, top)
        if x0 < mid < x1 and overlap >= 0.5 * max(y1 - y0, 1.0):
            return True
    return False


def _illegible(table) -> bool:
    """Whether the OCR the track table rests on is too unreliable to give structure.

    The rows and columns of a track table come from the alignment of its
    words alone; garbled OCR aligns at random (V11 p75: a 3×2 "table" of
    fragments, 45 % of its tokens below 0.6 confidence; the track tables that
    match the references have none).
    """
    confidences = [token.confidence for cell in table.cells for token in cell.tokens
                   if token.text.strip() and getattr(token, "confidence", None) is not None]
    return bool(confidences) and sum(value < 0.6 for value in confidences) > 0.20 * len(confidences)
