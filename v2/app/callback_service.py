"""Phase 10: AI voice callback policy, fixed non-diagnostic scripts, Sarvam TTS, and Exotel outbound API."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import io
import logging
import re
import struct
import time
from typing import Any, Awaitable, Callable
import uuid
import wave

import httpx

_REAL_HTTPX_ASYNC_CLIENT = httpx.AsyncClient
_TTS_PCM_CACHE: dict[tuple[str, str, str, int, str, str], tuple[float, bytes]] = {}
_TTS_CACHE_TTL_SECONDS = 900.0
_TTS_CACHE_MAX_ENTRIES = 160
_LOOP_TTS_CLIENTS: dict[int, httpx.AsyncClient] = {}
_EXOTEL_USERS_CACHE: dict[tuple[str, str], tuple[float, list[dict[str, Any]]]] = {}
_EXOTEL_USERS_CACHE_TTL = 30.0

from app.config import Settings
from app.greeting import generate_chime_pcm
from app.scoring import score_transcript_rules

logger = logging.getLogger("triage_central.callback")

CALLBACK_SCRIPT_TEMPLATES: dict[str, dict[str, str]] = {
    "en-IN": {
        "arrival_followup": (
            "This is Triage Central calling about your ambulance dispatch, status {status}. "
            "Has the ambulance arrived? Press 1 if it has arrived and you are okay, "
            "press 2 if it has not arrived or you need more help, or press 0 to speak to a human."
        ),
        "level_1": (
            "This is Triage Central emergency helpline. Your request is priority level 1, status {status}. "
            "Estimated arrival is {eta}. Our dispatcher is confirming your ambulance now. "
            "If the patient gets worse or you need a human, press 0 anytime."
        ),
        "level_2": (
            "This is Triage Central. Your ambulance request is priority level 2, status {status}. "
            "Estimated arrival is {eta}. Your dispatch is proceeding. "
            "If you arranged other transport, press 2 and a dispatcher will confirm before cancelling. Press 0 for a human."
        ),
        "level_3_4": (
            "This is Triage Central update for your request, status {status}. "
            "Ambulances free now: {free_count}. Estimated arrival is {eta}. "
            "Press 1 to confirm our ambulance, press 2 if you have your own transport, or press 0 to speak to a human."
        ),
        "wrong_key": "Invalid key pressed. Your request remains active. Press 1 to confirm, 2 for own transport, or 0 for a human.",
        "transfer": "Connecting you to a human emergency dispatcher now. Please stay on the line.",
        "hold_for_human": "Connecting you directly to our control room dispatcher. Please stay on the line.",
        "confirmed_1": "Confirmed. Your ambulance request is active.",
        "own_transport_2": "Noted own transport. A dispatcher will review before cancelling.",
        "arrived_ok_1": "Thank you for confirming ambulance arrival.",
        "unclear_retry": "Sorry, I did not understand that. Press 1 to request the ambulance, 2 for own transport, or 0 for a human.",
    },
    "hi-IN": {
        "arrival_followup": (
            "यह ट्राइएज सेंट्रल है, आपकी एम्बुलेंस स्थिति {status} है। "
            "क्या एम्बुलेंस पहुंच गई है? पहुंचने और ठीक होने पर 1 दबाएं, "
            "मदद या देरी के लिए 2 दबाएं, या मानव अधिकारी से बात करने के लिए 0 दबाएं।"
        ),
        "level_1": (
            "यह ट्राइएज सेंट्रल आपातकालीन सेवा है। आपकी स्थिति {status} है और अनुमानित समय {eta} है। "
            "डिस्पैचर तुरंत एम्बुलेंस की पुष्टि कर रहा है। किसी भी समय मदद के लिए 0 दबाएं।"
        ),
        "level_2": (
            "यह ट्राइएज सेंट्रल है। स्थिति {status}, अनुमानित समय {eta}। एम्बुलेंस प्रक्रिया में है। "
            "अन्य वाहन होने पर 2 दबाएं, या मानव अधिकारी के लिए 0 दबाएं।"
        ),
        "level_3_4": (
            "यह ट्राइएज सेंट्रल है। स्थिति {status}, उपलब्ध एम्बुलेंस {free_count}, अनुमानित समय {eta}। "
            "एम्बुलेंस के लिए 1 दबाएं, अपने वाहन के लिए 2 दबाएं, या मानव अधिकारी से बात करने के लिए 0 दबाएं।"
        ),
        "wrong_key": "गलत बटन दबाया गया। आपका अनुरोध सक्रिय है। पुष्टि के लिए 1, अपने वाहन के लिए 2, या 0 दबाएं।",
        "transfer": "आपको अभी मानव डिस्पैचर से जोड़ा जा रहा है। कृपया लाइन पर बने रहें।",
        "hold_for_human": "आपको अभी हमारे कंट्रोल रूम डिस्पैचर से जोड़ा जा रहा है। कृपया लाइन पर बने रहें।",
        "confirmed_1": "पुष्टि हो गई। आपकी एम्बुलेंस अनुरोध सक्रिय है।",
        "own_transport_2": "स्वयं के वाहन की सूचना दर्ज कर ली गई है। डिस्पैचर पुष्टि करेंगे।",
        "arrived_ok_1": "एम्बुलेंस पहुंचने की पुष्टि के लिए धन्यवाद।",
        "unclear_retry": "क्षमा करें, समझ नहीं आया। एम्बुलेंस के लिए 1, अपने वाहन के लिए 2, या मानव मदद के लिए 0 दबाएं।",
    },
    "mr-IN": {
        "arrival_followup": (
            "हा ट्रायएज सेंट्रल कॉल आहे, रुग्णवाहिका स्थिती {status} आहे. "
            "रुग्णवाहिका पोहोचली का? पोहोचली असल्यास 1 दाबा, मदतीसाठी 2 दाबा, किंवा मानवी अधिकाऱ्यासाठी 0 दाबा."
        ),
        "level_1": (
            "ट्रायएज सेंट्रल आपत्कालीन सेवा. स्थिती {status}, अंदाजे वेळ {eta}. "
            "डिस्पॅचर रुग्णवाहिका निश्चित करत आहे. मदतीसाठी कधीही 0 दाबा."
        ),
        "level_2": (
            "ट्रायएज सेंट्रल अपडेट. स्थिती {status}, अंदाजे वेळ {eta}. "
            "दुसऱ्या वाहनासाठी 2 दाबा किंवा मानवी डिस्पॅचरसाठी 0 दाबा."
        ),
        "level_3_4": (
            "ट्रायएज सेंट्रल अपडेट. स्थिती {status}, मोकळ्या रुग्णवाहिका {free_count}, अंदाजे वेळ {eta}. "
            "रुग्णवाहिकेसाठी 1, स्वतःच्या वाहनासाठी 2, किंवा मानवी मदतीसाठी 0 दाबा."
        ),
        "wrong_key": "चुकीचे बटण दाबले आहे. तुमची विनंती सुरू आहे. 1, 2 किंवा 0 दाबा.",
        "transfer": "तुम्हाला आता मानवी डिस्पॅचरशी जोडले जात आहे. कृपया थांबा.",
        "hold_for_human": "तुम्हाला आता आमच्या कंट्रोल रूम डिस्पॅचरशी जोडले जात आहे. कृपया लाईनवर थांबा.",
        "confirmed_1": "निश्चित केले आहे. तुमची रुग्णवाहिका विनंती सुरू आहे.",
        "own_transport_2": "स्वतःच्या वाहनाची नोंद केली आहे. डिस्पॅचर खात्री करतील.",
        "arrived_ok_1": "रुग्णवाहिका पोहोचल्याची खात्री केल्याबद्दल धन्यवाद.",
        "unclear_retry": "माफ करा, समजले नाही. कृपया 1, 2 किंवा मानवी मदतीसाठी 0 दाबा.",
    },
}

WORSENING_REGEX = re.compile(
    r"\b(?:worse|worsening|getting bad|fainted|collapsed|unconscious|stopped breathing|not breathing|"
    r"cannot breathe|trouble breathing|heavy bleeding|chest pain|seizure|critical|deteriorat\w*)\b"
    r"|(?:तबीयत खराब|ज्यादा खराब|बेहोश|सांस नहीं|साँस नहीं|सीने में दर्द|खून बहुत|बेशुद्ध|अवस्था गंभीर)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class DtmfDecision:
    """Outcome of a single DTMF keypress evaluated against confirmation policy."""

    outcome: str
    confirmation_state: str | None = None
    transfer_to_human: bool = False
    alert_dispatcher: bool = False
    reprompt_needed: bool = False
    ambulance_arrived: bool | None = None
    more_help_needed: bool | None = None
    prompt_key: str = ""
    detail: str = ""


@dataclass(frozen=True)
class CallbackDialResult:
    """Result of placing an outbound Exotel call to the Voicebot flow."""

    ok: bool
    exotel_call_sid: str
    status: str
    error: str = ""
    mode: str = "mock"
    request_payload: dict[str, Any] | None = None


CallbackDialerFn = Callable[[dict[str, Any]], Awaitable[CallbackDialResult]]
CallDetailsFetcherFn = Callable[[str], Awaitable[dict[str, Any] | None]]
TtsSynthesizerFn = Callable[[str, str], Awaitable[tuple[bytes, str]]]
ExotelUsersFetcherFn = Callable[[], Awaitable[list[dict[str, Any]]]]


def _lang_bucket(language_code: str) -> str:
    code = (language_code or "en-IN").strip()
    if code in CALLBACK_SCRIPT_TEMPLATES:
        return code
    prefix = code.split("-")[0].lower()
    for candidate in CALLBACK_SCRIPT_TEMPLATES:
        if candidate.lower().startswith(prefix + "-"):
            return candidate
    return "en-IN"


def get_script_phrase(language_code: str, phrase_key: str) -> str:
    """Fetch a localized fixed non-diagnostic prompt phrase."""
    bucket = _lang_bucket(language_code)
    return CALLBACK_SCRIPT_TEMPLATES[bucket].get(phrase_key) or CALLBACK_SCRIPT_TEMPLATES["en-IN"][phrase_key]


def build_callback_script(
    incident: dict[str, Any],
    *,
    purpose: str = "confirmation",
    language_code: str = "en-IN",
    free_ambulances: int = 0,
) -> str:
    """Render fixed non-diagnostic script strictly using database status & ETA facts."""
    level = int(incident.get("medical_level") or 3)
    status = str(incident.get("status") or "WAITING")
    eta = str(incident.get("eta_range") or "being estimated by dispatch")
    if purpose == "arrival_followup":
        key = "arrival_followup"
    elif level == 1:
        key = "level_1"
    elif level == 2:
        key = "level_2"
    else:
        key = "level_3_4"
    template = get_script_phrase(language_code, key)
    return template.format(status=status, eta=eta, free_count=int(free_ambulances))


def get_bilingual_phrase_parts(language_code: str, phrase_key: str) -> tuple[str, str]:
    """Return (native_phrase, english_phrase) so non-English callers hear their language first + English instructions."""
    en_phrase = CALLBACK_SCRIPT_TEMPLATES["en-IN"].get(phrase_key, "")
    bucket = _lang_bucket(language_code)
    if bucket == "en-IN":
        return "", en_phrase
    native_phrase = CALLBACK_SCRIPT_TEMPLATES[bucket].get(phrase_key, "")
    return native_phrase, en_phrase


def build_bilingual_callback_parts(
    incident: dict[str, Any],
    *,
    purpose: str = "confirmation",
    language_code: str = "en-IN",
    free_ambulances: int = 0,
) -> tuple[str, str]:
    """Build (caller_language_script, english_instruction_script) for bilingual single-call playback."""
    en_script = build_callback_script(
        incident,
        purpose=purpose,
        language_code="en-IN",
        free_ambulances=free_ambulances,
    )
    bucket = _lang_bucket(language_code)
    if bucket == "en-IN":
        return "", en_script
    native_script = build_callback_script(
        incident,
        purpose=purpose,
        language_code=bucket,
        free_ambulances=free_ambulances,
    )
    return native_script, en_script


async def synthesize_bilingual_tts_pcm(
    tts_fn: TtsSynthesizerFn,
    *,
    text_native: str,
    native_lang: str,
    text_english: str,
    sample_rate: int = 8000,
) -> tuple[bytes, str]:
    """Synthesize caller-language TTS and English TTS concurrently for sub-2s playback start."""
    bucket = _lang_bucket(native_lang)
    if text_native and bucket != "en-IN":
        native_coro = tts_fn(text_native, bucket)
        en_coro = tts_fn(text_english, "en-IN")
        (pcm_native, mode_native), (pcm_en, _mode_en) = await asyncio.gather(native_coro, en_coro)
        gap = b"\x00" * (2 * max(1, int(0.3 * sample_rate)))
        return pcm_native + gap + pcm_en, f"{mode_native}+en"
    return await tts_fn(text_english or text_native, "en-IN")


def detect_worsening_symptoms(text_en: str) -> tuple[bool, int, list[str]]:
    """Detect whether caller speech reports worsening emergency symptoms."""
    cleaned = (text_en or "").strip()
    if not cleaned:
        return False, 0, []
    analysis = score_transcript_rules(cleaned)
    matched = bool(WORSENING_REGEX.search(cleaned)) or analysis.red_flag_override or analysis.score >= 70
    return matched, analysis.score, list(analysis.reasons)


def classify_callback_speech(text_en: str, *, purpose: str = "confirmation") -> str:
    """Classify recognized caller speech into deterministic callback actions."""
    low = (text_en or "").strip().lower()
    if not low:
        return "unclear"
    worsening, _, _ = detect_worsening_symptoms(low)
    if worsening:
        return "worsening"
    if any(k in low for k in ("human", "operator", "agent", "person", "dispatcher", "transfer", "madad", "अधिकारी")):
        return "human"
    if purpose == "arrival_followup":
        if any(k in low for k in ("arrived", "reached", "here now", "yes okay", "yes it arrived", "पहुंच", "पोहोचली")):
            return "arrived_ok"
        if any(k in low for k in ("not arrived", "no", "not yet", "need help", "more help", "delayed", "नहीं")):
            return "needs_help"
        return "unclear"
    if any(k in low for k in ("own transport", "other transport", "my own", "cancel", "going ourselves", "अपनी गाड़ी", "स्वतः")):
        return "own_transport"
    if any(k in low for k in ("yes", "send ambulance", "confirm", "need ambulance", "please send", "हाँ", "होय", "पाठवा")):
        return "confirm_ambulance"
    return "unclear"


def evaluate_dtmf_action(
    digit: str,
    *,
    medical_level: int,
    purpose: str = "confirmation",
) -> DtmfDecision:
    """Apply Spec Confirmation Table to a Voicebot DTMF digit. Never auto-cancels requests."""
    d = (digit or "").strip()
    if d == "0":
        return DtmfDecision(
            outcome="TRANSFERRED_HUMAN",
            transfer_to_human=True,
            alert_dispatcher=True,
            prompt_key="transfer",
            detail="Caller pressed 0 for human dispatcher transfer.",
        )

    if purpose == "arrival_followup":
        if d == "1":
            return DtmfDecision(
                outcome="ARRIVED_OK",
                ambulance_arrived=True,
                more_help_needed=False,
                prompt_key="arrived_ok_1",
                detail="Caller pressed 1 confirming ambulance arrived and no extra help needed.",
            )
        if d == "2":
            return DtmfDecision(
                outcome="NEEDS_MORE_HELP",
                ambulance_arrived=False,
                more_help_needed=True,
                transfer_to_human=True,
                alert_dispatcher=True,
                prompt_key="transfer",
                detail="Caller pressed 2 reporting ambulance not arrived or needs more help.",
            )
        return DtmfDecision(
            outcome="WRONG_KEY_RETRY",
            alert_dispatcher=True,
            reprompt_needed=True,
            prompt_key="wrong_key",
            detail=f"Wrong DTMF key '{d}' during arrival follow-up; request preserved.",
        )

    # Confirmation / Waiting Update policy
    if d == "1":
        return DtmfDecision(
            outcome="CONFIRMED_AMBULANCE",
            confirmation_state="CONFIRMED_BY_CALLER",
            prompt_key="confirmed_1",
            detail=f"Caller pressed 1 to confirm ambulance request (Level {medical_level}).",
        )
    if d == "2":
        return DtmfDecision(
            outcome="OWN_TRANSPORT_PENDING_HUMAN",
            confirmation_state="CANCEL_REQUESTED_HUMAN_CONFIRM",
            alert_dispatcher=True,
            prompt_key="own_transport_2",
            detail=(
                f"Caller pressed 2 reporting own transport on Level {medical_level}. "
                "Human dispatcher confirmation required before cancelling."
            ),
        )
    return DtmfDecision(
        outcome="WRONG_KEY_RETRY",
        alert_dispatcher=True,
        reprompt_needed=True,
        prompt_key="wrong_key",
        detail=f"Wrong DTMF key '{d}' pressed during confirmation; request preserved.",
    )


def _extract_pcm_8k_from_wav(wav_bytes: bytes) -> bytes:
    """Extract 16-bit mono 8kHz PCM from WAV bytes (downsampling cleanly if needed)."""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        rate = wf.getframerate()
        channels = wf.getnchannels()
        width = wf.getsampwidth()
        frames = wf.readframes(wf.getnframes())
    if channels != 1 or width != 2:
        return generate_chime_pcm(8000)
    if rate == 8000:
        return frames
    if rate == 16000:
        samples = struct.unpack("<" + "h" * (len(frames) // 2), frames)
        return struct.pack("<" + "h" * len(samples[::2]), *samples[::2])
    return frames


def _get_tts_http_client() -> tuple[httpx.AsyncClient, bool]:
    """Return a shared keep-alive AsyncClient when httpx is not monkeypatched, else create per call."""
    if httpx.AsyncClient is not _REAL_HTTPX_ASYNC_CLIENT:
        return httpx.AsyncClient(timeout=12.0), True
    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        return _REAL_HTTPX_ASYNC_CLIENT(timeout=httpx.Timeout(8.0, connect=3.0)), True
    client = _LOOP_TTS_CLIENTS.get(loop_id)
    if client is None or getattr(client, "is_closed", False):
        client = _REAL_HTTPX_ASYNC_CLIENT(
            timeout=httpx.Timeout(8.0, connect=3.0),
            limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
        )
        _LOOP_TTS_CLIENTS[loop_id] = client
    return client, False


async def synthesize_sarvam_tts_pcm(
    settings: Settings,
    text: str,
    language_code: str = "en-IN",
) -> tuple[bytes, str]:
    """Synthesize speech in the caller's language via Sarvam TTS API (with keep-alive & cache)."""
    if not settings.sarvam_api_key:
        return generate_chime_pcm(settings.default_sample_rate), "fallback_tone"

    target_lang = _lang_bucket(language_code)
    clipped_text = text[:1400]
    use_cache = httpx.AsyncClient is _REAL_HTTPX_ASYNC_CLIENT
    cache_key = (
        settings.sarvam_tts_url,
        settings.sarvam_tts_model,
        settings.sarvam_tts_speaker,
        settings.default_sample_rate,
        target_lang,
        clipped_text,
    )
    now_mono = time.monotonic()
    if use_cache:
        cached = _TTS_PCM_CACHE.get(cache_key)
        if cached and (now_mono - cached[0]) < _TTS_CACHE_TTL_SECONDS:
            return cached[1], "sarvam_tts_cached"

    payload = {
        "text": clipped_text,
        "target_language_code": target_lang,
        "model": settings.sarvam_tts_model,
        "speaker": settings.sarvam_tts_speaker,
        "speech_sample_rate": settings.default_sample_rate,
    }
    headers = {
        "api-subscription-key": settings.sarvam_api_key,
        "Content-Type": "application/json",
    }
    client, should_close = _get_tts_http_client()
    try:
        resp = await client.post(settings.sarvam_tts_url, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
        audios = data.get("audios") or []
        if not audios:
            return generate_chime_pcm(settings.default_sample_rate), "fallback_tone"
        wav_bytes = base64.b64decode(audios[0])
        pcm = _extract_pcm_8k_from_wav(wav_bytes) if wav_bytes[:4] == b"RIFF" else wav_bytes
        final_pcm = pcm or generate_chime_pcm(settings.default_sample_rate)
        if use_cache and pcm:
            if len(_TTS_PCM_CACHE) >= _TTS_CACHE_MAX_ENTRIES:
                oldest = min(_TTS_PCM_CACHE.items(), key=lambda item: item[1][0])[0]
                _TTS_PCM_CACHE.pop(oldest, None)
            _TTS_PCM_CACHE[cache_key] = (now_mono, final_pcm)
        return final_pcm, "sarvam_tts"
    except Exception as exc:
        logger.warning("Sarvam TTS error lang=%s: %s", target_lang, exc)
        return generate_chime_pcm(settings.default_sample_rate), "fallback_tone"
    finally:
        if should_close:
            try:
                await client.aclose()
            except Exception:
                pass


def _normalize_subdomain(raw_subdomain: str) -> str:
    cleaned = (raw_subdomain or "api.exotel.com").strip()
    return cleaned.replace("https://", "").replace("http://", "").strip("/") or "api.exotel.com"


def _alternate_exotel_subdomain(subdomain: str) -> str:
    """Return the companion Exotel API cluster host when 401 cluster mismatch occurs."""
    norm = _normalize_subdomain(subdomain).lower()
    if norm == "api.in.exotel.com":
        return "api.exotel.com"
    if norm == "api.exotel.com":
        return "api.in.exotel.com"
    return ""


async def _post_exotel_connect(
    settings: Settings,
    form_data: dict[str, Any],
) -> httpx.Response:
    """Post to Exotel Calls/connect.json, retrying alternate regional cluster once on HTTP 401."""
    primary_sub = _normalize_subdomain(settings.exotel_subdomain)
    candidates = [primary_sub]
    alt_sub = _alternate_exotel_subdomain(primary_sub)
    if alt_sub:
        candidates.append(alt_sub)

    async with httpx.AsyncClient(timeout=12.0) as client:
        last_resp: httpx.Response | None = None
        for idx, sub in enumerate(candidates):
            url = f"https://{sub}/v1/Accounts/{settings.exotel_account_sid}/Calls/connect.json"
            resp = await client.post(
                url,
                auth=(settings.exotel_api_key, settings.exotel_api_token),
                data=form_data,
            )
            last_resp = resp
            if getattr(resp, "status_code", 200) == 401 and idx + 1 < len(candidates):
                logger.warning("Exotel 401 on cluster %s; retrying on companion cluster %s", sub, candidates[idx + 1])
                continue
            return resp
        return last_resp  # type: ignore[return-value]


async def default_exotel_callback_dialer(
    settings: Settings,
    callback_row: dict[str, Any],
) -> CallbackDialResult:
    """Place outbound call to Exotel Voicebot flow (or mock while flow/KYC is pending)."""
    phone = str(callback_row.get("phone_number") or "").strip()
    cb_id = str(callback_row.get("id") or "")
    flow_id = (settings.exotel_flow_id or "").strip()

    if (
        not settings.exotel_account_sid
        or not settings.exotel_api_key
        or not settings.exotel_api_token
        or not settings.exotel_caller_id
        or not flow_id
        or not phone
    ):
        mock_sid = f"MOCK-CB-{uuid.uuid4().hex[:10].upper()}"
        logger.info("Simulated AI voice callback cb=%s phone=%s sid=%s", cb_id, phone, mock_sid)
        return CallbackDialResult(
            ok=True,
            exotel_call_sid=mock_sid,
            status="SIMULATED",
            mode="mock",
        )

    flow_url = f"https://my.exotel.com/{settings.exotel_account_sid}/exoml/start_voice/{flow_id}"
    form_data: dict[str, Any] = {
        "From": phone,
        "CallerId": settings.exotel_caller_id,
        "Url": flow_url,
        "CustomField": f"callback_id={cb_id}"[:120],
        "StatusCallbackEvents[]": ["answered", "terminal"],
    }
    base = (settings.public_base_url or "").strip().rstrip("/")
    if base.startswith(("http://", "https://")):
        form_data["StatusCallback"] = f"{base}/voice-callbacks/status-callback"

    try:
        resp = await _post_exotel_connect(settings, form_data)
        if getattr(resp, "status_code", 200) >= 400:
            raw_text = getattr(resp, "text", "") or ""
            detail = raw_text[:250] if raw_text else f"HTTP {resp.status_code}"
            raise RuntimeError(f"Exotel HTTP {resp.status_code}: {detail}")
        data = resp.json() if resp.content else {}
        call_obj = data.get("Call") or data.get("call") or data
        sid = str(call_obj.get("Sid") or call_obj.get("sid") or "")
        return CallbackDialResult(
            ok=True,
            exotel_call_sid=sid,
            status="RINGING",
            mode="exotel",
            request_payload=dict(form_data),
        )
    except Exception as exc:
        logger.warning("Exotel outbound callback failed cb=%s: %s", cb_id, exc)
        return CallbackDialResult(
            ok=False,
            exotel_call_sid="",
            status="FAILED",
            error=str(exc),
            mode="exotel",
        )


async def default_exotel_call_details_fetcher(
    settings: Settings,
    exotel_call_sid: str,
) -> dict[str, Any] | None:
    """Query Exotel Call Details API as fallback/verification for call outcome."""
    if (
        not exotel_call_sid
        or exotel_call_sid.startswith("MOCK-")
        or not settings.exotel_account_sid
        or not settings.exotel_api_key
        or not settings.exotel_api_token
    ):
        return None
    subdomain = _normalize_subdomain(settings.exotel_subdomain)
    url = f"https://{subdomain}/v1/Accounts/{settings.exotel_account_sid}/Calls/{exotel_call_sid}.json"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, auth=(settings.exotel_api_key, settings.exotel_api_token))
            resp.raise_for_status()
            data = resp.json()
        return data.get("Call") or data.get("call") or data
    except Exception as exc:
        logger.warning("Exotel call details fetch failed sid=%s: %s", exotel_call_sid, exc)
        return None


def normalize_exotel_call_status(raw_status: str) -> str:
    """Normalize Exotel terminal/progress call status strings."""
    low = (raw_status or "").strip().lower()
    if low in {"completed", "answered"}:
        return "COMPLETED" if low == "completed" else "IN_PROGRESS"
    if low in {"no-answer", "noanswer", "busy", "canceled", "cancelled"}:
        return "NO_ANSWER"
    if low in {"failed", "error"}:
        return "FAILED"
    if low in {"ringing", "queued", "initiated"}:
        return "RINGING"
    return "COMPLETED" if not low else low.upper()


def _ccm_base_for_subdomain(raw_subdomain: str) -> str:
    sub = _normalize_subdomain(raw_subdomain).lower()
    if ".in." in sub or sub.startswith("api.in."):
        return "https://ccm-api.in.exotel.com"
    return "https://ccm-api.exotel.com"


def parse_exotel_users_response(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse Exotel CCM v2 /users?fields=devices response into normalized employee dicts."""
    raw_items = payload.get("response") or payload.get("users") or []
    employees: list[dict[str, Any]] = []
    for entry in raw_items:
        user = entry.get("data") if isinstance(entry, dict) and "data" in entry else entry
        if not isinstance(user, dict):
            continue
        first = str(user.get("first_name") or "").strip()
        last = str(user.get("last_name") or "").strip()
        full_name = f"{first} {last}".strip() or str(user.get("email") or "Exotel Agent")
        devices = user.get("devices") or []
        chosen_dev = None
        for dev in devices:
            if isinstance(dev, dict) and dev.get("contact_uri"):
                if chosen_dev is None or (dev.get("available") and dev.get("verified")):
                    chosen_dev = dev
        phone = str(chosen_dev.get("contact_uri") or "").strip() if chosen_dev else ""
        available = bool(chosen_dev.get("available")) if chosen_dev else False
        verified = bool(chosen_dev.get("verified")) if chosen_dev else False
        dev_status = str(chosen_dev.get("status") or "offline") if chosen_dev else "no_device"
        employees.append(
            {
                "id": str(user.get("id") or ""),
                "name": full_name,
                "email": str(user.get("email") or ""),
                "role": str(user.get("role") or "user"),
                "phone_number": phone,
                "available": available,
                "verified": verified,
                "device_status": dev_status,
                "active": bool(phone and available and verified),
            }
        )
    return employees


async def default_exotel_users_fetcher(settings: Settings) -> list[dict[str, Any]]:
    """Fetch active employees from Exotel CCM v2 /users?fields=devices (with 30s TTL cache)."""
    if (
        settings.exotel_account_sid
        and settings.exotel_api_key
        and settings.exotel_api_token
    ):
        ccm_base = _ccm_base_for_subdomain(settings.exotel_subdomain)
        cache_key = (ccm_base, settings.exotel_account_sid)
        use_cache = httpx.AsyncClient is _REAL_HTTPX_ASYNC_CLIENT
        now_m = time.monotonic()
        if use_cache:
            cached = _EXOTEL_USERS_CACHE.get(cache_key)
            if cached and (now_m - cached[0]) < _EXOTEL_USERS_CACHE_TTL:
                return list(cached[1])
        url = f"{ccm_base}/v2/accounts/{settings.exotel_account_sid}/users?fields=devices"
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.get(url, auth=(settings.exotel_api_key, settings.exotel_api_token))
                resp.raise_for_status()
                parsed = parse_exotel_users_response(resp.json())
                if use_cache:
                    _EXOTEL_USERS_CACHE[cache_key] = (now_m, list(parsed))
                return parsed
        except Exception as exc:
            logger.warning("Failed to fetch Exotel employees: %s", exc)

    fallback_nums = [n.strip() for n in (settings.human_agent_numbers or "").split(",") if n.strip()]
    return [
        {
            "id": f"env-agent-{idx + 1}",
            "name": f"On-Duty Dispatcher {idx + 1}",
            "email": "",
            "role": "agent",
            "phone_number": num,
            "available": True,
            "verified": True,
            "device_status": "free",
            "active": True,
        }
        for idx, num in enumerate(fallback_nums)
    ]


async def dial_ambulance_driver(
    settings: Settings,
    *,
    to_driver_phone: str,
    from_monitor_phone: str = "",
    ambulance_id: str = "",
) -> CallbackDialResult:
    """Call an ambulance driver directly from the dispatch monitor via Exotel (or simulate if unconfigured)."""
    driver_phone = (to_driver_phone or "").strip()
    if not driver_phone:
        return CallbackDialResult(
            ok=False,
            exotel_call_sid="",
            status="FAILED",
            error="Driver phone number is missing on this ambulance record",
            mode="none",
        )

    desk_phone = (from_monitor_phone or "").strip()
    if not desk_phone and settings.human_agent_numbers:
        desk_phone = settings.human_agent_numbers.split(",")[0].strip()

    if (
        not settings.exotel_account_sid
        or not settings.exotel_api_key
        or not settings.exotel_api_token
        or not settings.exotel_caller_id
        or not desk_phone
    ):
        mock_sid = f"MOCK-DRV-{uuid.uuid4().hex[:10].upper()}"
        logger.info("Simulated monitor-to-driver call amb=%s driver=%s sid=%s", ambulance_id, driver_phone, mock_sid)
        return CallbackDialResult(
            ok=True,
            exotel_call_sid=mock_sid,
            status="SIMULATED",
            mode="mock",
            request_payload={"From": desk_phone or "monitor", "To": driver_phone},
        )

    form_data: dict[str, Any] = {
        "From": desk_phone,
        "To": driver_phone,
        "CallerId": settings.exotel_caller_id,
        "CustomField": f"ambulance_id={ambulance_id}"[:120],
    }
    try:
        resp = await _post_exotel_connect(settings, form_data)
        if getattr(resp, "status_code", 200) >= 400:
            detail = (getattr(resp, "text", "") or "")[:240] or f"HTTP {resp.status_code}"
            raise RuntimeError(f"Exotel HTTP {resp.status_code}: {detail}")
        data = resp.json() if resp.content else {}
        call_obj = data.get("Call") or data.get("call") or data
        sid = str(call_obj.get("Sid") or call_obj.get("sid") or "")
        return CallbackDialResult(
            ok=True,
            exotel_call_sid=sid,
            status="RINGING",
            mode="exotel",
            request_payload=dict(form_data),
        )
    except Exception as exc:
        logger.warning("Monitor-to-driver Exotel call failed amb=%s: %s", ambulance_id, exc)
        return CallbackDialResult(
            ok=False,
            exotel_call_sid="",
            status="FAILED",
            error=str(exc),
            mode="exotel",
        )
