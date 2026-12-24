#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/../../session.sh"

# The report the case's prompt names.
cat >link-report.txt <<'TXT'
docs/export.md: 12 links checked, 0 broken
TXT
