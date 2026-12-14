"""Stream a 16-bit mono PCM WAV file over WebSocket in Exotel AgentStream format."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
from pathlib import Path
import struct
import sys
import time
import uuid
import wave

import httpx
import websockets

# Allow direct execution via `python scripts/stream_wav_exotel.py` from v2/
V2_ROOT = Path(__file__).resolve().parent.parent
if str(V2_ROOT) not in sys.path:
    sys.path.insert(0, str(V2_ROOT))

from app.exotel_protocol import encode_pcm_chunk  # noqa: E402

DEFAULT_WS_URL = "ws://localhost:8000/ws/exotel"
DEFAULT_CHUNK_BYTES = 3200  # 200 ms at 8000 Hz, 16-bit mono (multiple of 320 bytes)
SUPPORTED_SAMPLE_RATES = (8000, 16000, 24000)


def generate_synthetic_wav(
    output_path: Path,
    *,
    duration_seconds: float = 2.0,
    sample_rate: int = 8000,
    freq_hz: float = 440.0,
) -> Path:
    """Create a synthetic 16-bit mono PCM WAV file for local testing."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    num_samples = int(duration_seconds * sample_rate)
    frames = bytearray()
    for i in range(num_samples):
        sample = int(0.35 * 32767 * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
        frames.extend(struct.pack("<h", sample))

    with wave.open(str(output_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))

    return output_path


def read_wav_pcm(wav_path: Path) -> tuple[bytes, int]:
    """Read raw PCM frames and sample rate from a 16-bit mono PCM WAV file."""
    with wave.open(str(wav_path), "rb") as wf:
        channels = wf.getnchannels()
        sample_width = wf.getsampwidth()
        sample_rate = wf.getframerate()
        comptype = wf.getcomptype()
        pcm_data = wf.readframes(wf.getnframes())

    if comptype != "NONE":
        raise ValueError(f"Unsupported WAV compression {comptype!r}; expected uncompressed PCM")
    if channels != 1:
        raise ValueError(f"Expected mono (1 channel) WAV, got {channels} channels")
    if sample_width != 2:
        raise ValueError(f"Expected 16-bit (2-byte) WAV, got {sample_width * 8}-bit")
    if sample_rate not in SUPPORTED_SAMPLE_RATES:
        raise ValueError(
            f"Sample rate {sample_rate} Hz not in Exotel supported rates {SUPPORTED_SAMPLE_RATES}"
        )
    return pcm_data, sample_rate


async def _poll_live_transcripts(
    http_base_url: str,
    call_sid: str,
    stop_event: asyncio.Event,
) -> None:
    """Poll /sessions while audio is streaming to print live partial and final text."""
    seen_events = 0
    async with httpx.AsyncClient(timeout=5.0) as client:
        while not stop_event.is_set():
            try:
                resp = await client.get(f"{http_base_url}/sessions")
                if resp.status_code == 200:
                    data = resp.json()
                    matches = [
                        s
                        for s in (data.get("active", []) + data.get("completed", []))
                        if s.get("call_sid") == call_sid
                    ]
                    if matches:
                        events = matches[0].get("transcript_events", [])
                        while seen_events < len(events):
                            ev = events[seen_events]
                            seen_events += 1
                            tag = "FINAL" if ev.get("is_final") else "LIVE "
                            during = "while_playing" if ev.get("received_during_stream") else "after_stop"
                            print(
                                f"[{tag} | {ev.get('language_code')} | {during}] "
                                f"ORIG: {ev.get('original_text')} | EN: {ev.get('english_text')}"
                            )
            except Exception:
                pass
            await asyncio.sleep(0.25)


async def stream_wav_file(
    wav_path: Path,
    ws_url: str = DEFAULT_WS_URL,
    *,
    chunk_bytes: int = DEFAULT_CHUNK_BYTES,
    chunk_delay_ms: float | None = None,
    call_sid: str | None = None,
    stream_sid: str | None = None,
    from_number: str = "+919000000001",
    to_number: str = "+918000000112",
    language_code: str = "auto",
    watch_transcript: bool = False,
) -> dict[str, object]:
    """Connect to the FastAPI WebSocket server and stream a WAV file in Exotel format."""
    if chunk_bytes <= 0 or chunk_bytes % 320 != 0:
        raise ValueError("chunk_bytes must be a positive multiple of 320 per Exotel spec")

    pcm_data, sample_rate = read_wav_pcm(wav_path)
    call_sid = call_sid or f"CA{uuid.uuid4().hex[:24]}"
    stream_sid = stream_sid or f"MZ{uuid.uuid4().hex[:24]}"
    account_sid = "AC_SYNTHETIC_TEST_0001"

    if chunk_delay_ms is None:
        delay_seconds = chunk_bytes / (sample_rate * 2)
    else:
        delay_seconds = max(0.0, chunk_delay_ms / 1000.0)

    separator = "&" if "?" in ws_url else "?"
    target_url = f"{ws_url}{separator}sample-rate={sample_rate}"

    http_base_url = ws_url.replace("wss://", "https://").replace("ws://", "http://")
    http_base_url = http_base_url.split("/ws/")[0]

    stop_watch = asyncio.Event()
    watch_task: asyncio.Task[None] | None = None
    if watch_transcript:
        watch_task = asyncio.create_task(_poll_live_transcripts(http_base_url, call_sid, stop_watch))

    chunks_sent = 0
    bytes_sent = 0
    seq = 1

    try:
        async with websockets.connect(target_url) as ws:
            await ws.send(
                json.dumps(
                    {
                        "event": "connected",
                        "protocol": "CallStream",
                        "version": "1.0.0",
                    }
                )
            )

            await ws.send(
                json.dumps(
                    {
                        "event": "start",
                        "sequence_number": str(seq),
                        "stream_sid": stream_sid,
                        "start": {
                            "stream_sid": stream_sid,
                            "call_sid": call_sid,
                            "account_sid": account_sid,
                            "from": from_number,
                            "to": to_number,
                            "custom_parameters": {
                                "simulation": "true",
                                "language_code": language_code,
                            },
                            "media_format": {
                                "encoding": "audio/x-raw",
                                "sample_rate": str(sample_rate),
                                "bit_rate": "16",
                            },
                        },
                    }
                )
            )

            for offset in range(0, len(pcm_data), chunk_bytes):
                seq += 1
                chunks_sent += 1
                chunk = pcm_data[offset : offset + chunk_bytes]
                bytes_sent += len(chunk)
                await ws.send(
                    json.dumps(
                        {
                            "event": "media",
                            "sequence_number": str(seq),
                            "stream_sid": stream_sid,
                            "media": {
                                "track": "inbound",
                                "chunk": chunks_sent,
                                "timestamp": str(int(time.time() * 1000)),
                                "payload": encode_pcm_chunk(chunk),
                            },
                        }
                    )
                )
                if delay_seconds > 0:
                    await asyncio.sleep(delay_seconds)

            seq += 1
            await ws.send(
                json.dumps(
                    {
                        "event": "stop",
                        "sequence_number": str(seq),
                        "stream_sid": stream_sid,
                        "stop": {
                            "call_sid": call_sid,
                            "account_sid": account_sid,
                            "reason": "callended",
                        },
                    }
                )
            )

            try:
                await asyncio.wait_for(ws.wait_closed(), timeout=5.0)
            except asyncio.TimeoutError:
                await ws.close()

            close_code = ws.close_code
    finally:
        if watch_task is not None:
            await asyncio.sleep(0.4)
            stop_watch.set()
            await watch_task

    return {
        "call_sid": call_sid,
        "stream_sid": stream_sid,
        "sample_rate": sample_rate,
        "chunks_sent": chunks_sent,
        "bytes_sent": bytes_sent,
        "close_code": close_code,
    }


def main() -> None:
    """CLI entrypoint for streaming a WAV file in Exotel AgentStream format."""
    parser = argparse.ArgumentParser(
        description="Stream a 16-bit mono PCM WAV file to the Triage Central Exotel WebSocket server."
    )
    parser.add_argument(
        "--wav",
        type=Path,
        default=None,
        help="Path to a 16-bit mono PCM WAV file (8000, 16000, or 24000 Hz). Generates a synthetic WAV if omitted.",
    )
    parser.add_argument(
        "--url",
        default=DEFAULT_WS_URL,
        help=f"WebSocket server URL (default: {DEFAULT_WS_URL})",
    )
    parser.add_argument(
        "--chunk-bytes",
        type=int,
        default=DEFAULT_CHUNK_BYTES,
        help=f"PCM chunk size in bytes, multiple of 320 (default: {DEFAULT_CHUNK_BYTES})",
    )
    parser.add_argument(
        "--delay-ms",
        type=float,
        default=None,
        help="Optional override delay between chunks in ms (default: real-time pacing).",
    )
    parser.add_argument(
        "--language",
        default="auto",
        help="Sarvam language_code hint (e.g., auto, en-IN, hi-IN, mr-IN).",
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Poll /sessions while streaming to print live partial and final transcripts.",
    )
    args = parser.parse_args()

    wav_path = args.wav
    if wav_path is None:
        wav_path = V2_ROOT / "sample_audio" / "synthetic_test_call_8k.wav"
        generate_synthetic_wav(wav_path)
        print(f"Generated synthetic test WAV: {wav_path}")

    summary = asyncio.run(
        stream_wav_file(
            wav_path,
            ws_url=args.url,
            chunk_bytes=args.chunk_bytes,
            chunk_delay_ms=args.delay_ms,
            language_code=args.language,
            watch_transcript=args.watch,
        )
    )
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
