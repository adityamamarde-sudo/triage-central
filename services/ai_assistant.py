"""
TriageCentral: Phase 5 Hybrid AI Assistant & Conversation Protocol Engine
Manages controlled interactive emergency dialogues:
- Discloses AI identity clearly at the start of any conversation
- Administers approved structured emergency triage protocol questions
- Detects immediate escalation triggers (critical symptoms, caller requesting human, low confidence, component error)
- Never delays escalation to finish asking protocol questions
- Compiles structured Handover Packages for seamless dispatcher takeover
- Adheres strictly to the safety invariant: AI cannot close, downgrade, or dispatch
"""

import re
import json
import time
from typing import Dict, List, Optional, Tuple
from datetime import datetime, timezone

from core.config import settings
from core.logger import get_logger
from core.states import HandoverReason, HandlingMode, HandoverStatus

logger = get_logger("ai_assistant")

# Standard Approved Protocol Questions (Section 5 Tasks 1 & 5)
PROTOCOL_QUESTIONS = [
    {
        "step": 1,
        "key": "incident_type",
        "question": "What is the emergency? Please describe what happened.",
        "indic_hi": "Emergency kya hai? Kya hua hai batayein.",
        "indic_mr": "Emergency kay ahe? Kay ghadla ahe te sanga."
    },
    {
        "step": 2,
        "key": "location",
        "question": "Where is the emergency located? Give your landmark, road, or area.",
        "indic_hi": "Yeh ghatna kahan hui hai? Landmark ya rasta batayein.",
        "indic_mr": "He kothun bolat ahat? Landmark kiwa rasta sanga."
    },
    {
        "step": 3,
        "key": "people_affected",
        "question": "How many people are hurt, unconscious, or bleeding?",
        "indic_hi": "Kitne log ghayal, behosh, ya zakhmi hain?",
        "indic_mr": "Kiti lok jakhmi, behosh, kiwa unconscious ahet?"
    },
    {
        "step": 4,
        "key": "safety_posture",
        "question": "Are you and the patient currently safe from immediate hazards like fire or moving traffic?",
        "indic_hi": "Kya aap aur mareez aag ya traffic ke khatre se surakshit jagah par hain?",
        "indic_mr": "Aapan aani patient aag kiwa traffic pasun safe ahat ka?"
    }
]

# Caller requesting human triggers
HUMAN_REQUEST_PATTERNS = [
    r"\b(operator|human|person|agent|real person|human being)\b",
    r"\b(baat karao|transfer|connect me|insan|manushya)\b",
    r"\b(talk to (someone|operator|human|agent))\b",
    r"\b(leave ai|stop robot|real operator)\b"
]

# Immediate critical danger keywords that trigger instant handover without waiting
CRITICAL_DANGER_KEYWORDS = [
    "unconscious", "behosh", "not breathing", "saans nahi", "chest pain", "heart attack",
    "severe bleeding", "khoon bah raha", "cylinder blast", "head injury", "arterial",
    "multiple casualties", "trapped", "stroke", "collapsed", "cardiac arrest"
]


class AIAssistantSession:
    """Manages an individual call's interactive AI assistant dialogue and state."""

    def __init__(self, call_id: str, caller_phone: str, received_on_phone: str = "112",
                 language: str = "en-IN"):
        self.call_id = call_id
        self.caller_phone = caller_phone
        self.received_on_phone = received_on_phone
        self.language = language
        self.handling_mode = HandlingMode.AI_FIRST
        self.current_step = 1
        self.dialog_turns: List[Dict] = []
        self.extracted_fields: Dict = {
            "incident_type": "",
            "location": "",
            "people_affected": "",
            "safety_posture": "",
            "danger_indicators": []
        }
        self.handover_required = False
        self.handover_reason = None
        self.handover_details = ""
        self.created_at = time.time()

    def get_greeting(self) -> str:
        """
        Returns mandatory AI identity disclosure greeting.
        Section 5 Acceptance: 'AI-first demo identifies itself as AI'.
        """
        disclosure = getattr(settings, "AI_ASSISTANT_DISCLOSURE",
                             "I am an automated emergency intake assistant. I am collecting your details for immediate dispatch.")
        first_q = PROTOCOL_QUESTIONS[0]["question"]
        return f"{disclosure} {first_q}"

    def check_immediate_handover(self, caller_text: str, confidence: float = 1.0) -> Tuple[bool, Optional[str], str]:
        """
        Evaluates whether the caller input mandates immediate human handover.
        Triggers:
        1. Caller explicitly requests a human operator.
        2. Critical clinical indicators detected -> handover immediately without waiting.
        3. Low acoustic confidence or gasping / unparseable audio.
        """
        text_lower = caller_text.lower().strip()

        # 1. Caller requested human
        for pat in HUMAN_REQUEST_PATTERNS:
            if re.search(pat, text_lower):
                return True, HandoverReason.CALLER_REQUEST, "Caller explicitly asked to speak with a human operator."

        # 2. Critical acute symptom detected -> immediate escalation
        for kw in CRITICAL_DANGER_KEYWORDS:
            if kw in text_lower:
                return True, HandoverReason.CRITICAL_INDICATOR, f"Critical life-safety indicator detected: '{kw}'. Handing over to dispatcher immediately."

        # 3. Acoustic uncertainty / gasping / low confidence
        words = text_lower.split()
        if confidence < 0.65 or (len(words) < 3 and any(w in text_lower for w in ["help", "madat", "saans", "pain"])):
            return True, HandoverReason.LOW_CONFIDENCE, f"Acoustic confidence ({confidence:.2f}) or speech brevity requires human dispatcher review (Doubt goes UP)."

        return False, None, ""

    def process_turn(self, caller_speech: str, speech_confidence: float = 0.95) -> Dict:
        """
        Processes a single conversational turn from the caller:
        - Logs the turn
        - Extracts structured fields
        - Checks for immediate handover triggers
        - Produces the next AI response or triggers instant handover
        """
        turn_idx = len(self.dialog_turns) + 1
        ts_str = datetime.now(timezone.utc).strftime("%H:%M:%S")

        # Record caller turn
        caller_turn = {
            "turn": turn_idx,
            "speaker": "CALLER",
            "text": caller_speech,
            "confidence": speech_confidence,
            "timestamp": ts_str
        }
        self.dialog_turns.append(caller_turn)

        # Check for immediate handover
        must_handover, reason, details = self.check_immediate_handover(caller_speech, speech_confidence)

        # Update structured extraction
        self._extract_fields_from_turn(caller_speech)

        if must_handover:
            self.handover_required = True
            self.handover_reason = reason
            self.handover_details = details
            
            ai_reply = "I am transferring you to a human emergency dispatcher right now. Please stay on the line, our operator is receiving your details."
            self.dialog_turns.append({
                "turn": turn_idx + 1,
                "speaker": "AI_ASSISTANT",
                "text": ai_reply,
                "is_handover_announcement": True,
                "timestamp": datetime.now(timezone.utc).strftime("%H:%M:%S")
            })

            return {
                "handover_required": True,
                "handover_reason": reason,
                "handover_details": details,
                "ai_reply": ai_reply,
                "extracted_fields": self.extracted_fields,
                "dialog_turns": self.dialog_turns,
                "current_step": self.current_step,
                "handover_package": self.generate_handover_package()
            }

        # Otherwise advance to next protocol question
        self.current_step += 1
        if self.current_step <= len(PROTOCOL_QUESTIONS):
            q_info = PROTOCOL_QUESTIONS[self.current_step - 1]
            ai_reply = q_info["question"]
            completed = False
        else:
            # Protocol complete -> transfer to human for final verification and dispatch
            self.handover_required = True
            self.handover_reason = HandoverReason.PROTOCOL_COMPLETED
            self.handover_details = "All emergency protocol questions gathered. Ready for dispatcher review and unit dispatch."
            ai_reply = "Thank you. I have recorded all details and am connecting you directly with the dispatch supervisor."
            completed = True

        self.dialog_turns.append({
            "turn": turn_idx + 1,
            "speaker": "AI_ASSISTANT",
            "text": ai_reply,
            "is_handover_announcement": completed,
            "timestamp": datetime.now(timezone.utc).strftime("%H:%M:%S")
        })

        res = {
            "handover_required": self.handover_required,
            "handover_reason": self.handover_reason,
            "handover_details": self.handover_details,
            "ai_reply": ai_reply,
            "extracted_fields": self.extracted_fields,
            "dialog_turns": self.dialog_turns,
            "current_step": self.current_step,
            "protocol_completed": completed
        }

        if self.handover_required:
            res["handover_package"] = self.generate_handover_package()

        return res

    def _extract_fields_from_turn(self, text: str):
        """Extracts symptoms, location, and casualties incrementally from speech."""
        text_lower = text.lower()
        
        # Danger indicators
        for kw in ["accident", "collision", "unconscious", "behosh", "bleeding", "fire",
                   "chest pain", "heart attack", "cylinder blast", "fracture", "choking"]:
            if kw in text_lower and kw not in self.extracted_fields["danger_indicators"]:
                self.extracted_fields["danger_indicators"].append(kw)

        # Step-based extraction
        if self.current_step == 1:
            if not self.extracted_fields["incident_type"]:
                self.extracted_fields["incident_type"] = text.strip()
        elif self.current_step == 2:
            if not self.extracted_fields["location"]:
                self.extracted_fields["location"] = text.strip()
        elif self.current_step == 3:
            # Extract casualty numbers
            num_match = re.search(r"\b(\d+|two|three|four|five|one|do|teen|char|ek)\b", text_lower)
            if num_match:
                self.extracted_fields["people_affected"] = num_match.group(0)
            else:
                self.extracted_fields["people_affected"] = text.strip()
        elif self.current_step == 4:
            self.extracted_fields["safety_posture"] = text.strip()

    def generate_handover_package(self) -> Dict:
        """
        Compiles the complete context package for the human dispatcher.
        Contains turn-by-turn dialogue, extracted fields, handover trigger, and audio reference.
        """
        full_transcript = " | ".join(
            f"{t['speaker']}: {t['text']}" for t in self.dialog_turns
        )
        return {
            "call_id": self.call_id,
            "caller_phone": self.caller_phone,
            "received_on_phone": self.received_on_phone,
            "handling_mode": self.handling_mode,
            "handover_status": HandoverStatus.PENDING_HANDOVER,
            "handover_reason": self.handover_reason or HandoverReason.OPERATOR_TRIGGERED,
            "handover_details": self.handover_details or "Interactive AI session transitioned to human operator.",
            "handover_timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "extracted_fields": self.extracted_fields,
            "total_turns": len(self.dialog_turns),
            "full_transcript": full_transcript,
            "dialog_turns": self.dialog_turns,
            "safety_reminder": "HUMAN DISPATCH REQUIRED: The AI cannot close, downgrade, or dispatch units autonomously."
        }

