#!/bin/sh
# Close this container's own local network (OTODOCK_LOCAL_NETWORK=closed).
#
# Run by the entrypoint while it is still root, with the one capability the
# platform adds for it (NET_ADMIN); the entrypoint drops every capability
# from the bounding set before the server's user starts, so nothing the tool
# runs (yt-dlp, the ffmpeg and the Node it starts) can take the rules back.
# Every NEW connection to a private, shared, link-local, benchmark, multicast
# or reserved address is rejected, the container's own Docker network, its
# sibling containers and its gateway included. Kept: the loopback, the
# replies to connections made to this container (the platform reaches it
# inbound), DNS (Docker's resolver forwards from this namespace, to a
# resolver that may sit on the LAN), and one opening: the platform's own
# port at each address the host of PROXY_URL resolves to, which the tool's
# hooks call. Exits non-zero when a rule did not hold, when IPv6 is up and
# cannot be closed, or when a new connection to the gateway is not refused
# by the rules: the entrypoint then writes the marker "failed" and starts
# the server all the same, and an import refuses.
#
# The marker (its first argument) is written last and names what was done:
# "closed" and the openings, one "hook <address> <port>" line each. The
# server reads it; an import refuses without it.
#
# Three limits: a LAN with global IPv6 addresses is outside the ranges
# below, so on an IPv6-enabled Docker network those hosts stay reachable by
# their global address; port 53 is accepted to every destination, so a
# program the tool runs can open TCP or UDP 53 on a private host; and the
# opening is by address and port, so everything in the container reaches
# the platform's port, as any machine that can open the dashboard does.
set -eu

MARKER="${1:?usage: close_exit.sh <marker file>}"
V4="10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10 169.254.0.0/16 0.0.0.0/8 198.18.0.0/15 224.0.0.0/4 240.0.0.0/4"
V6="fc00::/7 fe80::/10 ff00::/8 64:ff9b::/96 64:ff9b:1::/48"
IF_INET6="${CLOSE_EXIT_IF_INET6:-/proc/net/if_inet6}"
ROUTE="${CLOSE_EXIT_ROUTE:-/proc/net/route}"

# The openings: "<family> <address> <port>" lines for the host of PROXY_URL,
# by the one rule the server and the watch read it with
# (ingest/exit_marker.py, root's own file beside this script). No PROXY_URL,
# a URL with no host, or a name that does not resolve yet: no opening (the
# entrypoint's watch restarts the tool once it resolves).
APP_DIR="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)"
OPENINGS="$(VT_APP_DIR="$APP_DIR" python3 - <<'RESOLVE'
import ipaddress, os, sys

sys.path.insert(0, os.environ["VT_APP_DIR"])
from ingest.exit_marker import platform_endpoints

found = sorted((ipaddress.ip_address(a).version, a, p) for a, p in platform_endpoints())
print("\n".join(f"{version} {address} {port}" for version, address, port in found))
RESOLVE
)"

close() { # close <iptables binary> <family> <reject type> <networks>
    tool="$1"
    family="$2"
    reject="$3"
    shift 3
    "$tool" -w -F OUTPUT
    "$tool" -w -A OUTPUT -o lo -j ACCEPT
    "$tool" -w -A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
    "$tool" -w -A OUTPUT -p udp --dport 53 -j ACCEPT
    "$tool" -w -A OUTPUT -p tcp --dport 53 -j ACCEPT
    while read -r fam address port; do
        [ "$fam" = "$family" ] || continue
        "$tool" -w -A OUTPUT -d "$address" -p tcp --dport "$port" -j ACCEPT
    done <<OPENED
$OPENINGS
OPENED
    for net in "$@"; do
        "$tool" -w -A OUTPUT -d "$net" -j REJECT --reject-with "$reject"
    done
    for net in "$@"; do
        "$tool" -w -C OUTPUT -d "$net" -j REJECT --reject-with "$reject"
    done
}

# An administrative rejection, not a port one: the probe below tells it from
# a host that simply answers "closed".
# shellcheck disable=SC2086  # the lists split on purpose
close iptables 4 icmp-admin-prohibited $V4

# IPv6 on any interface but the loopback must be closed too, or the start
# stops: a container that holds an IPv6 address is never left open on it.
v6=""
if [ -r "$IF_INET6" ]; then
    while read -r _addr _index _len _scope _flags dev; do
        [ "$dev" = "lo" ] || v6=1
    done < "$IF_INET6"
fi
if [ -n "$v6" ]; then
    ip6tables -w -L OUTPUT >/dev/null 2>&1 || {
        echo "video-tools: IPv6 is up and ip6tables cannot close it" >&2
        exit 1
    }
    # shellcheck disable=SC2086
    close ip6tables 6 icmp6-adm-prohibited $V6
fi

# The rules, proven: a new connection to the default gateway must be refused
# by them (an administrative rejection), not answered by the host. The probe
# never uses an opening's port.
python3 - "$ROUTE" "$OPENINGS" <<'PROBE'
import errno, socket, sys

gateway = ""
try:
    with open(sys.argv[1]) as table:
        for line in table.read().splitlines()[1:]:
            parts = line.split()
            if len(parts) > 2 and parts[1] == "00000000":
                gateway = socket.inet_ntoa(int(parts[2], 16).to_bytes(4, "little"))
                break
except OSError:
    pass
if not gateway:
    print("video-tools: no default route, nothing to probe")
    sys.exit(0)
opened = {line.split()[2] for line in sys.argv[2].splitlines() if len(line.split()) == 3}
port = next(p for p in (9, 7, 13) if str(p) not in opened)
probe = socket.socket()
probe.settimeout(3)
try:
    probe.connect((gateway, port))
except OSError as e:
    if e.errno in (errno.EHOSTUNREACH, errno.EACCES, errno.EPERM):
        sys.exit(0)
    sys.stderr.write(f"video-tools: the gateway {gateway} answered past the rules ({e})\n")
    sys.exit(1)
sys.stderr.write(f"video-tools: a new connection to the gateway {gateway} went through\n")
sys.exit(1)
PROBE

umask 022
{
    echo "closed"
    while read -r _fam address port; do
        [ -z "$address" ] || echo "hook $address $port"
    done <<OPENED
$OPENINGS
OPENED
} > "$MARKER.new"
mv "$MARKER.new" "$MARKER"
echo "video-tools: the local network is closed"
