
# syntax=docker/dockerfile:1

# ==========================================
# STAGE 1: BUILDER
# ==========================================

FROM python:3.13-slim AS builder

WORKDIR /build

# Configure pip network timeout and retries
ENV PIP_DEFAULT_TIMEOUT=120
ENV PIP_RETRIES=10

# Create an isolated Python environment
RUN python -m venv /opt/venv

# Use the virtual environment
ENV PATH="/opt/venv/bin:$PATH"

# Copy dependency file separately for better layer caching
COPY backend/requirements.txt ./requirements.txt

# Upgrade global Python packaging tools
# This also updates pip bundled dependencies in the base image
RUN --mount=type=cache,target=/root/.cache/pip \
    python -m pip install \
    --timeout 120 \
    --retries 10 \
    --upgrade pip setuptools

# Upgrade packaging tools inside the virtual environment
RUN --mount=type=cache,target=/root/.cache/pip \
    /opt/venv/bin/python -m pip install \
    --timeout 120 \
    --retries 10 \
    --upgrade pip setuptools

# Install application dependencies
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install \
    --timeout 120 \
    --retries 10 \
    -r requirements.txt

# Upgrade patched transitive dependencies
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install \
    --timeout 120 \
    --retries 10 \
    --upgrade \
    "msgpack>=1.2.4" \
    "urllib3>=2.8.0"

# Verify dependency consistency
RUN pip check

# Verify installed dependency versions
RUN pip show pip setuptools msgpack urllib3


# ==========================================
# STAGE 2: RUNTIME
# ==========================================

FROM python:3.13-slim AS runtime

# Configure pip network timeout and retries
ENV PIP_DEFAULT_TIMEOUT=120
ENV PIP_RETRIES=10

# Update operating system packages
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Upgrade global pip and setuptools in runtime image
# Important: the runtime image has its own pip installation
RUN python -m pip install \
    --timeout 120 \
    --retries 10 \
    --upgrade pip setuptools

# Copy installed Python dependencies
COPY --from=builder /opt/venv /opt/venv

# Configure Python environment
ENV PATH="/opt/venv/bin:$PATH"
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

# Create non-root application user, upload directory, and log directory
RUN useradd --create-home appuser \
    && mkdir -p /app/uploads /app/logs \
    && chown -R appuser:appuser /app

# Copy application source code
COPY --chown=appuser:appuser backend/app ./backend/app
COPY --chown=appuser:appuser frontend ./frontend

# Run application as non-root user
USER appuser

# Expose FastAPI application port
EXPOSE 8000

# Start FastAPI application
CMD ["uvicorn", "--app-dir", "backend", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

