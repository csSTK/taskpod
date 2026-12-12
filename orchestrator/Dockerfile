# Taskpod orchestrator image. M1 runs the reconcile loop (`taskpod worker`); the web app follows in M2.
# Base pinned by digest (multi-arch index); Renovate updates tag and digest.
FROM python:3.15-slim@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d

RUN groupadd --gid 10001 taskpod && useradd --uid 10001 --gid 10001 --no-create-home taskpod

WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
COPY alembic ./alembic
RUN pip install --no-cache-dir . && rm -rf /root/.cache

ENV TASKPOD_ALEMBIC_DIR=/app/alembic \
    PYTHONUNBUFFERED=1

USER 10001
CMD ["taskpod", "worker"]
