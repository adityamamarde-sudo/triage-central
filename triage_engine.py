"""
SafeLine 112: Triage Engine Prototype
Implements the 7-layer emergency call triage pipeline based on keyword-rule safety floor logic.
"""

import time
import re
import uuid
import datetime

class SafeLineTriageEngine:
    def __init__(self):
        # Layer 4: Urgency Keyword Rules with Weights
        self.critical_keywords = {
            # Level 5 triggers (+2.5 to +3.0)
            "unconscious": 3.0, "behoshi": 3.0, "behosh": 3.0, "beshuddha": 3.0,
            "cardiac": 3.0, "heart attack": 3.0, "dil ka daura": 3.0, "chest pain": 2.5,
            "not breathing": 3.0, "saans band": 3.0, "saans nahi": 3.0, "saans ruk": 3.0, "breathless": 2.5, "choking": 3.0,
            "no pulse": 3.0, "pulse nahi hai": 3.0, "seizure": 2.5, "mirgi": 2.5, "fit ahe": 2.5,
            "coma": 3.0, "drowning": 3.0, "dub gaya": 3.0, "electrocution": 3.0, "current laga": 3.0,
            
            # Level 4 triggers (+1.5 to +2.0)
            "accident": 2.0, "collision": 2.0, "gadi palat gayi": 2.0, "dhakka": 1.5,
            "bleeding": 2.0, "bohot khun": 2.0, "rakth": 2.0, "arterial": 2.5, "head injury": 2.5,
            "fire": 2.5, "aag lag gayi": 2.5, "cylinder blast": 3.0, "explosion": 2.5,
            "fracture": 1.5, "haath tut gaya": 1.5, "haad modla": 1.5, "stab": 2.5, "chaku": 2.5,
            "poison": 2.5, "zeher": 2.5, "snake bite": 2.5, "saanp ne kata": 2.5,
            
            # Level 3 triggers (+0.8 to +1.2)
            "fever": 1.0, "bukhar": 1.0, "taap": 1.0, "high fever": 1.2,
            "vomiting": 0.8, "ulti": 0.8, "dizziness": 0.8, "chhakkar": 0.8,
            "abdominal pain": 1.0, "pet dard": 1.0, "pot dukhata": 1.0,
            "burn": 1.2, "jal gaya": 1.2, "asthma": 1.5, "saans lene me dikkat": 1.5,
            
            # Level 2 triggers (+0.5)
            "sprain": 0.5, "moch": 0.5, "minor cut": 0.5, "chhoti chot": 0.5,
            "body ache": 0.5, "badandard": 0.5, "headache": 0.5, "sar dard": 0.5,
            
            # Level 1 triggers (Non-emergency / administrative)
            "recharge": 0.0, "galat number": 0.0, "wrong number": 0.0, "enquiry": 0.0,
            "hospital time": 0.0, "movie": 0.0, "prank": 0.0
        }

        # Hardcoded Safety Floor Triggers: If present, urgency CANNOT be below 4.0
        self.safety_floor_keywords = [
            "unconscious", "behosh", "beshuddha", "cardiac", "heart attack", "dil ka daura",
            "not breathing", "saans band", "saans nahi", "saans ruk", "choking", "cylinder blast", "head injury",
            "arterial", "snake bite", "poison", "zeher", "no pulse"
        ]

        # Junk Phrases
        self.junk_phrases = [
            "recharge kardo", "recharge", "galat number", "wrong number", "balance nahi hai",
            "pizza", "koun bol raha hai", "prank", "gaali", "koi hai kya"
        ]

    # ------------------------------------------------------------------
    # LAYER 1: INTAKE & TELEMETRY
    # ------------------------------------------------------------------
    def layer1_intake(self, caller_phone, location_name, lat, lon,
                      location_provenance="CALLER_REPORTED", source="VOICE_SIMULATOR",
                      audio_reference=None, audio_seconds=12, is_silent=False):
        from core.states import mask_phone_number, LocationProvenance, IntakeSource

        call_id = f"112-{str(uuid.uuid4())[:8].upper()}"
        clean_phone = caller_phone or "+91-98" + str(uuid.uuid4().int)[:8]
        provenance = location_provenance if location_provenance in LocationProvenance.ALL else LocationProvenance.CALLER_REPORTED
        source_val = source if source in IntakeSource.ALL else IntakeSource.VOICE_SIMULATOR
        audio_ref = audio_reference or f"sim://audio/{call_id.lower()}.wav"

        return {
            "call_id": call_id,
            "caller_phone": clean_phone,
            "caller_number_masked": mask_phone_number(clean_phone),
            "location_name": location_name or "Emergency Hub, MH",
            "location_provenance": provenance,
            "source": source_val,
            "lat": lat or 18.5204,
            "lon": lon or 73.8567,
            "audio_reference": audio_ref,
            "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "arrival_time": time.time(),
            "audio_duration_seconds": audio_seconds,
            "is_silent": is_silent,
            "state": "INTAKE",
            "operator_id": None,
            "state_history": []
        }

    # ------------------------------------------------------------------
    # LAYER 2: JUNK & SILENCE FILTER
    # ------------------------------------------------------------------
    def layer2_junk_filter(self, call_data, transcript, silence_duration=0, repeat_prank_count=0):
        is_junk = False
        junk_reason = None

        text_lower = (transcript or "").lower()

        # Check silence
        if call_data.get("is_silent") or silence_duration >= 4.0:
            is_junk = True
            junk_reason = "SILENCE_DETECTED: Continuous silence > 4s with background ambient noise only"
        elif repeat_prank_count >= 3:
            is_junk = True
            junk_reason = f"REPEAT_PRANK_CALLER: Number has {repeat_prank_count} recorded prank calls"
        else:
            for phrase in self.junk_phrases:
                if phrase in text_lower:
                    is_junk = True
                    junk_reason = f"WRONG_NUMBER_PHRASE: Matched '{phrase}'"
                    break

        call_data["is_junk_flagged"] = is_junk
        call_data["junk_reason"] = junk_reason
        call_data["junk_action"] = "HELD_FOR_HUMAN_REVIEW" if is_junk else "PASSED"
        return is_junk, junk_reason

    # ------------------------------------------------------------------
    # LAYER 3: MULTILINGUAL INDIC SPEECH TO TEXT
    # ------------------------------------------------------------------
    def layer3_speech_to_text(self, transcript_input, simulated_noise_level=0.15):
        from services.transcription import MockTranscriptionProvider
        provider = MockTranscriptionProvider(simulated_noise_level=simulated_noise_level)
        res = provider.transcribe("sim://audio/call_stream.wav", raw_text_fallback=transcript_input)
        return {
            "normalized_transcript": res.transcript,
            "transcript_original": res.original_transcript,
            "word_count": res.word_count,
            "speech_confidence": res.speech_confidence,
            "language_detected": res.language_detected,
            "asr_provider": res.provider_name
        }

    def _is_negated(self, text: str, keyword: str):
        """
        Phase 3 Negation & Context Check:
        Detects whether an emergency symptom keyword is negated in context
        within +/- 3 words (e.g. 'accident nahi hua', 'not bleeding', 'no fracture').
        """
        negations = ["nahi", "nahin", "nako", "not", "no", "never", "koi nahi", "kuch nahi",
                     "without", "zero", "negative", "modla nahi", "jhalela nahi", "nahi ahe"]
        
        words = text.lower().split()
        kw_parts = keyword.lower().split()
        
        for i in range(len(words) - len(kw_parts) + 1):
            if words[i:i+len(kw_parts)] == kw_parts:
                start = max(0, i - 3)
                end = min(len(words), i + len(kw_parts) + 3)
                before_words = words[start:i]
                after_words = words[i+len(kw_parts):end]
                surrounding_str = " ".join(before_words + after_words)
                
                for neg in negations:
                    if neg in surrounding_str:
                        context_str = " ".join(words[start:end])
                        return True, context_str
        return False, ""

    # ------------------------------------------------------------------
    # LAYER 4: EXPLAINABLE URGENCY SCORER WITH NEGATION DETECTION
    # ------------------------------------------------------------------
    def layer4_urgency_scorer(self, text, is_junk=False):
        RULESET_VERSION = "v3.0.0-phase3"
        if is_junk:
            return {
                "urgency_score": 1.0,
                "urgency_level": "LEVEL 1 — NON-EMERGENCY",
                "reason_codes": ["[JUNK_SUSPECT: HELD FOR REVIEW]"],
                "safety_floor_triggered": False,
                "ruleset_version": RULESET_VERSION,
                "structured_extraction": {
                    "reported_indicators": [],
                    "negated_indicators": [],
                    "requires_human_review": True,
                    "explanation": "Flagged by Layer 2 screening filter as potential silence or prank."
                }
            }

        lower = text.lower()
        matched_tags = []
        reported_indicators = []
        negated_indicators = []
        score_accum = 1.0 # Baseline non-emergency

        for kw, weight in self.critical_keywords.items():
            if kw in lower:
                is_neg, snippet = self._is_negated(lower, kw)
                if is_neg:
                    negated_indicators.append(kw)
                    matched_tags.append(f"[NEGATED: {kw.upper()} (Context: '{snippet}')]")
                else:
                    reported_indicators.append(kw)
                    score_accum += weight
                    matched_tags.append(f"[{kw.upper()}: +{weight}]")

        # Safety floor check: Only active if un-negated
        safety_floor_active = False
        for sf_kw in self.safety_floor_keywords:
            if sf_kw in lower:
                is_neg, _ = self._is_negated(lower, sf_kw)
                if not is_neg:
                    safety_floor_active = True
                    matched_tags.append(f"[SAFETY_FLOOR_RULE: {sf_kw.upper()} >= Level 4]")
                    if score_accum < 4.0:
                        score_accum = 4.0
                    break

        # Cap score between 1.0 and 5.0
        final_score = min(5.0, max(1.0, score_accum))
        final_score = round(final_score, 1)

        # Categorize Level
        if final_score >= 4.5:
            level_str = "LEVEL 5 - CRITICAL"
        elif final_score >= 3.5:
            level_str = "LEVEL 4 - URGENT"
        elif final_score >= 2.5:
            level_str = "LEVEL 3 - MODERATE"
        elif final_score >= 1.5:
            level_str = "LEVEL 2 - LOW"
        else:
            level_str = "LEVEL 1 - NON-EMERGENCY"

        if not matched_tags:
            matched_tags.append("[NO_CRITICAL_SYMPTOMS_MATCHED: Standard Baseline]")

        return {
            "urgency_score": final_score,
            "urgency_level": level_str,
            "reason_codes": matched_tags,
            "safety_floor_triggered": safety_floor_active,
            "ruleset_version": RULESET_VERSION,
            "structured_extraction": {
                "reported_indicators": reported_indicators,
                "negated_indicators": negated_indicators,
                "requires_human_review": safety_floor_active or (final_score >= 4.0),
                "explanation": f"Caller-reported facts analyzed under ruleset {RULESET_VERSION}. Advisory recommendation for operator."
            }
        }

    # ------------------------------------------------------------------
    # LAYER 5: CONFIDENCE CHECK & AMBIGUITY GUARDRAIL
    # ------------------------------------------------------------------
    def layer5_confidence_check(self, asr_result, urgency_result):
        word_count = asr_result["word_count"]
        speech_conf = asr_result["speech_confidence"]
        
        needs_review = False
        reasons = []

        if word_count < 3:
            needs_review = True
            reasons.append("SHORT_TRANSCRIPT: < 3 words spoken")
        if speech_conf < 0.65:
            needs_review = True
            reasons.append(f"LOW_ACOUSTIC_CONFIDENCE: {speech_conf} < 0.65 threshold")
        
        # DOUBT GOES UP, NOT DOWN!
        # If doubt is raised and score is low, do not leave it low
        if needs_review and urgency_result["urgency_score"] <= 2.5:
            urgency_result["urgency_score"] = max(urgency_result["urgency_score"], 3.5)
            urgency_result["urgency_level"] = "FLAGGED — NEEDS HUMAN REVIEW"
            urgency_result["reason_codes"].append("[DOUBT_GOES_UP: Escalated to Level 3.5+ for Operator Check]")

        return {
            "needs_human_review": needs_review,
            "confidence_reasons": reasons,
            "final_confidence": speech_conf
        }

    # ------------------------------------------------------------------
    # LAYER 6: DYNAMIC DISPATCH PRIORITY QUEUE RANKING (PHASE 4)
    # ------------------------------------------------------------------
    def layer6_calculate_priority_rank(self, call_data):
        from core.queue_manager import calculate_call_metrics
        return calculate_call_metrics(call_data)

    # ------------------------------------------------------------------
    # FULL 7-LAYER PIPELINE EXECUTION
    # ------------------------------------------------------------------
    def process_call(self, caller_phone, location_name, lat, lon, transcript,
                     location_provenance="CALLER_REPORTED", source="VOICE_SIMULATOR",
                     audio_reference=None, is_silent=False, silence_seconds=0, repeat_prank_count=0):
        # Step 1: Intake
        call = self.layer1_intake(caller_phone, location_name, lat, lon,
                                  location_provenance=location_provenance,
                                  source=source, audio_reference=audio_reference,
                                  is_silent=is_silent)
        
        # Step 2: Junk Filter
        is_junk, junk_reason = self.layer2_junk_filter(call, transcript, silence_seconds, repeat_prank_count)
        
        # Step 3: Indic Speech to Text
        asr = self.layer3_speech_to_text(transcript)
        call.update(asr)

        # Step 4: Urgency Scorer
        urgency = self.layer4_urgency_scorer(transcript, is_junk=is_junk)
        call.update(urgency)

        # Step 5: Confidence Check
        conf = self.layer5_confidence_check(asr, urgency)
        call.update(urgency)
        call.update(conf)

        # Step 6: Initial Queue Score
        rank_score, wait_sec = self.layer6_calculate_priority_rank(call)
        call["rank_score"] = rank_score
        call["wait_seconds"] = wait_sec

        # Step 7: Initial State
        if is_junk:
            call["state"] = "HELD_FOR_REVIEW"
        elif call.get("needs_human_review"):
            call["state"] = "NEEDS_HUMAN_REVIEW"
        else:
            call["state"] = "TRIAGED"

        return call
