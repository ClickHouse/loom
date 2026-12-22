#!/usr/bin/env bash
# The network fence of CI's no-network check. It changes the host's firewall and has no
# command that takes the change back: it is for a runner that is thrown away, and `up`
# refuses anywhere but on a GitHub-hosted runner (RUNNER_ENVIRONMENT=github-hosted).
#
# One group is fenced. In iptables and in ip6tables a chain rejects, and counts, what a
# process sends on a socket made with that group as its primary one: every DNS packet,
# a loopback one too (the host's resolver listens there and would look the name up from
# outside the fence), and every packet that does not leave through `lo`. The rest of
# loopback stays open: the server reaches its ClickHouse there, and the check reaches
# the server.
#
#   no_network_fence.sh up                create the group, the chain and its rules
#   no_network_fence.sh gid               print the group's id
#   no_network_fence.sh run COMMAND...    run a command as the caller, in the group
#                                         and no other, with no way to more privileges
#   no_network_fence.sh probe PYTHON      attempts made through `run` fail, and the
#                                         rules they meet count them
#   no_network_fence.sh assert-clean      fail unless the jump into the chain is in
#                                         place and every rule counted nothing: no
#                                         packet of the group was rejected
#
# `probe` zeroes the counters once it passes, so `assert-clean` after a `run` answers
# for that run. Its attempts meet the three IPv4 rules and, on `::1`, the two DNS rules
# of IPv6. The third IPv6 rule is not shown to count: a host with no IPv6 route sends
# it nothing.
set -euo pipefail

GROUP=loom-no-network
CHAIN=LOOM_NO_NETWORK
PROBE='
import socket

socket.setdefaulttimeout(5)
# A lookup of a public name, then a connect to a public address on the DNS port and on
# another: one attempt for each IPv4 rule. An attempt that does not fail went through.
attempts = {
    "the lookup of example.com": lambda: socket.getaddrinfo("example.com", 443),
    "the connect to 1.1.1.1:53": lambda: socket.create_connection(("1.1.1.1", 53)),
    "the connect to 1.1.1.1:443": lambda: socket.create_connection(("1.1.1.1", 443)),
}
for what, attempt in attempts.items():
    try:
        attempt()
    except OSError as stopped:
        print(f"{what} failed: {stopped!r}")
    else:
        raise SystemExit(f"{what} went through the fence")
# A datagram and a connect to port 53 of ::1, for the two DNS rules of IPv6. Where
# nothing listens there they fail without the fence too, so the counts of those rules
# are the evidence, not the failure.
for kind in (socket.SOCK_DGRAM, socket.SOCK_STREAM):
    try:
        with socket.socket(socket.AF_INET6, kind) as sender:
            sender.connect(("::1", 53))
            sender.send(b"probe")
    except OSError as stopped:
        print(f"{kind.name} to port 53 of ::1 failed: {stopped!r}")
'

gid() {
  local entry
  if ! entry=$(getent group "$GROUP"); then
    echo "no group $GROUP: run \`up\` first" >&2
    exit 2
  fi
  echo "$entry" | cut -d: -f3
}

usage() {
  echo "usage: $0 up | gid | run COMMAND... | probe PYTHON | assert-clean" >&2
  exit 2
}

hosted() {
  if [ "${RUNNER_ENVIRONMENT:-}" != github-hosted ]; then
    echo "up changes this host's firewall and nothing takes that back: it runs on a" \
      "GitHub-hosted runner only (RUNNER_ENVIRONMENT=github-hosted)" >&2
    exit 2
  fi
}

up() {
  local tables
  hosted
  sudo groupadd "$GROUP"
  for tables in iptables ip6tables; do
    sudo "$tables" -w -N "$CHAIN"
    sudo "$tables" -w -A "$CHAIN" -p udp --dport 53 -j REJECT
    sudo "$tables" -w -A "$CHAIN" -p tcp --dport 53 -j REJECT
    sudo "$tables" -w -A "$CHAIN" ! -o lo -j REJECT
    # First in OUTPUT: no earlier rule accepts a packet of the group before the chain.
    sudo "$tables" -w -I OUTPUT -m owner --gid-owner "$GROUP" -j "$CHAIN"
    # What this host's backend made of the rules, for the log.
    "$tables" --version
    sudo "$tables" -w -S OUTPUT
    sudo "$tables" -w -S "$CHAIN"
  done
}

run() {
  # sudo gives a command its own PATH, may give it another HOME and drops the loader's
  # library path: the command keeps the caller's. Root then drops to the caller, with
  # the fenced group as its one group: a socket that another group of the caller opens,
  # the container runtime's among them, is closed to the command. Neither the command
  # nor a child of it gains a privilege again: a setuid or setgid program, sudo among
  # them, runs as the caller in the fenced group.
  set -- env "PATH=$PATH" "HOME=$HOME" ${LD_LIBRARY_PATH:+"LD_LIBRARY_PATH=$LD_LIBRARY_PATH"} "$@"
  sudo -E setpriv --reuid "$(id -un)" --regid "$GROUP" --clear-groups --no-new-privs "$@"
}

listing() {
  sudo iptables -w -L "$CHAIN" -v -x -n
  sudo ip6tables -w -L "$CHAIN" -v -x -n
}

fail() {
  echo "$1" >&2
  listing >&2
  exit 1
}

# counted TABLES COMPARE WHAT [RULES]: fail with WHAT unless TABLES lists the chain's
# three rules and the packet count of each of the first RULES, all three when not
# given, passes `[ count COMPARE 0 ]`.
counted() {
  local tables=$1 compare=$2 what=$3 asked=${4:-3} counts packets rules=0
  counts=$(sudo "$tables" -w -L "$CHAIN" -v -x -n | awk 'NR > 2 { print $1 }')
  for packets in $counts; do
    rules=$((rules + 1))
    if [ "$rules" -le "$asked" ] && ! [ "$packets" "$compare" 0 ]; then
      fail "$tables rule $rules of $CHAIN counted $packets packets: $what"
    fi
  done
  if [ "$rules" -ne 3 ]; then
    fail "$tables lists $rules rules in $CHAIN, not 3"
  fi
}

probe() {
  # The user and the groups a fenced command runs with, for the log.
  run id
  run "$1" -c "$PROBE"
  listing
  counted iptables -gt "the probe did not reach it"
  counted ip6tables -gt "the probe did not reach it" 2
  sudo iptables -w -Z "$CHAIN"
  sudo ip6tables -w -Z "$CHAIN"
}

assert_clean() {
  local tables
  for tables in iptables ip6tables; do
    # Without the jump no packet reaches the chain, and its counts would say nothing.
    if ! sudo "$tables" -w -C OUTPUT -m owner --gid-owner "$GROUP" -j "$CHAIN"; then
      fail "$tables has no jump from OUTPUT into $CHAIN"
    fi
    counted "$tables" -eq "the fence rejected a packet of its group"
  done
  echo "Every rule of $CHAIN counted nothing: no packet of the fenced group was rejected."
}

case "${1:-}" in
  up) up ;;
  gid) gid ;;
  run)
    shift
    [ $# -gt 0 ] || usage
    run "$@"
    ;;
  probe)
    [ $# -eq 2 ] || usage
    probe "$2"
    ;;
  assert-clean) assert_clean ;;
  *) usage ;;
esac
