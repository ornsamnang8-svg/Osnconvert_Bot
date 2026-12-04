# syntax=docker/dockerfile:1
FROM python:3.13-slim

# Install FFmpeg and CA certificates only (minimal attack surface)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Create non-privileged application user
RUN useradd -m -u 1000 -s /usr/sbin/nologin appuser

WORKDIR /app

# Install Python requirements
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Ensure deno binary installed by deno wheel is on PATH and prevent runtime .pyc writes
ENV PATH="/home/appuser/.local/bin:/usr/local/bin:$PATH"
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1
ENV DATA_DIR=/app/data

# Prepare private writable data directory only
RUN mkdir -p /app/data && chown -R appuser:appuser /app/data && chmod 700 /app/data

# Copy application source code as root-owned read-only so appuser cannot tamper with code
COPY link2media/ /app/link2media/
RUN chown -R root:root /app/link2media && chmod -R a-w /app/link2media

USER appuser

CMD ["python", "-m", "link2media.main"]
