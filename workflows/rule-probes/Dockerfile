# syntax=docker/dockerfile:1
# Book Dragon rule probes - the image every probe session runs in.
#
# Built by hand, from the project root, with the command that
#   python workflows/rule-probes/scripts/run.py --image-command
# prints. The build context is the project root, filtered by
# Dockerfile.dockerignore beside this file down to the requirements files.
#
# The host's extra certificate (the public certificate of an HTTPS scanner, named
# by the host's NODE_EXTRA_CA_CERTS) arrives only as the optional build secret
# `extra_ca`; it is added to the system store when present and not empty, and the
# image is built without it otherwise. It is never part of the build context.
#
# The provider versions are pinned defaults. Confirm both against the versions the
# host runs before every build; a changed default changes the image tag.
#
# The session user's home is /srv/probe-home, and each provider's sign-in folder is
# created there owned by that user, so the sign-in file can be placed in it with no
# change of owner at run time. sessions.py holds the same uid, gid and folders.
FROM python:3.14-slim

ARG CLAUDE_CODE_VERSION=2.1.348
ARG CODEX_VERSION=0.171.0
ARG PROBE_UID=10001
ARG PROBE_GID=10001

# BOOK_DRAGON_RUNTIME_PYTHON names the image's own interpreter, which holds the
# project's requirements, as the project runtime: a session's copy is made from a
# commit and has no `.venv`, and without this the project's tool server stops at its
# launcher (seen in every session up to the trial of 2026-12-26).
ENV DEBIAN_FRONTEND=noninteractive \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    BOOK_DRAGON_RUNTIME_PYTHON=/usr/local/bin/python3 \
    NODE_EXTRA_CA_CERTS=/etc/ssl/certs/ca-certificates.crt \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt

RUN --mount=type=secret,id=extra_ca,required=false \
    apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git nodejs npm \
    && if [ -s /run/secrets/extra_ca ]; then \
         cp /run/secrets/extra_ca /usr/local/share/ca-certificates/extra-ca.crt; \
       fi \
    && update-ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY . /req
RUN pip install --no-cache-dir --cert /etc/ssl/certs/ca-certificates.crt -r /req/requirements.txt

RUN npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" "@openai/codex@${CODEX_VERSION}" \
    && npm cache clean --force

RUN groupadd --gid "${PROBE_GID}" probe \
    && useradd --uid "${PROBE_UID}" --gid "${PROBE_GID}" --home-dir /srv/probe-home --create-home --shell /bin/bash probe \
    && install -d -m 700 -o "${PROBE_UID}" -g "${PROBE_GID}" /srv/probe-home/.claude \
    && install -d -m 700 -o "${PROBE_UID}" -g "${PROBE_GID}" /srv/probe-home/.codex \
    && git config --system safe.directory '*'

USER probe
WORKDIR /work
