# ============================================
# Stage 1: Dependencies - Install Python deps
# ============================================
FROM python:3.11.11-slim AS deps

# Set working directory
WORKDIR /app

# Install system-level dependencies for audio and TTS/ASR
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        ffmpeg \
        libsndfile1 \
        libasound2-dev \
        portaudio19-dev \
        git \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# Copy dependency files
COPY pyproject.toml setup.py* LICENSE LICENSE-MIT ./
COPY rex/ ./rex/

# Install Python dependencies (CPU-only by default)
# Select the CPU wheels before installing the application.
RUN pip install --no-cache-dir --upgrade 'pip>=25.3' 'setuptools>=84.1.0' wheel && \
    pip install --no-cache-dir torch==2.15.0 torchvision==0.29.2 torchaudio==2.11.1 \
        --index-url https://download.pytorch.org/whl/cpu && \
    pip install --no-cache-dir -e .

# ============================================
# Stage 2: Runtime - Minimal runtime image
# ============================================
FROM python:3.11.11-slim AS runner

WORKDIR /app

# Install only runtime system dependencies (smaller than deps stage)
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        ffmpeg \
        libsndfile1 \
        libasound2 \
        libportaudio2 \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# Copy Python environment from deps stage
COPY --from=deps /usr/local/lib/python3.11/site-packages /usr/local/lib/python3.11/site-packages
COPY --from=deps /usr/local/bin /usr/local/bin

# Copy only production-required files (allowlist replaces broad COPY . .)
# Runtime mounts expected:
#   /app/config/rex_config.json  — runtime configuration (bind-mount or secret)
#   /app/Memory/                 — per-user memory profiles (volume)
#   /app/models/                 — downloaded ML models (volume)
#   /app/transcripts/            — voice transcripts (volume)
#   /app/logs/                   — application logs (volume)
COPY rex/ ./rex/
COPY rex_speak_api.py rex_loop.py voice_loop.py ./
COPY pyproject.toml setup.py* LICENSE LICENSE-MIT ./
COPY config/rex_config.example.json ./config/
COPY assets/ ./assets/

# Create non-root user for security
RUN useradd -m -u 1000 -s /bin/bash rex && \
    mkdir -p /app/Memory /app/logs /app/transcripts /app/models && \
    chown -R rex:rex /app

# Switch to non-root user
USER rex

# Environment variables (set sensible defaults for containers)
ENV PYTHONUNBUFFERED=1 \
    ASKREX_DEVELOPER_CONTAINER=1 \
    LOG_LEVEL=INFO

# Mountable volumes for persistent state
VOLUME ["/app/Memory", "/app/models", "/app/transcripts"]

# Expose ports (if using Flask APIs)
EXPOSE 5000

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD python -m rex doctor --healthcheck

# Default command: use the module entrypoint
CMD ["python", "-m", "rex"]
