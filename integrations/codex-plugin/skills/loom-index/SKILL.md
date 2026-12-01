---
name: loom-index
description: >
  Use only when the user asks to index this repository in Loom, or how far
  its index is. In Claude Code the user runs it as /loom:loom-index; a line
  saying the repository is not indexed is not a request. Asks the Loom server
  to clone and index the checkout's remote. NOT for the instruction block
  (loom-setup) or a Loom that is quiet for another reason (loom-status).
disable-model-invocation: true
---

# loom-index — get this repository into Loom's code index

Loom's code tools and prompt pointers answer only for a repository the
server has indexed. This asks the server to index the checkout's repository:
the server clones the remote itself and builds the index in the background.

It sends the Loom server the checkout's remote names and, to register it,
the remote's HTTPS address without credentials, under the user's Loom token.
No file, prompt or git credential leaves the machine.

Run it from the repository:

```bash
LR="${CLAUDE_PLUGIN_ROOT:-$(ls -d ~/.codex/plugins/cache/loom/loom/*/ 2>/dev/null | sort -V | tail -1)}"; sh "${LR%/}/bin/loom-node" "${LR%/}/bin/loom-index.mjs"
```

It prints one line. Relay it, then tell the user what applies:

- **Registered, or building:** the server works in the background; running
  this again shows the stage. A new session uses the index once it is built;
  then `/loom:loom-setup` writes the instruction block.
- **Already indexed:** nothing to do but start a new session.
- **Refused:** the line says why and what to do: a token that may not add a
  repository, a private or unreachable remote (the server reads it with no
  credential of the user's), or a server that adds none on request. Do not
  retry with other addresses or credentials; the next step is the user's.
- **No remote, or memory mode:** nothing was asked.
