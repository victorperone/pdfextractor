"""TDD tests for M2: multi-MCID extraction per structure tree element.

Verifies that _structure_element_summary() uses
FPDF_StructElement_GetMarkedContentIdCount + GetMarkedContentIdAtIndex
instead of (only) the single-value GetMarkedContentID, so elements with
multiple content streams no longer report marked_content_id = -1.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Helpers — build fake pdfium_c with controllable MCID functions
# ---------------------------------------------------------------------------

def _fake_pdfium_c(
    *,
    single_mcid: int = -1,
    mcid_count: int = 0,
    mcids: list[int] | None = None,
    child_mcid: int = -1,
    has_count_fn: bool = True,
    has_at_fn: bool = True,
    has_child_fn: bool = True,
):
    """Return a namespace that mimics pdfium_c for MCID-related functions."""
    ns = SimpleNamespace()

    # Legacy single-value API
    ns.FPDF_StructElement_GetMarkedContentID = MagicMock(return_value=single_mcid)

    # Multi-value APIs
    if has_count_fn:
        ns.FPDF_StructElement_GetMarkedContentIdCount = MagicMock(return_value=mcid_count)
    if has_at_fn:
        values = mcids or []
        ns.FPDF_StructElement_GetMarkedContentIdAtIndex = MagicMock(
            side_effect=lambda elem, i: values[i] if i < len(values) else -1
        )
    if has_child_fn:
        ns.FPDF_StructElement_GetChildMarkedContentID = MagicMock(return_value=child_mcid)

    return ns


# ---------------------------------------------------------------------------
# Import the function under test with pdfium_c mocked out
# ---------------------------------------------------------------------------

def _call_summary(fake_c, element, children=None):
    """Call _structure_element_summary with mocked pdfium_c."""
    with patch(
        "structured_pdf_text.native.pdfium_source.pdfium_c", fake_c
    ):
        from structured_pdf_text.native.pdfium_source import _structure_element_summary

        # count_children and get_child return empty list for simplicity
        count_fn = MagicMock(return_value=0)
        get_child_fn = MagicMock(return_value=None)
        get_type_fn = MagicMock(return_value=None)  # skip wide-string read

        return _structure_element_summary(element, count_fn, get_child_fn, get_type_fn)


# ---------------------------------------------------------------------------
# M2-T1: element with a single MCID via multi-value API
# ---------------------------------------------------------------------------

def test_single_mcid_via_count_api():
    """An element with one MCID should report marked_content_ids = [N]."""
    fake_c = _fake_pdfium_c(single_mcid=-1, mcid_count=1, mcids=[5])
    result = _call_summary(fake_c, object())
    assert "marked_content_ids" in result, (
        "marked_content_ids key must be present when count API is available"
    )
    assert result["marked_content_ids"] == [5]


# ---------------------------------------------------------------------------
# M2-T2: element with multiple MCIDs (composite text run)
# ---------------------------------------------------------------------------

def test_multiple_mcids_collected():
    """An element with 3 MCIDs should collect all three."""
    fake_c = _fake_pdfium_c(single_mcid=-1, mcid_count=3, mcids=[2, 7, 11])
    result = _call_summary(fake_c, object())
    assert result.get("marked_content_ids") == [2, 7, 11], (
        "All valid MCIDs must be collected"
    )


# ---------------------------------------------------------------------------
# M2-T3: negative MCIDs are filtered out
# ---------------------------------------------------------------------------

def test_negative_mcids_filtered():
    """MCID -1 (error/absent) must be excluded from marked_content_ids."""
    fake_c = _fake_pdfium_c(single_mcid=-1, mcid_count=3, mcids=[-1, 4, -1])
    result = _call_summary(fake_c, object())
    assert result.get("marked_content_ids") == [4], (
        "Only valid (>=0) MCIDs should be kept"
    )


# ---------------------------------------------------------------------------
# M2-T4: all MCIDs negative → key absent or empty list
# ---------------------------------------------------------------------------

def test_all_negative_mcids_produces_no_key():
    """When all MCIDs are -1 the key should be absent (or list empty)."""
    fake_c = _fake_pdfium_c(single_mcid=-1, mcid_count=2, mcids=[-1, -1])
    result = _call_summary(fake_c, object())
    ids = result.get("marked_content_ids", [])
    assert ids == [], f"Expected no valid MCIDs, got {ids}"


# ---------------------------------------------------------------------------
# M2-T5: count API absent → fall back gracefully (no crash, legacy key OK)
# ---------------------------------------------------------------------------

def test_fallback_when_count_api_absent():
    """When GetMarkedContentIdCount is absent the function must not raise."""
    fake_c = _fake_pdfium_c(
        single_mcid=3,
        has_count_fn=False,
        has_at_fn=False,
        has_child_fn=False,
    )
    result = _call_summary(fake_c, object())
    # Must not raise; legacy key still populated from GetMarkedContentID
    assert "marked_content_id" in result
    assert result["marked_content_id"] == 3


# ---------------------------------------------------------------------------
# M2-T6: child MCID for leaf elements (no children, GetChildMarkedContentID)
# ---------------------------------------------------------------------------

def test_child_marked_content_id_on_leaf():
    """Leaf elements (count=0 children) with GetChildMarkedContentID should
    store child_marked_content_id when the return value is >= 0."""
    fake_c = _fake_pdfium_c(
        single_mcid=-1,
        mcid_count=0,
        mcids=[],
        child_mcid=9,
        has_count_fn=True,
        has_at_fn=True,
        has_child_fn=True,
    )
    result = _call_summary(fake_c, object())
    assert result.get("child_marked_content_id") == 9, (
        "child_marked_content_id must be populated from GetChildMarkedContentID"
    )


# ---------------------------------------------------------------------------
# M2-T7: child MCID -1 → key absent
# ---------------------------------------------------------------------------

def test_child_mcid_negative_not_stored():
    """GetChildMarkedContentID returning -1 must not add the key."""
    fake_c = _fake_pdfium_c(
        single_mcid=-1,
        mcid_count=0,
        mcids=[],
        child_mcid=-1,
    )
    result = _call_summary(fake_c, object())
    assert "child_marked_content_id" not in result
