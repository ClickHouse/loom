#!/usr/bin/env bash
# The network fence of CI's no-network check. It changes the host's firewall and has no
# command that takes the change back: run it on a runner that is thrown away.
#
# One group is fenced. In iptables and in ip6tables a chain rejects, and counts, what a
# process of that group sends: every DNS packet, a loopback one too (the host's resolver
# listens there and would look the name up from outside the fence), and every packet
# that does not leave through `lo`. The rest of loopback stays open: the server reaches
# its ClickHouse there, and the check reaches the server.
#
#   no_network_fence.sh up                create the group, the chain and its rules
#   no_network_fence.sh gid               print the group's id
#   no_network_fence.sh run COMMAND...    run a command in the group, as the caller
#   no_network_fence.sh probe PYTHON      a lookup and two connects made through `run`
#                                         fail, and every IPv4 rule counts one of them
#   no_network_fence.sh assert-clean      fail unless every rule counted nothing
#
# `probe` zeroes the counters once it passes, so `assert-clean` after a `run` answers
# for that run. A host with no IPv6 route sends the IPv6 rules nothing, so `probe` asks
# a count of the IPv4 rules alone; `assert-clean` reads both.
set -euo pipefail

GROUP=loom-no-network
CHAIN=LOOM_NO_NETWORK
# A lookup of a public name, then a connect to a public address on the DNS port and on
# another: one attempt for each rule. An attempt that does not fail went through.
PROBE='
import socket

socket.setdefaulttimeout(5)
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
'

gid() {
  getent group "$GROUP" | cut -d: -f3
}

up() {
  local tables
  sudo groupadd "$GROUP"
  # sudo starts a command in a group its user belongs to.
  sudo usermod --append --groups "$GROUP" "$(id -un)"
  for tables in iptables ip6tables; do
    sudo "$tables" -w -N "$CHAIN"
    sudo "$tables" -w -A "$CHAIN" -p udp --dport 53 -j REJECT
    sudo "$tables" -w -A "$CHAIN" -p tcp --dport 53 -j REJECT
    sudo "$tables" -w -A "$CHAIN" ! -o lo -j REJECT
    # First in OUTPUT: no earlier rule accepts a packet of the group before the chain.
    sudo "$tables" -w -I OUTPUT -m owner --gid-owner "$GROUP" -j "$CHAIN"
  done
}

run() {
  local user
  user=$(id -un)
  # sudo gives a command its own PATH, may give it another HOME and drops the loader's
  # library path; the command keeps the caller's.
  set -- env "PATH=$PATH" "HOME=$HOME" "LD_LIBRARY_PATH=${LD_LIBRARY_PATH-}" "$@"
  if sudo -n -g "$GROUP" -u "$user" true 2>/dev/null; then
    sudo -E -g "$GROUP" -u "$user" "$@"
  else
    # This sudo starts no command in the group: root drops to the caller in the group.
    sudo -E setpriv --reuid "$user" --regid "$GROUP" --init-groups "$@"
  fi
}

fail() {
  echo "$1" >&2
  sudo iptables -w -L "$CHAIN" -v -x -n >&2
  sudo ip6tables -w -L "$CHAIN" -v -x -n >&2
  exit 1
}

# counted TABLES COMPARE WHAT: fail with WHAT unless TABLES lists the chain's three
# rules and each one's packet count passes `[ count COMPARE 0 ]`.
counted() {
  local tables=$1 compare=$2 what=$3 counts packets rules=0
  counts=$(sudo "$tables" -w -L "$CHAIN" -v -x -n | awk 'NR > 2 { print $1 }')
  for packets in $counts; do
    rules=$((rules + 1))
    if ! [ "$packets" "$compare" 0 ]; then
      fail "$tables rule $rules of $CHAIN counted $packets packets: $what"
    fi
  done
  if [ "$rules" -ne 3 ]; then
    fail "$tables lists $rules rules in $CHAIN, not 3"
  fi
}

probe() {
  run "$1" -c "$PROBE"
  counted iptables -gt "the probe did not reach it"
  sudo iptables -w -Z "$CHAIN"
  sudo ip6tables -w -Z "$CHAIN"
}

assert_clean() {
  local tables
  for tables in iptables ip6tables; do
    counted "$tables" -eq "a process inside the fence tried to leave"
  done
  echo "Every rule of $CHAIN counted nothing: no process inside the fence tried to leave."
}

case "${1:-}" in
  up) up ;;
  gid) gid ;;
  run)
    shift
    run "$@"
    ;;
  probe) probe "$2" ;;
  assert-clean) assert_clean ;;
  *)
    echo "usage: $0 up | gid | run COMMAND... | probe PYTHON | assert-clean" >&2
    exit 2
    ;;
esac
