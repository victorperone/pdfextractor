"""Neutral recovery-profile mechanism; each engine owns its profile values."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import math
import re

from structured_pdf_text.geometry import BBox, Point
from structured_pdf_text.ocr.quality import _union_area

from .contracts import IntegrationProposal, ProposalKind, WorkGoal


@dataclass(frozen=True, slots=True)
class ConservativeIntegrationPolicy:
    """Engine-owned proposal policy; mandatory conservation stays in the core."""

    policy_id: str

    def propose(self, request, authorization_id: str, evidence_ids):
        kind = ProposalKind.COMPLEMENT
        replaced = ()
        if request.goal is WorkGoal.FIGURE:
            kind = ProposalKind.ASSOCIATE_FIGURE
            replaced = tuple(request.native_context.get("replacement_evidence_ids", ()))
        elif request.goal is WorkGoal.CELL:
            kind = ProposalKind.CORRECT_CELL
            replaced = tuple(request.native_context.get("replacement_evidence_ids", ()))
        elif "replacement_evidence_ids" in request.native_context:
            kind = ProposalKind.REPLACE
            replaced = tuple(request.native_context["replacement_evidence_ids"])
        return IntegrationProposal(
            f"{request.request_id}:{authorization_id}:{kind.value}",
            authorization_id, request.scope.target, kind, tuple(evidence_ids),
            f"{self.policy_id}:core_authorized_{request.goal.value}", replaced,
            composition="join_critical" if request.goal is WorkGoal.CRITICAL_DATA else "preserve",
        )

    def prepare_token(self, token, request):
        if request.goal is WorkGoal.TABLE and request.native_context.get("visual_table_refinement"):
            return replace(token, provenance="visual_table_refinement")
        if request.goal is WorkGoal.FIGURE and request.native_context.get("dedicated_refinement"):
            return replace(token, provenance="figure_ocr")
        if request.goal is WorkGoal.NOTE:
            return replace(token, provenance="footnote_high_scale")
        return token


LEGACY_INTEGRATION_POLICY = ConservativeIntegrationPolicy("legacy-compat-v1")


@dataclass(frozen=True, slots=True)
class RasterBoundaryPolicy:
    """Local choice of authorized raster boundary representation."""

    mode: str = "mask"
    confine_masked_border: bool = False

    def __post_init__(self):
        if self.mode not in ("mask", "trim"):
            raise ValueError("Raster boundary policy must be mask or trim")

    def confine(self, token, authorized: BBox, frame):
        """Clip a mapped token whose overshoot of ``authorized`` lies only on masked pixels.

        In ``mask`` mode every pixel whose footprint is not fully authorized is
        painted white, so the part of ``frame.bbox`` outside ``authorized`` holds
        no page content. A detector may still extend a box onto that blank
        border; clipping it there removes no evidence and cannot widen the
        authorization, which the core still validates exactly. Tokens reaching
        beyond the rendered frame are left untouched for validation to reject.
        """
        if not self.confine_masked_border or self.mode != "mask":
            return token
        box, outer, eps = token.bbox, frame.bbox, _ROUNDING_TOLERANCE
        if not (outer.x0 - eps <= box.x0 and outer.y0 - eps <= box.y0
                and box.x1 <= outer.x1 + eps and box.y1 <= outer.y1 + eps):
            return token
        clipped = BBox(max(box.x0, authorized.x0), max(box.y0, authorized.y0),
                       min(box.x1, authorized.x1), min(box.y1, authorized.y1))
        if clipped == box or clipped.x1 <= clipped.x0 or clipped.y1 <= clipped.y0:
            return token
        polygon = tuple(
            Point(min(max(p.x, clipped.x0), clipped.x1), min(max(p.y, clipped.y0), clipped.y1))
            for p in token.polygon
        ) if token.polygon else token.polygon
        return replace(token, bbox=clipped, polygon=polygon)


# Same float-rounding allowance the authorization registry forgives.
_ROUNDING_TOLERANCE = 1e-6


LEGACY_RASTER_BOUNDARY_POLICY = RasterBoundaryPolicy()


@dataclass(frozen=True, slots=True)
class SourceRasterPreparation:
    """Render each authorized box from the source at the requested scale.

    Pixels are canonical-oriented; a preprocessing rotation is a derived lease.
    Returns the lease and engine diagnostics (none for this default).
    """

    preparation_id: str = "source-render-v1"

    def prepare(self, request, services, authorization_id, box, *, base_scale, boundary_policy, stack):
        lease = stack.enter_context(services.render(
            request, authorization_id, box, scale=request.render_scale,
            boundary_policy=boundary_policy,
        ))
        if request.preprocessing_rotation % 360:
            lease = stack.enter_context(services.rotate(lease, request.preprocessing_rotation))
        return lease, {}


SOURCE_RASTER_PREPARATION = SourceRasterPreparation()


@dataclass(frozen=True, slots=True)
class EvidenceAdmissionPolicy:
    """Default admission preserves all validated observations."""

    policy_id: str = "admit-observed-evidence-v1"

    def rejection_reason(self, token, request):
        return None


LEGACY_EVIDENCE_ADMISSION_POLICY = EvidenceAdmissionPolicy()


@dataclass(frozen=True, slots=True)
class FigureShapeAdmissionPolicy:
    """Abstain on figure detections that are drawn shapes rather than text.

    A lone glyph read from a figure is rejected when it is uncertain, far taller
    than any label, or a closed-contour character (``O``, ``口``...) in a square
    box below near-certain confidence. Uncertain detections spanning almost the
    whole authorized figure are rejected too. Multi-character text and real
    single-letter labels stay eligible. Each engine owns its calibration.
    """

    policy_id: str
    reason_prefix: str
    minimum_confidence: float = .70
    minimum_scope_coverage: float = .85
    lone_glyph_minimum_confidence: float = .80
    shape_glyphs: str = "Ooe0口□○◯〇●◎"
    shape_glyph_minimum_confidence: float = .995
    shape_aspect_range: tuple[float, float] = (.85, 1.25)
    lone_glyph_maximum_height: float = 36.0

    def __post_init__(self):
        for value in (self.minimum_confidence, self.minimum_scope_coverage,
                      self.lone_glyph_minimum_confidence, self.shape_glyph_minimum_confidence):
            if isinstance(value, bool) or not math.isfinite(value) or not 0 <= value <= 1:
                raise ValueError("Figure admission calibration must be finite in [0, 1]")

    def rejection_reason(self, token, request):
        if request.goal is not WorkGoal.FIGURE or token.confidence_normalized is None:
            return None
        glyphs = "".join(token.text.split())
        if len(glyphs) == 1:
            confidence = token.confidence_normalized
            if confidence < self.lone_glyph_minimum_confidence:
                return f"{self.reason_prefix}_uncertain_lone_figure_glyph"
            if token.bbox.height > self.lone_glyph_maximum_height:
                return f"{self.reason_prefix}_oversized_lone_figure_glyph"
            aspect = token.bbox.width / token.bbox.height if token.bbox.height > 0 else 0.
            low, high = self.shape_aspect_range
            if glyphs in self.shape_glyphs and confidence < self.shape_glyph_minimum_confidence and low <= aspect <= high:
                return f"{self.reason_prefix}_geometric_shape_glyph"
        if token.confidence_normalized >= self.minimum_confidence:
            return None
        authorization = next(a for a in request.authorizations if a.authorization_id == token.authorization_id)
        # Actual authorized rectangles, not a convex envelope with unobserved gaps.
        if token.bbox.area / _union_area(list(authorization.regions)) >= self.minimum_scope_coverage:
            return f"{self.reason_prefix}_uncertain_figure_spanning_detection"
        return None


@dataclass(frozen=True, slots=True)
class IsolatedGlyphAdmissionPolicy:
    """Abstain on page-OCR glyphs that stand alone with no text around them.

    A full-page OCR call over a scanned emblem, seal or chart reads its shapes
    as one or a few glyphs ("O", "Q", "9", "典", "新场督局"). An observation is
    rejected when it holds at most ``maximum_glyphs`` characters in a box no
    wider than ``glyph_width_heights`` heights per character (plus one), no other
    observation of the same call lies within ``neighbour_heights`` of its
    height (``minimum_neighbour_gap`` points at least), and its appearance is
    not that of text: a CJK glyph, an underline/caret mark, a glyph taller
    than ``oversized_body_ratio`` body heights (``oversized_height`` points
    when the call read no body text) or a confidence below
    ``minimum_confidence``. Page numbers, check marks and labels next to text
    are untouched. Per-token decisions are delegated to ``base``.

    With ``binding_mark_run`` set, a column of at least that many identical
    one- or two-character observations is also rejected when every member is
    taller than ``binding_mark_body_ratio`` body heights and lies beside the
    text body, outside its horizontal extent: the rings of a spiral binding or
    the holes of a punched sheet read as "C"/"O" (V11 p62, 007-P1-01). Such a
    mark sits next to a line and would otherwise join it. Zero keeps the
    legacy behaviour.
    """

    policy_id: str
    reason_prefix: str
    base: object = None
    goals: tuple[WorkGoal, ...] = (WorkGoal.PAGE,)
    maximum_glyphs: int = 4
    neighbour_heights: float = 1.0
    minimum_neighbour_gap: float = 12.0
    oversized_body_ratio: float = 3.0
    oversized_height: float = 30.0
    minimum_confidence: float = .70
    mark_glyphs: str = "_~^`|"
    glyph_width_heights: float = 1.6
    binding_mark_run: int = 0
    binding_mark_body_ratio: float = 1.5

    def rejection_reason(self, token, request):
        return self.base.rejection_reason(token, request) if self.base is not None else None

    def _binding_marks(self, tokens, body_height) -> set:
        """Ids of the members of margin columns of identical tall glyphs."""
        if self.binding_mark_run <= 0 or not body_height:
            return set()
        body = [token.bbox for token in tokens if len("".join(token.text.split())) > self.maximum_glyphs]
        if not body:
            return set()
        left, right = min(box.x0 for box in body), max(box.x1 for box in body)
        marks = {}
        for token in tokens:
            glyphs = "".join(token.text.split())
            box = token.bbox
            if (1 <= len(glyphs) <= 2 and glyphs.isalnum()
                    and box.height >= self.binding_mark_body_ratio * body_height
                    and box.width <= (self.glyph_width_heights * len(glyphs) + 1.0) * box.height
                    and (box.x0 >= right or box.x1 <= left)):
                marks.setdefault(glyphs.casefold(), []).append(token)
        rejected = set()
        for members in marks.values():
            members.sort(key=lambda token: token.bbox.cx)
            column = [members[0]]
            for token in members[1:] + [None]:
                if token is not None and token.bbox.x0 <= max(item.bbox.x1 for item in column):
                    column.append(token)
                    continue
                if len(column) >= self.binding_mark_run:
                    rejected.update(item.token_id for item in column)
                if token is not None:
                    column = [token]
        return rejected

    def attempt_rejections(self, tokens, request) -> dict[str, str]:
        if request.goal not in self.goals:
            return {}
        bodies = [token.bbox.height for token in tokens if len("".join(token.text.split())) > self.maximum_glyphs]
        body = sorted(bodies)[len(bodies) // 2] if bodies else None
        tall = max(self.oversized_height, self.oversized_body_ratio * body) if body else self.oversized_height
        reasons = {token_id: f"{self.reason_prefix}_binding_mark" for token_id in self._binding_marks(tokens, body)}
        for token in tokens:
            if token.token_id in reasons:
                continue
            glyphs = "".join(token.text.split())
            if not glyphs or len(glyphs) > self.maximum_glyphs:
                continue
            if token.bbox.width > (self.glyph_width_heights * len(glyphs) + 1.0) * token.bbox.height:
                # A wide box holds a misread line of text, not a lone shape.
                continue
            reach = max(self.minimum_neighbour_gap, self.neighbour_heights * token.bbox.height)
            if any(other is not token and "".join(other.text.split())
                   and _box_gap(token.bbox, other.bbox) <= reach for other in tokens):
                continue
            confidence = token.confidence_normalized
            if any(_is_cjk(char) for char in glyphs):
                reasons[token.token_id] = f"{self.reason_prefix}_isolated_cjk_glyph"
            elif all(char in self.mark_glyphs for char in glyphs):
                reasons[token.token_id] = f"{self.reason_prefix}_isolated_mark"
            elif token.bbox.height > tall:
                reasons[token.token_id] = f"{self.reason_prefix}_isolated_oversized_glyph"
            elif confidence is not None and confidence < self.minimum_confidence:
                reasons[token.token_id] = f"{self.reason_prefix}_isolated_uncertain_glyph"
        return reasons


def _box_gap(first: BBox, second: BBox) -> float:
    return max(second.x0 - first.x1, first.x0 - second.x1, second.y0 - first.y1, first.y0 - second.y1, 0.0)


def _is_cjk(char: str) -> bool:
    code = ord(char)
    return (0x2E80 <= code <= 0x9FFF or 0xAC00 <= code <= 0xD7AF
            or 0xF900 <= code <= 0xFAFF or 0xFF00 <= code <= 0xFFEF or 0x20000 <= code <= 0x2FA1F)


@dataclass(frozen=True, slots=True)
class CellRecoveryPolicy:
    """Candidate selection values owned independently by each engine pipeline."""

    automatic_recovery: bool = False
    maximum_automatic_cells: int = 0
    minimum_existing_confidence: float = .70
    render_scale_factor: float = 1.75
    enlarged_scale_factor: float = 2.0
    empty_minimum_confidence: float = .75
    empty_minimum_characters: int = 2

    def header_context(self, table, cell, header_rows):
        return next((item.text for item in table.cells
                     if item.col == cell.col and item.row in header_rows and item.text.strip()), "")

    def automatic_priority(self, cell, header_text, *, is_header=False):
        return None

    def select(self, candidates, *, current_text, cell_bbox, header_text):
        from dataclasses import replace
        from structured_pdf_text.ocr.critical_data import CriticalDataRefiner

        candidates = [tuple(candidate) for candidate in candidates if candidate]
        if not candidates:
            return ()
        refiner = CriticalDataRefiner()
        data_type = refiner.detect_type_from_context([header_text]) if header_text else None
        texts = [" ".join(token.text.strip() for token in group if token.text.strip()) for group in candidates]

        def rank(index):
            confidence = sum(token.confidence or 0.0 for token in candidates[index]) / len(candidates[index])
            score = refiner.score_token(replace(candidates[index][0], text=texts[index]), data_type) if data_type else 1.0
            return score, confidence

        index = max(range(len(candidates)), key=rank)
        chosen, text = candidates[index], texts[index]
        if not text:
            return ()
        if not current_text.strip():
            confidence = sum(token.confidence or 0.0 for token in chosen) / len(chosen)
            if confidence < self.empty_minimum_confidence or len(text.strip()) < self.empty_minimum_characters:
                return ()
            if not any(token.text.strip() and token.bbox.overlap_ratio(cell_bbox) >= .30 for token in chosen):
                return ()
        if data_type and current_text.strip():
            old_score = refiner.score_token(replace(chosen[0], text=current_text), data_type)
            if rank(index)[0] < old_score:
                return ()
        return chosen


LEGACY_CELL_POLICY = CellRecoveryPolicy()


@dataclass(frozen=True, slots=True)
class TokenRefinementPolicy:
    footnote_scale_factor: float = 2.0
    footnote_score_gain: float = .05
    footnote_character_ratio: float = 1.2
    footnote_confidence_tolerance: float = .10
    weak_line_score_gain: float = .03
    unknown_confidence: float = .5
    character_bonus_cap: int = 400
    character_bonus_divisor: int = 4000
    duplicate_iou: float = .50
    critical_render_scale_factor: float = 1.75
    critical_sufficient_score: float = .98
    critical_confidence_weight: float = .01

    def prepare_visual_table(self, original, candidate):
        """Propose a draft using observed evidence; core validation follows."""
        return candidate

    def accept_visual_table(self, original, candidate):
        """Optional engine preference, before mandatory core validation."""
        return True

    def needs_critical(self, token, data_type):
        from structured_pdf_text.ocr.critical_data import CriticalDataRefiner

        return data_type is not None and CriticalDataRefiner().score_token(token, data_type) < self.critical_sufficient_score

    def select_critical(self, candidates, original, data_type):
        from structured_pdf_text.ocr.critical_data import CriticalDataRefiner

        refiner = CriticalDataRefiner()
        candidates = [tuple(items) for items in candidates if items]
        if not candidates:
            return ()
        def format_score(items):
            text = " ".join(item.text.strip() for item in items if item.text.strip())
            return refiner.score_token(replace(original, text=text), data_type)
        def rank(items):
            return format_score(items) + sum(item.confidence or 0. for item in items) / len(items) * self.critical_confidence_weight
        selected = max(candidates, key=rank)
        return selected if format_score(selected) > refiner.score_token(original, data_type) else ()

    def token_score(self, tokens):
        if not tokens:
            return -math.inf
        confidences = [token.confidence for token in tokens if token.confidence is not None]
        average = sum(confidences) / len(confidences) if confidences else self.unknown_confidence
        characters = sum(len(token.text.strip()) for token in tokens)
        return average + min(characters, self.character_bonus_cap) / self.character_bonus_divisor

    def deduplicate(self, tokens):
        from unicodedata import normalize
        kept = []
        for token in tokens:
            text = " ".join(normalize("NFKC", token.text).casefold().split())
            duplicate = next((index for index, old in enumerate(kept)
                              if " ".join(normalize("NFKC", old.text).casefold().split()) == text
                              and token.bbox.iou(old.bbox) >= self.duplicate_iou), None)
            if duplicate is None:
                kept.append(token)
            elif (token.confidence or 0.) > (kept[duplicate].confidence or 0.):
                kept[duplicate] = token
        return kept

    def accept_footnote(self, old, new):
        if not new:
            return False
        old_score, new_score = self.token_score(old), self.token_score(new)
        old_chars = len(re.sub(r"\s+", "", " ".join(token.text.strip() for token in old)))
        new_chars = len(re.sub(r"\s+", "", " ".join(token.text.strip() for token in new)))
        return (new_score > old_score + self.footnote_score_gain
                or (new_chars >= old_chars * self.footnote_character_ratio
                    and new_score >= old_score - self.footnote_confidence_tolerance))

    def accept_weak_line(self, old, new, thresholds):
        from structured_pdf_text.ocr.quality import assess_ocr_quality

        before = assess_ocr_quality(old, thresholds=thresholds)
        after = assess_ocr_quality(new, thresholds=thresholds)
        accepted = bool(new) and (not old or after.score >= before.score + self.weak_line_score_gain
                                  or (after.sufficient and not before.sufficient))
        return accepted, before, after


LEGACY_TOKEN_REFINEMENT_POLICY = TokenRefinementPolicy()


@dataclass(frozen=True, slots=True)
class FigureSegmentationPolicy:
    """Local splitting preferences; the core owns geometry and authorization."""

    minimum_width: int = 240
    minimum_height: int = 80
    minimum_aspect: float = 2.0
    dark_threshold: int = 210
    occupied_ratio: float = .025
    minimum_gap: int = 8
    gap_width_ratio: float = .025
    minimum_segment_ratio: float = .18
    maximum_segments: int = 4

    def segments(self, crop, *, aspect):
        width, height = crop.size
        whole = ((0, width),)
        if width < self.minimum_width or height < self.minimum_height or aspect < self.minimum_aspect:
            return whole
        try:
            with crop.convert("L") as gray:
                pixels = list(gray.getdata())
        except MemoryError:
            raise
        except Exception:
            return whole
        occupied = [
            sum(pixels[y * width + x] < self.dark_threshold for y in range(height))
            / max(height, 1) > self.occupied_ratio
            for x in range(width)
        ]
        gaps = []
        start = None
        for index, value in enumerate(occupied + [True]):
            if not value and start is None:
                start = index
            elif value and start is not None:
                if index - start >= max(self.minimum_gap, int(width * self.gap_width_ratio)):
                    gaps.append((start, index))
                start = None
        segments = []
        left = 0
        for gap_left, gap_right in gaps:
            if gap_left - left >= int(width * self.minimum_segment_ratio):
                segments.append((left, gap_left))
            left = gap_right
        if width - left >= int(width * self.minimum_segment_ratio):
            segments.append((left, width))
        return tuple(segments) if 2 <= len(segments) <= self.maximum_segments else whole


LEGACY_FIGURE_SEGMENTATION_POLICY = FigureSegmentationPolicy()


@dataclass(frozen=True, slots=True)
class RegionalCandidatePolicy:
    """Local calibration for regional filtering, ranking and numeric consensus."""

    character_bonus_cap: float = .08
    character_log_weight: float = .012
    horizontal_weight: float = .02
    numeric_token_bonus_cap: float = .05
    numeric_token_weight: float = .005
    numeric_syntax_weight: float = .03
    numeric_digit_weight: float = .002
    numeric_digit_cap: int = 6
    position_iou: float = .25
    position_coverage: float = .50
    textual_minimum_characters: int = 2

    def compose_tiles(self, tile_groups):
        """Select observations from completed tiles in canonical coordinates.

        Each pair contains the tile's authorized rectangle and its observed
        tokens. Selection never edits the underlying authorized observations.
        Engines may specialize composition without changing other pipelines.
        """
        from structured_pdf_text.ocr.recovery import _deduplicate_tiled_tokens

        return _deduplicate_tiled_tokens([
            token for _bounds, tokens in tile_groups for token in tokens
        ])

    def filter(self, tokens, request):
        filtered = [token for token in tokens if token.text.strip()
                    and (token.confidence is None or token.confidence >= request.min_confidence)]
        goal = getattr(request.goal, "value", request.goal)
        if goal == "numeric":
            return [token for token in filtered if any(ch.isdigit() for ch in token.text) or "%" in token.text]
        if goal == "textual":
            return [token for token in filtered if len(token.text.strip()) >= self.textual_minimum_characters
                    and any(ch.isalpha() for ch in token.text)]
        return filtered

    def score(self, tokens, goal):
        if not tokens:
            return -math.inf, 0.0
        confidences = [token.confidence for token in tokens if token.confidence is not None]
        average = sum(confidences) / len(confidences) if confidences else 0.0
        characters = sum(len("".join(token.text.split())) for token in tokens)
        horizontal = sum(token.bbox.width >= token.bbox.height for token in tokens) / len(tokens)
        score = average + min(self.character_bonus_cap, math.log1p(characters) * self.character_log_weight)
        score += horizontal * self.horizontal_weight
        if getattr(goal, "value", goal) == "numeric":
            score += min(self.numeric_token_bonus_cap, len(tokens) * self.numeric_token_weight)
        return score, average

    def same_position(self, first, second):
        if first.bbox.iou(second.bbox) >= self.position_iou:
            return True
        intersection = first.bbox.intersection(second.bbox)
        return intersection is not None and (
            intersection.area / max(first.bbox.area, 1.0) >= self.position_coverage
            or intersection.area / max(second.bbox.area, 1.0) >= self.position_coverage
        )

    def numeric_score(self, token):
        text = "".join(token.text.split())
        digits = sum(ch.isdigit() for ch in text)
        accepted = sum(ch.isdigit() or ch in ".,%+-/R$" for ch in text)
        return ((token.confidence or 0.0) + accepted / max(len(text), 1) * self.numeric_syntax_weight
                + min(digits, self.numeric_digit_cap) * self.numeric_digit_weight)

    def merge_numeric(self, candidates):
        merged = []
        for _score, _scale, _rotation, tokens in sorted(candidates, key=lambda item: item[0], reverse=True):
            for token in tokens:
                overlaps = [index for index, existing in enumerate(merged) if self.same_position(existing, token)]
                if not overlaps:
                    merged.append(token)
                    continue
                best = max(overlaps, key=lambda index: self.numeric_score(merged[index]))
                if self.numeric_score(token) > self.numeric_score(merged[best]):
                    merged[best] = token
        return sorted(merged, key=lambda token: (token.bbox.y0, token.bbox.x0))

    def select(self, candidates, goal):
        score, scale, rotation, tokens = max(candidates, key=lambda item: item[0])
        if getattr(goal, "value", goal) == "numeric" and len(candidates) > 1:
            tokens = self.merge_numeric(candidates)
        return score, scale, rotation, tokens


LEGACY_CANDIDATE_POLICY = RegionalCandidatePolicy()


@dataclass(frozen=True, slots=True)
class RegionalRecoveryProfile:
    """Scale schedules for core-selected work, without engine-name branching.

    This object contains policy values only. It does not select targets, mutate
    evidence, or execute OCR. The legacy-compatible defaults are deliberately
    explicit in each engine pipeline until that engine's equivalence gates pass.
    """
    weak_region_markers: tuple[str, ...] = ("small", "sparse", "missing", "damaged")
    weak_region_scales: tuple[float, ...] = (1.0, 1.5, 2.0)
    ordinary_region_scales: tuple[float, ...] = (1.0,)
    critical_data_scales: tuple[float, ...] = (1.5, 2.0, 3.0)
    weak_line_area_threshold: float = 0.12
    weak_line_small_scales: tuple[float, ...] = (1.5, 2.0, 3.0)
    weak_line_large_scales: tuple[float, ...] = (1.5, 2.0)
    candidates: RegionalCandidatePolicy = field(default_factory=RegionalCandidatePolicy)

    def scale_factors(self, stage: str, *, quality_policy: str | None = None,
                      reasons: tuple[str, ...] = (), area_ratio: float = 1.0) -> tuple[float, ...]:
        policy = str(quality_policy or "").lower()
        if stage == "critical_data":
            return self.critical_data_scales
        if stage == "weak_line":
            return (self.weak_line_small_scales if area_ratio <= self.weak_line_area_threshold
                    else self.weak_line_large_scales)
        if stage == "region":
            if policy == "baseline":
                return self.ordinary_region_scales
            reason_text = " ".join(reasons).lower()
            if any(marker in reason_text for marker in self.weak_region_markers):
                return self.weak_region_scales
            return self.ordinary_region_scales
        return self.ordinary_region_scales


# Compatibility schedule for caller-injected legacy engines. Production engine
# pipelines own separate profile instances under ``ocr/pipelines/<engine>``.
LEGACY_COMPATIBILITY_RECOVERY_PROFILE = RegionalRecoveryProfile(
    weak_region_markers=("small", "sparse", "missing", "damaged"),
    weak_region_scales=(1.0, 1.5, 2.0),
    ordinary_region_scales=(1.0,),
    critical_data_scales=(1.5, 2.0, 3.0),
    weak_line_area_threshold=0.12,
    weak_line_small_scales=(1.5, 2.0, 3.0),
    weak_line_large_scales=(1.5, 2.0),
)
