# Taskpod runner image (BUILD_SPEC 10.1).
# Contract for custom images: provide `git`, `claude` and `/entrypoint.sh` behaving like this one.
FROM ubuntu:24.04

ARG CLAUDE_CODE_VERSION=2.1.311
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

# Official native installer, pinned. Installs into the runner user's home.
USER runner
RUN curl -fsSL https://claude.ai/install.sh | bash -s "${CLAUDE_CODE_VERSION}" \
 && /home/runner/.local/bin/claude --version
USER root
RUN ln -s /home/runner/.local/bin/claude /usr/local/bin/claude

COPY condense.jq waves.jq result.jq resets.jq usage.jq wavework.sh /usr/local/lib/taskpod/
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
