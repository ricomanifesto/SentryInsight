FROM python:3.11-slim@sha256:6b8e3b0f5785d409e2f24d4a6267d397592c63345005593949f2872b8d56727c

RUN useradd --create-home --shell /bin/bash agent \
    && mkdir -p /workspace/output \
    && chown -R agent:agent /workspace

COPY bundle/ /workspace/bundle/
WORKDIR /workspace
USER agent
