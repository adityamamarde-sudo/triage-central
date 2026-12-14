"""Urgency scoring (0-100) with negation handling, red flags, and raise-only LLM advisor."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import re
from typing import Any, Awaitable, Callable

import httpx

logger = logging.getLogger("triage_central.scoring")

NEGATION_WORDS = {
    "not",
    "no",
    "never",
    "neither",
    "nor",
    "without",
    "isnt",
    "isn't",
    "arent",
    "aren't",
    "wasnt",
    "wasn't",
    "dont",
    "don't",
    "doesnt",
    "doesn't",
    "didnt",
    "didn't",
    "hardly",
    "nahi",
    "nahin",
    "na",
    "mat",
    "नहीं",
    "नही",
    "नाही",
    "नको",
}

UNCERTAINTY_PATTERNS = [
    r"\bmaybe\b",
    r"\bnot sure\b",
    r"\bunsure\b",
    r"\bmight be\b",
    r"\bcould be\b",
    r"\bi think\b",
    r"\bpossibly\b",
    r"\bprobably\b",
    r"\bshayad\b",
    r"\bpata nahi\b",
    r"शायद",
    r"पता नहीं",
]

# Phrases whose internal negation IS the critical emergency (never cancelled by their own "not"/"no").
SELF_NEGATED_CRITICAL_RULES: list[tuple[str, int, list[str]]] = [
    (
        "NOT_BREATHING",
        96,
        [
            r"\bnot breathing\b",
            r"\bisn'?t breathing\b",
            r"\baren'?t breathing\b",
            r"\bstopped breathing\b",
            r"\bno breathing\b",
            r"\bcease[sd]? breathing\b",
            r"\bcan(?:'|no)?t breathe\b",
            r"\bunable to breathe\b",
            r"\bsaans nahi\b",
            r"\bsaans ruk\b",
            r"सांस नहीं",
            r"साँस नहीं",
            r"श्वास येत नाही",
            r"श्वास बंद",
        ],
    ),
    (
        "NO_PULSE_OR_UNRESPONSIVE",
        95,
        [
            r"\bno pulse\b",
            r"\bno heartbeat\b",
            r"\bheart stopped\b",
            r"\bnot responding\b",
            r"\bisn'?t responding\b",
            r"\bno response\b",
            r"\bnot waking up\b",
            r"\bwon'?t wake up\b",
            r"होश नहीं",
            r"जवाब नहीं",
        ],
    ),
]

# Standard rules checked against clause-local negation windows.
# Tuple: (code, tier, base_score, is_red_flag, regex_patterns)
STANDARD_SYMPTOM_RULES: list[tuple[str, str, int, bool, list[str]]] = [
    (
        "CARDIAC_ARREST",
        "Critical",
        96,
        True,
        [r"\bcardiac arrest\b", r"\bcpr\b", r"\bflatlined\b"],
    ),
    (
        "UNCONSCIOUS",
        "Critical",
        94,
        True,
        [
            r"\bunconscious\b",
            r"\bunresponsive\b",
            r"\bpassed out\b",
            r"\bblacked out\b",
            r"\bcollapsed\b",
            r"\bbehosh\b",
            r"बेहोश",
            r"बेशुद्ध",
        ],
    ),
    (
        "HEAVY_BLEEDING",
        "Critical",
        93,
        True,
        [
            r"\bheavy bleeding\b",
            r"\bsevere bleeding\b",
            r"\bbleeding heavily\b",
            r"\bprofuse bleeding\b",
            r"\barterial bleed\b",
            r"\blots of blood\b",
            r"\bblood everywhere\b",
            r"\bvomiting blood\b",
            r"\bkhoon beh\b",
            r"\bbahut khoon\b",
            r"खून बह",
            r"खून निकल",
            r"रक्तस्राव",
        ],
    ),
    (
        "STROKE_SIGNS",
        "Critical",
        92,
        True,
        [
            r"\bstroke\b",
            r"\bface drooping\b",
            r"\bfacial droop\b",
            r"\bslurred speech\b",
            r"\bparalysis\b",
            r"\bparalyzed\b",
            r"\bcannot move (?:left|right|arm|leg)\b",
            r"\bone[- ]sided weakness\b",
            r"\blakwa\b",
            r"लकवा",
        ],
    ),
    (
        "AIRWAY_OR_CRITICAL_TRAUMA",
        "Critical",
        94,
        True,
        [
            r"\bchoking\b",
            r"\bdrowning\b",
            r"\bhanging\b",
            r"\banaphylaxis\b",
            r"\bsevere allergic\b",
            r"\bthroat (?:swelling|closing)\b",
            r"\bcylinder blast\b",
            r"\bexplosion\b",
            r"\bsevere burns?\b",
            r"\bon fire\b",
            r"स्फोट",
        ],
    ),
    (
        "POISONING_OR_SNAKEBITE",
        "High",
        85,
        True,
        [
            r"\bpoison(?:ing|ed)?\b",
            r"\boverdose\b",
            r"\bsnake ?bite\b",
            r"\bzahar\b",
            r"\bpesticide\b",
            r"जहर",
        ],
    ),
    (
        "CHEST_PAIN",
        "High",
        84,
        True,
        [
            r"\bchest pain\b",
            r"\bheart attack\b",
            r"\btightness in chest\b",
            r"\bpain in (?:the )?chest\b",
            r"\bseene mein dard\b",
            r"छाती में दर्द",
            r"छातीत दुख",
        ],
    ),
    (
        "SERIOUS_ACCIDENT",
        "High",
        82,
        True,
        [
            r"\bserious accident\b",
            r"\bmajor accident\b",
            r"\bhighway accident\b",
            r"\bcar crash\b",
            r"\bcollision\b",
            r"\bhead injury\b",
            r"\bhit by (?:a )?(?:car|truck|bus|bike)\b",
            r"\bfell from (?:the )?(?:roof|balcony|stairs)\b",
            r"\belectrocuted\b",
            r"\baccident\b",
            r"एक्सीडेंट",
            r"दुर्घटना",
            r"अपघात",
        ],
    ),
    (
        "BREATHING_DIFFICULTY",
        "High",
        80,
        True,
        [
            r"\bbreathing difficulty\b",
            r"\bdifficulty breathing\b",
            r"\bshortness of breath\b",
            r"\bshort of breath\b",
            r"\bhard to breathe\b",
            r"\bbreathless\b",
            r"\bgasping\b",
            r"\basthma attack\b",
            r"\bsaans lene\b",
            r"सांस लेने",
            r"दम लागत",
        ],
    ),
    (
        "SEIZURE",
        "High",
        80,
        True,
        [r"\bseizure\b", r"\bconvulsion\b", r"\bmirgi\b", r"\bfits\b", r"मिर्गी", r"दौरा"],
    ),
    (
        "LABOR_OR_SEVERE_PAIN",
        "Medium",
        64,
        False,
        [
            r"\bsevere pain\b",
            r"\bpregnant\b",
            r"\bcontractions\b",
            r"\blabor pain\b",
            r"\bdeep cut\b",
            r"\bbleeding\b",
        ],
    ),
    (
        "SUSPECTED_FRACTURE",
        "Medium",
        58,
        False,
        [
            r"\bfracture\b",
            r"\bbroken (?:bone|leg|arm|wrist|ankle)\b",
            r"\bdislocated\b",
            r"\bhaddi toot\b",
            r"हड्डी टूट",
        ],
    ),
    (
        "HIGH_FEVER",
        "Medium",
        52,
        False,
        [
            r"\bhigh fever\b",
            r"\b10[3-6]\s*(?:f|degree|fever)?\b",
            r"\bpersistent vomiting\b",
            r"\bdehydration\b",
            r"\btej bukhar\b",
            r"तेज बुखार",
        ],
    ),
    (
        "MODERATE_ILLNESS",
        "Medium",
        45,
        False,
        [r"\bdizziness\b", r"\bfainted\b", r"\bmigraine\b", r"\bburn\b"],
    ),
    (
        "MINOR_COMPLAINT",
        "Low",
        24,
        False,
        [
            r"\bmild fever\b",
            r"\bsprain\b",
            r"\bmoch\b",
            r"\bheadache\b",
            r"\bcold\b",
            r"\bcough\b",
            r"\bsmall cut\b",
            r"\btoothache\b",
            r"\bslight pain\b",
        ],
    ),
    (
        "GENERAL_QUESTION",
        "Low",
        10,
        False,
        [
            r"\bgeneral question\b",
            r"\bvisiting hours\b",
            r"\bopd timing\b",
            r"\bappointment\b",
            r"\bbilling\b",
            r"\bjust asking\b",
            r"\binquiry\b",
        ],
    ),
]


RED_FLAG_CODES = {
    "NOT_BREATHING",
    "NO_PULSE_OR_UNRESPONSIVE",
    "CARDIAC_ARREST",
    "UNCONSCIOUS",
    "HEAVY_BLEEDING",
    "STROKE_SIGNS",
    "CHOKING",
    "SEVERE_BURNS",
}
SERIOUS_CODES = {
    "CHEST_PAIN",
    "BREATHING_DIFFICULTY",
    "SERIOUS_ACCIDENT",
    "SEIZURE",
}
URGENT_CODES = {
    "LABOR_OR_SEVERE_PAIN",
    "SUSPECTED_FRACTURE",
    "HIGH_FEVER",
    "MODERATE_ILLNESS",
}


def classify(
    symptoms: list[str] | set[str],
    llm_level: int | None = None,
    unclear: bool = False,
) -> int:
    """Classify medical severity into Levels 1-4 (Spec Page 4); LLM may only raise urgency."""
    sym_set = {str(s).upper() for s in symptoms}
    # Support both snake_case spec names and internal uppercase codes cleanly
    red = RED_FLAG_CODES | {"NOT_BREATHING", "UNCONSCIOUS", "HEAVY_BLEEDING", "STROKE_SIGNS"}
    serious = SERIOUS_CODES | {"CHEST_PAIN", "BREATHING_DIFFICULTY", "MAJOR_ACCIDENT"}
    urgent = URGENT_CODES | {"SUSPECTED_FRACTURE", "HIGH_FEVER"}

    if sym_set & red:
        level = 1
    elif sym_set & serious:
        level = 2
    elif (sym_set & urgent) or unclear:
        level = 3
    else:
        level = 4

    if llm_level in (1, 2, 3, 4):
        level = min(level, int(llm_level))
    return level


def score_to_medical_level(score: int, *, unclear: bool = False) -> int:
    """Map numeric 0-100 urgency score (and unclear flag) to spec Levels 1-4."""
    if score >= 90:
        return 1
    if score >= 70:
        return 2
    if score >= 40 or unclear:
        return 3
    return 4


def score_to_level(score: int) -> str:
    """Map numeric 0-100 medical score to Triage Central urgency level."""
    if score >= 90:
        return "Critical"
    if score >= 70:
        return "High"
    if score >= 40:
        return "Medium"
    return "Low"


def _is_negated_in_clause(text: str, start_idx: int, end_idx: int) -> bool:
    """Check whether a matched phrase is negated within its local clause."""
    # Bound lookback to the nearest clause separator so earlier clauses don't leak negation.
    prefix_slice = text[max(0, start_idx - 64) : start_idx]
    clause_prefix = re.split(r"[,.;!?]|\b(?:but|however|although|and)\b", prefix_slice)[-1]
    pre_words = re.findall(r"[^\W_]+(?:'[^\W_]+)?", clause_prefix.lower())[-4:]
    if any(w in NEGATION_WORDS for w in pre_words):
        return True

    suffix_slice = text[end_idx : min(len(text), end_idx + 40)]
    clause_suffix = re.split(r"[,.;!?]|\b(?:but|however|and)\b", suffix_slice)[0]
    post_words = re.findall(r"[^\W_]+(?:'[^\W_]+)?", clause_suffix.lower())[:2]
    if any(w in NEGATION_WORDS for w in post_words):
        return True

    return False


@dataclass
class UrgencyScoreResult:
    """Structured medical urgency assessment (0-100) with explicit reasons."""

    score: int
    level: str
    rule_score: int
    llm_score: int | None = None
    reasons: list[str] = field(default_factory=list)
    matched_codes: list[str] = field(default_factory=list)
    negated_codes: list[str] = field(default_factory=list)
    red_flag_override: bool = False
    is_unsure: bool = False
    llm_error: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize score result for API responses and audit logs."""
        return {
            "score": self.score,
            "level": self.level,
            "rule_score": self.rule_score,
            "llm_score": self.llm_score,
            "reasons": list(self.reasons),
            "matched_codes": list(self.matched_codes),
            "negated_codes": list(self.negated_codes),
            "red_flag_override": self.red_flag_override,
            "is_unsure": self.is_unsure,
            "llm_error": self.llm_error,
        }


def score_transcript_rules(text: str) -> UrgencyScoreResult:
    """Score emergency transcript 0-100 using keyword rules and negation handling."""
    cleaned = (text or "").strip()
    if not cleaned:
        return UrgencyScoreResult(
            score=15,
            level="Low",
            rule_score=15,
            reasons=["NO_TRANSCRIPT_YET: defaulted to unsure for human review"],
            is_unsure=True,
        )

    lowered = cleaned.lower()
    matched_scores: list[int] = []
    matched_codes: list[str] = []
    negated_codes: list[str] = []
    reasons: list[str] = []
    red_flag = False
    is_unsure = any(re.search(pat, lowered) for pat in UNCERTAINTY_PATTERNS)

    # 1. Self-negated critical symptoms ("not breathing", "no pulse", etc.)
    for code, base_score, patterns in SELF_NEGATED_CRITICAL_RULES:
        for pat in patterns:
            m = re.search(pat, lowered)
            if m:
                red_flag = True
                matched_scores.append(base_score)
                matched_codes.append(code)
                reasons.append(f"Critical ({base_score}): {code} ['{m.group(0)}']")
                break

    # 2. Standard rules with clause-local negation filtering
    tier_max = 39
    for code, tier, base_score, is_rf, patterns in STANDARD_SYMPTOM_RULES:
        matched_positive = False
        negated_here = False
        matched_phrase = ""
        for pat in patterns:
            for m in re.finditer(pat, lowered):
                if _is_negated_in_clause(lowered, m.start(), m.end()):
                    negated_here = True
                    matched_phrase = m.group(0)
                else:
                    matched_positive = True
                    matched_phrase = m.group(0)
                    break
            if matched_positive:
                break

        if matched_positive:
            if is_rf:
                red_flag = True
            matched_scores.append(base_score)
            matched_codes.append(code)
            reasons.append(f"{tier} ({base_score}): {code} ['{matched_phrase}']")
            if base_score >= 90:
                tier_max = max(tier_max, 100)
            elif base_score >= 70:
                tier_max = max(tier_max, 89)
            elif base_score >= 40:
                tier_max = max(tier_max, 69)
        elif negated_here:
            negated_codes.append(code)
            reasons.append(f"Negated: {code} ['{matched_phrase}'] excluded")

    if matched_scores:
        anchor = max(matched_scores)
        extra_count = max(0, len(matched_scores) - 1)
        cap = 100 if anchor >= 90 else (89 if anchor >= 70 else (69 if anchor >= 40 else 39))
        final_score = min(cap, anchor + extra_count * 2)
    else:
        final_score = 15
        is_unsure = True
        reasons.append("NO_CLEAR_SYMPTOM_MATCH: marked unsure for human review")

    if is_unsure and "UNCERTAIN_PHRASING: marked for immediate human review" not in reasons:
        reasons.append("UNCERTAIN_PHRASING: marked for immediate human review")

    return UrgencyScoreResult(
        score=final_score,
        level=score_to_level(final_score),
        rule_score=final_score,
        reasons=reasons,
        matched_codes=matched_codes,
        negated_codes=negated_codes,
        red_flag_override=red_flag,
        is_unsure=is_unsure,
    )


@dataclass
class LLMAssessment:
    """Structured output from the optional LLM urgency and prank advisor."""

    suggested_score: int
    reasons: list[str] = field(default_factory=list)
    is_prank: bool = False
    prank_reason: str = ""
    is_unsure: bool = False


LLMAdvisorFn = Callable[[str], Awaitable[LLMAssessment]]


class GeminiUrgencyAdvisor:
    """Async Gemini client that assesses urgency and prank likelihood (raise-only)."""

    def __init__(
        self,
        api_key: str,
        model: str = "gemini-2.5-flash",
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=10.0)

    async def close(self) -> None:
        """Close the HTTP client if owned."""
        if self._owns_client:
            await self._client.aclose()

    async def assess(self, english_transcript: str) -> LLMAssessment:
        """Ask Gemini to assess emergency urgency (0-100) and prank signs."""
        if not self.api_key:
            raise RuntimeError("GEMINI_API_KEY is not configured")

        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model}:generateContent?key={self.api_key}"
        )
        prompt = (
            "You are an emergency medical dispatch triage assistant. "
            "Given the English call transcript below, return ONLY valid JSON with keys:\n"
            '{"suggested_score": <int 0-100>, "reasons": [<short strings>], '
            '"is_prank": <bool>, "prank_reason": <string>, "is_unsure": <bool>}.\n'
            "Scoring guide: 90-100 Critical (not breathing, unconscious, heavy bleeding, stroke), "
            "70-89 High (chest pain, breathing difficulty, serious accident), "
            "40-69 Medium (suspected fracture, high fever), 0-39 Low.\n"
            f"Transcript: {english_transcript}"
        )
        resp = await self._client.post(
            url,
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
            },
        )
        resp.raise_for_status()
        body = resp.json()
        raw_text = body["candidates"][0]["content"]["parts"][0]["text"]
        parsed = json.loads(raw_text)
        score = max(0, min(100, int(parsed.get("suggested_score", 0))))
        return LLMAssessment(
            suggested_score=score,
            reasons=[str(r) for r in parsed.get("reasons", [])],
            is_prank=bool(parsed.get("is_prank", False)),
            prank_reason=str(parsed.get("prank_reason", "")),
            is_unsure=bool(parsed.get("is_unsure", False)),
        )


def merge_rule_and_llm_score(
    rule_result: UrgencyScoreResult,
    llm_assessment: LLMAssessment | None = None,
    *,
    llm_error: str = "",
) -> UrgencyScoreResult:
    """Combine rule score with LLM assessment enforcing Safety Rule 3 (raise-only)."""
    if llm_error:
        reasons = list(rule_result.reasons)
        reasons.append(f"LLM_SCORING_FAILED: {llm_error} (routed to human review)")
        return UrgencyScoreResult(
            score=rule_result.score,
            level=rule_result.level,
            rule_score=rule_result.rule_score,
            llm_score=None,
            reasons=reasons,
            matched_codes=list(rule_result.matched_codes),
            negated_codes=list(rule_result.negated_codes),
            red_flag_override=rule_result.red_flag_override,
            is_unsure=True,
            llm_error=llm_error,
        )

    if llm_assessment is None:
        return rule_result

    reasons = list(rule_result.reasons)
    llm_score = max(0, min(100, int(llm_assessment.suggested_score)))
    if llm_score > rule_result.rule_score:
        final_score = llm_score
        reasons.append(
            f"LLM_RAISED_SCORE: {rule_result.rule_score} -> {llm_score} "
            f"({'; '.join(llm_assessment.reasons) or 'contextual severity'})"
        )
    else:
        final_score = rule_result.rule_score
        if llm_score < rule_result.rule_score:
            reasons.append(
                f"LLM_SUGGESTED_{llm_score}_IGNORED: rule score {rule_result.rule_score} preserved (Safety Rule 3)"
            )

    red_flag = rule_result.red_flag_override or final_score >= 70
    is_unsure = rule_result.is_unsure or llm_assessment.is_unsure

    return UrgencyScoreResult(
        score=final_score,
        level=score_to_level(final_score),
        rule_score=rule_result.rule_score,
        llm_score=llm_score,
        reasons=reasons,
        matched_codes=list(rule_result.matched_codes),
        negated_codes=list(rule_result.negated_codes),
        red_flag_override=red_flag,
        is_unsure=is_unsure,
    )
