// What the code hook prints for a call it lets run, per client: the only allow
// literals, so every path that lets a call run prints the same bytes. No
// imports: the code hook's entry loads this before anything that could fail or
// hang, and each adapter's ALLOW_OUTPUT is read from it. Claude Code and Codex
// read empty output as allow.
export const ALLOW_BY_CLIENT = Object.freeze({ "claude-code": "", codex: "" });
