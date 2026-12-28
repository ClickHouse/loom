// A launcher that knows the case supplies its full key for this session. Only
// that setting can name a row. The prompt is checked locally for the same ID.
import { okBody, pluginMode, postBoundedResult, redactSecrets, repoHeader, resolveServerUrl } from "./loom-client.mjs";
import { RECALL_HEADER, recalledDataBlock } from "./prompt-recall.mjs";
import { answeredCall, noteCall, recallHeaders } from "./recall-gate.mjs";

export function caseKey(env = process.env) {
  const key = String(env.LOOM_CASE_KEY || "").trim();
  return key && pluginMode(env) === "memory" ? key : "";
}

// A malformed setting still leaves broad recall off. A second case in the
// prompt makes the intended one ambiguous.
export function caseInPrompt(key, prompt, token) {
  if (key.length > 160 || !/^(?:[\w-]+\/)+[A-Za-z][A-Za-z0-9]*-\d+$/.test(key) || redactSecrets(key, token) !== key)
    return false;
  const ids = new Set(prompt.match(/(?<![\w-])[A-Za-z][A-Za-z0-9]*-\d+(?![\w-])/g));
  return ids.size === 1 && ids.has(key.split("/").at(-1));
}

const fields = [
  "value",
  "memory_type",
  "sensitivity",
  "fact_scope",
  "stage",
  "tags",
  "agent",
  "status",
  "confidence",
  "expires_at",
  "valid_at",
  "valid_to",
  "source_gone",
  "rederiving",
];

// An exact read can serve rows that automatic recall must leave out. The
// server omits fact_scope for unscoped rows (same_repository in fact_scope.py).
function applies(row, repoIds) {
  if (!["episodic", "semantic"].includes(row.memory_type)) return false;
  if (!["", "low", "medium"].includes(row.sensitivity) || !["", "decided"].includes(row.stage)) return false;
  if (row.fact_scope !== undefined && row.fact_scope !== "everywhere") return false;
  if (!repoIds.length) return true;
  if (!Array.isArray(row.tags)) return false;
  const repos = row.tags.filter((t) => typeof t === "string" && t.startsWith("repo:"));
  return !repos.length || repoIds.some((id) => repos.includes(`repo:${id}`));
}

// A case match says nothing about whether the old observation still holds.
// Show just the lead, whole, as quoted data inside the usual recall fence.
function caseText(row, key, { token, minConf, maxChars, repoIds }) {
  const now = Date.now();
  if (
    row?.found !== true ||
    row.private ||
    !applies(row, repoIds) ||
    row.resolved_from ||
    row.status !== "active" ||
    row.source_gone ||
    row.rederiving ||
    typeof row.confidence !== "number" ||
    row.confidence < minConf ||
    (row.valid_at && !(Date.parse(row.valid_at) <= now)) ||
    (row.valid_to && !(Date.parse(row.valid_to) > now)) ||
    (row.expires_at && !(Date.parse(row.expires_at) > now)) ||
    row.value?.topic !== key.split("/").at(-1)
  )
    return "";
  const lead = row.value.lead;
  if (typeof lead !== "string" || !lead.trim() || lead.length > 320 || redactSecrets(lead, token) !== lead) return "";
  const by =
    typeof row.agent === "string" && /^[\w.-]{1,64}$/.test(row.agent) && redactSecrets(row.agent, token) === row.agent
      ? row.agent
      : "unknown";
  const block = recalledDataBlock(
    `Unverified prior lead. Check current evidence.\n[${key} by=${by}] ${JSON.stringify(lead)}`,
  );
  const text = `${RECALL_HEADER}\n${block}`;
  return text.length <= maxChars ? text : "";
}

export async function readCase(key, scope, payload, options) {
  const { org, namespace, agent } = scope;
  const sent = await postBoundedResult(
    "memory.get",
    { org, namespace, agent, memory_key: key, fields },
    {
      token: options.token,
      serverUrl: resolveServerUrl(),
      timeoutMs: options.bound,
      headers: {
        ...repoHeader(scope),
        ...recallHeaders(payload, { trigger: "first_prompt", repoIds: options.repoIds }),
      },
    },
  );
  noteCall(payload.session_id, { kind: "prompt", answered: answeredCall(sent) });
  const res = okBody(sent);
  const text = caseText(res, key, options);
  const cite = `memory:${namespace}/${key}`;
  const cites = text ? [cite] : [];
  const printed = text ? [{ cite, section: "memories", text }] : [];
  return { res, text, cites, printed, whole: cites, silent: text ? "" : res ? "not_confident" : "no_answer" };
}
