# Taskpod orchestrator image. M1 runs the reconcile loop (`taskpod worker`); the web app follows in M2.
# Base pinned by digest (multi-arch index); Renovate updates tag and digest.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

RUN groupadd --gid 10001 taskpod && useradd --uid 10001 --gid 10001 --no-create-home taskpod

WORKDIR /app
# The packages CI tested, by hash and only as wheels: building one would fetch unlocked build tools.
COPY requirements.txt ./
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.txt && rm -rf /root/.cache
COPY pyproject.toml ./
COPY src ./src
COPY alembic ./alembic
RUN pip install --no-cache-dir --no-deps --no-build-isolation . && rm -rf /root/.cache

ENV TASKPOD_ALEMBIC_DIR=/app/alembic \
    PYTHONUNBUFFERED=1

USER 10001
CMD ["taskpod", "worker"]
