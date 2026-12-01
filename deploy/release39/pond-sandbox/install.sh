#!/bin/bash
# Install (or update) the pond-sandbox helper (Release 3.9). Run it in tmux, after building the image:
#   cd ~ && sudo bash /opt/uacc/current/deploy/release39/pond-sandbox/install.sh
# It installs nothing from Docker Hub and builds nothing: it takes the local image pond-sandbox:3.9.0 you built, and
# (Release 3.10) the Studio image pond-studio:3.10.0 when you built it too (without it the Studio stays off).
# Safe to run again. It stops at the first problem and says what it was. It does not restart uacc (do that after).
set -Eeuo pipefail
[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }
fail() { echo "STOP: $*" >&2; exit 1; }

SRC=$(dirname "$(readlink -f "$0")")
REL=$(readlink -f "$SRC/../../..")
HELPER_SRC="$REL/backend/pond_sandbox/helper.py"
HELPER=/usr/local/lib/pond-sandbox/helper.py
IMAGE_TAG=pond-sandbox:3.9.0
STUDIO_TAG=pond-studio:3.10.0

# 1. Only from an installed release: root-owned, nobody else can write it (never from ~/uacc or a worktree).
case "$REL" in /opt/uacc/releases/*) ;; *) fail "run this from /opt/uacc/current (it is $REL)" ;; esac
for f in "$SRC" "$REL/backend/pond_sandbox" "$HELPER_SRC" "$SRC"/pond-sandbox*; do
  [ "$(stat -c %u "$f")" = 0 ] || fail "$f is not owned by root"
  [ $(( 0$(stat -c %a "$f") & 022 )) = 0 ] || fail "$f can be written by others"
done

# 2. The uacc user must never be in the docker group: the helper is the only way to Docker.
id uacc >/dev/null 2>&1 || fail "there is no uacc user"
if id -nG uacc | tr ' ' '\n' | grep -qx docker; then
  fail "uacc is in the docker group. Remove it first: sudo gpasswd -d uacc docker (then restart uacc)"
fi

# Nor reach Docker's socket any other way (an ACL, a second group).
if runuser -u uacc -- test -w /var/run/docker.sock 2>/dev/null; then
  fail "uacc can write /var/run/docker.sock (an ACL or a group). Remove that access first"
fi

# 3. What the helper needs on the host.
for cmd in docker mkfs.ext4 mount umount /usr/bin/python3; do
  command -v "$cmd" >/dev/null || fail "$cmd is missing"
done
systemctl is-active --quiet docker || fail "Docker is not running (sudo systemctl status docker)"

# 4. The image: built locally, from a base pinned by digest. The helper runs it by this ID, never by name.
IMAGE_ID=$(docker image inspect --format '{{.Id}}' "$IMAGE_TAG" 2>/dev/null) \
  || fail "no image $IMAGE_TAG: build it first (README.md, Pond agents and the sandbox, step 2)"
[[ $IMAGE_ID =~ ^sha256:[0-9a-f]{64}$ ]] || fail "unexpected image id: $IMAGE_ID"
BASE=$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.base.name"}}' "$IMAGE_TAG")
[[ $BASE == node:24.22.1-bookworm-slim@sha256:* || $BASE == node@sha256:* ]] \
  || fail "$IMAGE_TAG was not built from node:24.22.1-bookworm-slim pinned by digest (base: $BASE)"
[ "$(docker image inspect --format '{{.Config.User}}' "$IMAGE_TAG")" = "10001:10001" ] \
  || fail "$IMAGE_TAG does not run as 10001:10001"

# 4b. Release 3.10: the Studio image, optional. The same checks; its ID goes into the config as studio_image.
STUDIO_ID=""
if docker image inspect "$STUDIO_TAG" >/dev/null 2>&1; then
  STUDIO_ID=$(docker image inspect --format '{{.Id}}' "$STUDIO_TAG")
  [[ $STUDIO_ID =~ ^sha256:[0-9a-f]{64}$ ]] || fail "unexpected image id: $STUDIO_ID"
  STUDIO_BASE=$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.base.name"}}' \
    "$STUDIO_TAG")
  [[ $STUDIO_BASE == node:24.22.1-bookworm-slim@sha256:* || $STUDIO_BASE == node@sha256:* ]] \
    || fail "$STUDIO_TAG was not built from node:24.22.1-bookworm-slim pinned by digest (base: $STUDIO_BASE)"
  [ "$(docker image inspect --format '{{.Config.User}}' "$STUDIO_TAG")" = "10001:10001" ] \
    || fail "$STUDIO_TAG does not run as 10001:10001"
else
  echo "Studio image not built: the Studio stays off (build $STUDIO_TAG, then run this again)."
fi

# 5. The group that may use the socket, and uacc in it.
getent group pond-sandbox >/dev/null || groupadd --system pond-sandbox
usermod -aG pond-sandbox uacc

# 6. Folders. Root only (0700): /srv/pond-sandbox holds every agent's image and files; only the helper and dockerd
#    (both root) use them, so no other user can read a workspace by its folder name.
install -d -o root -g root -m 0755 /usr/local/lib/pond-sandbox /etc/pond-sandbox
install -d -o root -g root -m 0700 /srv/pond-sandbox /srv/pond-sandbox/work /srv/pond-sandbox/images \
  /srv/pond-sandbox/skills /srv/pond-sandbox/locks
chmod 0700 /srv/pond-sandbox /srv/pond-sandbox/{work,images,skills,locks}  # also on a re-run over older modes

# 7. The helper, root-owned (it runs as root: never from a path uacc or an admin account can write).
install -o root -g root -m 0644 "$HELPER_SRC" "$HELPER"

# 8. The config: the image IDs and uacc's uid, one JSON object (studio_image only when the Studio image is there).
#    No key, no secret.
UACC_UID=$(id -u uacc)
/usr/bin/python3 -I -c 'import json, sys
cfg = {"image": sys.argv[1], "uacc_uid": int(sys.argv[2])}
if sys.argv[3]:
    cfg["studio_image"] = sys.argv[3]
print(json.dumps(cfg))' "$IMAGE_ID" "$UACC_UID" "$STUDIO_ID" > /etc/pond-sandbox/config.json.new
chown root:root /etc/pond-sandbox/config.json.new; chmod 0644 /etc/pond-sandbox/config.json.new
mv /etc/pond-sandbox/config.json.new /etc/pond-sandbox/config.json

# 9. The units: the socket (Pond's way in), one helper per connection, and the reap timer.
for u in pond-sandbox.socket pond-sandbox@.service pond-sandbox-reap.service pond-sandbox-reap.timer; do
  install -o root -g root -m 0644 "$SRC/$u" "/etc/systemd/system/$u"
done
systemctl daemon-reload
systemctl enable --now pond-sandbox.socket pond-sandbox-reap.timer
systemctl restart pond-sandbox.socket  # picks up a changed socket unit on a re-run

# 10. Check what was made.
SOCK=/run/pond-sandbox/pond-sandbox.sock
chmod 0755 /run/pond-sandbox  # the socket's folder: uacc must be able to reach the socket inside it
[ -S "$SOCK" ] || fail "the socket $SOCK is not there"
[ "$(stat -c '%U:%G %a' "$SOCK")" = "root:pond-sandbox 660" ] || fail "socket is $(stat -c '%U:%G %a' "$SOCK")"
id -nG uacc | tr ' ' '\n' | grep -qx pond-sandbox || fail "uacc is not in pond-sandbox"
if id -nG uacc | tr ' ' '\n' | grep -qx docker; then fail "uacc is in the docker group"; fi
/usr/bin/python3 -I -c 'import json; c = json.load(open("/etc/pond-sandbox/config.json")); print("config:", c)'

echo
echo "pond-sandbox is installed. Image $IMAGE_ID (base $BASE)."
if [ -n "$STUDIO_ID" ]; then echo "Studio image $STUDIO_ID (base $STUDIO_BASE)."; fi
echo "Next: sudo systemctl restart uacc   (so Pond picks up the pond-sandbox group), then the escape tests."
