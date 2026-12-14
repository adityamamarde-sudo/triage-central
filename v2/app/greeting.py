"""Outbound Exotel AgentStream greeting loader and 320-byte-aligned chunker."""

from __future__ import annotations

import math
from pathlib import Path
import struct
from typing import Any
import wave

from app.exotel_protocol import encode_pcm_chunk

EXOTEL_ALIGNMENT_BYTES = 320
EXOTEL_MIN_OUTBOUND_CHUNK = 3200  # 3.2 KB minimum per Exotel AgentStream docs
EXOTEL_MAX_OUTBOUND_CHUNK = 96000  # < 100 KB max, multiple of 320


def generate_chime_pcm(sample_rate: int = 8000) -> bytes:
    """Generate a brief 0.4-second dual-tone emergency chime in 16-bit mono PCM."""
    segments = [
        (880.0, 0.2),
        (1046.5, 0.2),
    ]
    frames = bytearray()
    for freq_hz, dur_s in segments:
        count = int(dur_s * sample_rate)
        for i in range(count):
            envelope = min(1.0, i / 80.0, max(0.0, (count - i) / 80.0))
            val = int(0.25 * 32767 * envelope * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
            frames.extend(struct.pack("<h", val))
    return bytes(frames)


def load_greeting_pcm(wav_path: Path | None, sample_rate: int = 8000) -> bytes:
    """Load 16-bit mono PCM greeting bytes from WAV if present, else generate chime."""
    if wav_path is not None and wav_path.exists():
        with wave.open(str(wav_path), "rb") as wf:
            if wf.getnchannels() == 1 and wf.getsampwidth() == 2 and wf.getframerate() == sample_rate:
                pcm = wf.readframes(wf.getnframes())
                if pcm:
                    return pcm
    return generate_chime_pcm(sample_rate=sample_rate)


def build_outbound_media_frames(
    pcm_bytes: bytes,
    stream_sid: str,
    *,
    chunk_bytes: int = 6400,
    mark_name: str = "greeting_done",
) -> list[dict[str, Any]]:
    """Split PCM audio into Exotel-compliant 320-byte-aligned outbound media frames + mark."""
    if not pcm_bytes:
        return []

    aligned_chunk = max(EXOTEL_MIN_OUTBOUND_CHUNK, min(chunk_bytes, EXOTEL_MAX_OUTBOUND_CHUNK))
    aligned_chunk -= aligned_chunk % EXOTEL_ALIGNMENT_BYTES

    # Pad total PCM to at least EXOTEL_MIN_OUTBOUND_CHUNK and an exact multiple of 320 bytes
    remainder = len(pcm_bytes) % EXOTEL_ALIGNMENT_BYTES
    padded = pcm_bytes + (b"\x00" * ((EXOTEL_ALIGNMENT_BYTES - remainder) % EXOTEL_ALIGNMENT_BYTES))
    if len(padded) < EXOTEL_MIN_OUTBOUND_CHUNK:
        padded += b"\x00" * (EXOTEL_MIN_OUTBOUND_CHUNK - len(padded))

    pieces: list[bytes] = [
        padded[offset : offset + aligned_chunk]
        for offset in range(0, len(padded), aligned_chunk)
    ]
    if len(pieces) >= 2 and len(pieces[-1]) < EXOTEL_MIN_OUTBOUND_CHUNK:
        if len(pieces[-2]) + len(pieces[-1]) <= EXOTEL_MAX_OUTBOUND_CHUNK:
            pieces[-2] = pieces[-2] + pieces[-1]
            pieces.pop()
        else:
            pieces[-1] = pieces[-1] + (b"\x00" * (EXOTEL_MIN_OUTBOUND_CHUNK - len(pieces[-1])))

    frames: list[dict[str, Any]] = []
    for piece in pieces:
        frames.append(
            {
                "event": "media",
                "stream_sid": stream_sid,
                "media": {
                    "payload": encode_pcm_chunk(piece),
                },
            }
        )

    if mark_name:
        frames.append(
            {
                "event": "mark",
                "stream_sid": stream_sid,
                "mark": {"name": mark_name},
            }
        )
    return frames
