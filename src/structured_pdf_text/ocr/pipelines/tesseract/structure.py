"""Tesseract-local raster table policy."""


class TesseractTableStructureEngine:
    """Default OpenCV grid recognition plus the Tesseract garble veto.

    Tesseract reads the vertical rules of rotated or mirrored raster grids as
    ``|`` inside words; a grid whose cells carry such embedded pipes is a
    garbled read, not a table. Other engines keep literal pipes as content.
    """

    rejects_embedded_pipes = True

    def recognize(self, image):
        from structured_pdf_text.tables.visual import detect_visual_grid
        return detect_visual_grid(image)
