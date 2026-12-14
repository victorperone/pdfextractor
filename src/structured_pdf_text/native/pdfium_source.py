"""PDFium-backed native evidence source.

Wraps ``pypdfium2`` to extract immutable, loss-minimising evidence from a PDF
file. The source deliberately does not perform layout, OCR, deduplication, or
reading-order decisions — those are downstream consumers of the evidence it
produces.

Key responsibilities:
- PDF header validation and security limit enforcement
- Per-page character extraction with full typographic metadata
- Page object enumeration (images, paths, annotations)
- PDF structure-tree harvesting
- Coordinate-system normalisation to a top-left origin (y grows down)
"""
from __future__ import annotations

import ctypes
import functools
import math
import re
import threading
from dataclasses import replace as _dataclass_replace
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from structured_pdf_text.config import DocumentContext, ExtractorConfig
from structured_pdf_text.document import (
    AnnotationEvidence,
    ImageEvidence,
    NativeCharacter,
    NativeObjectEvidence,
    NativeObjectSummary,
    NativePageEvidence,
    PathEvidence,
    StructureTreeEvidence,
)
from structured_pdf_text.geometry import BBox, Point
from structured_pdf_text.visibility import glyph_pixel_box, inkless_glyphs

# Analysis raster for glyph visibility: thin glyphs need a few pixels each.
GLYPH_VISIBILITY_SCALE = 2.0

try:
    import pypdfium2 as pdfium
    import pypdfium2.raw as pdfium_c
except Exception:  # pragma: no cover - exercised only when dependency is missing
    pdfium = None
    pdfium_c = None


class PdfiumUnavailableError(RuntimeError):
    pass


_PDFIUM_LOCK = threading.RLock()


def _pdfium_serialized(method):
    """Serialize every source operation that may enter PDFium's native code."""
    @functools.wraps(method)
    def wrapped(*args, **kwargs):
        with _PDFIUM_LOCK:
            return method(*args, **kwargs)
    return wrapped


class PdfiumNativeEvidenceSource:
    """Collect immutable, loss-minimizing evidence exposed by PDFium.

    This class deliberately does not perform layout, OCR, deduplication or
    reading-order decisions. Those are consumers of this evidence and must
    not mutate it.
    """

    def __init__(
        self,
        path: str | Path,
        config: ExtractorConfig | None = None,
        password: str | None = None,
    ) -> None:
        self.path = Path(path)
        self.config = config or ExtractorConfig()
        self.password = password
        self._doc: Any | None = None
        # Separate handle whose pages are edited (text removed) for visibility
        # analysis; the evidence document is never modified.
        self._scratch_doc: Any | None = None
        self._context: DocumentContext | None = None
        self._metrics: dict[str, int] = {
            "document_acquisitions": 0,
            "page_acquisitions": 0,
            "textpage_acquisitions": 0,
            "render_calls": 0,
            "character_iterations": 0,
            "object_iterations": 0,
            "annotation_iterations": 0,
            "ffi_calls_estimated": 0,
        }

    def __enter__(self) -> PdfiumNativeEvidenceSource:
        self.open()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    @_pdfium_serialized
    def open(self) -> DocumentContext:
        """Open and validate the PDF, returning a ``DocumentContext``.

        Validates the ``%PDF-`` file header, checks file size and page count
        against the configured security limits, and loads the document via
        ``pypdfium2``. Idempotent: calling ``open`` more than once returns the
        cached context. Raises ``PdfiumUnavailableError`` when ``pypdfium2`` is
        not installed.
        """
        if self._doc is not None and self._context is not None:
            return self._context
        if pdfium is None:
            raise PdfiumUnavailableError("pypdfium2 is not installed")
        if not self.path.exists():
            raise FileNotFoundError(self.path)
        self._validate_header()
        size = self.path.stat().st_size
        if size > self.config.security_limits.max_file_size_bytes:
            raise ValueError(
                f"PDF exceeds max_file_size_bytes: {size} > "
                f"{self.config.security_limits.max_file_size_bytes}"
            )
        kwargs: dict[str, Any] = {}
        if self.password is not None:
            kwargs["password"] = self.password
        self._doc = pdfium.PdfDocument(str(self.path), **kwargs)
        self._record_metric("document_acquisitions")
        self._record_metric("ffi_calls_estimated")
        page_count = len(self._doc)
        if page_count > self.config.security_limits.max_pages:
            self.close()
            raise ValueError(
                f"PDF exceeds max_pages: {page_count} > {self.config.security_limits.max_pages}"
            )
        self._context = DocumentContext(
            path=self.path,
            page_count=page_count,
            pdfium_version=_pdfium_version(),
            config=self.config,
        )
        return self._context

    @_pdfium_serialized
    def extract_page(self, page_index: int) -> NativePageEvidence:
        """Extract immutable native evidence for a single page.

        Acquires the PDFium text-page, iterates every character to populate
        ``NativeCharacter`` objects with bounding boxes, typography, and flags,
        then enumerates page objects (images, paths) and annotations. Coordinates
        are transformed from PDFium's bottom-left origin to the canonical top-left
        origin (y grows down). Closes the text-page and page objects before
        returning; the returned ``NativePageEvidence`` is safe to hold
        indefinitely without holding the document open.
        """
        if self._doc is None:
            self.open()
        if self._doc is None:
            raise RuntimeError("Document failed to open")
        if page_index < 0 or page_index >= len(self._doc):
            raise IndexError(f"page_index out of range: {page_index}")

        page = self._doc[page_index]
        self._record_metric("page_acquisitions")
        try:
            width, height = (float(value) for value in page.get_size())
            media_box = _get_page_box(page, "get_mediabox")
            crop_box = _get_page_box(page, "get_cropbox")
            page_box = _get_page_box(page, "get_bbox") or crop_box or media_box
            if page_box is None:
                page_box = (0.0, 0.0, width, height)
            if crop_box is None:
                crop_box = page_box
            if media_box is None:
                media_box = crop_box

            # PDFium's effective page bbox is the coordinate frame used by
            # text/object bounds and rendering. Some third-party PDFs retain
            # stale inherited MediaBox/CropBox values that disagree with this
            # effective frame; using those values shifts every native object
            # relative to the rendered image. A valid non-zero CropBox is
            # already reflected in get_bbox(), so it remains supported here.
            origin_x = float(page_box[0])
            origin_y = float(page_box[1])
            canvas_width = max(float(page_box[2]) - origin_x, 0.0) or width
            canvas_height = max(float(page_box[3]) - origin_y, 0.0) or height
            canonical_page_bbox = _canonical_page_box(page_box, origin_x, origin_y, canvas_width, canvas_height)
            canonical_crop_bbox = _canonical_page_box(crop_box, origin_x, origin_y, canvas_width, canvas_height)
            canonical_media_bbox = _canonical_page_box(media_box, origin_x, origin_y, canvas_width, canvas_height)
            rotation = int(getattr(page, "get_rotation", lambda: 0)() or 0)

            textpage = page.get_textpage()
            self._record_metric("textpage_acquisitions")
            try:
                characters, character_capabilities = self._extract_characters(
                    textpage,
                    page_index,
                    canvas_height,
                    origin_x,
                    origin_y,
                )
                extracted_text = _get_full_text(textpage)
                objects = self._extract_objects(
                    page,
                    textpage,
                    page_index,
                    canonical_page_bbox,
                    canonical_crop_bbox,
                    canonical_media_bbox,
                    canvas_height,
                    origin_x,
                    origin_y,
                    rotation,
                )
            finally:
                close = getattr(textpage, "close", None)
                if callable(close):
                    close()

            structure_tree = _extract_structure_tree(page)
            objects = _with_structure_tree(objects, structure_tree)
            # M3: replace text of characters whose unicode mapping failed using
            # ActualText from the structure tree, when available.
            if structure_tree.available and structure_tree.raw_summary:
                actual_text_index = _build_actual_text_index(structure_tree.raw_summary)
                if actual_text_index:
                    characters = apply_actual_text_fallback(characters, actual_text_index)
            self._record_extraction_metrics(
                len(characters),
                character_capabilities,
                len(objects.objects),
                len(objects.annotations),
                structure_tree.node_count or 0,
            )
            capabilities = {
                **character_capabilities,
                **objects.capabilities,
                "page_media_box": media_box is not None,
                "page_crop_box": crop_box is not None,
                "page_bbox": page_box is not None,
                "page_rotation": hasattr(page, "get_rotation"),
                "structure_tree": structure_tree.available,
            }
            return NativePageEvidence(
                page_index=page_index,
                bbox=canonical_page_bbox,
                characters=tuple(characters),
                objects=objects,
                extracted_text=extracted_text,
                capabilities=capabilities,
            )
        finally:
            page.close()

    @_pdfium_serialized
    def render_page(self, page_index: int, scale: float = 0.5) -> Any:
        """Render a low-resolution diagnostic image while the document is open."""
        if self._doc is None:
            self.open()
        if self._doc is None:
            raise RuntimeError("Document failed to open")
        if page_index < 0 or page_index >= len(self._doc):
            raise IndexError(f"page_index out of range: {page_index}")
        page = self._doc[page_index]
        self._record_metric("page_acquisitions")
        self._record_metric("render_calls")
        # Page acquisition, render, bitmap conversion and two closes are
        # explicit binding transitions made by this method.
        self._record_metric("ffi_calls_estimated", 5)
        try:
            width, height = (float(value) for value in page.get_size())
            effective_scale = _bounded_render_scale(width, height, float(scale), self.config)
            bitmap = page.render(scale=effective_scale, rev_byteorder=True)
            try:
                return bitmap.to_pil().convert("RGB")
            finally:
                bitmap.close()
        finally:
            page.close()

    @_pdfium_serialized
    def hidden_glyphs(
        self,
        page_index: int,
        characters: Any,
        page_bbox: BBox,
        rotation: int = 0,
        scale: float = GLYPH_VISIBILITY_SCALE,
    ) -> frozenset[int] | None:
        """Char indices whose glyphs leave no ink in the rendered page.

        Returns None when this PDFium build cannot attribute glyphs to text
        objects; callers then fall back to the pixel occlusion heuristic.

        A glyph is visible only if removing its text object changes the page
        raster inside its box, so paint order decides: a later opaque path or
        image, a same-color background, clipping or an invisible render mode
        all hide it. The page is rendered once as is and once without any text
        object. Where a glyph overlaps a glyph of another text object (e.g. a
        white label drawn over a redaction bar that covers the original text),
        the ink is attributed by rendering without that single object.
        """
        if self._doc is None:
            self.open()
        if self._doc is None or pdfium_c is None:
            raise RuntimeError("Document failed to open")
        if not all(_has_raw_function(name) for name in (
                "FPDFText_GetTextObject", "FPDFPage_RemoveObject", "FPDFFormObj_RemoveObject")):
            return None
        glyphs = [character for character in characters if character.text.strip()]
        if not glyphs:
            return frozenset()
        if self._scratch_doc is None:
            kwargs: dict[str, Any] = {} if self.password is None else {"password": self.password}
            self._scratch_doc = pdfium.PdfDocument(str(self.path), **kwargs)
            self._record_metric("document_acquisitions")
        page = self._doc[page_index]
        self._record_metric("page_acquisitions")
        try:
            width, height = (float(value) for value in page.get_size())
            effective = _bounded_render_scale(width, height, float(scale), self.config)
            full = self._render_gray(page, effective)
            textpage = page.get_textpage()
            self._record_metric("textpage_acquisitions")
            try:
                paths = {_handle_address(obj): path for path, obj in _text_object_paths(page.raw)}
                owner = {
                    character.char_index: paths.get(_handle_address(
                        pdfium_c.FPDFText_GetTextObject(textpage.raw, character.char_index)))
                    for character in glyphs
                }
            finally:
                textpage.close()
            boxes = {
                character.char_index: box for character in glyphs
                if (box := glyph_pixel_box(character.bbox, page_bbox, rotation, full.size)) is not None
            }
            hidden = inkless_glyphs(full, self._render_without(page_index, list(paths.values()), effective), boxes)
            by_owner: dict[Any, list[int]] = {}
            for index, path in owner.items():
                by_owner.setdefault(path, []).append(index)
            ambiguous = _objects_overlapping_other_text(boxes, owner, hidden)
            for path in ambiguous:
                own = {index: boxes[index] for index in by_owner[path] if index in boxes}
                hidden |= inkless_glyphs(full, self._render_without(page_index, [path], effective), own)
            return frozenset(hidden)
        finally:
            page.close()

    def _render_gray(self, page: Any, scale: float) -> Any:
        self._record_metric("render_calls")
        bitmap = page.render(scale=scale, rev_byteorder=True)
        try:
            return bitmap.to_pil().convert("L")
        finally:
            bitmap.close()

    def _render_without(self, page_index: int, paths: list[tuple[int, ...]], scale: float) -> Any:
        """Render a scratch copy of the page without the given text objects."""
        page = self._scratch_doc[page_index]
        self._record_metric("page_acquisitions")
        try:
            # Deepest/last first keeps the remaining sibling indices valid.
            for path in sorted(paths, reverse=True):
                parent, get, remove = page.raw, pdfium_c.FPDFPage_GetObject, pdfium_c.FPDFPage_RemoveObject
                for index in path[:-1]:
                    parent = get(parent, index)
                    get, remove = pdfium_c.FPDFFormObj_GetObject, pdfium_c.FPDFFormObj_RemoveObject
                obj = get(parent, path[-1])
                if remove(parent, obj):
                    pdfium_c.FPDFPageObj_Destroy(obj)
            # Edits are not persisted: the page is closed without regenerating content.
            return self._render_gray(page, scale)
        finally:
            page.close()

    @_pdfium_serialized
    def render_region(
        self,
        page_index: int,
        bbox: BBox,
        scale: float,
        page_bbox: BBox | None = None,
        page_rotation: int | None = None,
    ) -> Any:
        """Rasterize a PDF-coordinate region at the requested source scale.

        *page_rotation* is the rotation of the caller's page frame relative to
        the rendered (displayed) page; it defaults to the page's ``/Rotate``.
        A page analysed in its upright reading frame passes that frame's
        rotation so the crop is not turned a second time.
        """
        if self._doc is None:
            self.open()
        if self._doc is None:
            raise RuntimeError("Document failed to open")
        if page_index < 0 or page_index >= len(self._doc):
            raise IndexError(f"page_index out of range: {page_index}")
        if not math.isfinite(scale) or scale <= 0:
            raise ValueError(f"scale must be finite and positive, got {scale!r}")
        page = self._doc[page_index]
        self._record_metric("page_acquisitions")
        self._record_metric("render_calls")
        self._record_metric("region_render_calls")
        self._record_metric("ffi_calls_estimated", 5)
        try:
            if page_bbox is None:
                width, height = (float(value) for value in page.get_size())
                page_bbox = BBox(0.0, 0.0, width, height)
            clipped = bbox.intersection(page_bbox)
            if clipped is None or clipped.area <= 0:
                raise ValueError("Requested PDF region does not intersect the page raster")
            rotation = (
                int(page_rotation) % 360 if page_rotation is not None
                else int(getattr(page, "get_rotation", lambda: 0)() or 0) % 360
            )
            visual = clipped.rotate_to_visual(rotation, page_bbox.width, page_bbox.height)
            visual_width = page_bbox.height if rotation in (90, 270) else page_bbox.width
            visual_height = page_bbox.width if rotation in (90, 270) else page_bbox.height
            crop = (
                max(0.0, visual.x0),
                max(0.0, visual_height - visual.y1),
                max(0.0, visual_width - visual.x1),
                max(0.0, visual.y0),
            )
            effective_scale = _bounded_render_scale(clipped.width, clipped.height, float(scale), self.config)
            bitmap = page.render(scale=effective_scale, crop=crop, rev_byteorder=True)
            try:
                rendered = bitmap.to_pil().convert("RGB")
                if rendered.size == 0:
                    raise ValueError("Requested PDF region does not intersect the page raster")
                return rendered
            finally:
                bitmap.close()
        finally:
            page.close()

    @_pdfium_serialized
    def extract_embedded_image(self, page_index: int, object_index: int) -> tuple[Any, BBox] | None:
        """Extract a dominant image's source-resolution bitmap when its placement is affine and axis aligned."""
        if self._doc is None:
            self.open()
        if self._doc is None or page_index < 0 or page_index >= len(self._doc):
            return None
        page = self._doc[page_index]
        self._record_metric("page_acquisitions")
        self._record_metric("embedded_image_extract_calls")
        self._record_metric("ffi_calls_estimated", 4)
        try:
            objects = _get_page_objects(page, None)
            if object_index < 0 or object_index >= len(objects):
                return None
            image_obj = objects[object_index]
            if getattr(image_obj, "type", None) != _constant("FPDF_PAGEOBJ_IMAGE", 3):
                return None
            matrix = _get_object_matrix(getattr(image_obj, "raw", image_obj))
            if matrix is None or len(matrix) != 6:
                return None
            # A simple positive scale/translation gives an unambiguous mapping
            # from original bitmap axes to page axes. Reject rotations, shears,
            # and mirrors until their quadrilateral transform can be verified.
            a, b, c, d, _, _ = matrix
            if abs(b) > 1e-5 or abs(c) > 1e-5 or a <= 0 or d <= 0:
                return None
            effective_box = _get_page_box(page, "get_bbox") or _get_page_box(page, "get_cropbox")
            origin_x = float(effective_box[0]) if effective_box else 0.0
            origin_y = float(effective_box[1]) if effective_box else 0.0
            bounds = _get_object_bbox(image_obj, float(page.get_size()[1]), origin_x, origin_y)
            if bounds is None or bounds.area <= 0:
                return None
            try:
                source_width, source_height = image_obj.get_px_size()
                limits = self.config.security_limits
                if source_width * source_height > limits.max_render_pixels or source_width * source_height * 3 > limits.max_render_bytes:
                    return None
            except (AttributeError, TypeError, ValueError):
                pass
            bitmap = image_obj.get_bitmap(render=False, scale_to_original=True)
            try:
                pil = bitmap.to_pil().convert("RGB")
            finally:
                bitmap.close()
            if pil.width <= 0 or pil.height <= 0:
                return None
            source_ratio = pil.width / pil.height
            page_ratio = bounds.width / bounds.height
            if abs(source_ratio / page_ratio - 1.0) > 0.15:
                return None
            return pil, bounds
        except Exception:
            return None
        finally:
            page.close()

    @_pdfium_serialized
    def close(self) -> None:
        if self._scratch_doc is not None:
            self._scratch_doc.close()
            self._record_metric("ffi_calls_estimated")
        self._scratch_doc = None
        if self._doc is not None:
            self._doc.close()
            self._record_metric("ffi_calls_estimated")
        self._doc = None
        self._context = None

    def metrics_snapshot(self) -> dict[str, int]:
        """Return source counters without exposing mutable internal state."""
        return dict(self._metrics)

    def _record_metric(self, name: str, amount: int = 1) -> None:
        self._metrics[name] = self._metrics.get(name, 0) + max(0, int(amount))

    def _record_extraction_metrics(
        self,
        character_count: int,
        capabilities: dict[str, bool],
        object_count: int,
        annotation_count: int,
        structure_node_count: int,
    ) -> None:
        """Count explicit acquisitions and estimate binding/FFI transitions.

        pypdfium2 may perform more than one native transition inside a Python
        method. The estimate deliberately counts calls visible at this adapter
        boundary and is labelled as such in diagnostics.
        """
        self._record_metric("character_iterations", character_count)
        self._record_metric("object_iterations", object_count)
        self._record_metric("annotation_iterations", annotation_count)
        per_character = 2  # text range and bbox
        per_character += sum(
            bool(capabilities.get(name))
            for name in (
                "character_unicode",
                "character_angle",
                "character_origin",
                "character_font",
                "character_fill_color",
                "character_stroke_color",
                "text_render_mode",
                "marked_content_id",
                "is_generated",
                "is_hyphen",
                "unicode_map_error",
            )
        )
        fixed_page_calls = 12
        object_calls = object_count * 4
        annotation_calls = annotation_count * 10
        structure_calls = structure_node_count * 3
        self._record_metric(
            "ffi_calls_estimated",
            fixed_page_calls
            + character_count * per_character
            + object_calls
            + annotation_calls
            + structure_calls,
        )

    def _validate_header(self) -> None:
        with self.path.open("rb") as file:
            header = file.read(5)
        if header != b"%PDF-":
            raise ValueError(f"File does not start with %PDF- header: {self.path}")

    def _extract_characters(
        self,
        textpage: Any,
        page_index: int,
        page_height: float,
        origin_x: float,
        origin_y: float,
    ) -> tuple[list[NativeCharacter], dict[str, bool]]:
        """Iterate the PDFium text-page and build one ``NativeCharacter`` per glyph.

        Collects text, bounding box, angle, origin point, font metadata, fill/stroke
        colours, render mode, and boolean flags (generated, hyphen, unicode mapping
        failure). Returns the character list together with a capabilities dict that
        records which optional PDFium APIs were available for this build.
        """
        count = int(textpage.count_chars() or 0)
        chars: list[NativeCharacter] = []
        style_cache: dict[
            Any,
            tuple[str | None, float | None, int | None, int | None, int | None],
        ] = {}
        capabilities = {
            "character_unicode": _has_raw_function("FPDFText_GetUnicode"),
            "character_bbox": hasattr(textpage, "get_charbox"),
            "character_angle": _has_raw_function("FPDFText_GetCharAngle"),
            "character_origin": _has_raw_function("FPDFText_GetCharOrigin"),
            "character_font": hasattr(textpage, "get_textobj"),
            "character_fill_color": _has_raw_function("FPDFText_GetFillColor"),
            "character_stroke_color": _has_raw_function("FPDFText_GetStrokeColor"),
            "text_render_mode": _has_raw_function("FPDFTextObj_GetTextRenderMode"),
            "marked_content_id": _has_raw_function("FPDFPageObj_GetMarkedContentID"),
            "is_generated": _has_raw_function("FPDFText_IsGenerated"),
            "is_hyphen": _has_raw_function("FPDFText_IsHyphen"),
            "unicode_map_error": _has_raw_function("FPDFText_HasUnicodeMapError"),
        }
        for index in range(count):
            text = _get_char_text(textpage, index)
            unicode_codepoint = _get_unicode(textpage, index, text)
            bbox = _get_char_bbox(textpage, index, page_height, origin_x, origin_y)
            angle = _get_char_angle(textpage, index)
            origin = _get_char_origin(textpage, index, page_height, origin_x, origin_y)
            generated = _get_bool_feature("FPDFText_IsGenerated", textpage, index)
            hyphen = _get_bool_feature("FPDFText_IsHyphen", textpage, index)
            mapping_failed = _get_bool_feature("FPDFText_HasUnicodeMapError", textpage, index)
            fill_color = _get_character_color("FPDFText_GetFillColor", textpage, index)
            stroke_color = _get_character_color("FPDFText_GetStrokeColor", textpage, index)
            (
                font_name,
                font_size,
                font_weight,
                text_render_mode,
                marked_content_id,
            ) = _get_character_style(textpage, index, style_cache)
            visible_candidate = bool(text.strip()) and bbox.area > 0
            chars.append(
                NativeCharacter(
                    page_index=page_index,
                    char_index=index,
                    text=text,
                    unicode_codepoint=unicode_codepoint,
                    bbox=bbox,
                    origin=origin,
                    angle=angle,
                    font_name=font_name,
                    font_size=font_size,
                    font_weight=font_weight,
                    fill_color=fill_color,
                    stroke_color=stroke_color,
                    text_render_mode=text_render_mode,
                    marked_content_id=marked_content_id,
                    generated=generated,
                    hyphen=hyphen,
                    unicode_mapping_failed=mapping_failed,
                    visible_candidate=visible_candidate,
                )
            )
        return chars, capabilities

    def _extract_objects(
        self,
        page: Any,
        textpage: Any,
        page_index: int,
        page_bbox: BBox,
        crop_bbox: BBox,
        media_bbox: BBox,
        page_height: float,
        origin_x: float,
        origin_y: float,
        rotation: int,
    ) -> NativeObjectEvidence:
        """Enumerate page objects (images, paths) and build ``NativeObjectEvidence``.

        Iterates all page objects to collect ``ImageEvidence`` and
        ``PathEvidence`` with normalised bounding boxes, then calls
        ``_extract_annotations`` for annotation evidence. Returns a
        ``NativeObjectEvidence`` that records the coordinate origin, page
        boxes, rotation, and a capabilities dict.
        """
        images: list[ImageEvidence] = []
        paths: list[PathEvidence] = []
        summaries: list[NativeObjectSummary] = []
        objects = _get_page_objects(page, textpage)
        image_type = _constant("FPDF_PAGEOBJ_IMAGE", 3)
        path_type = _constant("FPDF_PAGEOBJ_PATH", 2)
        for object_index, obj in enumerate(objects):
            bbox = _get_object_bbox(obj, page_height, origin_x, origin_y)
            object_type = getattr(obj, "type", "unknown")
            level = _safe_int(getattr(obj, "level", None))
            summaries.append(
                NativeObjectSummary(
                    page_index,
                    object_index,
                    object_type,
                    bbox,
                    level,
                    marked_content_id=_get_marked_content_id(getattr(obj, "raw", None)),
                    matrix=_get_object_matrix(getattr(obj, "raw", None)),
                )
            )
            if object_type == image_type:
                images.append(
                    ImageEvidence(
                        page_index,
                        object_index,
                        bbox,
                        *_get_image_metadata(obj),
                    )
                )
            elif object_type == path_type:
                fill_color, is_filled = _get_path_fill_color(getattr(obj, "raw", None))
                paths.append(PathEvidence(page_index, object_index, bbox, level, fill_color, is_filled))

        capabilities = {
            "page_objects": hasattr(page, "get_objects"),
            "image_metadata": any(callable(getattr(obj, "get_px_size", None)) for obj in objects),
            "annotations": _has_raw_function("FPDFPage_GetAnnotCount"),
            "annotation_appearance_streams": _has_raw_function("FPDFAnnot_GetAP"),
            "annotation_objects": _has_raw_function("FPDFAnnot_GetObjectCount"),
            "object_marked_content_id": _has_raw_function("FPDFPageObj_GetMarkedContentID"),
            "object_matrix": _has_raw_function("FPDFPageObj_GetMatrix"),
        }
        annotations = _extract_annotations(page, page_index, page_height, origin_x, origin_y)
        return NativeObjectEvidence(
            images=tuple(images),
            paths=tuple(paths),
            annotations=tuple(annotations),
            structure_tree=None,
            page_bbox=page_bbox,
            crop_bbox=crop_bbox,
            rotation=rotation,
            objects=tuple(summaries),
            media_bbox=media_bbox,
            coordinate_origin=Point(origin_x, origin_y),
            capabilities=capabilities,
        )


def _pdfium_version() -> str | None:
    try:
        pypdfium_version = version("pypdfium2")
    except PackageNotFoundError:
        pypdfium_version = "unknown"
    info = getattr(pdfium, "PDFIUM_INFO", None) if pdfium is not None else None
    return f"pypdfium2 {pypdfium_version}; PDFium {info}" if info else f"pypdfium2 {pypdfium_version}"


def _handle_address(handle: Any) -> int | None:
    return ctypes.cast(handle, ctypes.c_void_p).value if handle else None


def _text_object_paths(container: Any, prefix: tuple[int, ...] = (), form: bool = False):
    """(index path, handle) of every text object, including inside form XObjects."""
    count = (pdfium_c.FPDFFormObj_CountObjects if form else pdfium_c.FPDFPage_CountObjects)(container)
    get = pdfium_c.FPDFFormObj_GetObject if form else pdfium_c.FPDFPage_GetObject
    for index in range(int(count)):
        obj = get(container, index)
        kind = pdfium_c.FPDFPageObj_GetType(obj)
        if kind == pdfium_c.FPDF_PAGEOBJ_TEXT:
            yield prefix + (index,), obj
        elif kind == pdfium_c.FPDF_PAGEOBJ_FORM:
            yield from _text_object_paths(obj, prefix + (index,), form=True)


def _boxes_overlap(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _objects_overlapping_other_text(
    boxes: dict[int, tuple[int, int, int, int]],
    owner: dict[int, Any],
    hidden: set[int],
    cell: int = 32,
) -> set[Any]:
    """Text objects with an inked glyph overlapping a glyph of another object.

    Only those need a per-object render to attribute their ink. A coarse
    pixel grid keeps the search linear in the number of glyphs.
    """
    grid: dict[tuple[int, int], list[int]] = {}
    for index, (left, top, right, bottom) in boxes.items():
        for gx in range(left // cell, (right - 1) // cell + 1):
            for gy in range(top // cell, (bottom - 1) // cell + 1):
                grid.setdefault((gx, gy), []).append(index)
    ambiguous: set[Any] = set()
    for members in grid.values():
        for position, index in enumerate(members):
            if index in hidden or owner[index] is None or owner[index] in ambiguous:
                continue
            box = boxes[index]
            if any(owner[other] != owner[index] and _boxes_overlap(box, boxes[other])
                   for other in members[:position] + members[position + 1:]):
                ambiguous.add(owner[index])
    return ambiguous


def _bounded_render_scale(width: float, height: float, requested: float, config: ExtractorConfig) -> float:
    """Cap raster dimensions before PDFium allocates the destination bitmap."""
    limits = config.security_limits
    area = max(width, 1.0) * max(height, 1.0)
    scale = min(requested, math.sqrt(limits.max_render_pixels / area), math.sqrt(limits.max_render_bytes / (3.0 * area)))
    while math.ceil(width * scale) * math.ceil(height * scale) > limits.max_render_pixels or math.ceil(width * scale) * math.ceil(height * scale) * 3 > limits.max_render_bytes:
        scale *= 0.999
    return scale


def _get_page_box(page: Any, method_name: str) -> tuple[float, float, float, float] | None:
    method = getattr(page, method_name, None)
    if not callable(method):
        return None
    try:
        values = tuple(float(value) for value in method())
    except Exception as exc:
        _rethrow_native_fatal(exc)
        return None
    if len(values) != 4 or values[2] <= values[0] or values[3] <= values[1]:
        return None
    return values  # type: ignore[return-value]


def _canonical_page_box(
    box: tuple[float, float, float, float],
    origin_x: float,
    origin_y: float,
    fallback_width: float,
    fallback_height: float,
) -> BBox:
    """Convert a PDFium page box (bottom-left origin) to a canonical top-left BBox.

    Subtracts the crop origin so that all coordinate values are relative to the
    effective page frame exposed by PDFium. Fallback dimensions are used when
    the computed width or height would be zero.
    """
    x0, y0, x1, y1 = box
    width = max(0.0, x1 - x0) or fallback_width
    height = max(0.0, y1 - y0) or fallback_height
    page_top = origin_y + fallback_height
    return BBox(x0 - origin_x, page_top - y1, x0 - origin_x + width, page_top - y1 + height)


def _rethrow_native_fatal(exc: BaseException) -> None:
    from structured_pdf_text.errors import FatalExtractionError, raise_if_resource_exhausted

    if isinstance(exc, FatalExtractionError):
        raise exc
    raise_if_resource_exhausted(exc, stage="native_evidence")


def _get_char_text(textpage: Any, index: int) -> str:
    try:
        return textpage.get_text_range(index, 1, errors="ignore") or ""
    except TypeError:
        try:
            return textpage.get_text_range(index, 1) or ""
        except Exception as exc:
            _rethrow_native_fatal(exc)
            return ""
    except Exception as exc:
        _rethrow_native_fatal(exc)
        return ""


def _get_full_text(textpage: Any) -> str:
    try:
        # This is the native range view. Per-character Unicode values remain
        # authoritative if PDFium omits or inserts code units in a range.
        return textpage.get_text_range(0, -1, errors="ignore") or ""
    except TypeError:
        try:
            return textpage.get_text_range(0, -1) or ""
        except Exception as exc:
            _rethrow_native_fatal(exc)
            return ""
    except Exception as exc:
        _rethrow_native_fatal(exc)
        return ""


def _get_char_bbox(
    textpage: Any,
    index: int,
    page_height: float,
    origin_x: float = 0.0,
    origin_y: float = 0.0,
) -> BBox:
    try:
        left, bottom, right, top = textpage.get_charbox(index)
        return BBox.from_pdfium_rect(
            float(left),
            float(bottom),
            float(right),
            float(top),
            page_height,
            origin_x=origin_x,
            origin_y=origin_y,
        )
    except Exception as exc:
        _rethrow_native_fatal(exc)
        return BBox(0.0, 0.0, 0.0, 0.0)


def _get_char_origin(
    textpage: Any,
    index: int,
    page_height: float,
    origin_x: float,
    origin_y: float,
) -> Point | None:
    if pdfium_c is None:
        return None
    function = getattr(pdfium_c, "FPDFText_GetCharOrigin", None)
    if function is None:
        return None
    try:
        x = ctypes.c_double()
        y = ctypes.c_double()
        ok = function(textpage.raw, index, x, y)
        if ok is False or ok == 0:
            return None
        return Point(float(x.value) - origin_x, origin_y + page_height - float(y.value))
    except Exception as exc:
        _rethrow_native_fatal(exc)
        return None


def _get_object_bbox(
    obj: Any,
    page_height: float,
    origin_x: float = 0.0,
    origin_y: float = 0.0,
) -> BBox | None:
    try:
        left, bottom, right, top = obj.get_bounds()
        return BBox.from_pdfium_rect(
            float(left),
            float(bottom),
            float(right),
            float(top),
            page_height,
            origin_x=origin_x,
            origin_y=origin_y,
        )
    except Exception as exc:
        _rethrow_native_fatal(exc)
        return None


def _get_object_matrix(raw_object: Any) -> tuple[float, float, float, float, float, float] | None:
    if pdfium_c is None or raw_object is None:
        return None
    function = getattr(pdfium_c, "FPDFPageObj_GetMatrix", None)
    if function is None:
        return None
    try:
        matrix = pdfium_c.FS_MATRIX()
        if not function(raw_object, matrix):
            return None
        return tuple(
            float(getattr(matrix, name))
            for name in ("a", "b", "c", "d", "e", "f")
        )  # type: ignore[return-value]
    except Exception as exc:
        _rethrow_native_fatal(exc)
        return None


def _get_marked_content_id(raw_object: Any) -> int | None:
    if pdfium_c is None or raw_object is None:
        return None
    function = getattr(pdfium_c, "FPDFPageObj_GetMarkedContentID", None)
    if function is None:
        return None
    try:
        value = int(function(raw_object))
        return value if value >= 0 else None
    except Exception as exc:
        _rethrow_native_fatal(exc)
        return None


def _get_unicode(textpage: Any, index: int, fallback_text: str) -> int | None:
    if pdfium_c is not None and hasattr(pdfium_c, "FPDFText_GetUnicode"):
        try:
            value = int(pdfium_c.FPDFText_GetUnicode(textpage.raw, index))
            return value if value >= 0 else None
        except Exception as exc:
            _rethrow_native_fatal(exc)
            pass
    return ord(fallback_text[0]) if fallback_text else None


def _get_char_angle(textpage: Any, index: int) -> float | None:
    if pdfium_c is not None and hasattr(pdfium_c, "FPDFText_GetCharAngle"):
        try:
            return float(pdfium_c.FPDFText_GetCharAngle(textpage.raw, index))
        except Exception as exc:
            _rethrow_native_fatal(exc)
            return None
    return None


def _get_bool_feature(function_name: str, textpage: Any, index: int) -> bool | None:
    if pdfium_c is None or not hasattr(pdfium_c, function_name):
        return None
    try:
        result = getattr(pdfium_c, function_name)(textpage.raw, index)
        # PDFium returns -1 on error; bool(-1) would be True, which is wrong.
        if result == -1:
            return None
        return bool(result)
    except Exception as exc:
        _rethrow_native_fatal(exc)
        return None


def _get_character_color(
    function_name: str,
    textpage: Any,
    index: int,
) -> tuple[int, int, int, int] | None:
    if pdfium_c is None:
        return None
    function = getattr(pdfium_c, function_name, None)
    if function is None:
        return None
    try:
        red = ctypes.c_uint()
        green = ctypes.c_uint()
        blue = ctypes.c_uint()
        alpha = ctypes.c_uint()
        if not function(textpage.raw, index, red, green, blue, alpha):
            return None
        return red.value, green.value, blue.value, alpha.value
    except Exception as exc:
        _rethrow_native_fatal(exc)
        return None


def _get_character_style(
    textpage: Any,
    index: int,
    cache: dict[
        Any,
        tuple[str | None, float | None, int | None, int | None, int | None],
    ],
) -> tuple[str | None, float | None, int | None, int | None, int | None]:
    """Extract font name, size, weight, render mode, and marked-content ID for a character.

    Results are keyed by the raw text-object pointer and cached to avoid
    redundant FFI round-trips for consecutive characters in the same run.
    Returns ``(None, None, None, None, None)`` when the text object is
    unavailable.
    """
    get_textobj = getattr(textpage, "get_textobj", None)
    if not callable(get_textobj):
        return None, None, None, None, None
    try:
        textobj = get_textobj(index)
    except Exception as exc:
        _rethrow_native_fatal(exc)
        return None, None, None, None, None
    if textobj is None:
        return None, None, None, None, None
    raw = getattr(textobj, "raw", None)
    key: Any = None
    try:
        hash(raw)
        key = ("raw", raw)
    except TypeError:
        # raw is a ctypes pointer — try to get its integer address as a stable key.
        try:
            ptr_int = int(raw)
            key = ("ptr", ptr_int)
        except (TypeError, ValueError):
            pass  # no stable key available; skip cache for this object
    if key is not None and key in cache:
        return cache[key]
    font_name: str | None = None
    font_size: float | None = None
    font_weight: int | None = None
    text_render_mode: int | None = None
    marked_content_id: int | None = None
    try:
        font_size = float(textobj.get_font_size())
    except Exception as exc:
        _rethrow_native_fatal(exc)
        pass
    try:
        font = textobj.get_font()
        get_name = getattr(font, "get_base_name", None) or getattr(font, "get_family_name", None)
        if callable(get_name):
            try:
                font_name = str(get_name(errors="replace"))
            except TypeError:
                font_name = str(get_name())
        get_weight = getattr(font, "get_weight", None)
        if callable(get_weight):
            font_weight = int(get_weight())
    except Exception as exc:
        _rethrow_native_fatal(exc)
        pass
    if pdfium_c is not None and raw is not None:
        render_function = getattr(pdfium_c, "FPDFTextObj_GetTextRenderMode", None)
        if render_function is not None:
            try:
                render_value = int(render_function(raw))
                text_render_mode = render_value if render_value >= 0 else None
            except Exception as exc:
                _rethrow_native_fatal(exc)
                pass
        marked_content_id = _get_marked_content_id(raw)
    value = (
        font_name,
        font_size,
        font_weight,
        text_render_mode,
        marked_content_id,
    )
    if key is not None:
        cache[key] = value
    return value


def _get_page_objects(page: Any, textpage: Any) -> list[Any]:
    get_objects = getattr(page, "get_objects", None)
    if not callable(get_objects):
        return []
    try:
        return list(get_objects(textpage=textpage))
    except TypeError:
        try:
            return list(get_objects())
        except Exception as exc:
            _rethrow_native_fatal(exc)
            return []
    except Exception as exc:
        _rethrow_native_fatal(exc)
        return []


def _get_image_metadata(
    obj: Any,
) -> tuple[int | None, int | None, float | None, float | None, int | None, int | str | None]:
    pixel_width: int | None = None
    pixel_height: int | None = None
    dpi_x: float | None = None
    dpi_y: float | None = None
    bits_per_pixel: int | None = None
    color_space: int | str | None = None
    try:
        width, height = obj.get_px_size()
        pixel_width, pixel_height = int(width), int(height)
    except Exception as exc:
        _rethrow_native_fatal(exc)
    try:
        metadata = obj.get_metadata()
        for target, names in (
            ("dpi_x", ("dpi_x", "horizontal_dpi")),
            ("dpi_y", ("dpi_y", "vertical_dpi")),
            ("bits_per_pixel", ("bits_per_pixel", "bpp")),
            ("color_space", ("color_space", "colorspace")),
        ):
            for name in names:
                if hasattr(metadata, name):
                    value = getattr(metadata, name)
                    if target == "color_space":
                        color_space = value
                    elif target == "bits_per_pixel":
                        bits_per_pixel = _safe_int(value)
                    elif target == "dpi_x":
                        dpi_x = _safe_float(value)
                    else:
                        dpi_y = _safe_float(value)
                    break
    except Exception as exc:
        _rethrow_native_fatal(exc)
    return pixel_width, pixel_height, dpi_x, dpi_y, bits_per_pixel, color_space


def _extract_annotations(
    page: Any,
    page_index: int,
    page_height: float,
    origin_x: float,
    origin_y: float,
) -> list[AnnotationEvidence]:
    """Collect all annotations on a page as ``AnnotationEvidence`` objects.

    Returns an empty list when the required PDFium raw functions are
    unavailable. Each annotation records its subtype, bounding box, text
    content, appearance streams, and object count.
    """
    if pdfium_c is None:
        return []
    count_function = getattr(pdfium_c, "FPDFPage_GetAnnotCount", None)
    get_function = getattr(pdfium_c, "FPDFPage_GetAnnot", None)
    close_function = getattr(pdfium_c, "FPDFPage_CloseAnnot", None)
    rect_function = getattr(pdfium_c, "FPDFAnnot_GetRect", None)
    subtype_function = getattr(pdfium_c, "FPDFAnnot_GetSubtype", None)
    if not all((count_function, get_function, close_function, rect_function, subtype_function)):
        return []
    try:
        count = max(0, int(count_function(page.raw)))
    except Exception as exc:
        _rethrow_native_fatal(exc)
        return []
    annotations: list[AnnotationEvidence] = []
    for index in range(count):
        annot = None
        try:
            annot = get_function(page.raw, index)
            if not annot:
                continue
            bbox: BBox | None = None
            try:
                rect = pdfium_c.FS_RECTF()
                if rect_function(annot, rect):
                    bbox = BBox.from_pdfium_rect(
                        float(rect.left),
                        float(rect.bottom),
                        float(rect.right),
                        float(rect.top),
                        page_height,
                        origin_x=origin_x,
                        origin_y=origin_y,
                    )
            except Exception as exc:
                _rethrow_native_fatal(exc)
            try:
                subtype = _annotation_subtype_name(subtype_function(annot))
            except Exception as exc:
                _rethrow_native_fatal(exc)
                subtype = None
            contents = _get_annotation_contents(annot)
            # VQ-20: extract URI for LINK annotations.
            link_uri: str | None = None
            if subtype == "link":
                link_uri = _get_annotation_link_uri(annot, getattr(getattr(page, "pdf", None), "raw", None))
            annotations.append(
                AnnotationEvidence(
                    page_index,
                    index,
                    subtype,
                    bbox,
                    contents,
                    appearance_streams=_get_annotation_appearance_streams(annot),
                    object_count=_get_annotation_object_count(annot),
                    link_uri=link_uri,
                )
            )
        except Exception as exc:
            _rethrow_native_fatal(exc)
            continue
        finally:
            if annot:
                try:
                    close_function(annot)
                except Exception as exc:
                    _rethrow_native_fatal(exc)
    return annotations


def _annotation_subtype_name(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if pdfium_c is not None:
        # PDFium exposes several unrelated enums with the FPDF_ANNOT_ prefix
        # (for example appearance modes). Restrict the reverse lookup to the
        # annotation subtype enum so a LINK is not reported as DOWN.
        subtype_names = {
            "UNKNOWN", "TEXT", "LINK", "FREETEXT", "LINE", "SQUARE", "CIRCLE",
            "POLYGON", "POLYLINE", "HIGHLIGHT", "UNDERLINE", "SQUIGGLY", "STRIKEOUT",
            "STAMP", "CARET", "INK", "POPUP", "FILEATTACHMENT", "SOUND", "MOVIE",
            "WIDGET", "SCREEN", "PRINTERMARK", "TRAPNET", "WATERMARK", "THREED",
            "RICHMEDIA", "XFAWIDGET",
        }
        for subtype in subtype_names:
            name = f"FPDF_ANNOT_{subtype}"
            if hasattr(pdfium_c, name) and getattr(pdfium_c, name) == value:
                return subtype.lower()
    return str(value) if value is not None else None


def _get_annotation_contents(annot: Any) -> str | None:
    if pdfium_c is None:
        return None
    function = getattr(pdfium_c, "FPDFAnnot_GetStringValue", None)
    if function is None:
        return None
    try:
        size = int(function(annot, b"Contents", None, 0))
        if size <= 0:
            return None
        buffer = ctypes.create_string_buffer(size)
        function(annot, b"Contents", ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ushort)), size)
        raw = bytes(buffer.raw[:size])
        # FPDFAnnot_GetStringValue returns a UTF-16LE string, including when
        # the byte-order mark is omitted.
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            raw = raw[2:]
        if len(raw) % 2:
            raw = raw[:-1]
        return raw.decode("utf-16-le", errors="replace").rstrip("\x00")
    except Exception as exc:
        _rethrow_native_fatal(exc)
        return None


def _get_annotation_appearance_streams(annot: Any) -> dict[str, str]:
    if pdfium_c is None:
        return {}
    function = getattr(pdfium_c, "FPDFAnnot_GetAP", None)
    if function is None:
        return {}
    modes = {
        "normal": getattr(pdfium_c, "FPDF_ANNOT_APPEARANCEMODE_NORMAL", 0),
        "rollover": getattr(pdfium_c, "FPDF_ANNOT_APPEARANCEMODE_ROLLOVER", 1),
        "down": getattr(pdfium_c, "FPDF_ANNOT_APPEARANCEMODE_DOWN", 2),
    }
    streams: dict[str, str] = {}
    for name, mode in modes.items():
        try:
            size = int(function(annot, int(mode), None, 0))
            if size <= 2:
                continue
            buffer = ctypes.create_string_buffer(size)
            pointer = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ushort))
            function(annot, int(mode), pointer, size)
            value = bytes(buffer.raw[:size]).decode(
                "utf-16-le",
                errors="replace",
            ).rstrip("\x00")
            if value:
                streams[name] = value
        except Exception as exc:
            _rethrow_native_fatal(exc)
            continue
    return streams


def _get_annotation_object_count(annot: Any) -> int | None:
    if pdfium_c is None:
        return None
    function = getattr(pdfium_c, "FPDFAnnot_GetObjectCount", None)
    if function is None:
        return None
    try:
        count = int(function(annot))
        return count if count >= 0 else None
    except Exception as exc:
        _rethrow_native_fatal(exc)
        return None


def _get_annotation_link_uri(annot: Any, document: Any = None) -> str | None:
    """Extract the URI target from a LINK annotation via PDFium.

    VQ-20: tries three strategies in order:
    1. ``FPDFAnnot_GetLink`` + ``FPDFLink_GetAction`` + ``FPDFAction_GetURIPath``
       with the owning *document* — the public API path for LINK annotations.
    2. ``FPDFAnnot_GetStringValue(annot, b"URI")`` — works when the annotation
       action dict is flattened as a string value by the binding.
    3. ``FPDFAnnot_GetAction`` + ``FPDFAction_GetURIPath`` — builds that expose
       the action object directly on the annotation.

    Returns None when the annotation has no URI action, is an internal link, or
    when the required PDFium functions are unavailable in this build.
    Only ``http://``, ``https://``, ``ftp://``, ``mailto:``, and bare-domain
    strings are returned; internal destinations and non-URI actions are silently
    ignored.
    """
    if pdfium_c is None:
        return None

    get_link = getattr(pdfium_c, "FPDFAnnot_GetLink", None)
    get_link_action = getattr(pdfium_c, "FPDFLink_GetAction", None)
    get_uri_path = getattr(pdfium_c, "FPDFAction_GetURIPath", None)
    if document and get_link is not None and get_link_action is not None and get_uri_path is not None:
        try:
            link = get_link(annot)
            action = get_link_action(link) if link else None
            if action:
                size = int(get_uri_path(document, action, None, 0))
                if size > 1:
                    buffer = ctypes.create_string_buffer(size)
                    get_uri_path(document, action, buffer, size)
                    uri = buffer.raw[:size].rstrip(b"\x00").decode("latin-1", errors="replace").strip()
                    if uri and _is_safe_uri(uri):
                        return uri
        except Exception as exc:
            _rethrow_native_fatal(exc)

    # Strategy 2: FPDFAnnot_GetStringValue with key "URI"
    get_string = getattr(pdfium_c, "FPDFAnnot_GetStringValue", None)
    if get_string is not None:
        try:
            size = int(get_string(annot, b"URI", None, 0))
            if size > 2:
                buffer = ctypes.create_string_buffer(size)
                get_string(annot, b"URI", ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ushort)), size)
                raw = bytes(buffer.raw[:size])
                if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
                    raw = raw[2:]
                if len(raw) % 2:
                    raw = raw[:-1]
                uri = raw.decode("utf-16-le", errors="replace").rstrip("\x00").strip()
                if uri and _is_safe_uri(uri):
                    return uri
        except Exception as exc:
            _rethrow_native_fatal(exc)

    # Strategy 3: FPDFAnnot_GetAction → FPDFAction_GetURIPath
    get_action = getattr(pdfium_c, "FPDFAnnot_GetAction", None)
    if get_action is not None and get_uri_path is not None:
        try:
            action = get_action(annot)
            if action:
                size = int(get_uri_path(None, action, None, 0))
                if size > 1:
                    buffer = ctypes.create_string_buffer(size)
                    get_uri_path(None, action, buffer, size)
                    uri = buffer.raw[:size].rstrip(b"\x00").decode("latin-1", errors="replace").strip()
                    if uri and _is_safe_uri(uri):
                        return uri
        except Exception as exc:
            _rethrow_native_fatal(exc)

    return None


_SAFE_URI_RE = re.compile(
    r"^(?:https?://|ftp://|mailto:|www\.)\S+",
    re.IGNORECASE,
)


def _is_safe_uri(uri: str) -> bool:
    """Return True only for recognised safe URI schemes.

    Rejects javascript:, file:, data: and other potentially dangerous schemes.
    """
    return bool(_SAFE_URI_RE.match(uri))


def _extract_structure_tree(page: Any) -> StructureTreeEvidence:
    """Walk the PDF logical structure tree and return a ``StructureTreeEvidence`` summary.

    Records root element count, total node count, and a recursive JSON-compatible
    summary of element types. Returns ``StructureTreeEvidence(available=False)``
    when the tree API is unavailable or the page has no structure tree.
    """
    if pdfium_c is None:
        return StructureTreeEvidence(available=False)
    get_tree = getattr(pdfium_c, "FPDF_StructTree_GetForPage", None)
    close_tree = getattr(pdfium_c, "FPDF_StructTree_Close", None)
    count_children = getattr(pdfium_c, "FPDF_StructTree_CountChildren", None)
    get_child = getattr(pdfium_c, "FPDF_StructTree_GetChildAtIndex", None)
    count_element_children = getattr(pdfium_c, "FPDF_StructElement_CountChildren", None)
    get_element_child = getattr(pdfium_c, "FPDF_StructElement_GetChildAtIndex", None)
    get_type = getattr(pdfium_c, "FPDF_StructElement_GetType", None)
    if not all((get_tree, close_tree, count_children, get_child)):
        return StructureTreeEvidence(available=False)
    tree = None
    try:
        tree = get_tree(page.raw)
        if not tree:
            return StructureTreeEvidence(available=False)
        root_count = max(0, int(count_children(tree)))
        elements: list[dict[str, Any]] = []
        for index in range(root_count):
            child = get_child(tree, index)
            if child:
                elements.append(_structure_element_summary(child, count_element_children, get_element_child, get_type))
        return StructureTreeEvidence(
            available=True,
            node_count=_count_structure_nodes(elements),
            raw_summary={"root_count": root_count, "elements": elements},
        )
    except Exception as exc:
        _rethrow_native_fatal(exc)
        return StructureTreeEvidence(available=False)
    finally:
        if tree:
            try:
                close_tree(tree)
            except Exception as exc:
                _rethrow_native_fatal(exc)


def _structure_element_summary(
    element: Any,
    count_children: Any,
    get_child: Any,
    get_type: Any,
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    if get_type is not None:
        result["type"] = _read_pdfium_wide_string(get_type, element)
    marked_content = getattr(pdfium_c, "FPDF_StructElement_GetMarkedContentID", None)
    if marked_content is not None:
        try:
            result["marked_content_id"] = int(marked_content(element))
        except Exception as exc:
            _rethrow_native_fatal(exc)
    # M4: read ColSpan/RowSpan for table cell elements.
    get_str_attr = getattr(pdfium_c, "FPDF_StructElement_GetStringAttribute", None)
    if get_str_attr is not None:
        type_str = (result.get("type") or "").upper()
        if type_str in ("TD", "TH"):
            for attr_key, result_key in (("ColSpan", "colspan"), ("RowSpan", "rowspan")):
                raw_val = _read_struct_string_attribute(get_str_attr, element, attr_key)
                if raw_val is not None:
                    try:
                        span_val = max(1, int(float(raw_val)))
                        if span_val > 1:
                            result[result_key] = span_val
                    except (ValueError, TypeError):
                        pass
    # M2: collect all MCIDs when the multi-value API is available.
    # GetMarkedContentID returns -1 for composite elements (multiple content
    # streams), so the count+index pair is the authoritative source.
    count_fn = getattr(pdfium_c, "FPDF_StructElement_GetMarkedContentIdCount", None)
    at_fn = getattr(pdfium_c, "FPDF_StructElement_GetMarkedContentIdAtIndex", None)
    if count_fn is not None and at_fn is not None:
        try:
            count = int(count_fn(element))
            mcids = [int(at_fn(element, i)) for i in range(count)]
            valid = [m for m in mcids if m >= 0]
            if valid:
                result["marked_content_ids"] = valid
        except Exception as exc:
            _rethrow_native_fatal(exc)
    # M2: leaf elements may expose their MCID via GetChildMarkedContentID.
    child_mcid_fn = getattr(pdfium_c, "FPDF_StructElement_GetChildMarkedContentID", None)
    if child_mcid_fn is not None:
        try:
            child_mcid = int(child_mcid_fn(element))
            if child_mcid >= 0:
                result["child_marked_content_id"] = child_mcid
        except Exception as exc:
            _rethrow_native_fatal(exc)
    children: list[dict[str, Any]] = []
    if count_children is not None and get_child is not None:
        try:
            child_count = max(0, int(count_children(element)))
            for index in range(child_count):
                child = get_child(element, index)
                if child:
                    children.append(_structure_element_summary(child, count_children, get_child, get_type))
        except Exception as exc:
            _rethrow_native_fatal(exc)
    if children:
        result["children"] = children
    return result


def _read_pdfium_wide_string(function: Any, handle: Any) -> str | None:
    try:
        size = int(function(handle, None, 0))
        if size <= 0:
            return None
        buffer = ctypes.create_string_buffer(size)
        function(handle, buffer, size)
        return bytes(buffer.raw[:size]).decode("utf-16-le", errors="replace").rstrip("\x00")
    except Exception as exc:
        _rethrow_native_fatal(exc)
        return None


def _with_structure_tree(objects: NativeObjectEvidence, structure_tree: StructureTreeEvidence) -> NativeObjectEvidence:
    capabilities = dict(objects.capabilities)
    capabilities["structure_tree"] = structure_tree.available
    return NativeObjectEvidence(
        images=objects.images,
        paths=objects.paths,
        annotations=objects.annotations,
        structure_tree=structure_tree,
        page_bbox=objects.page_bbox,
        crop_bbox=objects.crop_bbox,
        rotation=objects.rotation,
        objects=objects.objects,
        media_bbox=objects.media_bbox,
        coordinate_origin=objects.coordinate_origin,
        capabilities=capabilities,
    )


def _has_raw_function(name: str) -> bool:
    return pdfium_c is not None and hasattr(pdfium_c, name)


def _constant(name: str, fallback: int) -> int:
    value = getattr(pdfium_c, name, fallback) if pdfium_c is not None else fallback
    try:
        return int(value)
    except Exception:
        return fallback


def _safe_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _safe_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _count_structure_nodes(elements: list[dict[str, Any]]) -> int:
    return sum(1 + _count_structure_nodes(item.get("children", [])) for item in elements)


# ---------------------------------------------------------------------------
# M4: Read a named string attribute from a structure element (ColSpan/RowSpan)
# ---------------------------------------------------------------------------

def _read_struct_string_attribute(fn: Any, element: Any, key: str) -> str | None:
    """Read a named structure attribute as a string via PDFium.

    ``fn`` is ``FPDF_StructElement_GetStringAttribute``. Returns ``None`` when
    the attribute is absent, the function is unavailable, or any error occurs.
    The returned string is decoded from UTF-16LE, matching the convention used
    by other PDFium string getters in this module.
    """
    if fn is None or element is None:
        return None
    try:
        b_key = key.encode("latin-1")
        size = int(fn(element, b_key, None, 0))
        if size <= 0:
            return None
        buffer = ctypes.create_string_buffer(size)
        fn(element, b_key, ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ushort)), size)
        raw = bytes(buffer.raw[:size])
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            raw = raw[2:]
        if len(raw) % 2:
            raw = raw[:-1]
        value = raw.decode("utf-16-le", errors="replace").rstrip("\x00").strip()
        return value or None
    except Exception as exc:
        _rethrow_native_fatal(exc)
        return None


# ---------------------------------------------------------------------------
# Ciclo B: fill color extraction from PATH objects (shading detection)
# ---------------------------------------------------------------------------

def _get_path_fill_color(raw_object: Any) -> tuple[tuple[int, int, int, int] | None, bool]:
    """Extract fill color from a raw PDFium path object.

    Returns ``(fill_color, is_filled)`` where ``fill_color`` is a
    ``(r, g, b, a)`` tuple and ``is_filled`` is True when the object has a
    visible fill (alpha > 0). Returns ``(None, False)`` when the API is
    unavailable or the object has no fill color.
    """
    if pdfium_c is None or raw_object is None:
        return None, False
    function = getattr(pdfium_c, "FPDFPageObj_GetFillColor", None)
    if function is None:
        return None, False
    try:
        r = ctypes.c_uint()
        g = ctypes.c_uint()
        b = ctypes.c_uint()
        a = ctypes.c_uint()
        if not function(raw_object, r, g, b, a):
            return None, False
        if a.value == 0:
            return None, False
        fill_color = (r.value, g.value, b.value, a.value)
        return fill_color, True
    except Exception as exc:
        _rethrow_native_fatal(exc)
        return None, False


# ---------------------------------------------------------------------------
# M3: ActualText fallback for characters with unicode_mapping_failed
# ---------------------------------------------------------------------------

def _build_actual_text_index(raw_summary: dict[str, Any]) -> dict[int, str]:
    """Build an MCID → actual_text map from a structure tree raw_summary.

    Walks the element tree recursively. For each node that has ``actual_text``
    defined, all associated MCIDs (from ``marked_content_ids``, the legacy
    ``marked_content_id``, or ``child_marked_content_id``) are mapped to that
    text. This index is consumed by :func:`apply_actual_text_fallback`.
    """
    index: dict[int, str] = {}
    _walk_actual_text(raw_summary.get("elements", []), index)
    return index


def _walk_actual_text(elements: list[dict[str, Any]], index: dict[int, str]) -> None:
    for node in elements:
        actual = node.get("actual_text")
        if actual:
            # Multi-MCID (M2 key)
            for mcid in node.get("marked_content_ids", []):
                if mcid >= 0:
                    index[mcid] = actual
            # Legacy single-MCID key
            legacy = node.get("marked_content_id")
            if isinstance(legacy, int) and legacy >= 0:
                index.setdefault(legacy, actual)
            # Leaf child MCID
            child = node.get("child_marked_content_id")
            if isinstance(child, int) and child >= 0:
                index.setdefault(child, actual)
        _walk_actual_text(node.get("children", []), index)


def apply_actual_text_fallback(
    characters: list[NativeCharacter],
    index: dict[int, str],
) -> list[NativeCharacter]:
    """Replace text of characters whose unicode mapping failed using *index*.

    Only characters with ``unicode_mapping_failed=True`` and a ``marked_content_id``
    present in *index* are modified. All other characters are returned unchanged.
    The ``unicode_mapping_failed`` flag is preserved so callers can still audit
    which characters needed correction.
    """
    if not index:
        return characters
    result: list[NativeCharacter] = []
    for char in characters:
        if (
            char.unicode_mapping_failed
            and char.marked_content_id is not None
            and char.marked_content_id in index
        ):
            char = _dataclass_replace(char, text=index[char.marked_content_id])
        result.append(char)
    return result
