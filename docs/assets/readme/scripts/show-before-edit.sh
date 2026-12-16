#!/bin/sh
# The block memory.for_file renders before an edit, with the noisy fields
# (code_state, rev, first_written) left off and the states colored.
# A fresh row prints no state. The check marks that silence, which the
# dashboard calls Current. Each note uses the server's own words.
set -eu
amber=$(printf '\033[38;2;250;179;135m')
green=$(printf '\033[38;2;166;227;161m')
dim=$(printf '\033[38;2;166;173;200m')
bold=$(printf '\033[1m')
reset=$(printf '\033[0m')

# Wipe the typed command and the cursor. The tape stays hidden until the first line is up.
printf '\033[2J\033[3J\033[H\033[?25l'

printf '%b\n' "${dim}# What the ClickHouse Loom plugin adds before Claude Code edits payments/refunds.py${reset}"
# The tape is still hidden for the first fraction of this pause.
sleep 1.2
printf '%b\n\n' "${bold}Loom: 2 memories anchored to payments/refunds.py — read before editing:${reset}"
sleep 0.6
printf '%b\n' "${amber}⚠ changed since 2d71c9e${reset}  payments/fx/rounding"
printf '%s\n' "  (its code changed since it was written,"
printf '%s\n' "  commit 2d71c9e0b5a3: check before relying on it)"
printf '%s\n' "  FX conversion rounds half to even, as the settlement bank does; never switch"
printf '%s\n' "  \`payments.fx.convert\` to ROUND_HALF_UP, or \`payments.refunds.refund\` stops"
printf '%s\n' "  matching settlement."
sleep 0.8
printf '%b\n' "${green}✓ current${reset}  billing/refunds/threshold"
printf '%s\n' "  Refunds over \$250 need a second approver; the billing console enforces it."
# The tape ends during this hold, so the shell prompt never returns on screen.
sleep 12
