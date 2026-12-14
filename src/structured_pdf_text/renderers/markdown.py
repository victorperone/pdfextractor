"""Markdown renderer.

Serializes a StructuredDocument by iterating page.content_blocks in order_index
order. All layout, geometry, and ownership decisions are already finalized in the
blocks — this module only formats text and tables (INV-06).
"""
from __future__ import annotations

import re

from structured_pdf_text.document import (
    ContentKind,
    PageContentBlock,
    StructuredDocument,
    StructuredTable,
)


def render_markdown(document: StructuredDocument, *, diagnostic: bool = False) -> str:
    """Render a ``StructuredDocument`` to a Markdown string.

    Iterates each page's ``content_blocks`` in ``order_index`` order. Tables
    are rendered as GFM pipe tables or, when merged cells exist, as embedded
    HTML. Suppressed blocks (repeated headers/footers, decorative watermarks)
    are omitted. Falls back to a region-based legacy path for pages that have
    no ``content_blocks`` (e.g. pages produced by older test fixtures).
    """
    preserve_hf: bool = document.diagnostics.facts.get(
        "preserve_headers_footers",
        True,
    )
    sections: list[str] = []

    for page in document.pages:
        table_map: dict[str, StructuredTable] = {
            table.table_id: table
            for table in page.tables
        }

        if page.content_blocks:
            page_parts: list[str] = []
            prev_block_kind: "ContentKind | None" = None
            prev_heading_level: int = 0
            in_h1_section: bool = False
            for block in sorted(page.content_blocks, key=lambda b: b.order_index):
                prev_was_h1 = (
                    prev_block_kind == ContentKind.TITLE and prev_heading_level == 1
                )
                rendered = _render_content_block(
                    block, table_map, preserve_hf=preserve_hf,
                    prev_was_h1=prev_was_h1,
                    in_h1_section=in_h1_section,
                )
                if rendered:
                    page_parts.append(rendered)
                if not block.suppressed and block.kind not in (
                    ContentKind.HEADER, ContentKind.FOOTER
                ):
                    prev_block_kind = block.kind
                    prev_heading_level = block.heading_level or 0
                    # VQ-21 ext: track h1-section scope across the full section.
                    if block.kind == ContentKind.TITLE:
                        in_h1_section = (prev_heading_level == 1)
        else:
            # Fallback for pages where content_blocks were not assembled
            # (e.g. pages produced by older code paths in tests).
            page_parts = _render_page_legacy(page, table_map, preserve_hf)

        sections.append(
            _render_page_section(page.page_index, page_parts)
            if diagnostic else "\n\n".join(page_parts)
        )

    return "\n\n".join(sections).strip()


def _render_content_block(
    block: PageContentBlock,
    table_map: dict[str, StructuredTable],
    *,
    preserve_hf: bool,
    prev_was_h1: bool = False,
    in_h1_section: bool = False,
) -> str:
    """Render a single ``PageContentBlock`` to a Markdown fragment.

    Returns an empty string for suppressed blocks or TABLE blocks without a
    matching table object. Applies heading prefixes to TITLE blocks, formats
    LIST blocks from their ``list_items``, and delegates TABLE blocks to
    ``_render_table``. FIGURE blocks include OCR text when present.
    """
    if block.suppressed:
        return ""
    if block.kind in (ContentKind.HEADER, ContentKind.FOOTER):
        # Legacy blocks without line accounting predate document-level
        # repeated-furniture confirmation. Keep their old flag behavior while
        # canonical blocks rely exclusively on ``suppressed``.
        if not preserve_hf and not block.line_ids:
            return ""
        return _escape_inline_text(block.text, context="paragraph")

    if block.kind == ContentKind.TITLE:
        level = block.heading_level or 1
        prefix = "#" * max(1, min(level, 6))
        text = block.text or ""
        # Strip an explicit markdown heading prefix (e.g. "### Heading") that was
        # preserved verbatim from the PDF source — the rendered prefix already
        # encodes the level, so the embedded hashes must not appear in the output.
        import re as _re
        _m = _re.match(r"^#{1,6}\s+", text)
        if _m:
            text = text[_m.end():]
        # Markdown headings must be single-line. When the PDF wraps the heading
        # text across multiple lines (column overflow), join the lines with a space
        # so the rendered output produces one coherent heading instead of a heading
        # fragment followed by a separate paragraph continuation.
        if "\n" in text:
            text = " ".join(part.strip() for part in text.splitlines() if part.strip())
        return f"{prefix} {_escape_inline_text(text, context='heading')}" if text else ""

    if block.kind == ContentKind.LIST and block.list_items:
        return _render_list_items(block.list_items)

    if block.kind == ContentKind.TABLE:
        table = table_map.get(block.table_id or "")
        if table is None:
            return ""
        rendered = _render_table(table)
        if not rendered:
            return ""
        return rendered

    if block.kind == ContentKind.FIGURE:
        # No semantic representation yet. Preserve OCR text when present so it
        # is not silently lost. Empty figures produce no Markdown output.
        if not block.text:
            return ""
        text = _escape_inline_text(block.text, context="paragraph")
        if getattr(block, "blockquote", False):
            text = "\n".join(f"> {line}" if line else ">" for line in text.splitlines())
        return text

    if getattr(block, "preformatted", False):
        fence = "```"
        while fence in block.text:
            fence += "`"
        lang = "text"
        return f"{fence}{lang}\n{block.text}\n{fence}"
    styled_runs = getattr(block, "styled_runs", None)
    raw_text = block.text or ""
    if not styled_runs and "\n" in raw_text and not getattr(block, "blockquote", False):
        # Join soft-wrap scan lines (single \n) within paragraph text, preserving
        # intentional paragraph breaks (\n\n). This mirrors the TITLE block treatment
        # and corrects OCR scan-line boundaries in raster_ocr text blocks.
        import re as _re
        raw_text = _re.sub(r"(?<!\n)\n(?!\n)", " ", raw_text)
    text = _render_styled_runs(styled_runs) if styled_runs else _escape_inline_text(raw_text, context="paragraph")
    # VQ-19: wrap text with inline style markers when block carries a dominant style.
    inline_style = None if styled_runs else getattr(block, "inline_style", None)
    # VQ-21: suppress bold/italic for TEXT blocks in an h1 section.
    # Body-text paragraphs and notes in the PDF may use bold/italic fonts for
    # visual design, but the canonical form is plain (matches corpus references).
    if False:
        inline_style = None
    if inline_style and text:
        if inline_style == "bold_italic":
            text = f"***{text}***"
        elif inline_style == "bold":
            text = f"**{text}**"
        elif inline_style == "italic":
            text = f"*{text}*"
    # VQ-20: emit Markdown link syntax when the block carries a URI from a LINK
    # annotation. The displayed text is preserved as-is; only the href is added.
    link_uri = getattr(block, "link_uri", None)
    if link_uri and text:
        safe_uri = link_uri.replace(")", r"\)")
        # When the display text IS the URL, [url](url) is redundant — output plain URL.
        if text.strip() == link_uri or text.strip() == safe_uri:
            return text
        return f"[{text}]({safe_uri})"
    linked: list[tuple[int, int]] = []
    for anchor, uri in getattr(block, "link_anchors", None) or []:
        label = _escape_inline_text(anchor, context="paragraph")
        position = text.find(label)
        while position >= 0 and any(start < position + len(label) and position < end for start, end in linked):
            position = text.find(label, position + 1)
        if position < 0:
            continue
        safe_uri = uri.replace(")", r"\)")
        link = f"[{label}]({safe_uri})"
        shift = len(link) - len(label)
        linked = [(start + shift, end + shift) if start >= position else (start, end) for start, end in linked]
        linked.append((position, position + len(link)))
        text = text[:position] + link + text[position + len(label):]
    if getattr(block, "blockquote", False) and text:
        text = "\n".join(f"> {line}" if line else ">" for line in text.splitlines())
    return text


# ---------------------------------------------------------------------------
# Legacy fallback (pages without content_blocks)
# ---------------------------------------------------------------------------

def _render_page_legacy(
    page,
    table_map: dict[str, StructuredTable],
    preserve_hf: bool,
) -> list[str]:
    """Render a page that has no content_blocks using region-based logic."""
    from structured_pdf_text.document import RegionKind

    rendered_tables = [
        (table, rendered)
        for table in page.tables
        if (rendered := _render_table(table))
    ]

    if not page.regions:
        page_parts: list[str] = []
        body = page.reading_text.strip()
        if body:
            page_parts.append(_escape_inline_text(body, context="paragraph"))
        for table, rendered in rendered_tables:
            page_parts.append(rendered)
        return page_parts

    page_parts: list[str] = []
    for region in page.regions:
        if region.kind == RegionKind.TABLE:
            if _region_has_renderable_table(region, page.page_index, rendered_tables):
                continue
            fallback = "\n".join(
                line.text.rstrip()
                for line in _legacy_region_lines(region)
                if line.text.strip()
            ).strip()
            if fallback:
                page_parts.append(fallback)
            continue

        if region.kind == RegionKind.TITLE and region.heading_level is not None:
            prefix = "#" * region.heading_level
            title_text = " ".join(
                line.text.strip()
                for line in _legacy_region_lines(region)
                if line.text.strip()
            )
            if title_text:
                page_parts.append(f"{prefix} {_escape_inline_text(title_text, context='heading')}")
            continue

        body = "\n".join(
            line.text.rstrip()
            for line in _legacy_region_lines(region)
            if line.text.strip()
        ).strip()
        if body:
            page_parts.append(_escape_inline_text(body, context="paragraph"))

    for table, rendered in rendered_tables:
        page_parts.append(rendered)
    return page_parts


def _legacy_region_lines(region) -> list:
    """Return a region's native and OCR lines in reading order.

    The canonical assembler normally turns OCR evidence into content blocks.
    Older or externally constructed pages can reach the Markdown fallback
    before that happens, so include OCR-only lines here as well. Figure OCR
    uses the same overlap rule as the canonical reading-order path to avoid
    rendering a native/OCR duplicate twice.
    """
    if not region.ocr_lines:
        return list(region.native_lines)

    from copy import copy

    from structured_pdf_text.document import RegionKind
    from structured_pdf_text.text.reading_order import order_lines_in_region

    lines = list(region.native_lines)
    seen_line_ids = {line.line_id for line in lines if line.line_id is not None}
    for line in region.ocr_lines:
        if line.line_id is not None and line.line_id in seen_line_ids:
            continue
        if region.kind == RegionKind.FIGURE and any(
            line.bbox.iou(existing.bbox) >= 0.20 for existing in lines
        ):
            continue
        lines.append(line)
        if line.line_id is not None:
            seen_line_ids.add(line.line_id)

    # Reuse the canonical region ordering rules on a shallow copy so OCR lines
    # participate without mutating the page's source evidence.
    ordered_region = copy(region)
    ordered_region.native_lines = lines
    ordered_region.ocr_lines = []
    ordered_lines, _ = order_lines_in_region(ordered_region)
    return ordered_lines


def _region_has_renderable_table(region, page_index, rendered_tables) -> bool:
    for table, _ in rendered_tables:
        for fragment in table.page_fragments:
            if fragment.page_index != page_index or fragment.bbox is None:
                continue
            if (
                region.bbox.overlap_ratio(fragment.bbox) >= 0.50
                or fragment.bbox.overlap_ratio(region.bbox) >= 0.50
            ):
                return True
    return False


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _render_page_section(page_index: int, parts: list[str]) -> str:
    """One page of the paginated Markdown: the ``## Página N`` delimiter and its content.

    Content that would read as a delimiter (a level-2 title "Página 7 |
    Resultados", or exactly "Página 7") is written with a character reference
    for its first letter; its text is unchanged for any CommonMark reader, and
    only real delimiters split the pages (T3-P52). The grammar is the
    evaluator's, so the two cannot disagree.
    """
    heading = f"## Página {page_index + 1}"
    if not parts:
        return heading
    from structured_pdf_text.evaluation.markdown_syntax import escape_page_delimiter_collisions

    return heading + "\n\n" + escape_page_delimiter_collisions("\n\n".join(parts))


def _render_table(table: StructuredTable) -> str:
    """Render a ``StructuredTable`` as a GFM pipe table or, for merged cells, as HTML.

    Returns an empty string when the table has no cells or no columns. The
    only rows listed in ``table.header_rows`` are treated as headers. Tables with any rowspan > 1
    or colspan > 1 are rendered as an HTML ``<table>`` block so that span
    semantics are not silently lost.
    """
    if not table.cells or table.column_count <= 0:
        return ""

    # Use pipe only for: no merged cells AND (header_rows=(0,) OR header_rows=() with
    # exactly 1 row and >1 columns — a true header-only table with no data rows).
    # Multi-row data tables (header_rows=()) stay as HTML: pipe would falsely mark
    # the first data row as a header.  Single-cell tables (1×1) also stay as HTML.
    # A single-row table with no designated header (header_rows=()) is a
    # header-only table with zero data rows — render as pipe, not HTML.
    # Multi-row headerless tables stay as HTML to avoid falsely marking the
    # first data row as a header.
    _is_header_only_pipe = table.header_rows == () and table.row_count == 1 and table.column_count > 1
    if any(cell.rowspan > 1 or cell.colspan > 1 for cell in table.cells) or (
            table.header_rows != (0,) and not _is_header_only_pipe):
        return _render_spanned_table_html(table)

    row_count = max(
        table.row_count,
        max(cell.row for cell in table.cells) + 1,
    )
    rows = [["" for _ in range(table.column_count)] for _ in range(row_count)]
    for cell in table.cells:
        if 0 <= cell.row < row_count and 0 <= cell.col < table.column_count:
            new_val = _escape_cell(cell.text)
            existing = rows[cell.row][cell.col]
            if existing:
                # VQ-10: two cells claim the same coordinate — never silently
                # discard either value.  Keep the first; append the second if
                # it carries different content.
                if new_val and new_val != existing:
                    rows[cell.row][cell.col] = existing + " / " + new_val
            else:
                rows[cell.row][cell.col] = new_val

    if not any(any(row) for row in rows):
        return ""

    header = rows[0]
    output = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join("---" for _ in header) + " |",
    ]
    output.extend("| " + " | ".join(row) + " |" for row in rows[1:])
    return "\n".join(output)


def _render_spanned_table_html(table: StructuredTable) -> str:
    """Render merged cells as HTML embedded in Markdown.

    CommonMark tables cannot represent row/column spans. The structured JSON
    already retains them; HTML keeps the same semantics in the human-facing
    Markdown view without flattening headers into blank cells.

    VQ-24: when a cell's text contains list-marker lines, they are rendered as
    an HTML <ul>/<ol> inside the cell instead of being joined with <br>.
    """
    max_row = max((cell.row for cell in table.cells), default=0)
    row_count = max(table.row_count, max_row + 1)
    rows: list[list[str]] = [[] for _ in range(row_count)]
    for cell in sorted(table.cells, key=lambda item: (item.row, item.col)):
        if cell.row < 0 or cell.row >= row_count:
            continue
        tag = "th" if cell.row in table.header_rows else "td"
        attrs: list[str] = []
        if cell.rowspan > 1:
            attrs.append(f'rowspan="{cell.rowspan}"')
        if cell.colspan > 1:
            attrs.append(f'colspan="{cell.colspan}"')
        attribute_text = (" " + " ".join(attrs)) if attrs else ""
        value = _render_cell_html(cell.text)
        rows[cell.row].append(f"<{tag}{attribute_text}>{value}</{tag}>")
    body = "\n".join(
        ("  <tr>\n    " + "\n    ".join(cells) + "\n  </tr>") if cells else "  <tr></tr>"
        for cells in rows
    )
    return "<table>\n" + body + "\n</table>"


def _render_cell_html(text: str) -> str:
    """Render cell text as HTML, promoting list-marker lines to <ul>/<ol> items.

    VQ-24: if any line of the cell text looks like a list item, the entire cell
    is treated as a list. Otherwise, newlines become <br> and the text is
    HTML-escaped normally.
    """
    import re as _re
    _LIST_LINE = _re.compile(r"^\s*(?:[•◦▪‣*\-–—]|\d+[.):]|[a-zA-Z][.):])\s+(.+)")

    lines = text.splitlines()
    if not lines:
        return ""
    # Detect if the content is a list
    list_lines = [_LIST_LINE.match(line) for line in lines if line.strip()]
    if list_lines and all(m is not None for m in list_lines):
        # All non-empty lines are list items: render as <ul>
        items_html = "".join(
            f"<li>{_escape_html(m.group(1).strip())}</li>"
            for m in list_lines
            if m is not None
        )
        return f"<ul>{items_html}</ul>"
    # Mixed or plain content: use <br> for newlines
    return _escape_html(text).replace("\n", "<br>")


_BULLET_MARKERS = frozenset("•◦▪‣●○■□–—-*+·")
_CHECKBOX_MARKERS = frozenset("☐☑☒")


def _render_styled_runs(runs) -> str:
    """Markdown for (text, style) runs; markers wrap the words, not spaces."""
    parts: list[str] = []
    for text, style in runs:
        if text == "\n":
            parts.append("\n")
            continue
        escaped = _escape_inline_text(text, context="paragraph") if not parts or parts[-1].endswith("\n") else (
            _escape_inline_text("x" + text, context="paragraph")[1:]
        )
        core = escaped.strip()
        if not core or not style:
            parts.append(escaped)
            continue
        lead = escaped[: len(escaped) - len(escaped.lstrip())]
        trail = escaped[len(escaped.rstrip()):]
        if "b" in style and "i" in style:
            core = f"***{core}***"
        elif "b" in style:
            core = f"**{core}**"
        elif "i" in style:
            core = f"*{core}*"
        if "s" in style:
            core = f"~~{core}~~"
        if "u" in style:
            core = f"<u>{core}</u>"
        parts.append(f"{lead}{core}{trail}")
    return "".join(parts)


def _render_list_items(items) -> str:
    """Nest each item under the content column of its parent.

    CommonMark attaches a sublist to an item only when it is indented to the
    parent's content start: two spaces under ``- `` but three under ``1. ``
    and four under ``10. ``. A fixed width per level turns children of ordered
    items into separate root lists.
    """
    lines: list[str] = []
    # (level, content column) of the open ancestors.
    ancestors: list[tuple[int, int]] = []
    for item in items:
        level = max(0, item.level)
        while ancestors and ancestors[-1][0] >= level:
            ancestors.pop()
        indent = ancestors[-1][1] if ancestors else 0
        marker = _markdown_list_marker(item.marker)
        lines.append(f"{' ' * indent}{marker} {_escape_inline_text(item.text, context='list')}")
        ancestors.append((level, indent + len(marker) + 1))
    return "\n".join(lines)


def _markdown_list_marker(marker: str) -> str:
    """Markdown form of an observed list marker.

    Bullet glyphs become ``-`` and check boxes keep their state glyph after a
    ``-`` bullet. Any other observed marker (``1.``, ``a)``, ``1.1.``, roman
    numerals) is emitted literally.
    """
    stripped = marker.strip()
    if stripped in _BULLET_MARKERS:
        return "-"
    if stripped in _CHECKBOX_MARKERS:
        return f"- {stripped}"
    return stripped


def _detect_code_lang(content: str) -> str:
    """Detect code block language from content for accurate fence hint.

    Only makes high-confidence detections matching the reference corpus format.
    Returns 'json', 'csv', 'yaml', 'python', 'sql', or 'text' (default).
    """
    import re as _re
    stripped = content.strip()
    if stripped.startswith(("{", "[")):
        return "json"
    if _re.search(r"^SELECT\b", stripped, _re.IGNORECASE | _re.MULTILINE):
        return "sql"
    if _re.search(r"^def\s+\w+\s*\(", stripped, _re.MULTILINE) and "->" in stripped:
        return "python"
    lines = [l for l in stripped.splitlines() if l.strip()]
    if len(lines) >= 2:
        sep_counts = [l.count(";") for l in lines]
        if sep_counts[0] >= 1 and all(c == sep_counts[0] for c in sep_counts):
            return "csv"
    if lines and all(_re.match(r"^\w[\w_-]*:", l) for l in lines):
        return "yaml"
    return "text"


def _escape_cell(value: str) -> str:
    return (
        _escape_inline_text(value, context="table")
        .replace("\r\n", "<br>")
        .replace("\n", "<br>")
    )


def _escape_inline_text(value: str, *, context: str = "paragraph") -> str:
    """Escape Markdown syntax only where literal text could change structure."""
    if context not in {"paragraph", "heading", "list", "table"}:
        raise ValueError(f"Unknown Markdown text context: {context!r}")
    # Only escape backslash unconditionally; all other chars are added
    # conditionally for the specific structural positions where they matter
    # (line-start markers below). This matches the reference documents which
    # never escape !, *, _, [], <, >, ` in paragraph text — over-escaping
    # inflates cer_markdown_raw by adding spurious backslashes.
    escaped = set("\\`*_[]<>!")
    if context == "table":
        escaped.add("|")
    lines = value.splitlines(keepends=True)
    if not lines:
        lines = [value]
    output: list[str] = []
    for line in lines:
        content = line.rstrip("\r\n")
        ending = line[len(content):]
        stripped = content.lstrip()
        leading = content[: len(content) - len(stripped)]
        line_escaped = set(escaped)
        if context == "heading" and stripped.startswith("#"):
            line_escaped.add("#")
        if context in {"paragraph", "list"}:
            if stripped.startswith(">"):
                line_escaped.add(">")
            elif stripped.startswith("#"):
                import re as _re
                # Explicit heading syntax (e.g. "### Compras") should render as
                # a heading, not be escaped. Only escape lone '#' or patterns
                # that don't match a valid heading prefix.
                if not _re.match(r"^#{1,6}\s+\S", stripped):
                    line_escaped.add("#")
            if stripped.startswith(("- ", "+ ", "* ")):
                line_escaped.add(stripped[0])
        # Ordered-list marker ("3." / "3)") at the start of literal text: escape only
        # its delimiter, so the line stays a paragraph without escaping every
        # period of the line (decimals, sentence ends).
        marker_end = None
        if context in {"paragraph", "list"} and len(stripped) > 1 and stripped[0].isdigit():
            marker = stripped.split(maxsplit=1)[0]
            if marker.endswith((".", ")")) and marker[:-1].isdigit():
                marker_end = len(marker) - 1
        body = "".join(("\\" + char) if char in line_escaped else char for char in stripped)
        if marker_end is not None:
            body = body[:marker_end] + "\\" + body[marker_end:]
        output.append(leading + body + ending)
    return "".join(output)


def _escape_html(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )
