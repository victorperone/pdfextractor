"""Tables whose cells are drawn as individual rectangles (one stroked box per cell).

PDFium exposes such a table as a set of rectangle paths, not as thin rules.
The level-1 geometry (``tables/geometry.py``) used to look for thin
horizontal and vertical segments only, so these tables never became TABLE
regions; the detector's whole-page fallback then either lost them (cells as
loose paragraphs, V11 p9/p46), merged two of them, or stretched the grid up to
a page rule and took the title in as an extra row (V11 p42).
"""
from __future__ import annotations

from pathlib import Path

import pytest
from reportlab.pdfgen import canvas

from structured_pdf_text import PdfTextExtractor
from structured_pdf_text.config import ExtractionMode, ExtractorConfig
from structured_pdf_text.document import (
    NativeObjectEvidence,
    NativePageEvidence,
    PathEvidence,
    StructureTreeEvidence,
)
from structured_pdf_text.evaluation.markdown_parser import parse_page
from structured_pdf_text.geometry import BBox
from structured_pdf_text.renderers.markdown import render_markdown
from structured_pdf_text.tables.geometry import detect_path_table_candidates

NATIVE = ExtractorConfig(mode=ExtractionMode.BALANCED, enable_ocr=False, enable_tables=True)
PAGE = BBox(0, 0, 595, 842)


# ---------------------------------------------------------------------------
# Level 1: rectangle-cell components are table candidates
# ---------------------------------------------------------------------------

def _page(boxes: list[tuple[float, float, float, float]]) -> NativePageEvidence:
    paths = tuple(PathEvidence(page_index=0, object_index=i, bbox=BBox(*box)) for i, box in enumerate(boxes))
    objects = NativeObjectEvidence(images=(), paths=paths, annotations=(),
                                   structure_tree=StructureTreeEvidence(available=False),
                                   page_bbox=PAGE, crop_bbox=PAGE, rotation=0)
    return NativePageEvidence(page_index=0, bbox=PAGE, characters=(), objects=objects, extracted_text="")


def _cell_boxes(x0: float, y0: float, widths: list[float], rows: int, *, row_height: float = 26.0,
                shared: float = 2.0, header_fill: bool = True) -> list[tuple[float, float, float, float]]:
    """Stroked cell rectangles as PDFium reports them: neighbours share a band of
    ``shared`` points (the stroke width) and header cells carry an inner fill."""
    boxes = []
    y = y0
    for row in range(rows):
        x = x0
        for width in widths:
            boxes.append((x, y, x + width, y + row_height))
            if header_fill and row == 0:
                boxes.append((x + 1, y + 1, x + width - 1, y + row_height - 1))
            x += width - shared
        y += row_height - shared
    return boxes


def _union(boxes):
    return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))


def _close(box: BBox, expected, tolerance=1.0) -> bool:
    return all(abs(a - b) <= tolerance for a, b in zip((box.x0, box.y0, box.x1, box.y1), expected))


def test_rectangle_cell_table_is_a_candidate_apart_from_the_page_rule() -> None:
    cells = _cell_boxes(159.0, 160.0, [267.0, 267.0], 4)
    page_rule = (41.0, 36.0, 801.0, 38.0)
    candidates = detect_path_table_candidates(_page([page_rule, *cells]))
    assert len(candidates) == 1
    assert _close(candidates[0].bbox, _union(cells))


def test_two_rectangle_cell_tables_are_two_candidates() -> None:
    first = _cell_boxes(41.0, 142.0, [257.6, 257.6], 5)
    second = _cell_boxes(41.0, 306.0, [172.4, 172.4, 172.4], 4)
    candidates = sorted(detect_path_table_candidates(_page([(41.0, 36.0, 554.0, 38.0), *first, *second])),
                        key=lambda c: c.bbox.y0)
    assert len(candidates) == 2
    assert _close(candidates[0].bbox, _union(first))
    assert _close(candidates[1].bbox, _union(second))


def test_a_frame_around_the_table_does_not_join_it() -> None:
    cells = _cell_boxes(100.0, 200.0, [150.0, 150.0, 150.0], 3)
    panel = (60.0, 150.0, 540.0, 420.0)
    candidates = detect_path_table_candidates(_page([panel, *cells]))
    assert len(candidates) == 1
    assert _close(candidates[0].bbox, _union(cells))


@pytest.mark.parametrize("boxes", [
    pytest.param([(60.0, 150.0, 540.0, 260.0)], id="one-callout-box"),
    pytest.param([(60.0, 150.0, 300.0, 200.0), (298.0, 150.0, 540.0, 200.0)], id="two-boxes-side-by-side"),
    pytest.param([(60.0, 150.0, 540.0, 200.0), (60.0, 198.0, 540.0, 260.0)], id="two-stacked-boxes"),
    pytest.param([(60.0, 150.0 + 20 * i, 70.0, 160.0 + 20 * i) for i in range(6)], id="checkbox-column"),
    pytest.param([(60.0, 150.0, 540.0, 400.0), (80.0, 170.0, 520.0, 380.0), (100.0, 190.0, 500.0, 360.0)],
                 id="nested-frames"),
])
def test_boxes_that_do_not_form_a_grid_are_not_candidates(boxes) -> None:
    assert detect_path_table_candidates(_page(boxes)) == []


# ---------------------------------------------------------------------------
# End to end: native extraction keeps the structure in the Markdown
# ---------------------------------------------------------------------------

def _rect_table(c, x: float, top: float, widths: list[float], rows: list[list[str]]) -> float:
    """Draw one stroked rectangle per cell (header shaded), like the V11 producer."""
    y = top
    for index, row in enumerate(rows):
        height = 29 if index == 0 else 26
        left = x
        for width, text in zip(widths, row):
            if index == 0:
                c.setFillColorRGB(0.88, 0.94, 0.95)
                c.rect(left + 1, y - height + 1, width - 2, height - 2, stroke=0, fill=1)
            c.setStrokeColorRGB(0.6, 0.7, 0.75)
            c.setLineWidth(1)
            c.rect(left, y - height, width, height, stroke=1, fill=0)
            c.setFillColorRGB(0.1, 0.1, 0.1)
            c.setFont("Helvetica-Bold" if index == 0 else "Helvetica", 8)
            c.drawString(left + 4, y - 12, text)
            left += width
        y -= height - 2
    return y


def _page_furniture(c, title: str) -> None:
    c.setLineWidth(2)
    c.line(41, 805, 554, 805)
    c.setFont("Helvetica", 7)
    c.drawString(41, 812, "INSTITUTO DE ENSAIOS / R1")
    c.setFont("Helvetica-Bold", 14)
    c.drawString(43, 755, title)


_RESERVATORIOS = [["Reservatório", "Capacidade (L)"], ["R1", "90"], ["R2", "140"], ["R3", "75"]]
_CONSUMO = [["Dia", "Consumo (L)", "Perda (L)"], ["02/04", "36", "2"], ["03/04", "41", "1"]]


def _two_tables_pdf(path: Path) -> Path:
    c = canvas.Canvas(str(path), pagesize=(595, 842))
    _page_furniture(c, "Balanço experimental de reservatórios")
    c.setFont("Helvetica", 9)
    c.drawString(43, 725, "A capacidade nominal não equivale ao volume utilizado.")
    bottom = _rect_table(c, 41, 700, [257, 257], _RESERVATORIOS)
    c.setFont("Helvetica", 9)
    c.drawString(43, bottom - 25, "Consumo diário registrado no teste.")
    _rect_table(c, 41, bottom - 45, [172, 172, 172], _CONSUMO)
    c.save()
    return path


def _title_above_table_pdf(path: Path) -> Path:
    c = canvas.Canvas(str(path), pagesize=(595, 842))
    _page_furniture(c, "Medição de temperatura em sala de guarda")
    _rect_table(c, 41, 735, [128, 128, 128, 128],
                [["Ponto", "Turno", "Temperatura", "Umidade"], ["S-04", "tarde", "24,6 °C", "58%"],
                 ["S-05", "noite", "21,3 °C", "61%"]])
    c.save()
    return path


def _outline(markdown: str) -> list:
    """Top-level blocks in reading order; tables as their rows of cell texts."""
    nodes = parse_page(markdown, 1)
    children = {}
    for node in nodes:
        children.setdefault(node.parent_id, []).append(node)
    outline = []
    for node in children.get(None, []):
        if node.kind.value == "table":
            outline.append([[cell.visible_text for cell in children.get(row.node_id, [])]
                            for row in children.get(node.node_id, [])])
        else:
            outline.append(node.visible_text)
    return outline


def test_rectangle_cell_tables_keep_their_structure_and_place(tmp_path) -> None:
    document = PdfTextExtractor(NATIVE).extract(_two_tables_pdf(tmp_path / "two-tables.pdf"))
    assert [(t.row_count, t.column_count) for t in document.pages[0].tables] == [(4, 2), (3, 3)]
    assert _outline(render_markdown(document))[1:] == [
        "Balanço experimental de reservatórios",
        "A capacidade nominal não equivale ao volume utilizado.",
        _RESERVATORIOS,
        "Consumo diário registrado no teste.",
        _CONSUMO,
    ]


def test_title_above_a_rectangle_cell_table_stays_out_of_it(tmp_path) -> None:
    document = PdfTextExtractor(NATIVE).extract(_title_above_table_pdf(tmp_path / "title.pdf"))
    assert [(t.row_count, t.column_count) for t in document.pages[0].tables] == [(3, 4)]
    assert _outline(render_markdown(document))[1:] == [
        "Medição de temperatura em sala de guarda",
        [["Ponto", "Turno", "Temperatura", "Umidade"], ["S-04", "tarde", "24,6 °C", "58%"],
         ["S-05", "noite", "21,3 °C", "61%"]],
    ]


def test_boxed_paragraphs_do_not_become_tables(tmp_path) -> None:
    path = tmp_path / "boxes.pdf"
    c = canvas.Canvas(str(path), pagesize=(595, 842))
    _page_furniture(c, "Orientações gerais")
    c.setStrokeColorRGB(0.6, 0.7, 0.75)
    c.rect(41, 600, 513, 120, stroke=1, fill=0)
    c.setFont("Helvetica", 9)
    c.drawString(50, 700, "Nota: conferir a orientação do lote antes da leitura.")
    c.rect(41, 520, 255, 60, stroke=1, fill=0)
    c.rect(298, 520, 256, 60, stroke=1, fill=0)
    c.drawString(50, 560, "Responsável técnico")
    c.drawString(307, 560, "Data da coleta")
    c.save()
    document = PdfTextExtractor(NATIVE).extract(path)
    assert document.pages[0].tables == []


def test_check_boxes_drawn_inside_cells_do_not_break_the_grid(tmp_path) -> None:
    """V11 p54: vector check boxes (12×12 squares) inside the cells added their
    own edges to the grid and its occupancy fell below the threshold."""
    path = tmp_path / "boxes-in-cells.pdf"
    c = canvas.Canvas(str(path), pagesize=(595, 842))
    _page_furniture(c, "Inspeção de equipamentos")
    rows = [["Item", "Conforme", "Observação"], ["Extintor", "", "sem pendência"], ["Mangueira", "", "lacre trocado"]]
    _rect_table(c, 41, 735, [171, 171, 171], rows)
    c.setLineWidth(0.8)
    for top in (735 - 29 + 2 - 26, 735 - 29 + 2 - 26 - 24):
        c.rect(41 + 171 + 10, top + 7, 12, 12, stroke=1, fill=0)
    c.save()
    document = PdfTextExtractor(NATIVE).extract(path)
    assert [(t.row_count, t.column_count) for t in document.pages[0].tables] == [(3, 3)]


def test_cells_inside_a_panel_are_still_cells_and_a_check_box_is_content() -> None:
    """Each cell of a table drawn inside a larger panel is a small box inside
    the panel, but it shares its edges with its neighbours; only a box that
    touches nothing (a check box inside a cell) is cell content."""
    from structured_pdf_text.tables.detector import _without_cell_content

    cells = [BBox(*box) for box in _cell_boxes(100.0, 200.0, [150.0, 150.0, 150.0], 4, header_fill=False)]
    panel = BBox(60.0, 150.0, 540.0, 420.0)
    check_box = BBox(260.0, 230.0, 272.0, 242.0)
    # A tick drawn as two touching strokes inside the box (V11 p54).
    strokes = [BBox(262.0, 235.0, 268.0, 240.0), BBox(264.0, 231.0, 271.0, 241.0)]
    assert _without_cell_content([panel, *cells, check_box, *strokes]) == [panel, *cells]
