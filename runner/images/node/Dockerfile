# Taskpod runner with Node.js (runner/images/README.md). Built in the release workflow.
# Node 25+ no longer bundles corepack; it is installed from npm.
ARG BASE_IMAGE=ghcr.io/csstk/taskpod-runner:latest
FROM node:26-bookworm-slim@sha256:c54438ba7af5c051f986abcbd084d07111a0c442343f3c27941806a4dddcb57c AS node

FROM ${BASE_IMAGE}
LABEL org.opencontainers.image.title="taskpod-runner-node"
USER root
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && npm install --global --prefix /usr/local corepack \
 && corepack enable --install-directory /usr/local/bin pnpm yarn \
 && node --version && npm --version
ENV COREPACK_ENABLE_DOWNLOAD_PROMPT=0
USER 10001
