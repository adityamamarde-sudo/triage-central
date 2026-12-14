"""Cloud audio storage helpers (Supabase Storage S3/REST object upload & streaming)."""

from __future__ import annotations

import logging
from pathlib import Path

import httpx

from app.config import Settings

logger = logging.getLogger("triage_central.storage")


async def upload_wav_to_supabase(settings: Settings, wav_path: Path) -> str | None:
    """Upload a finalized WAV recording to Supabase Storage and return a `supabase://` reference."""
    base_url = settings.supabase_url.strip().rstrip("/")
    service_key = settings.supabase_service_key.strip()
    bucket = settings.supabase_storage_bucket.strip() or "call-recordings"
    if not base_url or not service_key or not wav_path.is_file():
        return None

    object_name = wav_path.name
    url = f"{base_url}/storage/v1/object/{bucket}/{object_name}"
    headers = {
        "Authorization": f"Bearer {service_key}",
        "apikey": service_key,
        "Content-Type": "audio/wav",
        "x-upsert": "true",
    }
    raw_bytes = wav_path.read_bytes()
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(url, headers=headers, content=raw_bytes)
            if resp.status_code < 300:
                cloud_ref = f"supabase://{bucket}/{object_name}"
                logger.info("Uploaded recording to cloud storage: %s (%d bytes)", cloud_ref, len(raw_bytes))
                if settings.storage_delete_local_after_upload:
                    try:
                        wav_path.unlink(missing_ok=True)
                    except OSError as exc:
                        logger.warning("Could not remove local temp WAV %s: %s", wav_path, exc)
                return cloud_ref
            logger.error("Supabase Storage upload failed HTTP %s: %s", resp.status_code, resp.text[:240])
            return None
    except Exception as exc:
        logger.error("Supabase Storage upload error for %s: %s", wav_path.name, exc)
        return None


async def download_wav_from_supabase(settings: Settings, cloud_ref: str) -> bytes | None:
    """Download recorded WAV bytes from a `supabase://bucket/object` reference."""
    if not cloud_ref.startswith("supabase://"):
        return None
    base_url = settings.supabase_url.strip().rstrip("/")
    service_key = settings.supabase_service_key.strip()
    if not base_url or not service_key:
        return None

    path_part = cloud_ref[len("supabase://") :]
    if "/" not in path_part:
        return None
    bucket, object_name = path_part.split("/", 1)
    url = f"{base_url}/storage/v1/object/{bucket}/{object_name}"
    headers = {
        "Authorization": f"Bearer {service_key}",
        "apikey": service_key,
    }
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                return resp.content
            logger.warning("Supabase Storage download HTTP %s for %s", resp.status_code, cloud_ref)
            return None
    except Exception as exc:
        logger.warning("Supabase Storage download error for %s: %s", cloud_ref, exc)
        return None
