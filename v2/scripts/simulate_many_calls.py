"""Simulate N concurrent Exotel AgentStream calls and verify call_id isolation (Phase 3)."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys

import httpx

V2_ROOT = Path(__file__).resolve().parent.parent
if str(V2_ROOT) not in sys.path:
    sys.path.insert(0, str(V2_ROOT))

from scripts.stream_wav_exotel import generate_synthetic_wav, stream_wav_file  # noqa: E402


async def run_concurrent_calls(
    *,
    num_calls: int = 10,
    ws_url: str = "ws://localhost:8000/ws/exotel",
    wav_paths: list[Path] | None = None,
    delay_ms: float | None = None,
) -> dict[str, object]:
    """Launch `num_calls` simultaneous simulated calls and inspect `/calls` isolation."""
    if not wav_paths:
        default_candidates = [
            V2_ROOT / "sample_audio" / "emergency_en.wav",
            V2_ROOT / "sample_audio" / "emergency_hi.wav",
            V2_ROOT / "sample_audio" / "emergency_mr.wav",
        ]
        existing = [p for p in default_candidates if p.exists()]
        if existing:
            wav_paths = existing
        else:
            fallback = V2_ROOT / "sample_audio" / "synthetic_test_call_8k.wav"
            generate_synthetic_wav(fallback, duration_seconds=1.5, sample_rate=8000)
            wav_paths = [fallback]

    tasks = []
    call_ids = []
    for idx in range(num_calls):
        call_id = f"CA_SIM_{idx + 1:02d}"
        call_ids.append(call_id)
        wav_path = wav_paths[idx % len(wav_paths)]
        tasks.append(
            stream_wav_file(
                wav_path,
                ws_url=ws_url,
                chunk_bytes=3200,
                chunk_delay_ms=delay_ms,
                call_sid=call_id,
                stream_sid=f"MZ_SIM_{idx + 1:02d}",
                from_number=f"+91900000{idx + 1:04d}",
                to_number="+918000000112",
            )
        )

    stream_results = await asyncio.gather(*tasks)

    http_base = ws_url.replace("wss://", "https://").replace("ws://", "http://").split("/ws/")[0]
    async with httpx.AsyncClient(timeout=10.0) as client:
        calls_resp = await client.get(f"{http_base}/calls")
        calls_resp.raise_for_status()
        calls_data = calls_resp.json()

    return {
        "num_calls": num_calls,
        "stream_results": stream_results,
        "calls_summary": {
            cid: {
                "state": calls_data["calls"].get(cid, {}).get("state"),
                "stt_status": calls_data["calls"].get(cid, {}).get("stt_status"),
                "detected_language": calls_data["calls"].get(cid, {}).get("detected_language"),
                "bytes_received": calls_data["calls"].get(cid, {}).get("bytes_received"),
                "original_transcript": calls_data["calls"].get(cid, {}).get("original_transcript"),
                "english_transcript": calls_data["calls"].get(cid, {}).get("english_transcript"),
                "needs_human_review": calls_data["calls"].get(cid, {}).get("needs_human_review"),
            }
            for cid in call_ids
        },
        "peak_concurrent_stt_streams": calls_data.get("peak_concurrent_stt_streams"),
        "max_concurrent_stt_streams": calls_data.get("max_concurrent_stt_streams"),
    }


def main() -> None:
    """CLI entrypoint for launching concurrent simulated calls."""
    parser = argparse.ArgumentParser(description="Simulate N concurrent calls for Phase 3.")
    parser.add_argument("--calls", type=int, default=10, help="Number of concurrent calls (default: 10).")
    parser.add_argument("--url", default="ws://localhost:8000/ws/exotel", help="Target WebSocket URL.")
    parser.add_argument("--delay-ms", type=float, default=None, help="Chunk delay override in ms.")
    args = parser.parse_args()

    result = asyncio.run(
        run_concurrent_calls(num_calls=args.calls, ws_url=args.url, delay_ms=args.delay_ms)
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
