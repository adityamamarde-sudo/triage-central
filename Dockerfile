# =============================================================================
# TriageCentral: Production Container Deployment (Phase 7)
# Autonomous AI-Assisted Emergency Call Triage, Telephony Bridge & Hospital Network
# =============================================================================

FROM python:3.11-slim

# Set environment invariants
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SAFELINE_HOST=0.0.0.0 \
    SAFELINE_PORT=8080 \
    SAFELINE_ENV=production \
    SAFELINE_LOG_LEVEL=INFO

WORKDIR /app

# Install minimal OS dependencies for healthchecks & audio codecs
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Install optional pytest for in-container validation
RUN pip install --no-cache-dir pytest==9.1.1 anyio==4.15.1

# Copy project codebase into container
COPY . /app/

# Ensure recording and database directories exist with appropriate permissions
RUN mkdir -p /app/recordings

# Expose primary CAD and Telephony Webhook port
EXPOSE 8080

# Health check probe
HEALTHCHECK --interval=15s --timeout=5s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:8080/health || exit 1

# Start TriageCentral 7-layer server daemon
CMD ["python", "server.py"]

