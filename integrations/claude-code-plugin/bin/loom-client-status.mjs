#!/usr/bin/env node
// A plugin-only client's status check. No Loom checkout, Python or SDK needed.
import { readdirSync, statSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  instructionStatus,
  missingBlockMessage,
  noBlockReason,
  setupMode,
  setupPointers,
} from "../lib/agent-instructions.mjs";
import {
  agentMode,
  decodeTokenClaims,
  gitToplevel,
  loomConfig,
  loomConfigPath,
  loomTokenPath,
  normalizeUrl,
  requestJson,
  resolveScope,
  resolveServerUrl,
  tokenLookup,
  unknownRecallValue,
} from "../lib/loom-client.mjs";
import {
  entryIsFixed,
  helperEnvHidden,
  helperToken,
  installMode,
  installPointers,
  installRecall,
  ranAsPlugin,
  sameServer,
  statusServerUrl,
} from "../lib/plugin-options.mjs";
import { serverVersionMessage } from "../lib/server-version.mjs";

// A flusher job, or a hook payload handed to hooks/loom-record.mjs (lib/flush-job.mjs).
const JOB_RE = /^loom-(?:flush|record-[A-Za-z]+)-\d{13}-\d+\.json$/;
const WRITER_ROLES = new Set(["writer", "admin", "jwt", "org_admin", "platform_admin"]);
/** What the `source` line calls a `tokenLookup` kind. */
function tokenSourceName(kind) {
  if (kind === "config") return loomConfigPath();
  if (kind === "file") return loomTokenPath();
  return { env: "LOOM_API_KEY", agent: "the workload-token exchange", option: "the plugin's install option" }[kind];
}

function staleFlushCount(directory, now) {
  try {
    return readdirSync(directory).filter((name) => {
      if (!JOB_RE.test(name)) return false;
      try {
        return now - statSync(join(directory, name)).mtimeMs > 600_000;
      } catch {
        return false;
      }
    }).length;
  } catch {
    return 0;
  }
}

export async function clientStatus({
  serverUrl,
  token,
  scope,
  tokenKind = "",
  // Where the MCP header helper is not given LOOM_API_KEY (`helperEnvHidden`):
  // the token it sends (`helperToken`) and the `url` saved beside a config
  // token. Unset where the `source` line compares nothing.
  mcpToken,
  configUrl = "",
  // The server an agent's exchange went to: the hooks' server, which may
  // differ from the MCP entry's checked here.
  exchangeUrl = serverUrl,
  // Where the checkout's instruction block stands (`instructionStatus`);
  // unset outside a checkout and where setup writes no block.
  instructions,
  // A prompt-recall setting that names no mode (`unknownRecallValue`); "" for
  // one that does.
  unknownRecall = "",
  fetchImpl = fetch,
  now = Date.now(),
  tempDirectory = tmpdir(),
} = {}) {
  const checks = [];
  const add = (name, grade, detail) => checks.push({ name, grade, detail });
  const health = await requestJson(`${serverUrl}/v1/health`, { method: "GET", timeoutMs: 5000, fetchImpl });
  if (health.status === 200) {
    add("server", "PASS", `${serverUrl} answers; build ${health.body?.build_commit || "unknown"}`);
    // The SessionStart line, here too: a check only when the server is older.
    const older = serverVersionMessage(health.body, { serverUrl });
    if (older) add("server version", "WARN", older);
  } else {
    add(
      "server",
      "FAIL",
      health.status
        ? `${serverUrl} answered HTTP ${health.status}`
        : `cannot reach ${serverUrl}: ${health.error || "network error"}`,
    );
  }

  const claims = decodeTokenClaims(token);
  const validJwt = Boolean(token && token.split(".").length === 3 && Object.keys(claims).length);
  if (!token && agentMode()) {
    add(
      "token",
      "FAIL",
      `no Loom token: the workload-token exchange at ${exchangeUrl} failed (agent mode, LOOM_CLIENT_ID)`,
    );
  } else if (!validJwt) {
    add("token", "FAIL", token ? "token is not a readable JWT" : "no Loom token resolved");
  } else if (typeof claims.exp === "number" && claims.exp * 1000 <= now) {
    add("token", "FAIL", "token has expired");
  } else {
    add("token", "PASS", `${claims.sub || "unknown subject"} @ ${claims.org || "unknown org"}`);
  }
  if (tokenKind) {
    // The MCP header helper sends the saved token to this server, whatever
    // the lookup here resolved: another token than this check's, none, or a
    // config token saved for another server.
    const saved = normalizeUrl(configUrl);
    let warn = "";
    if (mcpToken !== undefined && mcpToken !== token) {
      warn = `; the loom MCP tools read ${loomConfigPath()}, then ${loomTokenPath({})}, and ${mcpToken ? "send another token" : "find no token"}`;
    } else if (saved && !sameServer(saved, serverUrl)) {
      warn = `${tokenKind === "config" ? ", which" : `; ${loomConfigPath()}`} names ${saved}; this check uses ${serverUrl}`;
    }
    add("source", warn ? "WARN" : "PASS", `token from ${tokenSourceName(tokenKind)}${warn}`);
  }

  if (health.status === 200 && checks.find((c) => c.name === "token")?.grade === "PASS") {
    const auth = await requestJson(`${serverUrl}/v1/namespace.list_mine`, {
      body: { org: scope.org },
      token,
      timeoutMs: 10000,
      fetchImpl,
    });
    if (auth.status === 200 && Array.isArray(auth.body?.rows)) {
      const rows = auth.body.rows;
      add("auth", "PASS", `token accepted; ${rows.length} namespace(s) listed`);
      const row = rows.find((item) => item.namespace === scope.namespace && item.status !== "pending");
      if (row && WRITER_ROLES.has(row.role)) {
        add("namespace", "PASS", `${scope.namespace} has ${row.role} grant for hook writes`);
      } else {
        add("namespace", "FAIL", `${scope.namespace} has no listed writer grant`);
      }
    } else if (auth.status === 401 || auth.status === 403) {
      add("auth", "FAIL", `server rejected token (HTTP ${auth.status})`);
    } else {
      add(
        "auth",
        "WARN",
        auth.status
          ? `namespace.list_mine answered HTTP ${auth.status}`
          : `namespace.list_mine unreachable: ${auth.error || "network error"}`,
      );
    }
  } else {
    add("auth", "WARN", "skipped until server and token pass");
  }

  const stranded = staleFlushCount(tempDirectory, now);
  add(
    "flush",
    stranded ? "WARN" : "PASS",
    stranded ? `${stranded} capture job(s) older than ten minutes in ${tempDirectory}` : "no stale capture jobs",
  );
  if (instructions) {
    const { file, state, client } = instructions;
    // The PASS line names the rule that makes Claude Code read an AGENTS.md,
    // for a person whose own files or settings keep it from doing so.
    const rule =
      client === "claude-code" && file.endsWith("AGENTS.md")
        ? "; Claude Code reads AGENTS.md where it finds no CLAUDE.md, or through one that imports it"
        : "";
    if (state === "current") add("instructions", "PASS", `${file} holds the Loom instruction block${rule}`);
    else add("instructions", "WARN", missingBlockMessage(file, state, client));
  }
  if (unknownRecall) {
    add(
      "prompt recall",
      "WARN",
      `the prompt recall is set to "${unknownRecall}", which is not \`first\`, \`on\` or \`off\`, so it is off; ` +
        "set the `prompt_recall` option or LOOM_PROMPT_RECALL to one of them",
    );
  }
  const required = ["server", "token", "auth", "namespace"];
  return {
    ok: required.every((name) => checks.some((check) => check.name === name && check.grade === "PASS")),
    checks,
  };
}

if (process.env.LOOM_HOOK_NO_MAIN !== "1") {
  const { token, kind } = tokenLookup();
  // Under Codex the MCP entry's URL is unknown here: the check runs against
  // the hooks' server. The source line compares the saved token where the
  // helper lacks LOOM_API_KEY, which the SessionStart hook recorded: this
  // shell has no CLAUDE_PLUGIN_ROOT.
  const fixed = entryIsFixed();
  const envHidden = helperEnvHidden(process.env, ranAsPlugin());
  const config = loomConfig();
  const root = gitToplevel(process.cwd());
  const mode = setupMode(process.env, installMode());
  const result = await clientStatus({
    serverUrl: fixed ? resolveServerUrl() : statusServerUrl(),
    token,
    scope: resolveScope(process.cwd()),
    tokenKind: kind,
    mcpToken: envHidden ? helperToken(config.token) : undefined,
    configUrl: envHidden && String(config.token || "").trim() ? config.url : "",
    exchangeUrl: resolveServerUrl(),
    instructions:
      root && !noBlockReason(root, mode)
        ? instructionStatus(root, fixed ? "codex" : "claude-code", setupPointers(process.env, installPointers()))
        : undefined,
    // The option reaches hooks alone: the one the last SessionStart saved
    // stands in for it, below the variable as for the hooks. Code mode has
    // no recall for the setting to turn off.
    unknownRecall:
      mode === "code"
        ? ""
        : unknownRecallValue({
            LOOM_PROMPT_RECALL: process.env.LOOM_PROMPT_RECALL,
            CLAUDE_PLUGIN_OPTION_PROMPT_RECALL: process.env.CLAUDE_PLUGIN_OPTION_PROMPT_RECALL || installRecall(),
          }),
  });
  process.stdout.write(`${JSON.stringify(result, null, 2)}\n`);
  if (!result.ok) process.exitCode = 1;
}
