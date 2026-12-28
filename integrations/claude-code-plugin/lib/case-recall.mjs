// A launcher that knows the case supplies its full key for this session. Only
// that setting can name a row. The prompt is checked locally for the same ID.
import { okBody, pluginMode, postBoundedResult, redactSecrets, repoHeader, resolveServerUrl } from "./loom-client.mjs";
import { RECALL_HEADER, recalledDataBlock } from "./prompt-recall.mjs";
import { answeredCall, noteCall, recallHeaders } from "./recall-gate.mjs";
import { msOf } from "./run-intent.mjs";

export function caseKey(env = process.env) {
  const key = String(env.LOOM_CASE_KEY || "").trim();
  return key && pluginMode(env) === "memory" ? key : "";
}

// A malformed setting still leaves broad recall off. A second case in the
// prompt makes the intended one ambiguous.
export function caseInPrompt(key, prompt, token) {
  if (key.length > 160 || !/^(?:[\w-]+\/)+[A-Za-z][A-Za-z0-9]*-\d+$/.test(key) || redactSecrets(key, token) !== key)
    return false;
  const id = key.split("/").at(-1);
  const ids = prompt.match(/(?<![\w-])[A-Za-z][A-Za-z0-9]*-\d+(?![\w-])/g);
  return ids !== null && ids.every((found) => found === id);
}

const fields = [
  "value",
  "memory_type",
  "sensitivity",
  "fact_scope",
  "stage",
  "tags",
  "agent",
  "user_id",
  "session_id",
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
  // A miss on the shared key can resolve to another session's row.
  if (row.user_id !== "-" || row.session_id !== "-") return false;
  if (!["episodic", "semantic"].includes(row.memory_type)) return false;
  if (!["", "low", "medium"].includes(row.sensitivity) || !["", "decided"].includes(row.stage)) return false;
  if (row.fact_scope !== undefined && row.fact_scope !== "everywhere") return false;
  // A writer can set the high tag independently of the stored level.
  if (
    !Array.isArray(row.tags) ||
    row.tags.some((tag) => typeof tag !== "string" || tag.trim().toLowerCase() === "sensitivity:high")
  )
    return false;
  if (!repoIds.length) return true;
  const repos = row.tags.filter((t) => t.startsWith("repo:"));
  return !repos.length || repoIds.some((id) => repos.includes(`repo:${id}`));
}

// The writer can override detection. Besides credentials, keep stated
// PINs and long numbers such as card and identity numbers out of a lead.
function sensitiveLead(lead, token) {
  if (redactSecrets(lead, token) !== lead || /\d(?:[\s.-]*\d){8}/.test(lead)) return true;
  return (
    /\d{3}/.test(lead) && /(?:^|[^a-z0-9])(?:pin|pass[ _-]?code|cv[vc]2?|security[ _-]?code)(?![a-z0-9])/i.test(lead)
  );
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
    (row.valid_at && !(msOf(row.valid_at) <= now)) ||
    (row.valid_to && !(msOf(row.valid_to) > now)) ||
    (row.expires_at && !(msOf(row.expires_at) > now)) ||
    row.value?.topic !== key.split("/").at(-1)
  )
    return "";
  const lead = row.value.lead;
  if (typeof lead !== "string" || !lead.trim() || lead.length > 320 || sensitiveLead(lead, token)) return "";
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
  // Only the lead was shown. A linked file can still supply the full record.
  return { res, text, cites, printed, whole: [], silent: text ? "" : res ? "not_confident" : "no_answer" };
}
