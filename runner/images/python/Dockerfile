# Taskpod runner with Python and uv (runner/images/README.md). Built in the release workflow.
ARG BASE_IMAGE=ghcr.io/csstk/taskpod-runner:latest
FROM ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 AS uv

FROM ${BASE_IMAGE}
LABEL org.opencontainers.image.title="taskpod-runner-python"
USER root
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      python3 python3-dev python3-venv python3-pip python-is-python3 libpq-dev \
 && rm -rf /var/lib/apt/lists/*
COPY --from=uv /uv /uvx /usr/local/bin/
RUN python --version && uv --version
USER 10001
