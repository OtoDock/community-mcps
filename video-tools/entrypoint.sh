#!/bin/bash
# The container starts as root for one job: when the platform asks for the
# local network closed (OTODOCK_LOCAL_NETWORK=closed), close_exit.sh closes
# this container's own exit with the one capability the platform adds for
# it. Then every capability leaves the bounding set and the script runs
# itself again as `mcp`, the user the server and everything it starts run as.
#
# The marker (/run/video-tools/network, root's file) tells the server what
# was done: "closed" with the openings, "open" (the admin opened the local
# network), "failed" (the close did not hold on this host), or nothing at all
# (a platform before 2.0 sets no variable, and the exit stays as it was). An
# import refuses unless it says "closed" or "open". A close that fails does
# not stop the start: renders and the other tools run all the same,
# and only imports refuse, saying why.
set -e

# The suite names its own two places (test_ingest_entrypoint.py); the image
# sets neither, so the defaults are root's own.
MARKER_DIR="${VIDEO_TOOLS_RUN_DIR:-/run/video-tools}"
MARKER="$MARKER_DIR/network"
CLOSE_EXIT="${VIDEO_TOOLS_CLOSE_EXIT:-/app/close_exit.sh}"

if [ "$(id -u)" = "0" ]; then
  # A restart keeps the container's files: the last start's marker goes
  # before anything reads it.
  mkdir -p "$MARKER_DIR"
  chmod 0755 "$MARKER_DIR"
  rm -f "$MARKER" "$MARKER.new"
  case "${OTODOCK_LOCAL_NETWORK:-}" in
    closed)
      "$CLOSE_EXIT" "$MARKER" || {
        echo "video-tools: the local network could not be closed; the tool starts and imports refuse" >&2
        rm -f "$MARKER" "$MARKER.new"
        (umask 022 && echo "failed" > "$MARKER")
      }
      ;;
    open)
      (umask 022 && echo "open" > "$MARKER")
      ;;
  esac
  export HOME=/home/mcp USER=mcp LOGNAME=mcp
  exec setpriv --reuid=mcp --regid=mcp --init-groups --bounding-set=-all \
    --inh-caps=-all --no-new-privs -- "$0" "$@"
fi

# A command given to the container (a maintainer's smoke run, a shell) runs
# in place of the server, as `mcp` after the same close, in the image's
# working folder.
if [ "$#" -gt 0 ]; then
  exec "$@"
fi

cd /app
python server.py &
SERVER_PID=$!

# The opening of a closed exit is the platform's address as it resolved at
# this start. The watch ends when that address moved (the platform's
# container was made again) and no render runs: the container then
# restarts, and the next start opens the new address.
WATCH_PID=""
if [ -f "$MARKER" ] && [ "$(head -n 1 "$MARKER")" = "closed" ]; then
  python -m ingest.exit_watch "$MARKER" &
  WATCH_PID=$!
fi

stop() {
  kill -TERM "$SERVER_PID" 2>/dev/null || true
  [ -z "$WATCH_PID" ] || kill -TERM "$WATCH_PID" 2>/dev/null || true
  wait "$SERVER_PID" 2>/dev/null || true
}
trap 'stop; exit 0' TERM INT

# Whichever ends first decides: the server's own exit ends the container,
# and so does the watch when it says the address moved (its exit 3).
rc=0
wait -n || rc=$?
if kill -0 "$SERVER_PID" 2>/dev/null; then
  if [ "$rc" = "3" ]; then
    echo "video-tools: the platform's address moved; restarting to open it" >&2
    stop
    exit 1
  fi
  echo "video-tools: the watch of the platform's address ended ($rc); the server runs on" >&2
  WATCH_PID=""
  rc=0
  wait "$SERVER_PID" || rc=$?
fi
[ -z "$WATCH_PID" ] || kill -TERM "$WATCH_PID" 2>/dev/null || true
exit "$rc"
