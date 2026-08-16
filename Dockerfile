# Python is pinned here, inside the image, so the version installed on your
# machine doesn't matter. Several dependencies (pydantic-core in particular)
# ship compiled wheels only for specific Python versions; running them in a
# container avoids a build-from-source detour on newer interpreters.

FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
        curl \
    && rm -rf /var/lib/apt/lists/*

# Requirements first, so a code change doesn't invalidate the dependency layer.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Run as a non-root user — the container holds an API key and has network access.
RUN useradd --create-home --uid 1000 nexus && chown -R nexus:nexus /app
USER nexus

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS http://localhost:8000/health || exit 1

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]


# ── Dev image ─────────────────────────────────────────────────────────────────
# Adds pytest, ruff, and fakeredis. Kept as a separate stage so the running
# services don't carry test tooling, while still letting you run the suite
# without installing anything locally:
#
#   docker compose run --rm tools pytest
#   docker compose run --rm tools python doctor.py

FROM base AS dev

USER root
COPY requirements-dev.txt .
RUN pip install --no-cache-dir -r requirements-dev.txt
USER nexus

CMD ["pytest"]
