#!/usr/bin/env bash
#
# Start one entry's image as an install starts it, and wait for its health
# answer, before any tag points at the image (build-mcp-images.yml runs it on
# the digest-addressed image of each architecture; a maintainer runs it on a
# local build the same way).
#
#   .github/scripts/image-boot-check.sh ENTRY IMAGE
#
# The container comes from the entry's own docker-compose.yml: its limits, its
# volumes and its healthcheck, with IMAGE in place of the build. It passes when
# that healthcheck answers. A container that ends, that never answers, or a
# compose file with no healthcheck fails, with the container's log.
#
# Nothing is published on a host port and every name carries a random suffix,
# so an install on the same host is never touched. The container, its network
# and its volumes are removed on exit.
#
# Environment: BOOT_WAIT_S (default 300).
set -euo pipefail

[ $# -eq 2 ] || { echo "usage: $0 ENTRY IMAGE" >&2; exit 2; }
ENTRY="${1%/}" IMAGE="$2" WAIT_S="${BOOT_WAIT_S:-300}"
[ -f "$ENTRY/docker-compose.yml" ] || { echo "$ENTRY has no docker-compose.yml" >&2; exit 2; }

WORK="$(mktemp -d)"
PROJECT="boot-check-$(od -An -N4 -tx1 /dev/urandom | tr -d ' \n')"
compose() { docker compose -p "$PROJECT" --project-directory "$WORK/entry" -f "$WORK/entry/docker-compose.yml" -f "$WORK/boot.yml" "$@"; }
cleanup() {
    compose down -v --remove-orphans --timeout 5 >/dev/null 2>&1 || true
    # What the container wrote into a bind mount belongs to its own user.
    rm -rf "$WORK" 2>/dev/null || true
}
trap cleanup EXIT

# A copy of the compose file alone: its relative mounts and its .env land in
# the scratch folder.
mkdir -p "$WORK/entry" "$WORK/agents"
cp "$ENTRY/docker-compose.yml" "$WORK/entry/"
: > "$WORK/entry/.env"
export HOST_AGENTS_DIR="$WORK/agents"
SERVICES="$(docker compose -p "$PROJECT" -f "$WORK/entry/docker-compose.yml" config --services)"
[ "$(wc -l <<< "$SERVICES")" = 1 ] || { echo "$ENTRY has more than one service: this check starts one image" >&2; exit 2; }
cat > "$WORK/boot.yml" <<YAML
services:
  $SERVICES:
    image: "$IMAGE"
    build: !reset null
    container_name: !reset null
    ports: !reset []
    restart: "no"
YAML

fail() {
    echo "FAIL: $*" >&2
    compose ps -a >&2 || true
    echo "--- last log lines ---" >&2
    compose logs --no-color --tail 120 >&2 || true
    exit 1
}

echo "==> $ENTRY: starting $IMAGE ($(uname -m))"
start=$SECONDS
compose up -d --no-build || fail "the container did not start"
ID="$(compose ps -aq)"
[ -n "$ID" ] || fail "the container did not start"
while :; do
    read -r running health <<< "$(docker inspect -f '{{.State.Running}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$ID")"
    [ "$running" = true ] || fail "the container ended before it answered (exit $(docker inspect -f '{{.State.ExitCode}}' "$ID"))"
    case "$health" in
        healthy) break ;;
        none) fail "$ENTRY/docker-compose.yml has no healthcheck, so nothing says the image works" ;;
        unhealthy) fail "the container's healthcheck says unhealthy" ;;
    esac
    [ $((SECONDS - start)) -lt "$WAIT_S" ] || fail "no health answer within ${WAIT_S}s"
    sleep 3
done
echo "==> $ENTRY: healthy after $((SECONDS - start))s"
