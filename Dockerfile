
# ==========================================
# STAGE 1: BUILDER
# ==========================================

FROM python:3.13-slim AS builder

WORKDIR /build

# Create an isolated Python environment
RUN python -m venv /opt/venv

# Activate the virtual environment for subsequent commands
ENV PATH="/opt/venv/bin:$PATH"

# Copy dependency file
COPY requirements.txt .

# Install application dependencies
RUN pip install --no-cache-dir --upgrade pip setuptools \
    && pip install --no-cache-dir -r requirements.txt


# ==========================================
# STAGE 2: RUNTIME
# ==========================================

FROM python:3.13-slim AS runtime

RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Copy installed dependencies from builder
COPY --from=builder /opt/venv /opt/venv

# Keep the runtime's vulnerable transitive packages at patched releases.
RUN /opt/venv/bin/pip install --no-cache-dir \
    "msgpack==1.2.4" \
    "urllib3==2.8.0"

ENV PATH="/opt/venv/bin:$PATH"
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

# Create a non-root user
RUN useradd --create-home appuser \
    && mkdir -p /app/uploads \
    && chown -R appuser:appuser /app

# Copy application source
COPY --chown=appuser:appuser app ./app
COPY --chown=appuser:appuser frontend ./frontend

# Switch to non-root user
USER appuser

# Application port
EXPOSE 8000

# Start FastAPI
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
