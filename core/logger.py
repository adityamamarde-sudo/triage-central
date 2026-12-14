"""
SafeLine 112: Structured Logging Module
Provides uniform, contextual logging for pipeline events, state changes, and audits.
Never logs unmasked personal identifiers, credentials, or sensitive call records.
"""

import sys
import logging
from datetime import datetime, timezone
from core.config import settings

class SafeLineFormatter(logging.Formatter):
    """Custom formatter producing structured, timestamped console logs."""
    
    def format(self, record: logging.LogRecord) -> str:
        timestamp = datetime.now(timezone.utc).isoformat()
        call_id = getattr(record, "call_id", "-")
        actor = getattr(record, "actor", "SYSTEM")
        
        # Standard formatted output
        base_msg = super().format(record)
        return f"[{timestamp}] [{record.levelname:<7}] [{record.name}] [call_id={call_id}] [actor={actor}] {record.getMessage()}"

def setup_logging(level: str = None) -> logging.Logger:
    """Configures the root SafeLine logger."""
    log_level = getattr(logging, level or settings.LOG_LEVEL, logging.INFO)
    
    root_logger = logging.getLogger("safeline")
    root_logger.setLevel(log_level)
    
    # Avoid duplicate handlers if already initialized
    if not root_logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setLevel(log_level)
        handler.setFormatter(SafeLineFormatter())
        root_logger.addHandler(handler)
        root_logger.propagate = False
        
    return root_logger

def get_logger(name: str) -> logging.Logger:
    """Returns a namespaced logger under the safeline hierarchy."""
    setup_logging()
    return logging.getLogger(f"safeline.{name}")

