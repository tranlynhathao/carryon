# The agent's container in the test: Codex CLI (Apache-2.0) set up to ask the model beside the
# cluster. Build in a folder holding codex/ (the release's package), and these files.
FROM python:3.13-slim
COPY codex /opt/codex
COPY config.toml instructions.md hooks.json /etc/codex-test/
ENV PATH=/opt/codex/bin:$PATH
