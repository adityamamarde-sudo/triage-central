"""Generate synthetic 8 kHz mono WAV emergency test calls via Sarvam Bulbul TTS.

Requires SARVAM_API_KEY in v2/.env. Produces synthetic test audio for English,
Hindi, Marathi, and the short caller greeting for Phase 4.
"""

from __future__ import annotations

import base64
import os
from pathlib import Path
import sys

import httpx

V2_ROOT = Path(__file__).resolve().parent.parent
if str(V2_ROOT) not in sys.path:
    sys.path.insert(0, str(V2_ROOT))

from app.config import get_settings  # noqa: E402

SAMPLE_CALLS = [
    {
        "filename": "emergency_en.wav",
        "language_code": "en-IN",
        "speaker": "shubh",
        "text": (
            "Hello, please send an ambulance immediately. "
            "My grandfather collapsed with severe chest pain and is unconscious."
        ),
    },
    {
        "filename": "emergency_hi.wav",
        "language_code": "hi-IN",
        "speaker": "ritu",
        "text": (
            "जल्दी एम्बुलेंस भेजिए, हाईवे पर बहुत बड़ा एक्सीडेंट हो गया है "
            "और दो लोग बेहोश हैं, बहुत खून बह रहा है।"
        ),
    },
    {
        "filename": "emergency_mr.wav",
        "language_code": "mr-IN",
        "speaker": "shubh",
        "text": (
            "लवकर रुग्णवाहिका पाठवा, आमच्या घरात सिलेंडरचा स्फोट झाला आहे "
            "आणि दोघे जण बेशुद्ध पडले आहेत."
        ),
    },
    {
        "filename": "greeting_8k.wav",
        "language_code": "en-IN",
        "speaker": "shubh",
        "text": "Triage Central emergency helpline. Please describe the emergency and your location.",
    },
]


def main() -> None:
    """Synthesize synthetic English, Hindi, Marathi, and greeting WAVs via Sarvam TTS."""
    settings = get_settings()
    api_key = settings.sarvam_api_key or os.getenv("SARVAM_API_KEY", "")
    if not api_key:
        raise SystemExit("SARVAM_API_KEY is not set in v2/.env or environment.")

    out_dir = V2_ROOT / "sample_audio"
    out_dir.mkdir(parents=True, exist_ok=True)

    with httpx.Client(timeout=30.0) as client:
        for item in SAMPLE_CALLS:
            resp = client.post(
                settings.sarvam_tts_url,
                headers={
                    "api-subscription-key": api_key,
                    "Content-Type": "application/json",
                },
                json={
                    "text": item["text"],
                    "target_language_code": item["language_code"],
                    "model": "bulbul:v3",
                    "speaker": item["speaker"],
                    "speech_sample_rate": 8000,
                    "output_audio_codec": "wav",
                },
            )
            resp.raise_for_status()
            data = resp.json()
            audios = data.get("audios") or []
            if not audios:
                raise RuntimeError(f"Sarvam TTS returned no audio for {item['filename']}: {data}")

            wav_bytes = base64.b64decode(audios[0])
            dest = out_dir / item["filename"]
            dest.write_bytes(wav_bytes)
            print(f"Saved {dest} ({len(wav_bytes)} bytes, {item['language_code']})")


if __name__ == "__main__":
    main()
