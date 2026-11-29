ARG BASE
FROM ${BASE}
# Pond's sandbox image (Release 3.9). Build it on the server, from the base pinned by digest:
#   sudo docker build --pull=false --build-arg BASE=node:24.22.1-bookworm-slim@sha256:<digest> \
#       -t pond-sandbox:3.9.0 /opt/uacc/current/deploy/release39/pond-sandbox
# Nothing from the repo is copied in and no secret is ever put in it. The helper runs it by its local image ID with
# --pull never, no network, a read-only root and user 10001.
ARG BASE
LABEL org.opencontainers.image.base.name="${BASE}"
# Refuse a base that is not pinned by digest, or a Node under the CVE floor (24.22.1).
RUN case "${BASE}" in *@sha256:*) ;; *) echo "BASE must be pinned by digest (name@sha256:...)" >&2; exit 1 ;; esac \
 && [ "$(node --version)" = "v24.22.1" ]
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 git jq ripgrep zip unzip file sqlite3 procps less \
 && rm -rf /var/lib/apt/lists/*
# The base image's own `node` user (uid 1000) and /home are removed: the sandbox user is the only one.
RUN userdel node \
 && rm -rf /home \
 && groupadd --gid 10001 sandbox \
 && useradd --uid 10001 --gid 10001 --home-dir /workspace --no-create-home --shell /usr/sbin/nologin sandbox
ENTRYPOINT []
WORKDIR /workspace
USER 10001:10001
