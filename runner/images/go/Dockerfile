# Taskpod runner with Go (runner/images/README.md). Built in the release workflow.
ARG BASE_IMAGE=ghcr.io/csstk/taskpod-runner:latest
FROM golang:1.27-bookworm@sha256:d4287285014a0f2664e06158c254c19ac707abbdc2120e66cf6a5b6b6d29ed8f AS go

FROM ${BASE_IMAGE}
LABEL org.opencontainers.image.title="taskpod-runner-go"
USER root
COPY --from=go /usr/local/go /usr/local/go
ENV PATH=/usr/local/go/bin:/home/runner/go/bin:$PATH
RUN go version
USER 10001
