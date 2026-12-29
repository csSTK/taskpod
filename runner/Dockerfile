# Taskpod runner image (BUILD_SPEC 10.1).
# Contract for custom images: provide `git`, `claude` and `/entrypoint.sh` behaving like this one.
# Base pinned by digest (multi-arch index); Renovate updates tag and digest.
FROM ubuntu:24.04@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391

# Claude Code native build, pinned by version and SHA-256 per architecture. The checksums are in
# https://downloads.claude.ai/claude-code-releases/<version>/manifest.json (platforms.linux-x64 and
# linux-arm64); update all three together.
ARG CLAUDE_CODE_VERSION=2.1.311
ARG CLAUDE_CODE_SHA256_AMD64=86dc1fcc69498159eaf15f446613e847010f9036bfbbdffd4c49350be8489ada
ARG CLAUDE_CODE_SHA256_ARM64=2e2496c9a8065df93acb0fca2d341f59a6b8777649b2e025ab8c9bcd5eef61f3
ARG TARGETARCH
LABEL org.opencontainers.image.title="taskpod-runner" \
      io.taskpod.claude-code-version="${CLAUDE_CODE_VERSION}"

# tzdata: tests that use named time zones. PostgreSQL with PostGIS: the throwaway test database
# the entrypoint starts (no Docker in the sandbox, so no Testcontainers). No default cluster.
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends postgresql-common \
 && sed -i 's/^#\?create_main_cluster.*/create_main_cluster = false/' /etc/postgresql-common/createcluster.conf \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      git ca-certificates curl jq ripgrep build-essential tzdata \
      postgresql-16 postgresql-16-postgis-3 \
 # System libraries and fonts for Playwright's Chromium and Firefox (its Ubuntu 24.04 list). The
 # browsers themselves depend on each project's Playwright version and are downloaded per task.
      fonts-freefont-ttf fonts-ipafont-gothic fonts-liberation fonts-noto-color-emoji \
      fonts-tlwg-loma-otf fonts-unifont fonts-wqy-zenhei xvfb \
      libasound2t64 libatk-bridge2.0-0t64 libatk1.0-0t64 libatspi2.0-0t64 libcairo-gobject2 \
      libcairo2 libcups2t64 libdbus-1-3 libdrm2 libfontconfig1 libfreetype6 libgbm1 \
      libgdk-pixbuf-2.0-0 libglib2.0-0t64 libgtk-3-0t64 libnspr4 libnss3 libpango-1.0-0 \
      libpangocairo-1.0-0 libx11-6 libx11-xcb1 libxcb-shm0 libxcb1 libxcomposite1 libxcursor1 \
      libxdamage1 libxext6 libxfixes3 libxi6 libxkbcommon0 libxrandr2 libxrender1 \
 && rm -rf /var/lib/apt/lists/*

RUN groupadd --gid 10001 runner \
 && useradd --uid 10001 --gid 10001 --create-home --home-dir /home/runner --shell /bin/bash runner \
 && mkdir -p /work && chown runner:runner /work

# The native build, downloaded directly and checked against the pinned checksum, in the layout the
# official installer (install.sh) creates: the binary under ~/.local/share/claude/versions and a
# symlink in ~/.local/bin. install.sh itself is not used: it fetches the latest release first and
# lets that one download the pinned version, so nothing pinned checks what runs.
USER runner
RUN set -eu; \
    case "${TARGETARCH:-$(dpkg --print-architecture)}" in \
      amd64) platform=linux-x64; sum="${CLAUDE_CODE_SHA256_AMD64}" ;; \
      arm64) platform=linux-arm64; sum="${CLAUDE_CODE_SHA256_ARM64}" ;; \
      *) echo "unsupported architecture" >&2; exit 1 ;; \
    esac; \
    dest="/home/runner/.local/share/claude/versions/${CLAUDE_CODE_VERSION}"; \
    mkdir -p /home/runner/.local/share/claude/versions /home/runner/.local/bin; \
    curl -fsSLo "${dest}" \
      "https://downloads.claude.ai/claude-code-releases/${CLAUDE_CODE_VERSION}/${platform}/claude"; \
    echo "${sum}  ${dest}" | sha256sum -c -; \
    chmod 0755 "${dest}"; \
    ln -s "${dest}" /home/runner/.local/bin/claude; \
    /home/runner/.local/bin/claude --version
USER root
RUN ln -s /home/runner/.local/bin/claude /usr/local/bin/claude

COPY condense.jq waves.jq result.jq resets.jq usage.jq wavework.sh factory.sh beads-sync.mjs /usr/local/lib/taskpod/
# Factory packages (docs/factories.md) go into /usr/local/lib/taskpod/factories/<name>/; the
# example factory ships with the image.
COPY factories/ /usr/local/lib/taskpod/factories/
COPY --chmod=0755 entrypoint.sh /entrypoint.sh

# A turn that ends to wait for a background command looks finished to the runner, which then stops
# the session (entrypoint.sh, run_claude). So commands run in the foreground, with long timeouts,
# and the tools that only wait are denied below.
ENV HOME=/home/runner \
    PATH=/home/runner/.local/bin:/usr/local/bin:/usr/bin:/bin \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
    DISABLE_AUTOUPDATER=1 \
    CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1 \
    BASH_DEFAULT_TIMEOUT_MS=900000 \
    BASH_MAX_TIMEOUT_MS=3000000

RUN mkdir -p /etc/claude-code \
 && echo '{"permissions":{"deny":["ScheduleWakeup","Monitor","CronCreate"]}}' > /etc/claude-code/managed-settings.json

USER 10001
WORKDIR /work
ENTRYPOINT ["/entrypoint.sh"]
