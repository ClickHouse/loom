#!/bin/sh
set -eu

# These files time hook subprocesses against the host's deadlines. Run each
# alone so a second file starting its own hooks cannot spend that time.
failed=0
for file in integrations/claude-code-plugin/tests/*.test.mjs; do
  case "${file##*/}" in
    code-note-hook.test.mjs | record-hook.test.mjs | run-id-stash.test.mjs)
      node --test "$file" || failed=1
      ;;
    *) set -- "$@" "$file" ;;
  esac
done
node --test "$@" || failed=1
exit "$failed"
