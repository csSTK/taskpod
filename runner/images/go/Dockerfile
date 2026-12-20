# Taskpod runner with Go (runner/images/README.md). Built in the release workflow.
ARG BASE_IMAGE=ghcr.io/csstk/taskpod-runner:latest
FROM golang:1.27-bookworm@sha256:d545147393d9f53226bb60624f0f53a6173493c9d3eb456ec800e15b9152036e AS go

FROM ${BASE_IMAGE}
LABEL org.opencontainers.image.title="taskpod-runner-go"
USER root
COPY --from=go /usr/local/go /usr/local/go
ENV PATH=/usr/local/go/bin:/home/runner/go/bin:$PATH
RUN go version
USER 10001
