"""Seven filtering layers for Triage Central (Phase 5).

Each layer adds a flag and a reason; none can ever reject or drop a call.
Any red-flag medical phrase overrides all suppression flags and moves the call up immediately.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
import math
import re
import struct
from typing import Any

from app.scoring import LLMAssessment, UrgencyScoreResult

WRONG_NUMBER_PATTERNS = [
    r"\bwrong number\b",
    r"\bgalat number\b",
    r"\bby mistake\b",
    r"\bpocket dial\b",
    r"\bgalti se\b",
    r"\bchukicha number\b",
    r"\bsorry wrong\b",
    r"\brecharge\b",
    r"\border pizza\b",
    r"गलत नंबर",
    r"चुकीचा नंबर",
]

NOISE_OR_UNCLEAR_PATTERNS = [
    r"\[inaudible\]",
    r"\[noise\]",
    r"\[static\]",
    r"\[garbled\]",
    r"\.\.\.\s*\.\.\.",
]

PRANK_FALLBACK_PATTERNS = [
    r"\bjust kidding\b",
    r"\bprank call\b",
    r"\bhaha+\b",
    r"\bmazaak\b",
    r"\btimepass\b",
    r"मजाक",
]


def compute_pcm_rms(pcm_bytes: bytes) -> float:
    """Compute root-mean-square amplitude of 16-bit little-endian PCM audio."""
    sample_count = len(pcm_bytes) // 2
    if sample_count <= 0:
        return 0.0
    samples = struct.unpack(f"<{sample_count}h", pcm_bytes[: sample_count * 2])
    mean_sq = sum(s * s for s in samples) / sample_count
    return round(math.sqrt(mean_sq), 2)


class CallerHistoryTracker:
    """Tracks prior non-emergency calls per caller phone number (Layer 5)."""

    def __init__(self) -> None:
        self._non_emergency_counts: dict[str, int] = defaultdict(int)
        self._recorded_call_ids: set[str] = set()

    def get_prior_non_emergency_count(self, phone_number: str) -> int:
        """Return count of prior completed calls with no emergency content."""
        normalized = (phone_number or "").strip()
        if not normalized:
            return 0
        return self._non_emergency_counts[normalized]

    def record_call_outcome(
        self,
        call_id: str,
        phone_number: str,
        *,
        has_emergency_content: bool,
    ) -> None:
        """Increment counter once per call_id if the call had no emergency content."""
        normalized = (phone_number or "").strip()
        if not normalized or not call_id or call_id in self._recorded_call_ids:
            return
        self._recorded_call_ids.add(call_id)
        if not has_emergency_content:
            self._non_emergency_counts[normalized] += 1


@dataclass
class FilterFlag:
    """Single filtering layer observation (flag + human-readable reason)."""

    layer: int
    name: str
    flagged: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize flag for API responses and dashboard display."""
        return {
            "layer": self.layer,
            "name": self.name,
            "flagged": self.flagged,
            "reason": self.reason,
        }


@dataclass
class FilterEvaluation:
    """Combined outcome of all 7 filtering layers plus red-flag override status."""

    flags: list[FilterFlag] = field(default_factory=list)
    active_flags: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    needs_human_review: bool = False
    red_flag_override: bool = False
    move_up_immediately: bool = False
    hold_for_review: bool = False
    rejected: bool = False  # Always False: Safety Rule 1 forbids rejecting calls.

    def to_dict(self) -> dict[str, Any]:
        """Serialize filtering output."""
        return {
            "layers": [f.to_dict() for f in self.flags],
            "active_flags": list(self.active_flags),
            "reasons": list(self.reasons),
            "needs_human_review": self.needs_human_review,
            "red_flag_override": self.red_flag_override,
            "move_up_immediately": self.move_up_immediately,
            "hold_for_review": self.hold_for_review,
            "rejected": False,
        }


def evaluate_seven_layers(
    *,
    original_transcript: str,
    english_transcript: str,
    audio_duration_s: float,
    audio_rms: float | None,
    language_confidence: float | None,
    caller_phone: str,
    prior_non_emergency_calls: int,
    score_result: UrgencyScoreResult,
    llm_assessment: LLMAssessment | None = None,
    stt_error: str = "",
    low_confidence_threshold: float = 0.65,
    min_speech_seconds: float = 0.6,
    silent_rms_threshold: float = 80.0,
    repeated_call_threshold: int = 2,
) -> FilterEvaluation:
    """Evaluate all 7 filtering layers without ever discarding a call."""
    combined_text = f"{original_transcript} {english_transcript}".strip()
    lowered = combined_text.lower()
    words = [w for w in re.split(r"\s+", combined_text) if w]

    flags: list[FilterFlag] = []

    # Layer 1: Silent line or very short call
    is_silent_rms = audio_rms is not None and audio_duration_s >= min_speech_seconds and audio_rms < silent_rms_threshold and len(words) == 0
    is_too_short = (audio_duration_s > 0 and audio_duration_s < min_speech_seconds and len(words) <= 1) or (
        audio_duration_s == 0 and len(words) == 0
    )
    l1_flagged = is_silent_rms or is_too_short
    l1_reason = (
        f"Silent line or very short call (duration={audio_duration_s:.2f}s, words={len(words)}, rms={audio_rms})"
        if l1_flagged
        else "Speech duration and vocal activity sufficient"
    )
    flags.append(FilterFlag(1, "silent_or_short_call", l1_flagged, l1_reason))

    # Layer 2: Heavy noise or unclear speech
    noise_match = next((p for p in NOISE_OR_UNCLEAR_PATTERNS if re.search(p, lowered)), None)
    garbled_short = len(words) >= 1 and all(len(re.sub(r"[^\w]", "", w)) <= 1 for w in words)
    l2_flagged = bool(noise_match or garbled_short)
    l2_reason = (
        "Heavy noise or unclear/garbled speech detected"
        if l2_flagged
        else "Audio clarity acceptable"
    )
    flags.append(FilterFlag(2, "heavy_noise_or_unclear", l2_flagged, l2_reason))

    # Layer 3: Low transcription confidence, where the service provides it
    l3_flagged = (
        (language_confidence is not None and language_confidence < low_confidence_threshold)
        or bool(stt_error)
    )
    if stt_error:
        l3_reason = f"Transcription/STT warning: {stt_error}"
    elif language_confidence is not None and language_confidence < low_confidence_threshold:
        l3_reason = (
            f"Low transcription confidence ({language_confidence:.2f} < {low_confidence_threshold:.2f})"
        )
    elif language_confidence is not None:
        l3_reason = f"Transcription confidence sufficient ({language_confidence:.2f})"
    else:
        l3_reason = "Confidence not provided yet by STT stream"
    flags.append(FilterFlag(3, "low_confidence", l3_flagged, l3_reason))

    # Layer 4: Wrong-number or accidental-call phrases
    wrong_match = next((re.search(p, lowered) for p in WRONG_NUMBER_PATTERNS if re.search(p, lowered)), None)
    l4_flagged = wrong_match is not None
    l4_reason = (
        f"Wrong-number or accidental phrase matched: '{wrong_match.group(0)}'"
        if wrong_match
        else "No wrong-number or accidental-call phrases"
    )
    flags.append(FilterFlag(4, "wrong_number_or_accidental", l4_flagged, l4_reason))

    # Layer 5: Repeated calls from one number with no emergency content
    has_emergency = bool(score_result.matched_codes and score_result.score >= 40)
    l5_flagged = bool(caller_phone) and prior_non_emergency_calls >= repeated_call_threshold and not has_emergency
    l5_reason = (
        f"Caller {caller_phone} has {prior_non_emergency_calls} prior non-emergency calls"
        if l5_flagged
        else f"Caller history clear (prior_non_emergency={prior_non_emergency_calls})"
    )
    flags.append(FilterFlag(5, "repeated_non_emergency_caller", l5_flagged, l5_reason))

    # Layer 6: Signs of a prank, judged by the LLM (plus explicit prank patterns)
    prank_phrase = next((re.search(p, lowered) for p in PRANK_FALLBACK_PATTERNS if re.search(p, lowered)), None)
    llm_prank = bool(llm_assessment and llm_assessment.is_prank)
    l6_flagged = llm_prank or (prank_phrase is not None)
    if llm_prank and llm_assessment is not None:
        l6_reason = f"LLM flagged possible prank: {llm_assessment.prank_reason or 'non-serious call'}"
    elif prank_phrase:
        l6_reason = f"Prank indicator phrase matched: '{prank_phrase.group(0)}'"
    else:
        l6_reason = "No prank indicators detected"
    flags.append(FilterFlag(6, "llm_prank_suspected", l6_flagged, l6_reason))

    # Layer 7: Human review of anything flagged (or unsure / error)
    prior_flagged = [f for f in flags if f.flagged]
    l7_flagged = bool(prior_flagged) or score_result.is_unsure or bool(score_result.llm_error)
    if prior_flagged:
        l7_reason = "Flagged for human review by: " + ", ".join(f.name for f in prior_flagged)
    elif score_result.is_unsure or score_result.llm_error:
        l7_reason = "Flagged for human review due to scoring uncertainty or error"
    else:
        l7_reason = "No filtering flags raised"
    flags.append(FilterFlag(7, "human_review_required", l7_flagged, l7_reason))

    red_flag_override = score_result.red_flag_override
    move_up_immediately = red_flag_override
    # Hold for human review only if flagged (Layers 1-6) AND NOT overridden by a red-flag medical phrase
    hold_for_review = bool(prior_flagged) and not red_flag_override

    active_flags = [f.name for f in flags if f.flagged]
    reasons = [f"L{f.layer} {f.name}: {f.reason}" for f in flags if f.flagged]
    if red_flag_override and prior_flagged:
        reasons.append(
            "RED_FLAG_OVERRIDE: Red-flag medical phrase overrides all flags and moves call up immediately"
        )

    return FilterEvaluation(
        flags=flags,
        active_flags=active_flags,
        reasons=reasons,
        needs_human_review=l7_flagged,
        red_flag_override=red_flag_override,
        move_up_immediately=move_up_immediately,
        hold_for_review=hold_for_review,
        rejected=False,
    )
