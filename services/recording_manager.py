"""
TriageCentral: Emergency Call Recording Storage & Audio Manager
Manages storage, retrieval, and synthesis of audio recordings for emergency calls.
Stores audio files in a dedicated 'recordings/' directory.
Can generate playable standard PCM WAV audio files for browser preview.
"""

import os
import math
import wave
import struct
from pathlib import Path
from typing import Optional, Dict

BASE_DIR = Path(__file__).resolve().parent.parent
RECORDINGS_DIR = BASE_DIR / "recordings"
RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)

def generate_mock_wav(filepath: Path, duration_sec: float = 3.0, freq: float = 440.0):
    """Generates a valid standard 16-bit PCM mono WAV file for browser playback testing."""
    sample_rate = 16000
    num_samples = int(sample_rate * duration_sec)
    
    with wave.open(str(filepath), 'wb') as wav_file:
        wav_file.setnchannels(1)        # Mono
        wav_file.setsampwidth(2)       # 16-bit
        wav_file.setframerate(sample_rate)
        
        frames = []
        for i in range(num_samples):
            # Soft sine wave with gentle amplitude decay
            t = float(i) / sample_rate
            amplitude = 8000.0 * max(0.1, 1.0 - (t / duration_sec * 0.5))
            val = int(amplitude * math.sin(2.0 * math.pi * freq * t))
            frames.append(struct.pack('<h', val))
            
        wav_file.writeframes(b''.join(frames))

def save_call_recording(call_id: str, audio_bytes: Optional[bytes] = None,
                        custom_filename: Optional[str] = None, duration_seconds: float = 4.5) -> Dict:
    """
    Saves or synthesizes an emergency call recording for a specific call ID.
    Returns metadata including filename, path, and web URL.
    """
    ext = ".wav"
    if audio_bytes and len(audio_bytes) >= 4:
        if audio_bytes[:4] == b'\x1a\x45\xdf\xa3':
            ext = ".webm"
        elif audio_bytes[:3] == b'ID3' or audio_bytes[:2] == b'\xff\xfb':
            ext = ".mp3"
        elif audio_bytes[:4] == b'OggS':
            ext = ".ogg"
        elif len(audio_bytes) >= 8 and audio_bytes[4:8] == b'ftyp':
            ext = ".m4a"
            
    filename = custom_filename or f"rec_{call_id.replace('-', '_').lower()}{ext}"
    filepath = RECORDINGS_DIR / filename
    
    if audio_bytes:
        with open(filepath, 'wb') as f:
            f.write(audio_bytes)
    else:
        # Generate valid playable audio if file does not exist
        if not filepath.exists():
            generate_mock_wav(filepath, duration_sec=duration_seconds, freq=650.0)
            
    file_size = filepath.stat().st_size if filepath.exists() else 0

    return {
        "call_id": call_id,
        "filename": filename,
        "filepath": str(filepath),
        "url": f"/recordings/{filename}",
        "file_size_bytes": file_size,
        "duration_seconds": duration_seconds
    }

def get_recording_path(filename: str) -> Optional[Path]:
    """Returns absolute path to recording if file exists."""
    safe_name = os.path.basename(filename)
    path = RECORDINGS_DIR / safe_name
    return path if path.exists() else None

