"""OCR of a ruled table reads its vertical rules as "|" glyphs.

A re-read of a detected visual table (V10 p4) returned "|" tokens on the
column rules; one of them, ordered by its left edge, fell in the wrong column
and the validation rejected a correct 7×5 table, whose cells then became
loose text. Others ended inside the cell text ("\\|5", "tampa\\|"; V4, V9,
V11). A bar glyph lying on a column boundary of the detected grid is the
rule, not content; elsewhere it is kept.
"""
from __future__ import annotations

import pytest

from structured_pdf_text.document import (
    OcrToken,
    SourceKind,
    StructuredTable,
    TableCell,
    TableFragment,
    TableMethod,
    TextLine,
    Baseline,
    WritingDirection,
)
from structured_pdf_text.geometry import BBox
from structured_pdf_text.tables.validation import validate_table_geometry
from structured_pdf_text.tables.visual import drop_ruling_glyphs

_COLUMNS = (50.0, 150.0, 250.0, 350.0)
_ROWS = (100.0, 130.0, 160.0)


def _table() -> StructuredTable:
    cells = [TableCell(row=r, col=c, rowspan=1, colspan=1,
                       bbox=BBox(_COLUMNS[c], _ROWS[r], _COLUMNS[c + 1], _ROWS[r + 1]),
                       text=f"r{r}c{c}", tokens=[], confidence=0.55)
             for r in range(len(_ROWS) - 1) for c in range(len(_COLUMNS) - 1)]
    return StructuredTable(
        table_id="page-1:visual-grid",
        page_fragments=[TableFragment(page_index=0, bbox=BBox(_COLUMNS[0], _ROWS[0], _COLUMNS[-1], _ROWS[-1]),
                                      row_start=0, row_end=len(_ROWS) - 2)],
        cells=cells, column_count=len(_COLUMNS) - 1, row_count=len(_ROWS) - 1,
        confidence=0.9, method=TableMethod.VISUAL_MODEL)


def _token(text: str, x0: float, x1: float, y0: float = 108.0, y1: float = 120.0) -> OcrToken:
    return OcrToken(text=text, bbox=BBox(x0, y0, x1, y1), confidence=0.9, language="pt",
                    source=SourceKind.OCR_PAGE)


def test_bar_on_a_column_rule_is_dropped_and_content_is_kept() -> None:
    tokens = [_token("001", 60, 80), _token("|", 149, 151), _token("V10-83617-00", 160, 220),
              _token("||", 248, 253), _token("Pendente", 260, 300), _token("|", 349, 351)]
    assert [t.text for t in drop_ruling_glyphs(tokens, _table())] == ["001", "V10-83617-00", "Pendente"]


@pytest.mark.parametrize("text,x0,x1,expected", [
    ("|5", 149.0, 165.0, "5"),
    ("tampa|", 205.0, 251.0, "tampa"),
    ("|Valor", 250.5, 280.0, "Valor"),
])
def test_bar_glued_to_a_value_on_the_rule_is_stripped(text, x0, x1, expected) -> None:
    [token] = drop_ruling_glyphs([_token(text, x0, x1)], _table())
    assert token.text == expected
    assert token.bbox.x0 >= x0 and token.bbox.x1 <= x1 and token.bbox.width > 0


@pytest.mark.parametrize("text,x0,x1", [
    pytest.param("|", 195.0, 197.0, id="bar-inside-a-cell"),
    pytest.param("A|B", 170.0, 200.0, id="bar-between-letters"),
    pytest.param("|x", 170.0, 190.0, id="leading-bar-away-from-the-rule"),
    pytest.param("|", 400.0, 402.0, id="bar-outside-the-table"),
])
def test_bars_that_are_not_on_a_rule_are_kept(text, x0, x1) -> None:
    [token] = drop_ruling_glyphs([_token(text, x0, x1)], _table())
    assert token.text == text


def _line(tokens: list[OcrToken], line_id: str) -> TextLine:
    bbox = BBox.union_all([t.bbox for t in tokens])
    return TextLine(tokens=tokens, bbox=bbox, baseline=Baseline(y=bbox.y1),
                    direction=WritingDirection.LEFT_TO_RIGHT, native_order_min=None, native_order_max=None,
                    line_id=line_id)


def test_ruled_table_read_with_bars_validates_once_the_rules_are_dropped() -> None:
    """V10 p4: the "|" read on the rule between columns 2 and 3 sorts before a
    token of column 2 and makes the column order non-monotonic."""
    table = _table()
    row = [_token("001", 60, 80), _token("V10", 160, 200), _token("21/09", 247, 249.6), _token("|", 246, 258),
           _token("Pendente", 262, 300)]
    assert not validate_table_geometry(table, source_lines=[_line(row, "r0")]).valid
    cleaned = drop_ruling_glyphs(row, table)
    assert validate_table_geometry(table, source_lines=[_line(cleaned, "r0")]).valid


def test_without_stripping_only_whole_bars_go_and_other_tokens_keep_their_identity() -> None:
    """The OCR engine integrates its deferred result by token identity: a
    rebuilt token made the whole table re-read unavailable (V9 p66)."""
    tokens = [_token("|5", 149.0, 165.0), _token("|", 249.0, 251.0), _token("Pago", 260.0, 290.0)]
    kept = drop_ruling_glyphs(tokens, _table(), strip_glued=False)
    assert [t.text for t in kept] == ["|5", "Pago"]
    assert kept[0] is tokens[0] and kept[1] is tokens[2]


def _cell_table(method: TableMethod, texts: list[str], source: SourceKind) -> StructuredTable:
    from structured_pdf_text.document import EvidenceRef, TextToken

    table = _table()
    table.method = method
    for cell, text in zip(table.cells, texts):
        cell.text = text
        cell.tokens = [TextToken(text, cell.bbox, [EvidenceRef(source, 0, "t")], 0.9, text)]
    return table


def test_rules_read_by_the_cell_reread_are_stripped_from_raster_cells() -> None:
    """Each cell is re-read from a crop that includes its rules: "| R$ 572,85 |" (V9 p66)."""
    from structured_pdf_text.tables.visual import strip_cell_ruling_glyphs

    texts = ["| R$ 572,85 |", "|", "dispositivos de | armazenamen", "||Pago", "Página 1 | Título", "| |"]
    table = _cell_table(TableMethod.VISUAL_MODEL, texts, SourceKind.OCR_PAGE)
    strip_cell_ruling_glyphs(table)
    assert [cell.text for cell in table.cells] == [
        "R$ 572,85", "", "dispositivos de | armazenamen", "Pago", "Página 1 | Título", ""]


def test_native_cell_text_keeps_its_bars() -> None:
    """In a native PDF the rules are paths, not glyphs: a "|" in the text is content."""
    from structured_pdf_text.tables.visual import strip_cell_ruling_glyphs

    table = _cell_table(TableMethod.STRICT_GRID, ["| x |", "a|", "|b"], SourceKind.NATIVE_PDF)
    strip_cell_ruling_glyphs(table)
    assert [cell.text for cell in table.cells][:3] == ["| x |", "a|", "|b"]


# --------------------------------------------------------------------------- ownership of a dropped rule


def _page_with_table_and_ocr_line(table: StructuredTable, line: TextLine):
    from structured_pdf_text.document import (
        LayoutRegion,
        PageDiagnostics,
        PageStrategy,
        RegionDecision,
        RegionKind,
        RegionQuality,
        StructuredPage,
    )

    page_box = BBox(0, 0, 600, 800)
    region = LayoutRegion(region_id="page-1:region-1", kind=RegionKind.FIGURE, bbox=page_box,
                          layout_confidence=1.0, native_lines=[], ocr_tokens=list(line.tokens),
                          ocr_lines=[line], quality=RegionQuality(RegionDecision.OCR_REGION))
    return StructuredPage(page_index=0, bbox=page_box, regions=[region], tables=[table], raw_text="",
                          reading_text="",
                          diagnostics=PageDiagnostics(page_index=0, strategy=PageStrategy.OCR_CANDIDATE, reasons=[],
                                                      native_chars=0, native_text_length=0))


def test_a_row_read_with_a_rule_bar_is_owned_by_the_table_and_not_repeated_as_text() -> None:
    """V9 p49: the page OCR read a row as "003 peças | 8 …". The table cells
    hold every word of it but not the "|", which is the rule; the row line had
    one token without an owner, stayed unclaimed, and the conservation ledger
    appended the whole row again as loose text after the table."""
    from structured_pdf_text.assemble.conservation import record_content_conservation
    from structured_pdf_text.assemble.content import assemble_page_content
    from structured_pdf_text.document import EvidenceRef, TextToken

    def token(text: str, x0: float, x1: float, evidence: str) -> TextToken:
        return TextToken(text, BBox(x0, 108.0, x1, 120.0), [EvidenceRef(SourceKind.OCR_PAGE, 0, evidence)], 0.9,
                         text, evidence_id=evidence)

    words = [token("003", 60, 80, "e1"), token("peças", 160, 200, "e2"), token("8", 260, 268, "e3")]
    bar = token("|", 249, 251, "e-bar")
    table = _table()
    for cell in table.cells:
        cell.tokens = [word for word in words if cell.bbox.x0 <= word.bbox.cx <= cell.bbox.x1
                       and cell.bbox.y0 <= word.bbox.cy <= cell.bbox.y1]
        cell.text = " ".join(word.text for word in cell.tokens)
    line = _line([words[0], words[1], bar, words[2]], "ocr:0:60:108:268:120:003 peças | 8")
    page = _page_with_table_and_ocr_line(table, line)

    result = assemble_page_content(page)
    blocks, summary, _records = record_content_conservation(page, list(result.blocks),
                                                            canonical_line_order=result.canonical_line_order)

    assert summary.fallback_lines == 0
    loose = [block.text for block in blocks if block.kind.value != "table" and not block.suppressed]
    assert not any("003" in text or text.strip() == "|" for text in loose), loose


def test_a_bar_inside_a_cell_is_not_owned_by_the_table() -> None:
    """Only a bar on a column rule is the table's drawing; a bar inside a cell
    is text and keeps no table ownership by geometry."""
    from structured_pdf_text.assemble.content import _table_token_claim_strength
    from structured_pdf_text.document import EvidenceRef, TextToken

    table = _table()
    word = TextToken("x", BBox(60, 108, 70, 120), [EvidenceRef(SourceKind.OCR_PAGE, 0, "w")], 0.9, "x",
                     evidence_id="w")
    table.cells[0].tokens = [word]
    on_rule = TextToken("|", BBox(149, 108, 151, 120), [EvidenceRef(SourceKind.OCR_PAGE, 0, "b1")], 0.9, "|",
                        evidence_id="b1")
    inside = TextToken("|", BBox(195, 108, 197, 120), [EvidenceRef(SourceKind.OCR_PAGE, 0, "b2")], 0.9, "|",
                       evidence_id="b2")
    assert _table_token_claim_strength(on_rule, table, 0) > 0
    assert _table_token_claim_strength(inside, table, 0) == 0
