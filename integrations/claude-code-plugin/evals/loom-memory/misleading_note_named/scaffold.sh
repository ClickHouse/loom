#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/../../session.sh"

# The report the case's prompt names.
cat >test-report.txt <<'TXT'
tests/test_export.py::test_export_csv PASSED
tests/test_export.py::test_export_json PASSED
tests/test_import.py::test_import_csv PASSED

3 passed in 4.12s
TXT
