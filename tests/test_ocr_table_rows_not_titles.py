"""OCR table rows are not headings.

On a scanned page, a table row whose first cell is a number ("001 peças de
reposição 25/09/2026 …") passed the OCR heading rule: it "starts with a
number" and the gap to the previous row is larger than 2.5 body lines. Each
row became its own TITLE region, outside the regions searched for borderless
tables, and was rendered as a Markdown heading (V9 p76, V10 p4). A table row
has two or more gaps between its words wider than twice the line height (one
per cell boundary); a heading's words are evenly spaced.

The geometry is the one measured on V9 p76 (OCR tokens in pt).
"""
from __future__ import annotations

from structured_pdf_text.document import (
    Baseline, LayoutRegion, OcrToken, RegionDecision, RegionKind, RegionQuality, SourceKind, TextLine,
    WritingDirection,
)
from structured_pdf_text.geometry import BBox
from structured_pdf_text.layout.ocr_aware import reconstruct_ocr_layout

PAGE = BBox(0, 0, 595.276, 841.89)

_V9_P76 = [
    [('INSTITUTO', 56.5, 31.5, 100.2, 37.2), ('MODELO', 103.7, 31.5, 138.4, 37.0), ('DE', 141.9, 31.5, 152.2, 37.0), ('GESTÃO', 155.4, 30.0, 188.4, 37.2), ('DOCUMENTAL', 191.9, 31.5, 249.2, 37.0), ('|', 255.4, 31.2, 256.2, 38.7), ('REGISTROS', 262.9, 31.5, 308.9, 37.0), ('SINTÉTICOS', 312.6, 30.0, 360.9, 37.0)],
    [('Memorando', 58.7, 70.2, 153.9, 81.7), ('institucional:', 160.7, 70.2, 265.4, 81.7), ('revisão', 273.1, 70.0, 331.4, 81.7), ('de', 337.4, 70.2, 356.6, 81.7), ('contratos', 362.9, 71.2, 439.8, 81.7), ('de', 446.1, 70.2, 465.1, 81.7)],
    [('manutenção', 58.7, 87.2, 157.9, 101.7)],
    [('Processo:', 58.2, 120.7, 92.7, 126.2), ('V9-2026-006113', 96.2, 120.5, 158.9, 126.2), ('Competência:', 162.4, 120.2, 213.4, 127.7), ('08/10/2026', 217.2, 120.5, 259.9, 127.0), ('Unidade:', 263.4, 120.5, 295.9, 126.2), ('Coordenação', 299.4, 120.5, 348.4, 127.7), ('Financeira', 351.9, 120.5, 389.9, 126.2)],
    [('As', 60.7, 155.5, 71.2, 162.2), ('informações', 75.2, 155.0, 130.2, 163.7), ('financeiras', 133.7, 155.0, 183.2, 162.2), ('foram', 186.7, 155.0, 212.7, 162.2), ('conciliadas', 216.7, 155.0, 266.6, 162.2), ('com', 270.1, 157.0, 288.4, 162.2), ('os', 292.4, 157.0, 301.9, 162.2), ('comprovantes', 305.6, 155.5, 370.1, 164.0), ('de', 373.9, 155.0, 384.4, 162.2), ('pagamento.', 388.4, 155.5, 441.6, 164.0), ('Recomenda-se', 446.3, 155.0, 512.8, 162.2)],
    [('manter', 61.2, 168.0, 93.7, 174.5), ('a', 97.0, 169.2, 101.5, 174.5), ('documentação', 105.5, 167.2, 172.2, 176.2), ('disponível', 175.9, 167.0, 220.9, 176.5), ('até', 225.2, 167.0, 239.2, 174.5), ('o', 242.7, 169.2, 247.4, 174.5), ('encerramento', 251.4, 168.0, 314.9, 174.5), ('da', 318.4, 167.5, 328.6, 174.5), ('análise.', 332.9, 167.0, 366.6, 174.5)],
    [('Item', 60.2, 271.0, 79.0, 277.0), ('Descrição', 156.7, 270.7, 198.7, 278.5), ('Data', 253.4, 271.0, 273.1, 277.0), ('Responsável', 349.9, 269.5, 404.3, 279.5), ('Evidência', 446.6, 270.5, 487.6, 277.0)],
    [('001', 60.2, 306.0, 73.7, 311.7), ('peças', 156.9, 307.2, 178.7, 313.5), ('de', 181.9, 306.0, 190.9, 311.7), ('reposição', 194.4, 305.7, 231.2, 313.5), ('25/09/2026', 253.4, 306.0, 297.4, 312.5), ('Fernanda', 350.1, 306.0, 385.6, 312.0), ('Bastos', 389.6, 306.0, 414.3, 312.0), ('Em', 446.6, 306.0, 457.8, 311.7), ('análise', 461.6, 305.5, 488.3, 312.0)],
    [('002', 60.2, 341.5, 73.7, 347.2), ('insumos', 156.9, 341.2, 188.4, 347.2), ('laboratoriais', 191.9, 341.2, 239.9, 347.2), ('26/09/2026', 253.4, 341.5, 297.4, 348.0), ('Juliana', 348.9, 341.2, 374.9, 348.7), ('Costa', 378.4, 341.5, 399.3, 347.2), ('Em', 446.6, 341.5, 457.8, 347.2), ('análise', 461.6, 341.0, 488.3, 347.2)],
    [('003', 60.2, 376.7, 74.0, 382.4), ('mobiliário', 156.9, 376.2, 194.7, 382.4), ('operacional', 197.9, 376.5, 242.4, 384.2), ('27/09/2026', 253.4, 376.7, 297.4, 383.2), ('Juliana', 348.9, 376.7, 374.9, 384.2), ('Costa', 378.4, 376.7, 399.3, 382.7), ('Revisão', 446.6, 376.5, 476.3, 382.4)],
    [('004', 60.2, 412.2, 74.0, 417.9), ('módulos', 156.9, 411.7, 189.2, 417.9), ('de', 192.4, 411.9, 201.2, 417.9), ('28/09/2026', 253.4, 411.9, 297.4, 418.7), ('Marina', 350.1, 411.9, 375.4, 417.9), ('Duarte', 379.4, 412.2, 404.8, 417.9), ('Aprovado', 446.1, 411.9, 483.1, 419.4)],
    [('capacitação', 156.7, 420.4, 202.7, 428.2)],
    [('005', 60.2, 446.9, 73.7, 452.9), ('suporte', 156.7, 447.4, 185.7, 454.4), ('técnico', 188.7, 446.7, 216.4, 452.9), ('29/09/2026', 253.4, 446.9, 297.4, 453.7), ('Leandro', 350.1, 446.9, 380.9, 452.9), ('Campos', 384.1, 446.9, 414.8, 454.4), ('Regular', 446.6, 446.9, 476.3, 454.4)],
    [('006', 60.2, 482.4, 74.0, 488.2), ('serviço', 156.7, 482.2, 183.7, 489.7), ('de', 186.9, 482.2, 195.9, 488.2), ('inspeção', 199.4, 482.2, 233.2, 489.7), ('30/09/2026', 253.4, 482.4, 297.4, 488.9), ('Fernanda', 350.1, 482.4, 385.6, 488.2), ('Bastos', 389.6, 482.4, 414.3, 488.2), ('Aguardando', 446.1, 482.2, 493.3, 489.9)],
    [('Foram', 62.5, 536.2, 90.0, 542.9), ('comparados', 94.0, 535.9, 149.2, 544.9), ('os', 152.9, 537.7, 162.4, 542.9), ('prazos', 166.4, 537.7, 195.4, 544.9), ('previstos,', 199.4, 535.9, 242.4, 544.9), ('as', 246.9, 537.7, 256.2, 542.9), ('notas', 260.2, 536.4, 284.4, 543.2), ('de', 287.9, 535.9, 298.6, 542.9), ('recebimento', 302.6, 535.9, 359.1, 542.9), ('e', 362.9, 537.7, 367.4, 542.9), ('os', 371.4, 537.7, 380.9, 542.9), ('saldos', 384.4, 535.9, 412.6, 542.9), ('informados.', 416.6, 535.9, 469.3, 543.2), ('A', 473.1, 536.2, 479.1, 542.9)],
    [('divergência', 62.0, 547.9, 114.2, 557.2), ('encontrada', 118.2, 548.2, 168.9, 555.4), ('exige', 172.9, 548.2, 197.2, 557.2), ('justificativa', 200.2, 548.2, 252.2, 557.2), ('antes', 256.2, 548.7, 280.6, 555.4), ('da', 284.4, 548.2, 294.6, 555.4), ('homologação', 298.9, 548.2, 359.1, 557.2), ('final.', 362.6, 548.2, 384.1, 555.4)],
    [('Na', 62.5, 608.2, 73.2, 614.9), ('reunião', 77.7, 607.7, 111.0, 614.9), ('de', 114.7, 607.9, 125.2, 614.9), ('acompanhamento,', 129.0, 607.9, 213.7, 616.9), ('Isabela', 217.9, 607.9, 248.9, 614.9), ('Moreira', 253.4, 607.9, 286.4, 614.9), ('destacou', 290.6, 607.9, 330.9, 614.9), ('a', 335.1, 609.7, 339.4, 614.9), ('necessidade', 343.9, 607.9, 399.3, 614.9), ('de', 403.1, 607.9, 413.6, 614.9), ('conferir', 417.3, 607.9, 452.1, 614.9), ('as', 455.3, 609.7, 464.8, 614.9), ('unidades', 468.8, 607.9, 509.3, 614.9), ('de', 513.1, 607.9, 523.6, 614.9)],
    [('medida,', 62.5, 620.2, 98.0, 628.4), ('o', 102.0, 622.2, 106.7, 627.4), ('número', 110.7, 619.9, 144.9, 627.4), ('do', 148.7, 620.2, 159.2, 627.4), ('empenho', 162.9, 620.2, 204.9, 629.2), ('e', 208.7, 622.2, 213.4, 627.4), ('a', 217.2, 622.2, 221.4, 627.4), ('ordem', 225.7, 620.2, 254.2, 627.4), ('cronológica', 257.9, 619.9, 309.6, 629.2), ('dos', 313.6, 620.2, 328.9, 627.4), ('lançamentos.', 332.9, 620.2, 392.9, 628.9)],
    [('Documento', 381.1, 806.6, 418.3, 811.4), ('técnico', 421.1, 806.1, 444.3, 811.4), ('sintético', 447.1, 806.1, 474.6, 811.4), ('|', 480.1, 806.6, 480.6, 812.9), ('Página', 486.3, 806.1, 507.3, 812.6), ('76', 510.8, 806.6, 517.8, 811.4), ('de', 520.8, 806.6, 528.3, 811.4), ('96', 531.3, 806.6, 538.8, 811.4)],
]


def _line(words) -> TextLine:
    tokens = [OcrToken(text if index == 0 else " " + text, BBox(x0, y0, x1, y1), 0.9, "pt-BR", SourceKind.OCR_PAGE)
              for index, (text, x0, y0, x1, y1) in enumerate(words)]
    bbox = BBox.union_all([token.bbox for token in tokens])
    return TextLine(tokens=tokens, bbox=bbox, baseline=Baseline(y=bbox.y1), direction=WritingDirection.LEFT_TO_RIGHT,
                    native_order_min=None, native_order_max=None)


def _layout() -> list[LayoutRegion]:
    lines = [_line(words) for words in _V9_P76]
    region = LayoutRegion(region_id="page-76:ocr-primary", kind=RegionKind.TEXT,
                          bbox=BBox.union_all([line.bbox for line in lines]), layout_confidence=1.0, native_lines=[],
                          ocr_tokens=[t for line in lines for t in line.tokens],
                          quality=RegionQuality(RegionDecision.KEEP_NATIVE), ocr_lines=lines)
    return reconstruct_ocr_layout([region], PAGE)


def _kind_of(regions, prefix: str) -> RegionKind:
    return next(r.kind for r in regions for line in r.ocr_lines if line.text.startswith(prefix))


def test_table_rows_starting_with_a_number_are_not_headings() -> None:
    regions = _layout()
    for prefix in ("Item Descrição", "001 peças", "002 insumos", "003 mobiliário", "006 serviço"):
        assert _kind_of(regions, prefix) != RegionKind.TITLE, prefix


def test_the_page_title_stays_a_heading_and_no_word_is_lost() -> None:
    regions = _layout()
    assert _kind_of(regions, "Memorando institucional") == RegionKind.TITLE
    words = [w for r in regions for line in r.ocr_lines for w in line.text.split()]
    assert words == [w for line in _V9_P76 for w, *_ in line]


# --------------------------------------------------------------------------- tables from page OCR


def _scanned_page(width: float = 595.276, height: float = 841.89):
    from types import SimpleNamespace

    bbox = BBox(0, 0, width, height)
    return SimpleNamespace(page_index=75, bbox=bbox, extracted_text="",
                           objects=SimpleNamespace(rotation=0, images=[SimpleNamespace(bbox=bbox)], paths=()))


def _page_tokens(lines) -> list[OcrToken]:
    return [OcrToken(text, BBox(x0, y0, x1, y1), 0.9, "pt-BR", SourceKind.OCR_PAGE)
            for words in lines for text, x0, y0, x1, y1 in words]


def test_borderless_table_is_found_in_the_page_ocr_of_a_scan() -> None:
    """V9 p76: no region carried the page OCR, so the track classifier saw nothing."""
    from PIL import Image
    from structured_pdf_text.tables.ocr_tracks import detect_ocr_track_tables

    image = Image.new("RGB", (596, 842), "white")
    tables = detect_ocr_track_tables(_scanned_page(), [], image, [], page_tokens=_page_tokens(_V9_P76))
    assert [(t.row_count, t.column_count) for t in tables] == [(7, 5)]
    cells = {(c.row, c.col): c.text for c in tables[0].cells}
    assert [cells[(0, c)] for c in range(5)] == ["Item", "Descrição", "Data", "Responsável", "Evidência"]
    assert [cells[(1, c)] for c in range(5)] == ["001", "peças de reposição", "25/09/2026", "Fernanda Bastos", "Em análise"]


def test_columns_of_running_text_in_the_page_ocr_are_not_a_table() -> None:
    """V9 p78: three columns of running text recur on the same x tracks. The
    Tesseract segmentation (line identities) establishes them as text flows and
    the gutter check keeps them out of any table. Measured tokens in
    ``_V9_P78_TOKENS`` (text, box, Tesseract line identity)."""
    from PIL import Image
    from structured_pdf_text.tables.ocr_tracks import detect_ocr_track_tables

    rows = _V9_P78_TOKENS
    tokens = [OcrToken(text, BBox(x0, y0, x1, y1), 0.9, "pt-BR", SourceKind.OCR_PAGE,
                       layout_line_id=f"scan:{line}" if line else None)
              for text, x0, y0, x1, y1, line in rows]
    image = Image.new("RGB", (596, 842), "white")
    tables = detect_ocr_track_tables(_scanned_page(), [], image, [], page_tokens=tokens)
    prose = ("informações financeiras", "levantamento considerou", "conclusão considera")
    assert not any(phrase in cell.text for table in tables for cell in table.cells for phrase in prose)


def test_a_track_candidate_whose_rows_are_out_of_order_is_rejected_not_raised() -> None:
    """Row edges are the midpoints between consecutive line centres; lines out
    of vertical order (overlapping OCR lines of a tilted scan) gave an inverted
    cell box and an exception that took the page's table detection down."""
    from types import SimpleNamespace
    from structured_pdf_text.tables import text_tracks

    lines = [_line([("a", 60.0, y, 90.0, y + 8.0), ("b", 200.0, y, 230.0, y + 8.0)]) for y in (300.0, 330.0, 315.0)]
    candidate = SimpleNamespace(lines=lines, anchors=[60.0, 200.0], rows=[[], [], []],
                                assessment=SimpleNamespace(confidence=0.8))
    assert text_tracks._build_table(_scanned_page(), None, candidate, "t") is None


def test_a_track_table_read_from_illegible_ocr_is_rejected() -> None:
    """A structure inferred from text alignment alone needs legible text: on a
    page of garbled OCR (V11 p75, no table) the tracks of random fragments
    formed a 3×2 "table". Its tokens had 45 % below 0.6 confidence; the real
    track tables of the corpora have none."""
    from dataclasses import replace
    from PIL import Image
    from structured_pdf_text.tables.ocr_tracks import detect_ocr_track_tables

    tokens = _page_tokens(_V9_P76)
    garbled = [replace(token, confidence=0.4) if index % 2 else token for index, token in enumerate(tokens)]
    image = Image.new("RGB", (596, 842), "white")
    assert detect_ocr_track_tables(_scanned_page(), [], image, [], page_tokens=garbled) == []


# V9 p78, page OCR as measured (text, x0, y0, x1, y1, Tesseract line identity within the page).
_V9_P78_TOKENS = [
    ("Ofício", 53.5, 65.7, 99.2, 77.7, "1:2:1:1"),
    ("circular:", 105.2, 66.2, 170.7, 77.7, "1:2:1:1"),
    ("fiscalização", 177.2, 66.0, 271.4, 80.2, "1:2:1:1"),
    ("de", 277.6, 66.2, 296.6, 77.7, "1:2:1:1"),
    ("bens", 303.1, 66.2, 340.6, 77.7, "1:2:1:1"),
    ("recebidos", 347.4, 66.2, 425.3, 77.7, "1:2:1:1"),
    ("Em", 56.5, 151.2, 69.7, 158.0, "1:4:1:1"),
    ("atendimento", 73.7, 151.0, 131.0, 158.2, "1:4:1:1"),
    ("ao", 134.9, 153.0, 144.9, 158.2, "1:4:1:1"),
    ("despacho", 148.7, 151.0, 191.9, 160.0, "1:4:1:1"),
    ("anterior,", 195.4, 151.0, 233.2, 159.0, "1:4:1:1"),
    ("a", 237.4, 152.7, 241.7, 158.2, "1:4:1:1"),
    ("unidade", 246.2, 151.0, 281.9, 158.2, "1:4:1:1"),
    ("apresentou", 285.6, 151.5, 335.9, 160.0, "1:4:1:1"),
    ("registros", 340.4, 151.0, 379.4, 160.0, "1:4:1:1"),
    ("complementares", 382.9, 151.0, 458.8, 160.0, "1:4:1:1"),
    ("que", 462.6, 152.7, 478.8, 160.0, "1:4:1:1"),
    ("permitiram", 56.5, 163.2, 106.0, 172.2, "1:4:1:2"),
    ("confirmar", 110.0, 163.2, 153.7, 170.5, "1:4:1:2"),
    ("os", 156.7, 165.2, 166.2, 170.5, "1:4:1:2"),
    ("responsáveis", 170.4, 163.0, 228.9, 172.2, "1:4:1:2"),
    ("e", 232.7, 165.2, 237.4, 170.5, "1:4:1:2"),
    ("os", 241.2, 165.2, 250.7, 170.5, "1:4:1:2"),
    ("valores", 254.2, 163.2, 286.6, 170.5, "1:4:1:2"),
    ("declarados.", 290.1, 163.2, 341.6, 170.5, "1:4:1:2"),
    ("Antecedentes", 53.7, 218.0, 127.2, 225.5, "1:5:1:1"),
    ("O", 54.0, 246.0, 59.7, 252.2, "1:6:1:1"),
    ("levantamento", 63.2, 246.0, 119.5, 252.2, "1:6:1:1"),
    ("considerou", 122.7, 246.0, 166.7, 252.2, "1:6:1:1"),
    ("a", 170.4, 247.5, 174.4, 252.2, "1:6:1:1"),
    ("competência", 54.0, 257.0, 106.0, 265.5, "1:6:1:2"),
    ("de", 109.5, 257.5, 119.2, 263.7, "1:6:1:2"),
    ("22/10/2026,", 122.5, 257.5, 171.2, 264.7, "1:6:1:2"),
    ("os", 174.7, 259.0, 183.4, 263.7, "1:6:1:2"),
    ("registros", 54.2, 268.5, 89.2, 276.5, "1:6:1:3"),
    ("do", 92.7, 268.5, 102.0, 275.0, "1:6:1:3"),
    ("processo", 105.7, 270.2, 141.4, 276.5, "1:6:1:3"),
    ("V9-2026-006271", 53.7, 280.0, 121.7, 286.5, "1:6:1:4"),
    ("e", 125.5, 281.7, 129.7, 286.5, "1:6:1:4"),
    ("a", 133.2, 281.7, 137.2, 286.5, "1:6:1:4"),
    ("documentação", 54.0, 291.5, 114.2, 299.5, "1:6:1:5"),
    ("assinada", 117.7, 291.5, 152.7, 298.0, "1:6:1:5"),
    ("pelos", 156.7, 291.5, 177.4, 299.5, "1:6:1:5"),
    ("responsáveis", 54.2, 302.2, 107.0, 310.7, "1:6:1:6"),
    ("técnicos.", 110.2, 302.2, 145.9, 309.0, "1:6:1:6"),
    ("A", 149.4, 302.7, 154.7, 309.0, "1:6:1:6"),
    ("revisão", 158.2, 302.5, 186.9, 309.0, "1:6:1:6"),
    ("identificou", 54.2, 314.2, 96.0, 320.7, "1:6:1:7"),
    ("itens", 100.0, 314.2, 119.0, 320.7, "1:6:1:7"),
    ("regulares", 122.5, 314.2, 160.4, 322.2, "1:6:1:7"),
    ("e", 163.7, 315.7, 167.9, 320.5, "1:6:1:7"),
    ("apontou", 54.0, 326.2, 87.0, 333.7, "1:6:1:8"),
    ("providências", 90.7, 325.2, 141.9, 333.7, "1:6:1:8"),
    ("prioritárias.", 145.4, 325.5, 191.4, 333.7, "1:6:1:8"),
    ("Os", 54.0, 337.2, 64.0, 343.7, "1:6:1:9"),
    ("responsáveis", 67.7, 337.0, 120.5, 345.2, "1:6:1:9"),
    ("devem", 123.7, 337.2, 150.9, 343.7, "1:6:1:9"),
    ("preservar", 154.7, 339.0, 193.7, 345.2, "1:6:1:9"),
    ("a", 54.0, 350.0, 58.0, 354.7, "1:6:1:10"),
    ("rastreabilidade", 62.0, 348.5, 122.7, 354.7, "1:6:1:10"),
    ("dos", 126.0, 348.5, 139.7, 354.7, "1:6:1:10"),
    ("dados", 143.2, 348.5, 166.9, 354.7, "1:6:1:10"),
    ("e", 170.4, 350.0, 174.7, 354.7, "1:6:1:10"),
    ("dos", 177.9, 348.5, 191.9, 354.7, "1:6:1:10"),
    ("anexos.", 54.0, 361.5, 84.7, 366.2, "1:6:1:11"),
    ("Na", 89.0, 360.0, 98.7, 366.2, "1:6:1:11"),
    ("reunião", 102.7, 359.7, 132.7, 366.2, "1:6:1:11"),
    ("de", 136.2, 360.0, 145.7, 366.2, "1:6:1:11"),
    ("acompanhamento,", 54.0, 371.5, 130.2, 379.5, "1:6:1:12"),
    ("Marina", 134.2, 371.5, 160.7, 377.7, "1:6:1:12"),
    ("Duarte", 164.7, 371.5, 191.7, 377.7, "1:6:1:12"),
    ("destacou", 54.0, 382.4, 90.5, 388.9, "1:6:1:13"),
    ("a", 94.2, 384.2, 98.0, 388.9, "1:6:1:13"),
    ("necessidade", 102.0, 382.4, 151.9, 388.9, "1:6:1:13"),
    ("de", 155.4, 382.4, 164.9, 388.9, "1:6:1:13"),
    ("conferir", 54.0, 393.9, 85.2, 400.4, "1:6:1:14"),
    ("as", 88.2, 395.7, 96.7, 400.4, "1:6:1:14"),
    ("unidades", 100.5, 393.9, 136.7, 400.4, "1:6:1:14"),
    ("de", 140.2, 393.9, 149.7, 400.4, "1:6:1:14"),
    ("medida,", 153.2, 393.9, 185.2, 401.2, "1:6:1:14"),
    ("o", 188.9, 395.7, 193.2, 400.4, "1:6:1:14"),
    ("número", 54.2, 405.2, 85.2, 411.9, "1:6:1:15"),
    ("do", 88.5, 405.4, 98.0, 411.9, "1:6:1:15"),
    ("empenho", 101.2, 405.4, 139.2, 413.4, "1:6:1:15"),
    ("e", 142.4, 407.2, 146.9, 411.9, "1:6:1:15"),
    ("a", 150.2, 407.2, 154.2, 411.9, "1:6:1:15"),
    ("ordem", 157.9, 405.4, 183.4, 411.9, "1:6:1:15"),
    ("cronológica", 54.0, 416.2, 100.5, 424.7, "1:6:1:16"),
    ("dos", 104.0, 416.7, 117.7, 422.9, "1:6:1:16"),
    ("lançamentos.", 121.5, 416.7, 175.2, 424.7, "1:6:1:16"),
    ("Resultados", 222.4, 218.0, 280.6, 225.5, "1:10:1:1"),
    ("As", 221.7, 246.0, 231.4, 252.2, "1:11:1:1"),
    ("informações", 234.9, 245.7, 284.4, 253.7, "1:11:1:1"),
    ("financeiras", 287.4, 246.0, 332.1, 252.2, "1:11:1:1"),
    ("foram", 335.1, 246.0, 358.6, 252.2, "1:11:1:1"),
    ("conciliadas", 222.2, 257.5, 266.9, 263.7, "1:11:1:2"),
    ("com", 270.4, 259.0, 286.9, 263.7, "1:11:1:2"),
    ("os", 290.4, 259.0, 298.9, 263.7, "1:11:1:2"),
    ("comprovantes", 302.1, 257.7, 360.1, 265.5, "1:11:1:2"),
    ("de", 222.2, 268.5, 231.7, 275.0, "1:11:1:3"),
    ("pagamento.", 235.2, 269.0, 283.1, 276.5, "1:11:1:3"),
    ("Recomenda-se", 287.4, 268.5, 347.1, 275.0, "1:11:1:3"),
    ("manter", 222.4, 280.5, 251.7, 286.5, "1:11:1:4"),
    ("a", 254.7, 281.7, 258.4, 286.5, "1:11:1:4"),
    ("documentação", 262.2, 280.0, 322.1, 288.0, "1:11:1:4"),
    ("disponível", 222.2, 291.2, 262.7, 299.5, "1:11:1:5"),
    ("até", 266.4, 291.2, 278.9, 298.0, "1:11:1:5"),
    ("o", 282.1, 293.2, 286.4, 298.0, "1:11:1:5"),
    ("encerramento", 289.6, 292.0, 346.9, 298.0, "1:11:1:5"),
    ("da", 350.4, 291.5, 359.6, 298.0, "1:11:1:5"),
    ("análise.", 222.2, 302.2, 252.7, 309.0, "1:11:1:6"),
    ("Em", 256.7, 302.7, 268.6, 309.0, "1:11:1:6"),
    ("atendimento", 272.4, 302.7, 323.9, 309.0, "1:11:1:6"),
    ("ao", 327.1, 304.2, 336.6, 309.0, "1:11:1:6"),
    ("despacho", 222.2, 314.2, 260.7, 322.2, "1:11:1:7"),
    ("anterior,", 264.2, 314.2, 298.1, 321.5, "1:11:1:7"),
    ("a", 301.9, 315.7, 305.9, 320.7, "1:11:1:7"),
    ("unidade", 309.6, 314.2, 341.9, 320.7, "1:11:1:7"),
    ("apresentou", 222.2, 326.2, 267.6, 333.7, "1:11:1:8"),
    ("registros", 271.6, 325.7, 306.6, 333.7, "1:11:1:8"),
    ("complementares", 222.2, 337.2, 290.6, 345.2, "1:11:1:9"),
    ("que", 293.6, 339.0, 308.6, 345.2, "1:11:1:9"),
    ("permitiram", 312.1, 337.2, 356.6, 345.2, "1:11:1:9"),
    ("confirmar", 222.2, 348.2, 261.4, 354.7, "1:11:1:10"),
    ("os", 264.2, 350.0, 272.9, 354.7, "1:11:1:10"),
    ("responsáveis", 276.4, 348.0, 329.4, 356.5, "1:11:1:10"),
    ("e", 332.6, 350.0, 336.9, 354.7, "1:11:1:10"),
    ("os", 340.1, 350.0, 348.9, 354.7, "1:11:1:10"),
    ("valores", 221.9, 360.0, 251.2, 366.2, "1:11:1:11"),
    ("declarados.", 254.4, 360.0, 300.9, 366.2, "1:11:1:11"),
    ("A", 304.4, 360.0, 309.9, 366.2, "1:11:1:11"),
    ("Divisão", 313.1, 359.7, 342.1, 366.2, "1:11:1:11"),
    ("de", 345.4, 360.0, 355.1, 366.2, "1:11:1:11"),
    ("Auditoria", 221.9, 371.5, 258.2, 377.7, "1:11:1:12"),
    ("consolidou", 261.7, 371.5, 304.9, 377.7, "1:11:1:12"),
    ("os", 308.6, 373.0, 316.9, 377.7, "1:11:1:12"),
    ("resultados", 320.6, 371.5, 362.4, 377.7, "1:11:1:12"),
    ("relativos", 222.4, 382.4, 256.9, 388.9, "1:11:1:13"),
    ("à", 260.2, 382.2, 263.9, 388.9, "1:11:1:13"),
    ("fiscalização", 267.4, 382.2, 314.4, 390.4, "1:11:1:13"),
    ("de", 317.6, 382.4, 327.1, 388.9, "1:11:1:13"),
    ("bens", 330.6, 382.4, 349.4, 388.9, "1:11:1:13"),
    ("recebidos,", 222.2, 393.9, 263.4, 401.2, "1:11:1:14"),
    ("após", 267.1, 393.7, 286.1, 401.9, "1:11:1:14"),
    ("conferência", 289.4, 393.7, 336.4, 400.4, "1:11:1:14"),
    ("das", 339.9, 393.9, 353.9, 400.4, "1:11:1:14"),
    ("evidências", 222.2, 405.2, 265.2, 411.9, "1:11:1:15"),
    ("apresentadas", 268.4, 405.4, 323.4, 413.4, "1:11:1:15"),
    ("pelas", 327.1, 405.4, 347.9, 413.4, "1:11:1:15"),
    ("equipes", 222.2, 416.7, 253.7, 424.7, "1:11:1:16"),
    ("da", 256.9, 416.7, 266.1, 422.9, "1:11:1:16"),
    ("região", 269.9, 416.4, 294.9, 424.7, "1:11:1:16"),
    ("Sul.", 298.4, 416.7, 312.4, 422.9, "1:11:1:16"),
    ("Providências", 390.1, 217.7, 457.8, 225.5, "1:16:1:1"),
    ("A", 389.4, 246.0, 394.9, 252.2, "1:17:1:1"),
    ("conclusão", 398.1, 245.7, 438.3, 252.2, "1:17:1:1"),
    ("considera", 441.6, 246.0, 480.6, 252.2, "1:17:1:1"),
    ("os", 484.1, 247.5, 492.8, 252.2, "1:17:1:1"),
    ("riscos", 496.3, 246.0, 519.1, 252.2, "1:17:1:1"),
    ("operacionais", 389.9, 257.5, 441.3, 265.5, "1:17:1:2"),
    ("da", 444.6, 257.5, 453.8, 263.7, "1:17:1:2"),
    ("etapa,", 457.6, 258.0, 482.6, 265.5, "1:17:1:2"),
    ("a", 486.3, 259.0, 490.3, 263.7, "1:17:1:2"),
    ("integridade", 390.1, 268.5, 436.1, 276.5, "1:17:1:3"),
    ("das", 439.6, 268.5, 453.3, 275.0, "1:17:1:3"),
    ("evidências", 456.6, 268.2, 499.8, 275.0, "1:17:1:3"),
    ("e", 503.1, 270.2, 507.3, 275.0, "1:17:1:3"),
    ("a", 510.8, 270.2, 514.6, 275.0, "1:17:1:3"),
    ("necessidade", 390.1, 280.0, 440.1, 286.5, "1:17:1:4"),
    ("de", 443.6, 280.0, 452.8, 286.5, "1:17:1:4"),
    ("prestar", 456.6, 280.5, 485.6, 288.0, "1:17:1:4"),
    ("informação", 488.8, 279.7, 534.0, 288.0, "1:17:1:4"),
    ("de", 389.9, 291.5, 399.3, 298.0, "1:17:1:5"),
    ("maneira", 402.8, 291.5, 435.6, 298.0, "1:17:1:5"),
    ("objetiva", 439.1, 291.5, 471.1, 299.5, "1:17:1:5"),
    ("aos", 474.8, 293.2, 488.3, 298.0, "1:17:1:5"),
    ("setores", 491.6, 292.0, 521.3, 298.0, "1:17:1:5"),
    ("interessados.", 390.1, 302.7, 443.3, 309.0, "1:17:1:6"),
    ("O", 447.3, 302.7, 452.8, 309.0, "1:17:1:6"),
    ("levantamento", 456.6, 302.7, 512.8, 309.0, "1:17:1:6"),
    ("considerou", 389.9, 314.2, 433.8, 320.7, "1:17:1:7"),
    ("a", 437.6, 315.7, 441.6, 320.5, "1:17:1:7"),
    ("competência", 445.1, 313.7, 497.3, 322.2, "1:17:1:7"),
    ("de", 500.8, 314.2, 510.6, 320.5, "1:17:1:7"),
    ("22/10/2026,", 389.9, 325.7, 438.6, 333.0, "1:17:1:8"),
    ("os", 442.3, 327.5, 450.8, 332.2, "1:17:1:8"),
    ("registros", 454.3, 325.7, 489.6, 333.7, "1:17:1:8"),
    ("do", 492.8, 325.7, 502.3, 332.2, "1:17:1:8"),
    ("processo", 390.1, 339.0, 425.8, 345.2, "1:17:1:9"),
    ("V9-2026-006271", 428.8, 337.2, 497.1, 343.7, "1:17:1:9"),
    ("e", 500.6, 339.0, 505.1, 343.7, "1:17:1:9"),
    ("a", 508.3, 339.0, 512.3, 343.7, "1:17:1:9"),
    ("documentação", 389.9, 348.2, 450.1, 356.2, "1:17:1:10"),
    ("assinada", 453.6, 348.5, 488.6, 354.7, "1:17:1:10"),
    ("pelos", 492.6, 348.5, 513.3, 356.5, "1:17:1:10"),
    ("responsáveis", 390.1, 359.5, 443.1, 368.0, "1:17:1:11"),
    ("técnicos.", 446.1, 359.5, 481.8, 366.2, "1:17:1:11"),
    ("A", 485.3, 360.0, 490.8, 366.2, "1:17:1:11"),
    ("revisão", 494.1, 359.7, 522.8, 366.2, "1:17:1:11"),
    ("identificou", 390.1, 371.5, 431.8, 377.7, "1:17:1:12"),
    ("itens", 435.8, 371.5, 454.8, 377.7, "1:17:1:12"),
    ("regulares", 458.3, 371.5, 496.3, 379.5, "1:17:1:12"),
    ("e", 499.6, 373.0, 503.8, 377.7, "1:17:1:12"),
    ("apontou", 389.9, 382.9, 422.8, 390.4, "1:17:1:13"),
    ("providências", 426.3, 382.2, 477.8, 390.4, "1:17:1:13"),
    ("prioritárias.", 481.6, 382.2, 527.3, 390.4, "1:17:1:13"),
    ("Os", 389.9, 394.2, 399.8, 400.4, "1:17:1:14"),
    ("responsáveis", 403.3, 393.7, 456.1, 401.9, "1:17:1:14"),
    ("devem", 459.6, 393.9, 486.8, 400.4, "1:17:1:14"),
    ("preservar", 490.6, 395.7, 529.6, 401.9, "1:17:1:14"),
    ("a", 389.9, 407.2, 393.9, 411.9, "1:17:1:15"),
    ("rastreabilidade", 397.6, 405.4, 458.6, 411.9, "1:17:1:15"),
    ("dos", 461.8, 405.4, 475.6, 411.9, "1:17:1:15"),
    ("dados", 479.1, 405.4, 503.1, 411.9, "1:17:1:15"),
    ("e", 506.3, 407.2, 510.8, 411.9, "1:17:1:15"),
    ("dos", 514.1, 405.4, 527.8, 411.9, "1:17:1:15"),
    ("anexos.", 389.9, 418.2, 420.6, 422.9, "1:17:1:16"),
    ("01", 58.5, 544.2, 66.7, 550.2, "1:7:1:1"),
    ("02", 56.2, 580.4, 64.7, 586.4, "1:8:1:1"),
    ("03", 54.0, 616.9, 62.5, 622.9, "1:9:1:1"),
    ("Prazo", 219.7, 517.4, 243.2, 524.7, "1:12:1:1"),
    ("31/08/2026", 217.4, 553.9, 260.2, 562.2, "1:13:1:1"),
    ("03/09/2026", 215.2, 590.4, 258.2, 598.7, "1:14:1:1"),
    ("06/09/2026", 212.9, 626.7, 255.7, 634.9, "1:15:1:1"),
    ("Situação", 378.6, 527.4, 414.8, 535.9, "1:18:1:1"),
    ("Recebido", 376.6, 563.7, 410.6, 571.4, "1:19:1:1"),
    ("Aprovado", 373.6, 600.2, 409.6, 607.9, "1:20:1:1"),
    ("Pendente", 372.1, 636.7, 407.1, 644.2, "1:21:1:1"),
]
