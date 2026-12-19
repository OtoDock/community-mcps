#!/usr/bin/env bash
#
# Run one entry's own test suite inside the entry's image (validate.yml runs
# it on a pull request; a maintainer runs it on a local build the same way).
#
#   .github/scripts/entry-suite.sh ENTRY IMAGE
#
# The suite runs on the packages and programs the image installs, as the
# image's own unprivileged user (1000), in a copy of the entry's folder. What
# only the image holds (a built library, a fetched model) is laid beside it,
# and never over a file of the entry. pytest is added to the container alone,
# which has no mount and no published port, and is removed at the end.
#
# Environment: PYTEST_VERSION (default 9.2.0).
set -euo pipefail

[ $# -eq 2 ] || { echo "usage: $0 ENTRY IMAGE" >&2; exit 2; }
ENTRY="${1%/}" IMAGE="$2" SUITE=""
for d in __tests__ tests; do
    if [ -d "$ENTRY/$d" ]; then SUITE="$d"; break; fi
done
[ -n "$SUITE" ] || { echo "$ENTRY has no test suite" >&2; exit 2; }
BOX="entry-suite-$(od -An -N4 -tx1 /dev/urandom | tr -d ' \n')"
trap 'docker rm -f "$BOX" >/dev/null 2>&1 || true' EXIT

echo "==> $ENTRY: $SUITE inside $IMAGE"
docker run -d --init --name "$BOX" --user 0 --shm-size 1g --entrypoint sleep "$IMAGE" infinity >/dev/null
docker exec "$BOX" mkdir /suite
tar -C "$ENTRY" --exclude=./.venv --exclude=node_modules --exclude=__pycache__ -c . \
    | docker exec -i "$BOX" tar -x --no-same-owner -C /suite
docker exec "$BOX" sh -c 'tar -C /app --exclude=__pycache__ -c . | tar -x --skip-old-files -C /suite && chown -R 1000:1000 /suite'
docker exec "$BOX" python3 -m pip install -q --no-cache-dir --disable-pip-version-check --root-user-action=ignore "pytest==${PYTEST_VERSION:-9.2.0}"
LOG="$(mktemp)"
trap 'docker rm -f "$BOX" >/dev/null 2>&1 || true; rm -f "$LOG"' EXIT
docker exec --user 1000:1000 -w /suite "$BOX" python3 -m pytest "$SUITE" -q -rs -p no:cacheprovider | tee "$LOG"
# A skip for a piece the image is built to hold means the suite did not test it.
if grep -E '^SKIPPED' "$LOG" | grep -iE "chromium not available|the kit is not built|ffmpeg (is )?not"; then
    echo "$ENTRY: tests skipped for a piece its image must hold (above)" >&2
    exit 1
fi
