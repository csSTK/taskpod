# Taskpod runner with Go (runner/images/README.md). Built in the release workflow.
ARG BASE_IMAGE=ghcr.io/csstk/taskpod-runner:latest
FROM golang:1.27-bookworm@sha256:ce59b41415e2524ae99926fe1f37ce48ba8c194dcbd2a56a65436cdcefa2bd34 AS go

FROM ${BASE_IMAGE}
LABEL org.opencontainers.image.title="taskpod-runner-go"
USER root
COPY --from=go /usr/local/go /usr/local/go
ENV PATH=/usr/local/go/bin:/home/runner/go/bin:$PATH
RUN go version
USER 10001
