"""TDD tests for M4: ColSpan/RowSpan structural override.

Part A — _read_struct_string_attribute() in pdfium_source.py:
    Reads named attributes (ColSpan, RowSpan) from a structure element.

Part B — _extract_structural_spans() in detector.py:
    Builds an MCID → (rowspan, colspan) index from raw_summary.

Part C — span override in _table_from_grid:
    Verifies that geometric span_map entries are overridden by structural
    data when both MCID and span info are available.
"""
from __future__ import annotations

import ctypes
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Part A: _read_struct_string_attribute
# ---------------------------------------------------------------------------

def _make_pdfium_c_with_string_attr(key_response: dict[str, str]):
    """Build a fake pdfium_c that serves predefined ColSpan/RowSpan responses."""
    ns = SimpleNamespace()

    def get_string_attr(element, attr_name_bytes, buf, buflen):
        key = attr_name_bytes.rstrip(b"\x00").decode("latin-1")
        value = key_response.get(key, "")
        if not value:
            return 0
        encoded = value.encode("utf-16-le") + b"\x00\x00"
        if buf is None:
            return len(encoded)
        # write into buffer (cast)
        raw = ctypes.cast(buf, ctypes.POINTER(ctypes.c_char * len(encoded)))
        ctypes.memmove(raw.contents, encoded, len(encoded))
        return len(encoded)

    ns.FPDF_StructElement_GetStringAttribute = get_string_attr
    return ns


def _call_read_attr(fake_c, key: str) -> str | None:
    with patch("structured_pdf_text.native.pdfium_source.pdfium_c", fake_c):
        from structured_pdf_text.native.pdfium_source import _read_struct_string_attribute
        return _read_struct_string_attribute(fake_c.FPDF_StructElement_GetStringAttribute, object(), key)


def test_read_string_attr_returns_value():
    fake_c = _make_pdfium_c_with_string_attr({"ColSpan": "2"})
    result = _call_read_attr(fake_c, "ColSpan")
    assert result == "2"


def test_read_string_attr_absent_key_returns_none():
    fake_c = _make_pdfium_c_with_string_attr({})
    result = _call_read_attr(fake_c, "ColSpan")
    assert result is None


def test_read_string_attr_rowspan():
    fake_c = _make_pdfium_c_with_string_attr({"RowSpan": "3"})
    result = _call_read_attr(fake_c, "RowSpan")
    assert result == "3"


# ---------------------------------------------------------------------------
# Part B: _extract_structural_spans
# ---------------------------------------------------------------------------

from structured_pdf_text.document import StructureTreeEvidence


def _tree(elements: list) -> StructureTreeEvidence:
    return StructureTreeEvidence(available=True, raw_summary={"elements": elements})


def test_extract_spans_empty_tree():
    from structured_pdf_text.tables.detector import _extract_structural_spans
    result = _extract_structural_spans(_tree([]))
    assert result == {}


def test_extract_spans_no_td_elements():
    from structured_pdf_text.tables.detector import _extract_structural_spans
    tree = _tree([{"type": "P", "marked_content_ids": [1]}])
    assert _extract_structural_spans(tree) == {}


def test_extract_spans_td_no_span_attrs():
    """TD without colspan/rowspan → not added (default 1 needs no override)."""
    from structured_pdf_text.tables.detector import _extract_structural_spans
    tree = _tree([{"type": "TD", "marked_content_ids": [5]}])
    result = _extract_structural_spans(tree)
    assert result == {}, "Default span=1 should not produce an entry"


def test_extract_spans_td_with_colspan():
    from structured_pdf_text.tables.detector import _extract_structural_spans
    tree = _tree([
        {"type": "TD", "marked_content_ids": [3], "colspan": 2}
    ])
    result = _extract_structural_spans(tree)
    assert result[3] == (1, 2)


def test_extract_spans_td_with_rowspan():
    from structured_pdf_text.tables.detector import _extract_structural_spans
    tree = _tree([
        {"type": "TD", "marked_content_ids": [7], "rowspan": 3}
    ])
    result = _extract_structural_spans(tree)
    assert result[7] == (3, 1)


def test_extract_spans_th_with_both():
    from structured_pdf_text.tables.detector import _extract_structural_spans
    tree = _tree([
        {"type": "TH", "marked_content_ids": [4, 6], "colspan": 2, "rowspan": 2}
    ])
    result = _extract_structural_spans(tree)
    assert result[4] == (2, 2)
    assert result[6] == (2, 2)


def test_extract_spans_nested_in_table():
    from structured_pdf_text.tables.detector import _extract_structural_spans
    tree = _tree([{
        "type": "Table",
        "children": [{
            "type": "TR",
            "children": [
                {"type": "TD", "marked_content_ids": [1]},
                {"type": "TD", "marked_content_ids": [2], "colspan": 3},
            ]
        }]
    }])
    result = _extract_structural_spans(tree)
    assert 1 not in result  # no override needed
    assert result[2] == (1, 3)


def test_extract_spans_legacy_single_mcid_key():
    """Nodes using legacy marked_content_id (singular) are also indexed."""
    from structured_pdf_text.tables.detector import _extract_structural_spans
    tree = _tree([
        {"type": "TD", "marked_content_id": 9, "colspan": 2}
    ])
    result = _extract_structural_spans(tree)
    assert result.get(9) == (1, 2)


def test_extract_spans_unavailable_tree():
    from structured_pdf_text.tables.detector import _extract_structural_spans
    tree = StructureTreeEvidence(available=False)
    assert _extract_structural_spans(tree) == {}


# ---------------------------------------------------------------------------
# Part C: span override in _table_from_grid
# ---------------------------------------------------------------------------
# We test via _apply_structural_span_override — a pure function that merges
# the geometric span_map with the structural index.

def test_apply_override_replaces_geometric_span():
    from structured_pdf_text.tables.detector import _apply_structural_span_override
    # Geometric says (row=0,col=0) has rowspan=1,colspan=1
    geom = {(0, 0): (1, 1), (0, 1): (1, 1)}
    # Token at (0,0) has MCID=5; structural says MCID 5 → colspan=2
    struct_index = {5: (1, 2)}
    # cell_mcids: mapping (row,col) → set of MCIDs from tokens
    cell_mcids = {(0, 0): {5}, (0, 1): {6}}
    result = _apply_structural_span_override(geom, struct_index, cell_mcids)
    assert result[(0, 0)] == (1, 2), "Structural colspan=2 must override geometric colspan=1"
    assert result[(0, 1)] == (1, 1), "Unmatched cell unchanged"


def test_apply_override_no_match_unchanged():
    from structured_pdf_text.tables.detector import _apply_structural_span_override
    geom = {(0, 0): (2, 1)}
    struct_index = {99: (1, 3)}  # MCID 99 not in any cell
    cell_mcids = {(0, 0): {5}}
    result = _apply_structural_span_override(geom, struct_index, cell_mcids)
    assert result[(0, 0)] == (2, 1)


def test_apply_override_empty_index_unchanged():
    from structured_pdf_text.tables.detector import _apply_structural_span_override
    geom = {(0, 0): (1, 1)}
    result = _apply_structural_span_override(geom, {}, {(0, 0): {3}})
    assert result == geom


def test_apply_override_prefers_largest_span():
    """When structural span > geometric, structural wins; when geometric >=,
    keep geometric (structural may have errors for partial MCIDs)."""
    from structured_pdf_text.tables.detector import _apply_structural_span_override
    geom = {(0, 0): (2, 3)}
    struct_index = {5: (1, 2)}  # structural says smaller span
    cell_mcids = {(0, 0): {5}}
    result = _apply_structural_span_override(geom, struct_index, cell_mcids)
    # structural (1,2) is SMALLER than geometric (2,3) → keep geometric
    assert result[(0, 0)] == (2, 3)
