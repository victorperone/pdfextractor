from __future__ import annotations

from structured_pdf_text.document import (
    LayoutRegion,
    NativeObjectEvidence,
    NativePageEvidence,
    RegionDecision,
    RegionKind,
    RegionQuality,
    TextLine,
    TextToken,
    WritingDirection,
)
from structured_pdf_text.geometry import BBox
from structured_pdf_text.tables.detector import (
    _cell_text_preserving_vertical_lines,
    detect_tables_native,
)
from structured_pdf_text.tables.text_join import recover_cell_text


def _numeric_lines() -> list[TextLine]:
    lines = []
    for index, label in enumerate(("Cafe", "Leite", "Arroz", "Feijao")):
        y = 30 + index * 30
        tokens = [
            TextToken(label, BBox(10, y, 40, y + 10), [], 1.0, label),
            TextToken(" ", BBox(40, y, 100, y + 10), [], 1.0, " "),
        ]
        for char, x0, x1, y0, y1 in (
            ("1", 101, 104, y, y + 8.44),
            ("2", 107, 113, y, y + 8.44),
            (",", 114, 115, y + 7.17, y + 10.19),
            ("5", 117, 123, y + 0.18, y + 8.66),
            ("0", 124, 130, y, y + 8.66),
        ):
            tokens.append(TextToken(char, BBox(x0, y0, x1, y1), [], 1.0, char))
        lines.append(
            TextLine(
                tokens,
                BBox(10, y, 130, y + 11),
                None,
                WritingDirection.LEFT_TO_RIGHT,
                index * 7,
                index * 7 + 6,
                line_id=f"native:0:{index * 7}:{index * 7 + 6}",
            )
        )
    return lines


def test_native_decimal_glyphs_keep_order_in_all_table_reconstruction_tiers() -> None:
    lines = _numeric_lines()
    page_bbox = BBox(0, 0, 200, 200)
    objects = NativeObjectEvidence((), (), (), None, page_bbox, page_bbox, 0)
    page = NativePageEvidence(
        0,
        page_bbox,
        (),
        objects,
        "Cafe 12,50\nLeite 12,50\nArroz 12,50\nFeijao 12,50",
    )

    text_region = LayoutRegion(
        "text-tracks",
        RegionKind.TEXT,
        page_bbox,
        1.0,
        lines,
        [],
        RegionQuality(RegionDecision.KEEP_NATIVE),
    )
    text_tracks = detect_tables_native(page, [text_region])
    assert len(text_tracks) == 1
    assert text_tracks[0].method.value == "text_tracks"
    assert [cell.text for cell in text_tracks[0].cells if cell.col == 1] == ["12,50"] * 4

    relaxed_region = LayoutRegion(
        "relaxed",
        RegionKind.TABLE,
        page_bbox,
        1.0,
        lines,
        [],
        RegionQuality(RegionDecision.KEEP_NATIVE),
    )
    relaxed = detect_tables_native(page, [relaxed_region])
    assert len(relaxed) == 1
    assert relaxed[0].method.value == "relaxed_grid"
    assert [cell.text for cell in relaxed[0].cells if cell.col == 1] == ["12,50"] * 4

    # The strict-grid path passes partial native lines to the same native-cell
    # joiner when a cell owns only the value glyphs.
    value_tokens = [token for token in lines[0].tokens if token.text.strip() not in {"Cafe"}]
    assert _cell_text_preserving_vertical_lines(lines[:1], value_tokens, BBox(0, 0, 200, 50)) == "12,50"


def test_cell_text_two_visual_lines_joined_with_newline() -> None:
    """A2: two visual lines inside one cell must be separated by \\n, not space.

    V6 reference: | ST-01 | Curva 90°<br>DN 400 | Conferir<br>diâmetro |
    PDFium delivers two TextLine objects within the same cell bbox; they must
    be joined with \\n so that _escape_cell() can convert them to <br>.
    """
    t1 = TextToken("Curva 90°", BBox(5, 8, 55, 18), [], 1.0, "Curva 90°")
    t2 = TextToken("DN 400", BBox(5, 23, 40, 33), [], 1.0, "DN 400")
    line1 = TextLine([t1], BBox(5, 8, 55, 18), None, WritingDirection.LEFT_TO_RIGHT, 0, 0, line_id="L1")
    line2 = TextLine([t2], BBox(5, 23, 40, 33), None, WritingDirection.LEFT_TO_RIGHT, 1, 1, line_id="L2")
    # combined = 50+3+35 = 88pt; cell_width = 100pt → 88 ≤ 105 → \n
    result = _cell_text_preserving_vertical_lines([line1, line2], [t1, t2], BBox(0, 0, 100, 40))
    assert result == "Curva 90°\nDN 400", (
        f"Expected newline between visual lines, got: {result!r}"
    )


def test_word_wrap_two_words_uses_space() -> None:
    """A2-fix: dois fragmentos que juntos não cabem na célula são word-wrap → espaço."""
    t1 = TextToken("insumos", BBox(5, 10, 35, 20), [], 1.0, "insumos")
    t2 = TextToken("laboratoriais", BBox(5, 25, 60, 35), [], 1.0, "laboratoriais")
    line1 = TextLine([t1], BBox(5, 10, 35, 20), None, WritingDirection.LEFT_TO_RIGHT, 0, 0, line_id="L1")
    line2 = TextLine([t2], BBox(5, 25, 60, 35), None, WritingDirection.LEFT_TO_RIGHT, 1, 1, line_id="L2")
    # combined = 30+3+55 = 88pt; cell_width = 60pt → 88 > 60*1.05=63 → espaço
    cell_bbox = BBox(0, 0, 60, 40)
    result = _cell_text_preserving_vertical_lines([line1, line2], [t1, t2], cell_bbox)
    assert result == "insumos laboratoriais", (
        f"Word-wrap fragments must be joined with space, got: {result!r}"
    )


def test_intentional_break_fits_in_cell_uses_newline() -> None:
    """A2-fix: dois fragmentos que cabem juntos na célula → quebra intencional → \\n."""
    t1 = TextToken("Curva 90°", BBox(5, 8, 55, 18), [], 1.0, "Curva 90°")
    t2 = TextToken("DN 400", BBox(5, 23, 40, 33), [], 1.0, "DN 400")
    line1 = TextLine([t1], BBox(5, 8, 55, 18), None, WritingDirection.LEFT_TO_RIGHT, 0, 0, line_id="L1")
    line2 = TextLine([t2], BBox(5, 23, 40, 33), None, WritingDirection.LEFT_TO_RIGHT, 1, 1, line_id="L2")
    # combined = 50+3+35 = 88pt; cell_width = 100pt → 88 ≤ 100*1.05=105 → \n
    cell_bbox = BBox(0, 0, 100, 40)
    result = _cell_text_preserving_vertical_lines([line1, line2], [t1, t2], cell_bbox)
    assert result == "Curva 90°\nDN 400", (
        f"Intentional break (combined fits) must use newline, got: {result!r}"
    )


def test_monetary_value_not_split() -> None:
    """A2-fix: 'R$' + '12.531,00' em coluna estreita → word-wrap → espaço, não <br>."""
    t1 = TextToken("R$", BBox(5, 10, 13, 20), [], 1.0, "R$")
    t2 = TextToken("12.531,00", BBox(5, 25, 40, 35), [], 1.0, "12.531,00")
    line1 = TextLine([t1], BBox(5, 10, 13, 20), None, WritingDirection.LEFT_TO_RIGHT, 0, 0, line_id="L1")
    line2 = TextLine([t2], BBox(5, 25, 40, 35), None, WritingDirection.LEFT_TO_RIGHT, 1, 1, line_id="L2")
    # combined = 8+3+35 = 46pt; cell_width = 40pt → 46 > 40*1.05=42 → espaço
    cell_bbox = BBox(0, 0, 40, 40)
    result = _cell_text_preserving_vertical_lines([line1, line2], [t1, t2], cell_bbox)
    assert result == "R$ 12.531,00", (
        f"Monetary value split by word-wrap must be rejoined, got: {result!r}"
    )


def test_unclaimed_overflow_token_reattached_to_nearest_cell() -> None:
    """A5: token whose cx overflows cell.x1 by ≤ 15pt must be reattached to that cell.

    Scenario: right column cell has bbox.x1=150pt but the token 'cod' has cx=156pt
    (6pt beyond the right edge). Without reattachment the cell text is 'Prateleira'
    and 'cod' escapes. With reattachment cell text must include both.
    """
    from structured_pdf_text.tables.detector import _reattach_unclaimed_tokens
    from structured_pdf_text.document import TableCell

    t_main = TextToken("Prateleira", BBox(102, 10, 148, 20), [], 1.0, "Prateleira")
    t_overflow = TextToken("cod", BBox(150, 10, 162, 20), [], 1.0, "cod")

    line = TextLine([t_main, t_overflow], BBox(102, 10, 162, 20), None, WritingDirection.LEFT_TO_RIGHT, 0, 1, line_id="L1")

    # Cell that only claimed t_main (cx=125 ≤ 150); t_overflow cx=156 > 150 → unclaimed
    cell = TableCell(
        row=0, col=1, rowspan=1, colspan=1,
        bbox=BBox(100, 5, 150, 25),
        text="Prateleira",
        tokens=[t_main],
        confidence=0.95,
    )
    # table_bbox extends slightly beyond cell to allow the overflow token
    table_bbox = BBox(50, 5, 165, 25)
    _reattach_unclaimed_tokens([cell], [line], table_bbox)
    assert "cod" in cell.text, (
        f"Overflow token 'cod' must be reattached, got: {cell.text!r}"
    )
    assert len(cell.tokens) == 2, (
        f"Token list must include overflow token, got: {[t.text for t in cell.tokens]}"
    )


def test_overflow_token_beyond_max_distance_not_reattached() -> None:
    """A5: token at cx > cell.x1 + 15pt must NOT be reattached (too far away).

    Token 'far' sits at cx = 185pt while the nearest cell right edge is at 150pt
    (distance = 35pt > max_overflow = 15pt). It must stay unclaimed.
    """
    from structured_pdf_text.tables.detector import _reattach_unclaimed_tokens

    t_cell = TextToken("Prateleira", BBox(102, 10, 148, 20), [], 1.0, "Prateleira")
    t_far = TextToken("far", BBox(178, 10, 192, 20), [], 1.0, "far")

    line1 = TextLine([t_cell], BBox(102, 10, 148, 20), None, WritingDirection.LEFT_TO_RIGHT, 0, 1, line_id="L1")
    line2 = TextLine([t_far], BBox(178, 10, 192, 20), None, WritingDirection.LEFT_TO_RIGHT, 2, 3, line_id="L2")

    from structured_pdf_text.document import TableCell
    cell = TableCell(
        row=0, col=0, rowspan=1, colspan=1,
        bbox=BBox(100, 5, 150, 25),
        text="Prateleira",
        tokens=[t_cell],
        confidence=0.95,
    )
    table_bbox = BBox(100, 5, 150, 25)  # table ends at x1=150, token at cx=185 → 35pt away
    _reattach_unclaimed_tokens([cell], [line1, line2], table_bbox)
    assert cell.text == "Prateleira", (
        f"Token 35pt beyond right edge must NOT be reattached, cell text: {cell.text!r}"
    )
    assert len(cell.tokens) == 1, (
        f"Token list must remain unchanged, got: {[t.text for t in cell.tokens]}"
    )


def test_overflow_token_wrong_row_not_reattached() -> None:
    """A5: token within x-distance threshold but outside the cell y-range must NOT be reattached."""
    from structured_pdf_text.tables.detector import _reattach_unclaimed_tokens
    from structured_pdf_text.document import TableCell

    t_cell = TextToken("Prateleira", BBox(102, 10, 148, 20), [], 1.0, "Prateleira")
    # Token is 10pt beyond x1=150 (within threshold), but its cy=60 is well below cell y1=25
    t_wrong_row = TextToken("alien", BBox(152, 55, 162, 65), [], 1.0, "alien")

    line1 = TextLine([t_cell], BBox(102, 10, 148, 20), None, WritingDirection.LEFT_TO_RIGHT, 0, 1, line_id="L1")
    line2 = TextLine([t_wrong_row], BBox(152, 55, 162, 65), None, WritingDirection.LEFT_TO_RIGHT, 2, 3, line_id="L2")

    cell = TableCell(
        row=0, col=0, rowspan=1, colspan=1,
        bbox=BBox(100, 5, 150, 25),
        text="Prateleira",
        tokens=[t_cell],
        confidence=0.95,
    )
    table_bbox = BBox(100, 5, 165, 70)  # table spans both rows in y; token cx=157 is within
    _reattach_unclaimed_tokens([cell], [line1, line2], table_bbox)
    assert cell.text == "Prateleira", (
        f"Token in wrong row must NOT be reattached, cell text: {cell.text!r}"
    )
    assert len(cell.tokens) == 1, (
        f"Token list must remain unchanged, got: {[t.text for t in cell.tokens]}"
    )


def test_recover_cell_text_preserves_newlines_in_multiline_text() -> None:
    """A2: recover_cell_text must not flatten \\n to space when text is already multiline.

    The page-text stream replaces all newlines with spaces, so running recovery
    on a cell that already has \\n would destroy the line structure.
    """
    text = "Curva 90°\nDN 400"
    page_text = "ST-01 Curva 90° DN 400 Conferir diâmetro Regular"
    result = recover_cell_text(text, page_text)
    assert result == "Curva 90°\nDN 400", (
        f"Multiline cell text must be returned unchanged, got: {result!r}"
    )


def test_recover_cell_text_still_repairs_single_line_text() -> None:
    """A2 regression: recover_cell_text must still fix glyph-box artifacts for single-line cells."""
    text = "Conferirdiâmetro"
    page_text = "ST-01 Curva 90° DN 400 Conferir diâmetro Regular"
    result = recover_cell_text(text, page_text)
    assert result == "Conferir diâmetro", (
        f"Single-line cell must be recovered from page text stream, got: {result!r}"
    )
