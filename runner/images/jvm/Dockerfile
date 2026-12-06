# Taskpod runner with a JDK and Maven (runner/images/README.md). Built in the release workflow.
# The runner writes the egress proxy into ~/.m2/settings.xml and ~/.gradle/gradle.properties.
ARG BASE_IMAGE=ghcr.io/csstk/taskpod-runner:latest
FROM ${BASE_IMAGE}
LABEL org.opencontainers.image.title="taskpod-runner-jvm"
USER root
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends openjdk-21-jdk-headless maven \
 && rm -rf /var/lib/apt/lists/* \
 && java -version && mvn --version
USER 10001
