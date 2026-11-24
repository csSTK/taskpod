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

COPY condense.jq result.jq wavework.sh /usr/local/lib/taskpod/
COPY --chmod=0755 entrypoint.sh /entrypoint.sh

ENV HOME=/home/runner \
    PATH=/home/runner/.local/bin:/usr/local/bin:/usr/bin:/bin \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
    DISABLE_AUTOUPDATER=1

USER 10001
WORKDIR /work
ENTRYPOINT ["/entrypoint.sh"]
