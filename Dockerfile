# =====================================================================
#  OpenMailBot (OMB) - one container, both servers
#
#    Backend API + admin dashboard  -> port 5051   (backend/main.py)
#    Agent chat UI                  -> port 9003   (agent_backend/main.py)
#
#  Build & start:   docker compose up -d --build
#  Admin password:  docker logs openmailbot      (printed ONCE on first start)
# =====================================================================
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# build-essential : compiles wheels that have no prebuilt binary
# tesseract-ocr   : OCR for image attachments
# sqlite3         : lets you reset the admin password from inside the container
# curl            : health check
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
        build-essential curl sqlite3 tesseract-ocr \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# --- Python requirements (same set as run.sh) ---------------------------
# Only the requirement files are copied first, so code changes don't
# reinstall everything.
COPY requirements.txt ./requirements.txt
COPY agent_backend/requirements.txt ./agent_backend/requirements.txt

# CPU-only PyTorch first: sentence_transformers would otherwise pull the
# multi-GB CUDA build. Remove this line if you need GPU support.
RUN pip install --upgrade pip setuptools wheel \
 && pip install torch --index-url https://download.pytorch.org/whl/cpu \
 && pip install \
        -r requirements.txt \
        -r agent_backend/requirements.txt \
        itsdangerous langchain_anthropic langchain_groq langchain_google_genai \
        langchain_ollama llama-index-readers-file google-auth-oauthlib

# --- Application code ---------------------------------------------------
COPY . .
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

# Run as an unprivileged user. Everything the servers write goes to /data
# (a volume); docker-entrypoint.sh links it into the code folders.
RUN useradd --create-home --uid 1000 omb \
 && chmod +x /usr/local/bin/docker-entrypoint.sh \
 && mkdir -p /data \
 && chown -R omb:omb /app /data

USER omb
VOLUME ["/data"]
EXPOSE 5051 9003

HEALTHCHECK --interval=30s --timeout=5s --start-period=300s --retries=3 \
    CMD curl -fsS http://127.0.0.1:5051/health && curl -fsS http://127.0.0.1:9003/health || exit 1

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
