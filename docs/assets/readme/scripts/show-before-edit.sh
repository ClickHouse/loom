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

printf '%b\n' "${dim}# about to edit billing.py${reset}"
sleep 0.7
printf '%b\n\n' "${bold}Loom: 2 memories anchored to billing.py — read before editing:${reset}"
sleep 0.5
printf '%b\n' "${amber}⚠ changed since 2d71c9e${reset}  payments/fx/rounding"
printf '%s\n' "  (its code changed since it was written,"
printf '%s\n' "  commit 2d71c9e0b5a3: check before relying on it)"
printf '%s\n' "  FX conversion rounds half to even; never switch"
printf '%s\n\n' "  payments.fx.convert to ROUND_HALF_UP."
sleep 0.7
printf '%b\n' "${green}✓ current${reset}  billing/refunds/threshold"
printf '%s\n\n' "  Refunds over \$250 need a second approver; the billing console enforces it."
sleep 0.7
printf '%b\n' "${dim}code moved:${reset} \`reader::fetch_rows\` is now \`reader::load_rows\`"
printf '%s\n' "  at src/reader.py:12-40"
sleep 2.8
