"""TDD tests for M3: ActualText fallback for characters with unicode_mapping_failed.

Verifies that _build_actual_text_index() correctly builds an MCID→text map
from the structure tree raw_summary, and that apply_actual_text_fallback()
replaces the text of characters whose unicode_mapping_failed=True when a
match is found in that index.
"""
from __future__ import annotations

import pytest

from structured_pdf_text.native.pdfium_source import (
    _build_actual_text_index,
    apply_actual_text_fallback,
)
from structured_pdf_text.document import NativeCharacter
from structured_pdf_text.geometry import BBox


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _char(text: str, mcid: int | None, mapping_failed: bool = False) -> NativeCharacter:
    return NativeCharacter(
        page_index=0,
        char_index=0,
        text=text,
        unicode_codepoint=ord(text[0]) if text else None,
        bbox=BBox(0, 0, 10, 10),
        marked_content_id=mcid,
        unicode_mapping_failed=mapping_failed,
    )


# ---------------------------------------------------------------------------
# _build_actual_text_index tests
# ---------------------------------------------------------------------------

def test_build_index_empty_summary():
    """Empty raw_summary → empty index."""
    assert _build_actual_text_index({}) == {}


def test_build_index_no_actual_text():
    """Nodes without actual_text are not added to the index."""
    summary = {
        "root_count": 1,
        "elements": [{"type": "P", "marked_content_id": 3}],
    }
    assert _build_actual_text_index(summary) == {}


def test_build_index_leaf_with_actual_text():
    """A leaf node with actual_text and a single MCID is indexed correctly."""
    summary = {
        "elements": [
            {"type": "Span", "marked_content_ids": [7], "actual_text": "fi"},
        ]
    }
    idx = _build_actual_text_index(summary)
    assert idx == {7: "fi"}, f"Expected {{7: 'fi'}}, got {idx}"


def test_build_index_multiple_mcids_same_text():
    """When an element has multiple MCIDs all map to the same actual_text."""
    summary = {
        "elements": [
            {"type": "TD", "marked_content_ids": [2, 5, 8], "actual_text": "ABC"},
        ]
    }
    idx = _build_actual_text_index(summary)
    assert idx[2] == "ABC"
    assert idx[5] == "ABC"
    assert idx[8] == "ABC"


def test_build_index_nested_children():
    """actual_text from nested children is also indexed."""
    summary = {
        "elements": [
            {
                "type": "Table",
                "children": [
                    {
                        "type": "TR",
                        "children": [
                            {
                                "type": "TD",
                                "marked_content_ids": [3],
                                "actual_text": "α",
                            }
                        ],
                    }
                ],
            }
        ]
    }
    idx = _build_actual_text_index(summary)
    assert idx == {3: "α"}


def test_build_index_legacy_single_mcid_key():
    """Nodes using the legacy marked_content_id (singular) key also work."""
    summary = {
        "elements": [
            {"type": "Span", "marked_content_id": 10, "actual_text": "ﬀ"},
        ]
    }
    idx = _build_actual_text_index(summary)
    assert idx.get(10) == "ﬀ"


# ---------------------------------------------------------------------------
# apply_actual_text_fallback tests
# ---------------------------------------------------------------------------

def test_fallback_replaces_mapping_failed_char():
    """A character with unicode_mapping_failed=True whose MCID is in the index
    should have its text replaced."""
    index = {5: "fi"}
    char = _char("�", mcid=5, mapping_failed=True)
    result = apply_actual_text_fallback([char], index)
    assert result[0].text == "fi"
    assert result[0].unicode_mapping_failed is True  # flag preserved


def test_fallback_does_not_replace_valid_char():
    """A character without mapping failure must not be changed."""
    index = {5: "fi"}
    char = _char("f", mcid=5, mapping_failed=False)
    result = apply_actual_text_fallback([char], index)
    assert result[0].text == "f"


def test_fallback_no_mcid_match_leaves_char_unchanged():
    """mapping_failed=True but MCID not in index → text unchanged."""
    index = {99: "X"}
    char = _char("�", mcid=5, mapping_failed=True)
    result = apply_actual_text_fallback([char], index)
    assert result[0].text == "�"


def test_fallback_none_mcid_leaves_char_unchanged():
    """Character with no MCID (None) is not modified even if mapping failed."""
    index = {5: "fi"}
    char = _char("�", mcid=None, mapping_failed=True)
    result = apply_actual_text_fallback([char], index)
    assert result[0].text == "�"


def test_fallback_empty_index_no_change():
    """Empty index leaves all characters unchanged."""
    chars = [_char("�", mcid=1, mapping_failed=True)]
    result = apply_actual_text_fallback(chars, {})
    assert result[0].text == "�"


def test_fallback_mixed_characters():
    """Mixed list: only mapping_failed chars with matching MCID are replaced."""
    index = {2: "α", 4: "β"}
    chars = [
        _char("�", mcid=2, mapping_failed=True),   # replaced
        _char("x", mcid=4, mapping_failed=False),       # not replaced
        _char("�", mcid=7, mapping_failed=True),   # no match, unchanged
        _char("�", mcid=4, mapping_failed=True),   # replaced
    ]
    result = apply_actual_text_fallback(chars, index)
    assert result[0].text == "α"
    assert result[1].text == "x"
    assert result[2].text == "�"
    assert result[3].text == "β"
