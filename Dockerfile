# Python is pinned here, inside the image, so the version installed on your
# machine doesn't matter. Several dependencies (pydantic-core in particular)
# ship compiled wheels only for specific Python versions; running them in a
# container avoids a build-from-source detour on newer interpreters.

FROM python:3.12-slim AS deps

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

# Semgrep and the MCP SDK pin their own versions of libraries the app also
# uses, so they live in a separate virtual environment and are run as programs.
COPY requirements-tools.txt .
# The cache mount keeps finished downloads if a slow connection breaks the
# install halfway, and stays out of the image.
RUN --mount=type=cache,target=/root/.cache/pip \
    python -m venv /opt/tools \
    && PIP_NO_CACHE_DIR=false /opt/tools/bin/pip install \
        --timeout 120 --retries 10 -r requirements-tools.txt

# Run as a non-root user — the container holds an API key and has network access.
RUN useradd --create-home --uid 1000 nexus


# ── Dev image ─────────────────────────────────────────────────────────────────
# Adds pytest, ruff, and fakeredis, so you can run the suite without installing
# anything locally. The code is copied after the packages, so editing a file
# never reinstalls them.
#
#   docker compose run --rm tools pytest
#   docker compose run --rm tools python doctor.py

FROM deps AS dev

COPY requirements-dev.txt .
RUN --mount=type=cache,target=/root/.cache/pip \
    PIP_NO_CACHE_DIR=false pip install --timeout 120 --retries 10 -r requirements-dev.txt
COPY --chown=nexus:nexus . .
USER nexus

CMD ["pytest"]


# ── Runtime image ─────────────────────────────────────────────────────────────
# Last, because Docker builds the last stage when none is named. It was the dev
# stage before, so the running services carried the test tools.

FROM deps AS runtime

COPY --chown=nexus:nexus . .
USER nexus

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS http://localhost:8000/health || exit 1

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
