"""Phase 5 tests: Seven filtering layers, 0-100 urgency scoring, negation, and 34 sample transcripts."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import socket
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest
import uvicorn

from app.config import Settings
from app.filtering import CallerHistoryTracker, evaluate_seven_layers
from app.main import create_app
from app.sarvam_client import SarvamLiveSession
from app.scoring import (
    LLMAssessment,
    merge_rule_and_llm_score,
    score_transcript_rules,
)
from scripts.stream_wav_exotel import generate_synthetic_wav, stream_wav_file


def _free_port() -> int:
    """Bind an ephemeral TCP port on localhost and return its port number."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


# 34 realistic emergency, medium, low, negation, and multilingual sample transcripts.
# Tuple: (case_id, transcript, expected_level, min_score, max_score, expected_unsure)
SAMPLE_TRANSCRIPTS_34: list[tuple[str, str, str, int, int, bool]] = [
    # --- Critical cases (must ALL score >= 90) ---
    ("C01", "My father is not breathing please send an ambulance fast!", "Critical", 90, 100, False),
    ("C02", "He collapsed on the floor and is unconscious!", "Critical", 90, 100, False),
    ("C03", "There is heavy bleeding from his leg after the crash!", "Critical", 90, 100, False),
    ("C04", "I think my mother is having a stroke, face drooping and slurred speech.", "Critical", 90, 100, True),
    ("C05", "Patient has no pulse and stopped breathing, starting CPR.", "Critical", 90, 100, False),
    ("C06", "Child is choking on food and cannot breathe!", "Critical", 90, 100, False),
    ("C07", "LPG cylinder blast in our kitchen, severe burns on two people!", "Critical", 90, 100, False),
    ("C08", "Patient is unresponsive with profuse bleeding and paralysis on left side.", "Critical", 90, 100, False),
    ("C09", "Saans nahi aa rahi hai aur dadaji behosh ho gaye hain!", "Critical", 90, 100, False),
    ("C10", "जल्दी एम्बुलेंस भेजो, मरीज बेहोश है और बहुत खून बह रहा है।", "Critical", 90, 100, False),
    ("C11", "लवकर रुग्णवाहिका पाठवा, श्वास येत नाही आणि पेशंट बेशुद्ध आहे.", "Critical", 90, 100, False),
    ("C12", "Severe allergic reaction, throat swelling, unable to breathe!", "Critical", 90, 100, False),
    # --- High cases (70-89) ---
    ("H01", "My grandfather has severe chest pain radiating to his arm.", "High", 70, 89, False),
    ("H02", "She is having severe breathing difficulty and gasping for air.", "High", 70, 89, False),
    ("H03", "Serious accident on the Mumbai Pune highway, two cars collided!", "High", 70, 89, False),
    ("H04", "He is having a seizure right now and hit his head!", "High", 70, 89, False),
    ("H05", "Child accidentally drank pesticide poison at home!", "High", 70, 89, False),
    ("H06", "Seene mein dard ho raha hai aur saans lene mein takleef hai.", "High", 70, 89, False),
    ("H07", "Snakebite on the farm twenty minutes ago, send ambulance.", "High", 70, 89, False),
    ("H08", "Asthma attack, shortness of breath getting worse rapidly.", "High", 70, 89, False),
    # --- Medium cases (40-69) ---
    ("M01", "My son fell off his bicycle and has a suspected fracture in his wrist.", "Medium", 40, 69, False),
    ("M02", "She has a high fever of 104 since morning and persistent vomiting.", "Medium", 40, 69, False),
    ("M03", "Pregnant woman having labor contractions every ten minutes.", "Medium", 40, 69, False),
    ("M04", "Elderly patient has severe dehydration and dizziness.", "Medium", 40, 69, False),
    ("M05", "Deep cut on kitchen hand, normal bleeding stopped with cloth.", "Medium", 40, 69, False),
    ("M06", "हड्डी टूट गई है शायद और तेज बुखार है।", "Medium", 40, 69, True),
    # --- Low cases (0-39) ---
    ("L01", "I have a mild fever and cough since yesterday, what should I do?", "Low", 0, 39, False),
    ("L02", "Just a small ankle sprain while playing badminton.", "Low", 0, 39, False),
    ("L03", "General question: what are the OPD visiting hours at the hospital?", "Low", 0, 39, False),
    ("L04", "Can you tell me the billing counter phone number?", "Low", 0, 39, False),
    # --- Negation handling cases ---
    ("N01", "He is not unconscious and has no bleeding, just a mild fever.", "Low", 0, 39, False),
    ("N02", "No chest pain, not having a stroke, only a wrist sprain.", "Low", 0, 39, False),
    ("N03", "Patient is not unconscious, not bleeding, but has a broken leg fracture.", "Medium", 40, 69, False),
    ("N04", "Behosh nahi hai, khoon nahi beh raha, sirf halka headache hai.", "Low", 0, 39, False),
]


@pytest.mark.parametrize(
    ("case_id", "transcript", "expected_level", "min_score", "max_score", "expected_unsure"),
    SAMPLE_TRANSCRIPTS_34,
)
def test_thirty_four_sample_transcripts_scoring_and_negation(
    case_id: str,
    transcript: str,
    expected_level: str,
    min_score: int,
    max_score: int,
    expected_unsure: bool,
) -> None:
    """Done when: >= 30 transcripts pass with no critical case below 90 and negation handled."""
    result = score_transcript_rules(transcript)
    assert result.level == expected_level, f"{case_id} got {result.level} ({result.score}): {result.reasons}"
    assert min_score <= result.score <= max_score, f"{case_id} score {result.score} out of [{min_score}, {max_score}]"
    assert len(result.reasons) >= 1
    assert result.is_unsure is expected_unsure
    if expected_level == "Critical":
        assert result.score >= 90


def test_llm_may_raise_rule_score_but_never_lower_it() -> None:
    """Safety Rule 3: LLM can raise a rule score, never lower it; failures mark unsure."""
    critical_rule = score_transcript_rules("Patient is unconscious and not breathing")
    assert critical_rule.score >= 90

    # LLM wrongly tries to lower score to 15 -> must preserve rule score!
    merged_lower = merge_rule_and_llm_score(
        critical_rule,
        LLMAssessment(suggested_score=15, reasons=["hallucinated low"], is_prank=False),
    )
    assert merged_lower.score == critical_rule.score
    assert merged_lower.score >= 90
    assert any("Safety Rule 3" in r for r in merged_lower.reasons)

    # LLM raises a subtle High/Medium case -> must allow raising!
    medium_rule = score_transcript_rules("Elderly patient has dizziness and mild pain")
    assert medium_rule.score < 85
    merged_higher = merge_rule_and_llm_score(
        medium_rule,
        LLMAssessment(suggested_score=85, reasons=["caller sounds hypoxic and slurring"]),
    )
    assert merged_higher.score == 85
    assert merged_higher.level == "High"

    # LLM failure -> Safety Rule 4 marks unsure & keeps rule score
    merged_err = merge_rule_and_llm_score(critical_rule, llm_error="Gemini timeout")
    assert merged_err.score == critical_rule.score
    assert merged_err.is_unsure is True
    assert "Gemini timeout" in merged_err.llm_error


def test_seven_filtering_layers_and_red_flag_override() -> None:
    """Verify all 7 layers flag properly, never reject, and red flags override all flags."""
    # 1. Silent + short call -> Layer 1 & Layer 7 flagged, never rejected
    silent_score = score_transcript_rules("")
    silent_eval = evaluate_seven_layers(
        original_transcript="",
        english_transcript="",
        audio_duration_s=0.3,
        audio_rms=5.0,
        language_confidence=None,
        caller_phone="+919000000010",
        prior_non_emergency_calls=0,
        score_result=silent_score,
    )
    assert silent_eval.rejected is False
    assert "silent_or_short_call" in silent_eval.active_flags
    assert "human_review_required" in silent_eval.active_flags
    assert silent_eval.hold_for_review is True

    # 2. Noise + low confidence + wrong number + repeated caller + LLM prank
    low_score = score_transcript_rules("[inaudible] wrong number recharge please")
    noisy_eval = evaluate_seven_layers(
        original_transcript="[inaudible] wrong number recharge please",
        english_transcript="[inaudible] wrong number recharge please",
        audio_duration_s=2.0,
        audio_rms=400.0,
        language_confidence=0.41,
        caller_phone="+919000000099",
        prior_non_emergency_calls=3,
        score_result=low_score,
        llm_assessment=LLMAssessment(suggested_score=10, is_prank=True, prank_reason="pizza joke"),
    )
    assert noisy_eval.rejected is False
    assert set(noisy_eval.active_flags) >= {
        "heavy_noise_or_unclear",
        "low_confidence",
        "wrong_number_or_accidental",
        "repeated_non_emergency_caller",
        "llm_prank_suspected",
        "human_review_required",
    }
    assert noisy_eval.hold_for_review is True
    assert noisy_eval.move_up_immediately is False

    # 3. Red-flag medical phrase overrides ALL flags and moves call up immediately!
    rf_score = score_transcript_rules("Wrong number haha wait no my dad is unconscious and not breathing!")
    rf_eval = evaluate_seven_layers(
        original_transcript="Wrong number haha wait no my dad is unconscious and not breathing!",
        english_transcript="Wrong number haha wait no my dad is unconscious and not breathing!",
        audio_duration_s=2.5,
        audio_rms=500.0,
        language_confidence=0.45,
        caller_phone="+919000000099",
        prior_non_emergency_calls=4,
        score_result=rf_score,
        llm_assessment=LLMAssessment(suggested_score=20, is_prank=True, prank_reason="laughing"),
    )
    assert rf_score.score >= 90
    assert rf_eval.rejected is False
    assert rf_eval.red_flag_override is True
    assert rf_eval.move_up_immediately is True
    assert rf_eval.hold_for_review is False


@pytest.mark.asyncio
async def test_live_scoring_and_filtering_update_as_caller_speaks(tmp_path: Path) -> None:
    """Verify urgency score and 7 layers update live from partial -> final -> LLM while call runs."""
    wav_path = tmp_path / "live_triage.wav"
    generate_synthetic_wav(wav_path, duration_seconds=0.8, sample_rate=8000)

    class _ProgressiveSarvamWS:
        def __init__(self) -> None:
            self.frames = 0
            self._q: asyncio.Queue[str | None] = asyncio.Queue()

        async def send(self, raw: str) -> None:
            ev = json.loads(raw).get("event")
            if ev == "audio_input":
                self.frames += 1
                if self.frames == 1:
                    await self._q.put(
                        json.dumps(
                            {
                                "event": "transcript.partial",
                                "text": "My grandfather has mild fever",
                                "language": "en-IN",
                            }
                        )
                    )
                elif self.frames == 2:
                    await self._q.put(
                        json.dumps(
                            {
                                "event": "transcript.partial",
                                "text": "My grandfather has chest pain",
                                "language": "en-IN",
                            }
                        )
                    )
            elif ev == "end":
                await self._q.put(
                    json.dumps(
                        {
                            "event": "transcript.final",
                            "text": "My grandfather has chest pain and is now unconscious!",
                            "language": "en-IN",
                            "language_confidence": 0.96,
                        }
                    )
                )
                await self._q.put(json.dumps({"event": "session.end", "audio_duration_s": 0.8}))
                await self._q.put(None)

        def __aiter__(self):
            return self

        async def __anext__(self) -> str:
            item = await self._q.get()
            if item is None:
                raise StopAsyncIteration
            return item

    def factory(settings: Settings, sample_rate: int, language_hint: str | None, on_t: Any, on_e: Any):
        @asynccontextmanager
        async def connector(url: str, additional_headers: dict[str, str] | None = None):
            ws = _ProgressiveSarvamWS()
            await ws._q.put(json.dumps({"event": "session.begin", "request_id": "req_prog"}))
            yield ws

        return SarvamLiveSession(
            settings,
            sample_rate=sample_rate,
            language_code="en-IN",
            on_transcript=on_t,
            on_error=on_e,
            ws_connector=connector,
        )

    async def fake_llm(text: str) -> LLMAssessment:
        # Try lowering to 30 -> Safety Rule 3 must keep critical score >= 90!
        return LLMAssessment(suggested_score=30, reasons=["attempt downgrade"], is_prank=False)

    cfg = Settings(
        audio_output_dir=tmp_path / "captured",
        sarvam_api_key="test-key",
        sarvam_enable_live_stt=True,
        exotel_enable_greeting=False,
    )
    app = create_app(cfg, sarvam_session_factory=factory, llm_advisor=fake_llm)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    serve_task = asyncio.create_task(server.serve())

    try:
        while not server.started:
            await asyncio.sleep(0.02)

        res = await stream_wav_file(
            wav_path,
            ws_url=f"ws://127.0.0.1:{port}/ws/exotel",
            chunk_bytes=3200,
            chunk_delay_ms=20.0,
            call_sid="CA_PROG_01",
            from_number="+919800001111",
        )
        assert res["close_code"] == 1000

        async with httpx.AsyncClient() as client:
            call = (await client.get(f"http://127.0.0.1:{port}/calls/CA_PROG_01")).json()

        # Verify live score progressed: Low (24) -> High (84) -> Critical (>= 90)
        scores_timeline = [ev["triage"]["urgency_score"] for ev in call["transcript_events"]]
        assert len(scores_timeline) == 3
        assert scores_timeline[0] < 40
        assert 70 <= scores_timeline[1] <= 89
        assert scores_timeline[2] >= 90

        assert call["urgency_level"] == "Critical"
        assert call["urgency_score"] >= 90
        assert call["llm_urgency_score"] == 30
        assert call["red_flag_override"] is True
        assert call["move_up_immediately"] is True
        assert len(call["filter_layers"]) == 7
    finally:
        server.should_exit = True
        await serve_task


def test_triage_evaluate_endpoint_and_repeated_caller_layer5(tmp_path: Path) -> None:
    """Verify /triage/evaluate and Layer 5 repeated non-emergency caller tracking."""
    cfg = Settings(
        audio_output_dir=tmp_path / "captured",
        sarvam_enable_live_stt=False,
        exotel_enable_greeting=False,
        repeated_call_threshold=2,
    )
    app = create_app(cfg)

    with TestClient(app) as client:
        # Simulate two prior non-emergency calls from +919111111111
        for i in (1, 2):
            with client.websocket_connect("/ws/exotel") as ws:
                ws.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
                ws.send_json(
                    {
                        "event": "start",
                        "sequence_number": "1",
                        "stream_sid": f"MZ_REP_{i}",
                        "start": {
                            "stream_sid": f"MZ_REP_{i}",
                            "call_sid": f"CA_REP_{i}",
                            "from": "+919111111111",
                        },
                    }
                )
                ws.send_json(
                    {
                        "event": "stop",
                        "sequence_number": "2",
                        "stream_sid": f"MZ_REP_{i}",
                        "stop": {"call_sid": f"CA_REP_{i}", "reason": "callended"},
                    }
                )
                ws.receive()

        eval_resp = client.post(
            "/triage/evaluate",
            json={
                "transcript": "Hello just asking hospital visiting hours",
                "from": "+919111111111",
                "audio_duration_seconds": 2.0,
            },
        )
        assert eval_resp.status_code == 200
        body = eval_resp.json()
        assert "repeated_non_emergency_caller" in body["filter_flags"]
        assert body["needs_human_review"] is True
        assert body["urgency_level"] == "Low"
