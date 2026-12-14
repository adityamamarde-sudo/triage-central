"""
SafeLine 112: Central Configuration Module
Reads configuration from environment variables with safe defaults.
Supports optional .env loading via python-dotenv if present.
"""

import os
from pathlib import Path

# Base directory of the project
BASE_DIR = Path(__file__).resolve().parent.parent

# Attempt to load .env if python-dotenv is installed and file exists
try:
    from dotenv import load_dotenv
    env_file = BASE_DIR / ".env"
    if env_file.exists():
        load_dotenv(dotenv_path=env_file)
except ImportError:
    pass

class Settings:
    """Application settings class with safe fallback values."""
    
    # Server configuration
    HOST: str = os.getenv("SAFELINE_HOST", "0.0.0.0")
    PORT: int = int(os.getenv("SAFELINE_PORT", "8080"))
    ENV: str = os.getenv("SAFELINE_ENV", "development")
    DEBUG: bool = os.getenv("SAFELINE_DEBUG", "true").lower() in ("true", "1", "yes")
    
    # Database configuration
    DB_PATH: str = os.getenv("SAFELINE_DB_PATH", str(BASE_DIR / "safeline112.db"))
    
    # Structured Logging
    LOG_LEVEL: str = os.getenv("SAFELINE_LOG_LEVEL", "INFO").upper()
    
    # Queue Formula Constants (Phase 4)
    QUEUE_ALPHA: float = float(os.getenv("SAFELINE_QUEUE_ALPHA", "0.05"))
    SCORE_CAP: float = float(os.getenv("SAFELINE_SCORE_CAP", "15.0"))
    MAX_WAIT_SECONDS: float = float(os.getenv("SAFELINE_MAX_WAIT_SECONDS", "1800.0"))
    MAX_RANK_SCORE: float = float(os.getenv("SAFELINE_MAX_RANK_SCORE", "100.0"))
    
    # Callback Policy (Phase 4)
    CALLBACK_MAX_RETRIES: int = int(os.getenv("SAFELINE_CALLBACK_MAX_RETRIES", "3"))
    CALLBACK_RETRY_INTERVAL_SEC: float = float(os.getenv("SAFELINE_CALLBACK_RETRY_INTERVAL_SEC", "15.0"))
    
    # Hybrid AI Assistant & Handover Configuration (Phase 5)
    AI_ASSISTANT_DISCLOSURE: str = "I am an automated emergency intake assistant. I am gathering key details for immediate dispatch."
    AI_ASSISTANT_NAME: str = "TriageCentral AI Voice Assistant"
    
    # Feature Flags (Adapters kept disabled or mock by default)
    ENABLE_ASR: bool = os.getenv("SAFELINE_ENABLE_ASR", "false").lower() in ("true", "1")
    ASR_PROVIDER: str = os.getenv("SAFELINE_ASR_PROVIDER", "mock")
    ENABLE_TELEPHONY: bool = os.getenv("SAFELINE_ENABLE_TELEPHONY", "false").lower() in ("true", "1")
    TELEPHONY_ADAPTER: str = os.getenv("SAFELINE_TELEPHONY_ADAPTER", "webhook_bridge")
    ENABLE_LOCAL_SLM: bool = os.getenv("SAFELINE_ENABLE_LOCAL_SLM", "false").lower() in ("true", "1")
    SLM_PROVIDER: str = os.getenv("SAFELINE_SLM_PROVIDER", "mock")
    
    # Application Metadata
    APP_NAME: str = "TriageCentral"
    APP_VERSION: str = "1.0.0-phase5"
    API_PREFIX: str = "/api/v1"

# Singleton instance
settings = Settings()

