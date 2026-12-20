# Taskpod runner with Python and uv (runner/images/README.md). Built in the release workflow.
ARG BASE_IMAGE=ghcr.io/csstk/taskpod-runner:latest
FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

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
