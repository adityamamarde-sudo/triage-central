"""Configuration loaded from environment variables and .env."""

from dataclasses import dataclass
import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def _env_bool(name: str, default: bool) -> bool:
    """Parse boolean environment variables cleanly."""
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_clean(name: str, default: str = "") -> str:
    """Read an env key/URL/token stripping accidental pasted spaces or surrounding quotes."""
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().strip('"').strip("'").strip()


@dataclass(frozen=True)
class Settings:
    """Application settings sourced exclusively from environment variables."""

    host: str = os.getenv("TRIAGE_HOST", "0.0.0.0")
    port: int = int(os.getenv("TRIAGE_PORT", "8000"))
    log_level: str = os.getenv("TRIAGE_LOG_LEVEL", "INFO")
    public_base_url: str = ""

    # Database & Cloud Audio Storage (Phase 6 & Cloud Deployment)
    database_url: str = os.getenv("DATABASE_URL", "")
    sqlite_db_path: Path = Path(os.getenv("SQLITE_DB_PATH", str(BASE_DIR / "triage_central.db")))
    supabase_url: str = os.getenv("SUPABASE_URL", "")
    supabase_service_key: str = os.getenv("SUPABASE_SERVICE_KEY", "")
    supabase_storage_bucket: str = os.getenv("SUPABASE_STORAGE_BUCKET", "call-recordings")
    storage_delete_local_after_upload: bool = _env_bool("STORAGE_DELETE_LOCAL_AFTER_UPLOAD", False)

    audio_output_dir: Path = Path(
        os.getenv("TRIAGE_AUDIO_OUTPUT_DIR", str(BASE_DIR / "captured_audio"))
    )
    default_sample_rate: int = int(os.getenv("TRIAGE_DEFAULT_SAMPLE_RATE", "8000"))

    # Sarvam AI (Phase 2+)
    sarvam_api_key: str = ""
    sarvam_stt_ws_url: str = os.getenv(
        "SARVAM_STT_WS_URL", "wss://api.sarvam.ai/speech-to-text-realtime/ws"
    )
    sarvam_translate_url: str = os.getenv(
        "SARVAM_TRANSLATE_URL", "https://api.sarvam.ai/translate"
    )
    sarvam_tts_url: str = os.getenv(
        "SARVAM_TTS_URL", "https://api.sarvam.ai/text-to-speech"
    )
    sarvam_stt_model: str = "saaras:v4"
    sarvam_stt_mode: str = "transcribe"
    sarvam_stream_type: str = "fast"
    sarvam_language_code: str = "auto"
    sarvam_translate_model: str = os.getenv("SARVAM_TRANSLATE_MODEL", "mayura:v1")
    sarvam_tts_model: str = os.getenv("SARVAM_TTS_MODEL", "bulbul:v3")
    sarvam_tts_speaker: str = os.getenv("SARVAM_TTS_SPEAKER", "priya")
    sarvam_enable_live_stt: bool = _env_bool("SARVAM_ENABLE_LIVE_STT", True)

    # Concurrency & reconnects (Phase 3)
    sarvam_max_concurrent_streams: int = int(os.getenv("SARVAM_MAX_CONCURRENT_STREAMS", "10"))
    sarvam_max_reconnect_attempts: int = int(os.getenv("SARVAM_MAX_RECONNECT_ATTEMPTS", "2"))
    sarvam_reconnect_backoff_s: float = float(os.getenv("SARVAM_RECONNECT_BACKOFF_S", "0.25"))

    # Exotel AgentStream, Greeting, SMS (DLT) & Human Transfer (Phase 4, 6, 9, 10)
    exotel_account_sid: str = ""
    exotel_api_key: str = ""
    exotel_api_token: str = ""
    exotel_subdomain: str = os.getenv("EXOTEL_SUBDOMAIN", "api.in.exotel.com")
    exotel_caller_id: str = ""
    exotel_sender_id: str = ""
    exotel_flow_id: str = ""
    dlt_entity_id: str = ""
    dlt_template_dispatched_id: str = ""
    dlt_template_waiting_id: str = ""
    dlt_template_estimate_changed_id: str = ""
    dlt_template_tracking_id: str = ""
    exotel_sms_mock: bool = _env_bool("EXOTEL_SMS_MOCK", False)
    sms_max_retries: int = int(os.getenv("SMS_MAX_RETRIES", "2"))
    sms_retry_backoff_s: float = float(os.getenv("SMS_RETRY_BACKOFF_S", "0.25"))
    exotel_enable_greeting: bool = _env_bool("EXOTEL_ENABLE_GREETING", True)
    exotel_greeting_text: str = os.getenv(
        "EXOTEL_GREETING_TEXT",
        "Triage Central emergency helpline. Please describe the emergency and your location.",
    )
    exotel_greeting_wav_path: Path = Path(
        os.getenv("EXOTEL_GREETING_WAV_PATH", str(BASE_DIR / "sample_audio" / "greeting_8k.wav"))
    )
    human_agent_numbers: str = os.getenv("HUMAN_AGENT_NUMBERS", "+919000000999")
    exotel_dtmf_transfer_digit: str = os.getenv("EXOTEL_DTMF_TRANSFER_DIGIT", "0")
    human_transfer_mode: str = "pstn"
    voice_callback_max_retries: int = int(os.getenv("VOICE_CALLBACK_MAX_RETRIES", "2"))

    # Filtering & Scoring / Gemini LLM (Phase 5)
    gemini_api_key: str = ""
    gemini_model: str = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
    gemini_enable_llm_scoring: bool = _env_bool("GEMINI_ENABLE_LLM_SCORING", True)
    low_confidence_threshold: float = float(os.getenv("LOW_CONFIDENCE_THRESHOLD", "0.65"))
    min_speech_seconds: float = float(os.getenv("MIN_SPEECH_SECONDS", "0.6"))
    silent_rms_threshold: float = float(os.getenv("SILENT_RMS_THRESHOLD", "80.0"))
    repeated_call_threshold: int = int(os.getenv("REPEATED_CALL_THRESHOLD", "2"))

    # Dashboard Auth, Access Control & Follow-up (Phase 7 & 8)
    dispatcher_username: str = os.getenv("DISPATCHER_USERNAME", "dispatcher")
    dispatcher_password: str = os.getenv("DISPATCHER_PASSWORD", "triage112-demo")
    supervisor_username: str = os.getenv("SUPERVISOR_USERNAME", "supervisor")
    supervisor_password: str = os.getenv("SUPERVISOR_PASSWORD", "supervisor112-demo")
    viewer_username: str = os.getenv("VIEWER_USERNAME", "auditor")
    viewer_password: str = os.getenv("VIEWER_PASSWORD", "auditor112-demo")
    auth_secret: str = os.getenv("AUTH_SECRET", "local-dev-triage-central-secret-key")
    enforce_access_control: bool = False
    followup_auto_enabled: bool = _env_bool("FOLLOWUP_AUTO_ENABLED", True)
    followup_delay_seconds: float = float(os.getenv("FOLLOWUP_DELAY_SECONDS", "600"))

    def resolve_audio_dir(self) -> Path:
        """Return an absolute path for captured audio output."""
        if self.audio_output_dir.is_absolute():
            return self.audio_output_dir
        return (BASE_DIR / self.audio_output_dir).resolve()

    def resolve_sqlite_path(self) -> Path:
        """Return an absolute path for local SQLite fallback DB."""
        if self.sqlite_db_path.is_absolute():
            return self.sqlite_db_path
        return (BASE_DIR / self.sqlite_db_path).resolve()

    def resolve_greeting_wav_path(self) -> Path:
        """Return an absolute path for the pre-recorded greeting WAV."""
        if self.exotel_greeting_wav_path.is_absolute():
            return self.exotel_greeting_wav_path
        return (BASE_DIR / self.exotel_greeting_wav_path).resolve()


def get_settings() -> Settings:
    """Create a Settings instance reflecting current environment variables."""
    load_dotenv(BASE_DIR / ".env", override=False)
    return Settings(
        host=os.getenv("TRIAGE_HOST", "0.0.0.0"),
        port=int(os.getenv("TRIAGE_PORT", "8000")),
        log_level=os.getenv("TRIAGE_LOG_LEVEL", "INFO"),
        public_base_url=_env_clean("PUBLIC_BASE_URL", ""),
        database_url=_env_clean("DATABASE_URL", ""),
        sqlite_db_path=Path(os.getenv("SQLITE_DB_PATH", str(BASE_DIR / "triage_central.db"))),
        supabase_url=_env_clean("SUPABASE_URL", ""),
        supabase_service_key=_env_clean("SUPABASE_SERVICE_KEY", ""),
        supabase_storage_bucket=_env_clean("SUPABASE_STORAGE_BUCKET", "call-recordings"),
        storage_delete_local_after_upload=_env_bool("STORAGE_DELETE_LOCAL_AFTER_UPLOAD", False),
        audio_output_dir=Path(
            os.getenv("TRIAGE_AUDIO_OUTPUT_DIR", str(BASE_DIR / "captured_audio"))
        ),
        default_sample_rate=int(os.getenv("TRIAGE_DEFAULT_SAMPLE_RATE", "8000")),
        sarvam_api_key=_env_clean("SARVAM_API_KEY", ""),
        sarvam_stt_ws_url=os.getenv(
            "SARVAM_STT_WS_URL", "wss://api.sarvam.ai/speech-to-text-realtime/ws"
        ),
        sarvam_translate_url=os.getenv(
            "SARVAM_TRANSLATE_URL", "https://api.sarvam.ai/translate"
        ),
        sarvam_tts_url=os.getenv(
            "SARVAM_TTS_URL", "https://api.sarvam.ai/text-to-speech"
        ),
        sarvam_stt_model=os.getenv("SARVAM_STT_MODEL", "saaras:v4"),
        sarvam_stt_mode=os.getenv("SARVAM_STT_MODE", "transcribe"),
        sarvam_stream_type=os.getenv("SARVAM_STREAM_TYPE", "fast"),
        sarvam_language_code=os.getenv("SARVAM_LANGUAGE_CODE", "auto"),
        sarvam_translate_model=os.getenv("SARVAM_TRANSLATE_MODEL", "mayura:v1"),
        sarvam_tts_model=os.getenv("SARVAM_TTS_MODEL", "bulbul:v3"),
        sarvam_tts_speaker=os.getenv("SARVAM_TTS_SPEAKER", "priya"),
        sarvam_enable_live_stt=_env_bool("SARVAM_ENABLE_LIVE_STT", True),
        sarvam_max_concurrent_streams=int(os.getenv("SARVAM_MAX_CONCURRENT_STREAMS", "10")),
        sarvam_max_reconnect_attempts=int(os.getenv("SARVAM_MAX_RECONNECT_ATTEMPTS", "2")),
        sarvam_reconnect_backoff_s=float(os.getenv("SARVAM_RECONNECT_BACKOFF_S", "0.25")),
        exotel_account_sid=_env_clean("EXOTEL_ACCOUNT_SID", ""),
        exotel_api_key=_env_clean("EXOTEL_API_KEY", ""),
        exotel_api_token=_env_clean("EXOTEL_API_TOKEN", ""),
        exotel_subdomain=_env_clean("EXOTEL_SUBDOMAIN", "api.in.exotel.com"),
        exotel_caller_id=_env_clean("EXOTEL_CALLER_ID", ""),
        exotel_sender_id=_env_clean("EXOTEL_SENDER_ID", ""),
        exotel_flow_id=_env_clean("EXOTEL_FLOW_ID", ""),
        dlt_entity_id=os.getenv("DLT_ENTITY_ID", ""),
        dlt_template_dispatched_id=os.getenv("DLT_TEMPLATE_DISPATCHED_ID", ""),
        dlt_template_waiting_id=os.getenv("DLT_TEMPLATE_WAITING_ID", ""),
        dlt_template_estimate_changed_id=os.getenv("DLT_TEMPLATE_ESTIMATE_CHANGED_ID", ""),
        dlt_template_tracking_id=os.getenv("DLT_TEMPLATE_TRACKING_ID", ""),
        exotel_sms_mock=_env_bool("EXOTEL_SMS_MOCK", False),
        sms_max_retries=int(os.getenv("SMS_MAX_RETRIES", "2")),
        sms_retry_backoff_s=float(os.getenv("SMS_RETRY_BACKOFF_S", "0.25")),
        exotel_enable_greeting=_env_bool("EXOTEL_ENABLE_GREETING", True),
        exotel_greeting_text=os.getenv(
            "EXOTEL_GREETING_TEXT",
            "Triage Central emergency helpline. Please describe the emergency and your location.",
        ),
        exotel_greeting_wav_path=Path(
            os.getenv("EXOTEL_GREETING_WAV_PATH", str(BASE_DIR / "sample_audio" / "greeting_8k.wav"))
        ),
        human_agent_numbers=os.getenv("HUMAN_AGENT_NUMBERS", "+919000000999"),
        exotel_dtmf_transfer_digit=os.getenv("EXOTEL_DTMF_TRANSFER_DIGIT", "0"),
        human_transfer_mode=os.getenv("HUMAN_TRANSFER_MODE", "pstn"),
        voice_callback_max_retries=int(os.getenv("VOICE_CALLBACK_MAX_RETRIES", "2")),
        gemini_api_key=_env_clean("GEMINI_API_KEY", ""),
        gemini_model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
        gemini_enable_llm_scoring=_env_bool("GEMINI_ENABLE_LLM_SCORING", True),
        low_confidence_threshold=float(os.getenv("LOW_CONFIDENCE_THRESHOLD", "0.65")),
        min_speech_seconds=float(os.getenv("MIN_SPEECH_SECONDS", "0.6")),
        silent_rms_threshold=float(os.getenv("SILENT_RMS_THRESHOLD", "80.0")),
        repeated_call_threshold=int(os.getenv("REPEATED_CALL_THRESHOLD", "2")),
        dispatcher_username=os.getenv("DISPATCHER_USERNAME", "dispatcher"),
        dispatcher_password=os.getenv("DISPATCHER_PASSWORD", "triage112-demo"),
        supervisor_username=os.getenv("SUPERVISOR_USERNAME", "supervisor"),
        supervisor_password=os.getenv("SUPERVISOR_PASSWORD", "supervisor112-demo"),
        viewer_username=os.getenv("VIEWER_USERNAME", "auditor"),
        viewer_password=os.getenv("VIEWER_PASSWORD", "auditor112-demo"),
        auth_secret=os.getenv("AUTH_SECRET", "local-dev-triage-central-secret-key"),
        enforce_access_control=_env_bool("ENFORCE_ACCESS_CONTROL", False),
        followup_auto_enabled=_env_bool("FOLLOWUP_AUTO_ENABLED", True),
        followup_delay_seconds=float(os.getenv("FOLLOWUP_DELAY_SECONDS", "600")),
    )
