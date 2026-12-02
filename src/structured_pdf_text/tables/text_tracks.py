"""Borderless table detection from recurrent text alignment tracks.

A borderless table has no ruling lines — columns are implied by the consistent
horizontal alignment of words across multiple rows.  This module implements
three cooperating components:

* :class:`ProseVsTableClassifier` — scores a candidate run of lines on
  track recurrence, row-shape consistency, numeric density, and prose/code
  signals to decide whether to accept it as a table.
* :func:`_candidates` — segments a region's lines into multi-line runs,
  merges same-baseline lines and multiline-continuation rows, optionally
  prepends a header line, and hands each run to the classifier.
* :func:`detect_borderless_table` — picks the best accepted candidate and
  calls :func:`_build_table` to produce a
  :class:`~structured_pdf_text.document.StructuredTable`.
"""
from __future__ import annotations

import re

from collections import Counter
from dataclasses import dataclass, replace
from math import ceil
from statistics import median

from structured_pdf_text.document import (
    LayoutRegion,
    NativePageEvidence,
    StructuredTable,
    TableCell,
    TableFragment,
    TableMethod,
    TextLine,
    TextToken,
)
from structured_pdf_text.geometry import BBox
from structured_pdf_text.tables.headers import infer_header_rows
from structured_pdf_text.tables.text_join import join_native_cell_tokens, join_table_tokens


@dataclass(frozen=True, slots=True)
class TextTrackAssessment:
    """Auditable outcome of the prose-vs-table classification step.

    All numeric fields are rounded to six decimal places.

    Attributes:
        accepted: ``True`` when no rejection criterion was triggered.
        confidence: Weighted combination of evidence signals in [0, 1].
        reasons: Labels for both rejection causes and positive evidence.
        row_count: Number of lines in the candidate run.
        column_count: Number of inferred alignment anchors.
        track_recurrence: Fraction of rows that populated each anchor column,
            averaged across columns.
        row_consistency: Penalty-adjusted measure of how uniformly each row
            fills all columns.
        numeric_cell_ratio: Fraction of non-label cells containing a digit.
        prose_score: Combined signal from sentence-ending punctuation and long
            cell text.
        code_score: Fraction of rows matching common source-code patterns.
        prefix_candidate_count: Lines inspected as potential header prefixes.
        prefix_accepted_count: Prefix lines that passed structural filters.
        prefix_rejected_count: Prefix lines that were rejected.
        prefix_reasons: Rejection labels for each discarded prefix line.
    """

    accepted: bool
    confidence: float
    reasons: tuple[str, ...]
    row_count: int
    column_count: int
    track_recurrence: float
    row_consistency: float
    numeric_cell_ratio: float
    prose_score: float
    code_score: float = 0.0
    prefix_candidate_count: int = 0
    prefix_accepted_count: int = 0
    prefix_rejected_count: int = 0
    prefix_reasons: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _CellGroup:
    tokens: tuple[TextToken, ...]
    bbox: BBox
    text: str


@dataclass(frozen=True, slots=True)
class _Candidate:
    lines: tuple[TextLine, ...]
    rows: tuple[tuple[_CellGroup, ...], ...]
    anchors: tuple[float, ...]
    assessment: TextTrackAssessment


class ProseVsTableClassifier:
    """Reject prose before aligned text is promoted to a borderless table."""

    def assess(
        self,
        rows: tuple[tuple[_CellGroup, ...], ...],
        anchors: tuple[float, ...],
    ) -> TextTrackAssessment:
        """Score *rows* against *anchors* and return a :class:`TextTrackAssessment`.

        Computes per-column track recurrence (fraction of rows that populate
        the column), row consistency (penalty for rows with fewer occupied
        columns than the anchor count), numeric-cell density, and prose/code
        signals.  Returns :attr:`TextTrackAssessment.accepted` = ``True`` only
        when all four hard conditions pass: at least three rows, at least two
        anchor columns, track recurrence >= 0.58, and row consistency >= 0.58,
        with prose and code scores below their respective thresholds.
        """
        row_count = len(rows)
        column_count = len(anchors)
        assignments = [_assign_groups(row, anchors) for row in rows]
        populated_per_row = [len({column for column, _ in row}) for row in assignments]
        recurrence_by_column = [
            sum(any(column == index for column, _ in row) for row in assignments)
            / max(row_count, 1)
            for index in range(column_count)
        ]
        track_recurrence = (
            sum(recurrence_by_column) / max(column_count, 1)
            if recurrence_by_column
            else 0.0
        )
        row_consistency = 1.0 - sum(
            abs(count - column_count) / max(column_count, 1)
            for count in populated_per_row
        ) / max(row_count, 1)
        non_label_cells = [
            group
            for row in assignments
            for column, group in row
            if column > 0
        ]
        numeric_cell_ratio = sum(
            any(character.isdigit() for character in group.text)
            for group in non_label_cells
        ) / max(len(non_label_cells), 1)
        sentence_ratio = sum(
            " ".join(group.text for group in row).rstrip().endswith((".", "!", "?", ";"))
            for row in rows
        ) / max(row_count, 1)
        long_cell_ratio = sum(
            len(group.text.split()) >= 5 or len(group.text) >= 48
            for row in rows
            for group in row
        ) / max(sum(len(row) for row in rows), 1)
        prose_score = min(1.0, sentence_ratio * 0.60 + long_cell_ratio * 0.80)
        code_score = sum(
            _looks_like_code_row(" ".join(group.text for group in row))
            for row in rows
        ) / max(row_count, 1)
        # Dot leaders connect an entry to its page number (tables of
        # contents, indexes); the aligned page column is not a table track.
        leader_ratio = sum(
            _DOT_LEADER.search(" ".join(group.text for group in row)) is not None
            for row in rows
        ) / max(row_count, 1)

        reasons: list[str] = []
        if row_count < 3:
            reasons.append("fewer_than_three_rows")
        if column_count < 2:
            reasons.append("fewer_than_two_tracks")
        if track_recurrence < 0.58:
            reasons.append("x_tracks_not_recurrent")
        if row_consistency < 0.58:
            reasons.append("row_shape_inconsistent")
        if prose_score >= 0.40:
            reasons.append("continuous_prose_signal")
        if code_score >= 0.60:
            reasons.append("code_layout_signal")
        if leader_ratio >= 0.50:
            reasons.append("dot_leader_index")
        # A two-column block where most first-column cells end with ":" is a
        # key-value form field, not a data table.  Real tables have data values
        # in every column; form blocks have short colon-terminated labels on
        # the left and free-form values on the right.
        if column_count == 2:
            first_col_texts = [
                group.text.rstrip()
                for row in assignments
                for col, group in row
                if col == 0
            ]
            if first_col_texts:
                colon_ratio = sum(text.endswith(":") for text in first_col_texts) / len(first_col_texts)
                if colon_ratio >= 0.80:
                    reasons.append("form_label_colon_pattern")
        # When the label column (col 0) is dominated by long prose phrases the
        # candidate is paragraph text with spurious column groups injected by OCR
        # noise from decorative image elements beside the text.  Legitimate table
        # label columns contain short codes or identifiers, not prose sentences.
        label_col_texts = [
            group.text
            for row in assignments
            for col, group in row
            if col == 0
        ]
        if label_col_texts:
            label_long_ratio = sum(
                len(text.split()) >= 5 or len(text) >= 40
                for text in label_col_texts
            ) / len(label_col_texts)
            if label_long_ratio >= 0.60:
                reasons.append("prose_dominant_label_column")
        # Non-label cells containing the pipe character "|" are OCR artifacts
        # from rotated or mirrored printed text, not genuine table data.
        # Threshold 0.10: catches 1-pipe-in-9-cells (11.1%) from rotated-table
        # body-only runs where the garbled header is rejected as a prefix.
        if non_label_cells:
            pipe_cell_count = sum("|" in group.text for group in non_label_cells)
            if pipe_cell_count / len(non_label_cells) >= 0.10:
                reasons.append("pipe_chars_in_nolabel_cells")
        accepted = not reasons
        confidence = max(
            0.0,
            min(
                1.0,
                0.34 * track_recurrence
                + 0.30 * row_consistency
                + 0.18 * min(1.0, row_count / 5.0)
                + 0.10 * min(1.0, column_count / 4.0)
                + 0.08 * numeric_cell_ratio
                - 0.25 * prose_score
                - 0.30 * code_score,
            ),
        )
        if accepted:
            reasons.extend(("recurrent_x_tracks", "consistent_row_shape", "prose_rejected"))
        return TextTrackAssessment(
            accepted=accepted,
            confidence=round(confidence, 6),
            reasons=tuple(reasons),
            row_count=row_count,
            column_count=column_count,
            track_recurrence=round(track_recurrence, 6),
            row_consistency=round(row_consistency, 6),
            numeric_cell_ratio=round(numeric_cell_ratio, 6),
            prose_score=round(prose_score, 6),
            code_score=round(code_score, 6),
        )


_DOT_LEADER = re.compile(r"(?:[.·…]\s?){4,}")


def _looks_like_code_row(text: str) -> bool:
    normalized = " ".join(text.strip().split()).casefold()
    if normalized.startswith(
        ("def ", "for ", "while ", "if ", "elif ", "else:", "return ", "//")
    ):
        return True
    if normalized.startswith("# "):
        return True
    programming_punctuation = sum(character in "()[]{}_=/*" for character in normalized)
    return " = " in normalized and programming_punctuation >= 3


def assess_borderless_region(region: LayoutRegion) -> list[TextTrackAssessment]:
    """Return auditable assessments for every table-like run in a region."""
    return [candidate.assessment for candidate in _candidates(region)]


def detect_borderless_table(
    page: NativePageEvidence,
    region: LayoutRegion,
    table_id: str | None = None,
) -> StructuredTable | None:
    """Detect a borderless table from recurrent text alignment tracks."""
    accepted = [candidate for candidate in _candidates(region) if candidate.assessment.accepted]
    if not accepted:
        return None
    candidate = max(
        accepted,
        key=lambda item: (item.assessment.confidence, len(item.lines)),
    )
    return _build_table(
        page,
        region,
        candidate,
        table_id or f"{region.region_id}:text-tracks",
    )


def detect_borderless_tables(
    page: NativePageEvidence,
    region: LayoutRegion,
    table_id: str,
) -> list[StructuredTable]:
    """Return independent accepted runs, keeping the same admission policy.

    OCR regions can contain several tables separated by captions. Picking
    only the highest-scoring run discards the others even though each passed
    the classifier independently.
    """
    candidates = sorted(
        (c for c in _candidates(region) if c.assessment.accepted),
        key=lambda c: (c.assessment.confidence, len(c.lines)), reverse=True,
    )
    tables = []
    for candidate in candidates:
        box = BBox.union_all([line.bbox for line in candidate.lines])
        if any(box.overlap_ratio(t.page_fragments[0].bbox) >= .5 for t in tables):
            continue
        table = _build_table(page, region, candidate, f"{table_id}-{len(tables)+1}")
        if table is not None:
            tables.append(table)
    return tables


def complete_borderless_cells(tables: list[StructuredTable], regions: list[LayoutRegion]) -> None:
    """Associate detached native labels with established, otherwise populated rows.

    Layout can split a first-column label from its numeric row. Recover only
    an empty cell on an existing track, with the same baseline as at least two
    populated neighbours. No text is read again, split, replaced or invented.
    """
    from structured_pdf_text.document import RegionKind, TableMethod

    claimed = {id(token) for table in tables for cell in table.cells for token in cell.tokens}
    lines = [line for region in regions
             if region.kind in {RegionKind.TEXT, RegionKind.TABLE, RegionKind.UNKNOWN, RegionKind.LIST}
             for line in region.native_lines if line.text.strip()]
    for table in tables:
        if table.method != TableMethod.TEXT_TRACKS:
            continue
        for cell in table.cells:
            if cell.text.strip() or cell.bbox is None:
                continue
            neighbours = [c for c in table.cells if c.row == cell.row and c.text.strip() and c.tokens]
            peers = [c for c in table.cells if c.col == cell.col and c.text.strip() and c.tokens]
            if len(neighbours) < 2 or not peers:
                continue
            anchor = median(min(t.bbox.x0 for t in c.tokens if t.text.strip()) for c in peers)
            baseline = median(median(t.bbox.cy for t in c.tokens if t.text.strip()) for c in neighbours)
            height = median(t.bbox.height for c in neighbours for t in c.tokens if t.text.strip())
            right_anchor = min((min(t.bbox.x0 for t in c.tokens if t.text.strip())
                                for c in neighbours if c.col > cell.col), default=cell.bbox.x1)
            candidates = {}
            for line in lines:
                visible = [t for t in line.tokens if t.text.strip()]
                if not visible or any(id(t) in claimed for t in visible):
                    continue
                if (abs(line.bbox.x0-anchor) > max(4., cell.bbox.width*.12)
                        or abs(line.bbox.cy-baseline) > max(2., height*.5)
                        or line.bbox.x1 > right_anchor-4.
                        or not cell.bbox.y0 <= line.bbox.cy <= cell.bbox.y1
                        or len(line.text) > 100):
                    continue
                candidates[tuple(id(t) for t in visible)] = line
            if len(candidates) == 1:
                line = next(iter(candidates.values()))
                cell.tokens = list(line.tokens)
                cell.text = join_native_cell_tokens(cell.tokens)
                cell.confidence = table.confidence
                claimed.update(id(t) for t in cell.tokens)


def _wraps_inside_inner_cell(
    groups: list[_CellGroup] | tuple[_CellGroup, ...],
    above: tuple[_CellGroup, ...],
    tolerance: float,
) -> bool:
    """Whether a one-group line continues an inner cell of the row above.

    The continuation starts where a word of the row above starts, but not at
    the row's left edge, and ends before the row's next cell group.
    """
    if len(groups) != 1 or len(above) < 2:
        return False
    box = groups[0].bbox
    starts = sorted(token.bbox.x0 for group in above for token in group.tokens) or [group.bbox.x0 for group in above]
    if abs(box.x0 - starts[0]) <= tolerance:
        return False
    anchor = next((start for start in starts[1:] if abs(box.x0 - start) <= tolerance), None)
    if anchor is None:
        return False
    following = [group.bbox.x0 for group in above if group.bbox.x0 > anchor + tolerance]
    return not following or box.x1 <= min(following) + tolerance


def _candidates(region: LayoutRegion) -> list[_Candidate]:
    """Segment *region* into table-candidate runs and classify each.

    Steps for each run:

    1. Merge same-baseline lines that the native line builder split per cell.
    2. Split the sorted line sequence at large vertical gaps or single-group
       lines into contiguous multi-group runs (minimum three lines each).
    3. Merge physically adjacent continuation lines within each run.
    4. Walk backward from the first run line to find header or label lines
       that precede the data body; accept or reject each via
       :func:`_prefix_structural_reason`.
    5. Infer x-anchors and classify the enriched run with
       :class:`ProseVsTableClassifier`.

    Returns one :class:`_Candidate` per run (accepted or rejected).
    """
    lines = sorted(region.native_lines, key=lambda line: (line.bbox.y0, line.bbox.x0))
    lines = _merge_same_baseline_lines(lines)
    if len(lines) < 3:
        return []
    heights = [line.bbox.height for line in lines if line.bbox.height > 0]
    typical_height = median(heights) if heights else 10.0
    gap_threshold = max(7.0, typical_height * 0.85, region.bbox.width * 0.012)
    # Rows of one table repeat at a regular pitch; only a gap clearly larger
    # than that pitch (or the absolute floor) separates two runs.
    grouped = [len(_cell_groups(line, gap_threshold)) >= 2 for line in lines]
    # Touching or overlapping rows count as zero gaps: the typical gap must
    # come from the table body, not from one isolated gap to a footer.
    row_gaps = [
        max(0.0, current.bbox.y0 - previous.bbox.y1)
        for previous, current, both in zip(lines, lines[1:], (a and b for a, b in zip(grouped, grouped[1:])))
        if both
    ]
    break_gap = max(18.0, typical_height * 2.4, 1.6 * median(row_gaps) if row_gaps else 0.0)
    # A 1-group line immediately following a multi-group line and within
    # continuation_height is treated as a wrapped-cell continuation (e.g. a
    # description word that spills to a second line) rather than a run-breaker.
    # Only the FIRST consecutive 1-group line qualifies; a second consecutive
    # 1-group line indicates paragraph text, not a wrapped cell, and breaks the run.
    # A wrapped cell stays inside its own column: it starts under an inner word
    # of the row above and ends before that row's next cell. A line starting at
    # the row's left edge (a caption between two tables, a title or label above
    # a table) is not a wrapped cell.
    continuation_height = max(5.0, typical_height * 1.5)
    alignment_tolerance = max(2.0, typical_height * 0.75)
    runs: list[list[tuple[TextLine, tuple[_CellGroup, ...]]]] = []
    current: list[tuple[TextLine, tuple[_CellGroup, ...]]] = []
    previous: TextLine | None = None
    previous_groups: tuple[_CellGroup, ...] = ()
    consecutive_continuations: int = 0
    for line in lines:
        groups = _cell_groups(line, gap_threshold)
        vertical_break = previous is not None and (
            line.bbox.y0 - previous.bbox.y1 > break_gap
        )
        is_continuation = (
            len(groups) < 2
            and previous is not None
            and line.bbox.y0 - previous.bbox.y1 <= continuation_height
            and consecutive_continuations < 1
            and _wraps_inside_inner_cell(groups, previous_groups, alignment_tolerance)
        )
        if len(groups) >= 2:
            consecutive_continuations = 0
        elif is_continuation:
            consecutive_continuations += 1
        else:
            consecutive_continuations = 0
        if vertical_break or (len(groups) < 2 and not is_continuation):
            if len(current) >= 3:
                runs.append(current)
            current = []
        if len(groups) >= 2:
            current.append((line, groups))
        previous = line
        previous_groups = tuple(groups)
    if len(current) >= 3:
        runs.append(current)

    classifier = ProseVsTableClassifier()
    output: list[_Candidate] = []
    positions = {id(line): index for index, line in enumerate(lines)}
    for run in runs:
        first_index = positions[id(run[0][0])]
        body_lines = tuple(item[0] for item in run)
        body_rows = tuple(item[1] for item in run)
        body_anchors = _infer_anchors(body_rows, region.bbox.width)
        body_lines, body_rows = _merge_multiline_rows(
            body_lines,
            body_rows,
            body_anchors,
            typical_height=typical_height,
        )
        table_body_bbox = BBox.union_all([line.bbox for line in body_lines])
        prefix: list[tuple[TextLine, tuple[_CellGroup, ...]]] = []
        prefix_candidate_count = 0
        prefix_accepted_count = 0
        prefix_rejected_count = 0
        prefix_reasons: list[str] = []
        next_line = run[0][0]
        for line in reversed(lines[max(0, first_index - 2) : first_index]):
            text = line.text.strip()
            groups = _cell_groups(line, gap_threshold)
            prefix_candidate_count += 1
            close = next_line.bbox.y0 - line.bbox.y1 <= max(18.0, typical_height * 2.4)
            horizontally_related = not (
                line.bbox.x1 < table_body_bbox.x0 or line.bbox.x0 > table_body_bbox.x1
            )
            if not text or text.endswith((".", "!", "?", ";")) or not close or not horizontally_related:
                prefix_rejected_count += 1
                prefix_reasons.append("proximity_or_punctuation")
                break
            structural_reason = _prefix_structural_reason(
                line,
                groups,
                table_body_bbox,
                body_anchors,
                region.bbox.width,
            )
            if structural_reason is not None:
                prefix_rejected_count += 1
                prefix_reasons.append(structural_reason)
                break
            prefix.append((line, groups))
            prefix_accepted_count += 1
            next_line = line
        enriched = list(reversed(prefix)) + list(zip(body_lines, body_rows))
        run_lines = tuple(item[0] for item in enriched)
        rows = tuple(item[1] for item in enriched)
        anchors = _infer_anchors(rows, region.bbox.width)
        assessment = classifier.assess(rows, anchors)
        assessment = replace(
            assessment,
            prefix_candidate_count=prefix_candidate_count,
            prefix_accepted_count=prefix_accepted_count,
            prefix_rejected_count=prefix_rejected_count,
            prefix_reasons=tuple(prefix_reasons),
        )
        output.append(_Candidate(run_lines, rows, anchors, assessment))
    return output


def _merge_multiline_rows(
    lines: tuple[TextLine, ...],
    rows: tuple[tuple[_CellGroup, ...], ...],
    anchors: tuple[float, ...],
    *,
    typical_height: float,
) -> tuple[tuple[TextLine, ...], tuple[tuple[_CellGroup, ...], ...]]:
    """Join physically separate continuation lines into logical table rows.

    OCR commonly emits a second line for a wrapped cell.  It is a continuation
    when it overlaps the previous line vertically and its occupied x tracks
    are a subset of the previous row's tracks.  A normal next row has a clear
    vertical gap, so it remains a separate table row.
    """
    if len(lines) < 2 or len(lines) != len(rows) or len(anchors) < 2:
        return lines, rows

    merged_lines: list[TextLine] = []
    merged_rows: list[tuple[_CellGroup, ...]] = []
    for line, groups in zip(lines, rows):
        if merged_lines and _is_multiline_continuation(
            line,
            groups,
            merged_lines[-1],
            merged_rows[-1],
            anchors,
            typical_height=typical_height,
        ):
            merged_lines[-1] = _merge_table_lines(merged_lines[-1], line)
            merged_rows[-1] = _merge_cell_groups(merged_rows[-1], groups)
            continue
        merged_lines.append(line)
        merged_rows.append(groups)
    return tuple(merged_lines), tuple(merged_rows)


def _is_multiline_continuation(
    line: TextLine,
    groups: tuple[_CellGroup, ...],
    previous_line: TextLine,
    previous_groups: tuple[_CellGroup, ...],
    anchors: tuple[float, ...],
    *,
    typical_height: float,
) -> bool:
    """Return ``True`` when *line* is a wrapped continuation of *previous_line*.

    A line is considered a continuation when:

    - The vertical gap to the preceding line is <= 35 % of the typical line height.
    - The current line's occupied anchor columns form a *proper subset* of the
      preceding line's columns (same set means a new independent row).
    - The current line has at most two cell groups (wider rows are new entries).
    """
    if not groups or not previous_groups:
        return False
    vertical_gap = line.bbox.y0 - previous_line.bbox.y1
    if vertical_gap > max(2.0, typical_height * 0.35):
        return False
    previous_columns = {
        column for column, _ in _assign_groups(previous_groups, anchors)
    }
    current_columns = {
        column for column, _ in _assign_groups(groups, anchors)
    }
    # Require a *proper* subset: a line using exactly the same set of columns
    # as the previous line is a new independent row, not a continuation.
    # Also limit to at most 2 cell groups: genuine wrapped-cell continuations
    # almost never span more than two cells; a wider row is likely a new entry.
    return (
        bool(current_columns)
        and current_columns < previous_columns
        and len(groups) <= 2
    )


def _merge_table_lines(first: TextLine, second: TextLine) -> TextLine:
    """Merge two :class:`~structured_pdf_text.document.TextLine` objects into one.

    Combines all tokens from both lines, sorted by (y0, x0), and unions their
    bounding boxes.  Preserves the baseline and direction from *first* and
    builds a compound ``line_id`` from all source identifiers.
    """
    tokens = sorted(
        [*first.tokens, *second.tokens],
        key=lambda token: (token.bbox.y0, token.bbox.x0),
    )
    line_ids = tuple(
        line_id
        for line_id in (
            *first.merged_source_line_ids,
            first.line_id,
            *second.merged_source_line_ids,
            second.line_id,
        )
        if line_id
    )
    return TextLine(
        tokens=tokens,
        bbox=BBox.union_all([first.bbox, second.bbox]),
        baseline=first.baseline,
        direction=first.direction,
        native_order_min=min(
            (value for value in (first.native_order_min, second.native_order_min) if value is not None),
            default=None,
        ),
        native_order_max=max(
            (value for value in (first.native_order_max, second.native_order_max) if value is not None),
            default=None,
        ),
        gap_mode="geometry",
        order_mode="geometry",
        line_id="|".join(line_ids),
        merged_source_line_ids=line_ids,
    )


def _merge_cell_groups(
    first: tuple[_CellGroup, ...],
    second: tuple[_CellGroup, ...],
) -> tuple[_CellGroup, ...]:
    return tuple(
        sorted(
            (*first, *second),
            key=lambda group: (group.bbox.y0, group.bbox.x0),
        )
    )


def _merge_same_baseline_lines(lines: list[TextLine]) -> list[TextLine]:
    """Rebuild geometric rows when each borderless cell became a line.

    Native line reconstruction can legitimately return one line per cell when
    columns have slightly different glyph metrics.  Borderless-table analysis
    needs the row relationship, so combine only lines with nearly identical
    vertical centers; ordinary paragraph lines remain separate because their
    baseline gap is materially larger.
    """

    if len(lines) < 2:
        return lines
    heights = [line.bbox.height for line in lines if line.bbox.height > 0]
    tolerance = max(2.0, (median(heights) if heights else 10.0) * 0.45)
    rows: list[list[TextLine]] = []
    for line in lines:
        # Cells split into lines are side by side; two whole rows that only
        # look close because the scan is skewed overlap horizontally.
        if (rows and abs(line.bbox.cy - rows[-1][-1].bbox.cy) <= tolerance
                and not any(min(line.bbox.x1, other.bbox.x1) - max(line.bbox.x0, other.bbox.x0) > 2.0
                            for other in rows[-1])):
            rows[-1].append(line)
        else:
            rows.append([line])

    merged: list[TextLine] = []
    for row in rows:
        if len(row) == 1:
            merged.append(row[0])
            continue
        tokens = [token for line in row for token in line.tokens]
        tokens.sort(key=lambda token: (token.bbox.x0, token.bbox.y0))
        merged.append(
            TextLine(
                tokens=tokens,
                bbox=BBox.union_all([line.bbox for line in row]),
                baseline=row[0].baseline,
                direction=row[0].direction,
                native_order_min=min(
                    (line.native_order_min for line in row if line.native_order_min is not None),
                    default=None,
                ),
                native_order_max=max(
                    (line.native_order_max for line in row if line.native_order_max is not None),
                    default=None,
                ),
                gap_mode="geometry",
                order_mode="geometry",
                line_id="|".join(line.line_id for line in row if line.line_id),
                merged_source_line_ids=tuple(line.line_id for line in row if line.line_id),
            )
        )
    return merged


def _prefix_structural_reason(
    line: TextLine,
    groups: tuple[_CellGroup, ...],
    table_body_bbox: BBox,
    body_anchors: tuple[float, ...],
    region_width: float,
) -> str | None:
    """Evaluate whether a candidate prefix *line* should be rejected.

    A line is eligible as a table header or label when it either:
    - contains multiple groups aligned with body anchors, or
    - spans the full table body width (spanning title rows).

    Returns a rejection reason string when the line fails structural tests,
    or ``None`` when the line is acceptable as a prefix.
    """
    tolerance = max(4.0, region_width * 0.02)
    aligned = bool(
        body_anchors
        and any(
            abs(group.bbox.x0 - anchor) <= tolerance
            for group in groups
            for anchor in body_anchors
        )
    )
    spanning = (
        line.bbox.x0 <= table_body_bbox.x0 + tolerance
        and line.bbox.x1 >= table_body_bbox.x1 - tolerance
        and line.bbox.width >= table_body_bbox.width * 0.75
    )
    if len(groups) < 2 and not spanning:
        return "prefix_without_multi_track_or_spanning_geometry"
    long_prose = len(line.text.split()) >= 8 or len(line.text) >= 60
    if long_prose and not spanning and not aligned:
        return "prose_prefix_without_track_alignment"
    if not aligned and not spanning:
        return "prefix_without_anchor_or_spanning_geometry"
    return None


def _cell_groups(line: TextLine, gap_threshold: float) -> tuple[_CellGroup, ...]:
    """Split visible tokens on a line into spatially separated cell groups.

    A new group starts whenever the horizontal gap between consecutive tokens
    exceeds *gap_threshold*.  Each group's text is assembled by
    :func:`_join_original_tokens` over the full token list so that implicit
    whitespace from the native order is preserved.
    """
    visible = [token for token in line.tokens if token.text and not token.text.isspace()]
    if not visible:
        return ()
    groups: list[list[TextToken]] = []
    current: list[TextToken] = []
    previous: TextToken | None = None
    for token in sorted(visible, key=lambda item: item.bbox.x0):
        if previous is not None and token.bbox.x0 - previous.bbox.x1 > gap_threshold:
            groups.append(current)
            current = []
        current.append(token)
        previous = token
    if current:
        groups.append(current)
    output: list[_CellGroup] = []
    for group in groups:
        bbox = BBox.union_all([token.bbox for token in group])
        text = _join_original_tokens(line.tokens, bbox)
        output.append(_CellGroup(tuple(group), bbox, text))
    return tuple(output)


def _join_original_tokens(tokens: list[TextToken], bbox: BBox) -> str:
    selected = [
        token
        for token in tokens
        if bbox.x0 - 1.0 <= token.bbox.cx <= bbox.x1 + 1.0
    ]
    return join_native_cell_tokens(selected)


def _infer_anchors(
    rows: tuple[tuple[_CellGroup, ...], ...],
    region_width: float,
) -> tuple[float, ...]:
    """Infer column left-edge anchor positions from cell group bounding boxes.

    Clusters all group x0 values with a tolerance proportional to the region
    width.  Accepts clusters present in at least 45 % of rows.  When fewer
    than two anchors survive that threshold, falls back to the modal row width:
    if a single column count dominates at least 60 % of rows, the median x0 of
    each column slot in those rows is used instead.

    Returns a tuple of anchor coordinates sorted left-to-right, or an empty
    tuple when no reliable anchors can be found.
    """
    tolerance = max(4.0, region_width * 0.015)
    clusters: list[list[float]] = []
    for value in sorted(group.bbox.x0 for row in rows for group in row):
        if not clusters or abs(value - median(clusters[-1])) > tolerance:
            clusters.append([value])
        else:
            clusters[-1].append(value)
    required = max(2, ceil(len(rows) * 0.45))
    anchors = [float(median(cluster)) for cluster in clusters if len(cluster) >= required]
    if len(anchors) >= 2:
        return tuple(anchors)

    modal_count, frequency = Counter(len(row) for row in rows).most_common(1)[0]
    if modal_count < 2 or frequency < max(2, ceil(len(rows) * 0.60)):
        return ()
    modal_rows = [row for row in rows if len(row) == modal_count]
    return tuple(
        float(median(row[index].bbox.x0 for row in modal_rows))
        for index in range(modal_count)
    )


def _assign_groups(
    row: tuple[_CellGroup, ...],
    anchors: tuple[float, ...],
) -> list[tuple[int, _CellGroup]]:
    if not anchors:
        return []
    return [
        (min(range(len(anchors)), key=lambda index: abs(anchors[index] - group.bbox.x0)), group)
        for group in row
    ]


def _build_table(
    page: NativePageEvidence,
    region: LayoutRegion,
    candidate: _Candidate,
    table_id: str,
) -> StructuredTable | None:
    """Construct a :class:`~structured_pdf_text.document.StructuredTable` from an accepted *candidate*.

    Returns ``None`` when the candidate's rows are not in vertical order.

    Derives column edges as midpoints between consecutive anchors (bounded by
    the table bbox) and row edges as midpoints between consecutive line centres.
    Assigns cell groups to columns by nearest-anchor distance and assembles
    :class:`~structured_pdf_text.document.TableCell` objects with the joined
    group text and the candidate's confidence score.
    """
    lines = candidate.lines
    anchors = candidate.anchors
    table_bbox = BBox.union_all([line.bbox for line in lines])
    x_edges = [table_bbox.x0]
    x_edges.extend((left + right) / 2.0 for left, right in zip(anchors, anchors[1:]))
    x_edges.append(table_bbox.x1)
    y_centers = [line.bbox.cy for line in lines]
    if any(lower <= upper for upper, lower in zip(y_centers, y_centers[1:])) or any(
            right <= left for left, right in zip(anchors, anchors[1:])):
        # Rows out of vertical order (overlapping OCR lines of a tilted scan)
        # are not a grid; their midpoints gave inverted cell boxes.
        return None
    y_edges = [table_bbox.y0]
    y_edges.extend((top + bottom) / 2.0 for top, bottom in zip(y_centers, y_centers[1:]))
    y_edges.append(table_bbox.y1)
    cells: list[TableCell] = []
    for row_index, groups in enumerate(candidate.rows):
        assigned = _assign_groups(groups, anchors)
        by_column: dict[int, list[_CellGroup]] = {}
        for column, group in assigned:
            by_column.setdefault(column, []).append(group)
        for column in range(len(anchors)):
            cell_groups = sorted(
                by_column.get(column, []),
                key=lambda group: (group.bbox.y0, group.bbox.x0),
            )
            tokens = [token for group in cell_groups for token in group.tokens]
            text = " ".join(
                group.text.strip()
                for group in cell_groups
                if group.text.strip()
            )
            cells.append(
                TableCell(
                    row=row_index,
                    col=column,
                    rowspan=1,
                    colspan=1,
                    bbox=BBox(
                        x_edges[column],
                        y_edges[row_index],
                        x_edges[column + 1],
                        y_edges[row_index + 1],
                    ),
                    text=text,
                    tokens=tokens,
                    confidence=candidate.assessment.confidence if text else 0.45,
                )
            )
    return StructuredTable(
        table_id=table_id,
        page_fragments=[
            TableFragment(
                page_index=page.page_index,
                bbox=table_bbox,
                row_start=0,
                row_end=len(lines) - 1,
            )
        ],
        cells=cells,
        column_count=len(anchors),
        row_count=len(lines),
        confidence=candidate.assessment.confidence,
        method=TableMethod.TEXT_TRACKS,
        header_rows=infer_header_rows(cells),
    )
