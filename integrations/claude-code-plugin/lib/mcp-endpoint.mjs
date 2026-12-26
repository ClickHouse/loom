// Claude Code's single endpoint also determines where its hooks call HTTP ops.
import { perItemValue } from "./automatic-reads.mjs";
import { withoutTrailing } from "./end-strip.mjs";

const CURATED = new Set(["core", "coding", "atomic", "tasks", "tracker", "context"]);
const WHOLE = new Set(["readonly", "assistant", "all"]);
const DEFAULT_ENDPOINT_SUFFIX = "/mcp?toolset=coding&schema_profile=plugin";

const PY_SPACE = /[\p{White_Space}\u001c-\u001f]/u;
const LEADING_PY_SPACE = /^[\p{White_Space}\u001c-\u001f]+/u;

/** Trimmed as Python's `str.strip()` trims, the server's reading of the URL. */
const trimSpace = (value) => withoutTrailing(String(value ?? "").replace(LEADING_PY_SPACE, ""), PY_SPACE);

export class EndpointError extends Error {
  constructor() {
    super(
      `Loom: configure server_url as the full MCP URL, for example "https://<loom>${DEFAULT_ENDPOINT_SUFFIX}"; keep any proxy prefix and put the desired toolset in the URL.`,
    );
    this.name = "EndpointError";
  }
}

/** A toolset value as the server reads it (`toolset_parts`, `is_toolset`): its canonical
 *  `+` form, or null for a missing or unknown value. A `+`, a space (a URL's decoded `+`)
 *  and a comma all join parts. */
export function parseToolset(value) {
  const parts = [
    ...new Set(
      String(value || "")
        .toLowerCase()
        .split(/[+ ,]+/)
        .map(trimSpace)
        .filter(Boolean),
    ),
  ];
  const known =
    parts.length === 1
      ? CURATED.has(parts[0]) || WHOLE.has(parts[0])
      : parts.length > 1 && parts.every((p) => CURATED.has(p));
  return known ? parts.join("+") : null;
}

/** `includePerItem` of an endpoint whose `include_per_item` reads as none of
 *  `own`, `false` and `true`. */
export const INVALID_PER_ITEM = "invalid";

/** A connection's `include_per_item` as the server reads it (`connection_value`):
 *  trimmed as Python trims, in any case; INVALID_PER_ITEM for any other word. */
function connectionPerItem(value) {
  const word = trimSpace(value);
  // perItemValue trims as JavaScript does, which also drops a character Python keeps.
  return (word === word.trim() ? perItemValue(word) : null) ?? INVALID_PER_ITEM;
}

/** A complete endpoint, its control-plane base and the explicitly requested roster.
 *  Missing/unknown toolsets use the server's setting, which the client cannot infer.
 *  `includePerItem` is what the connection's automatic reads ask of per-item
 *  content (`?include_per_item=`, beside `toolset`), read as a server that reads
 *  it does (perItemValue: in any case, `on`, `yes` and `1` as true, `off`, `no`
 *  and `0` as false): true, false or "own", null where the URL names none,
 *  INVALID_PER_ITEM where it names another value. */
export function parseEndpoint(value) {
  try {
    const text = String(value || "").trim();
    const url = new URL(text);
    if (!/^https?:$/.test(url.protocol) || url.username || url.password || url.hash) throw new EndpointError();
    // The path stays as written, empty segments included: the hooks call the
    // base the MCP entry itself connects under, so the two never split.
    if (!url.pathname.endsWith("/mcp") || /[\\\s]/.test(text) || /%2f|%5c/i.test(url.pathname))
      throw new EndpointError();
    const names = [...url.searchParams.keys()];
    if (new Set(names).size !== names.length) throw new EndpointError();
    // As the server reads it (`plugin_profile`): only the `plugin` profile takes
    // a `mode`, trimmed and in any case, and a URL that names a one-plane profile
    // itself names no profile.
    const requested = url.searchParams.get("schema_profile")?.toLowerCase() ?? null;
    const schemaProfile = requested === "plugin-memory" || requested === "plugin-code" ? null : requested;
    const requestedMode = trimSpace(url.searchParams.get("mode")).toLowerCase();
    const mode = schemaProfile === "plugin" && ["memory", "code"].includes(requestedMode) ? requestedMode : "both";
    return {
      url: text,
      base: url.origin + url.pathname.slice(0, -4),
      toolset: parseToolset(url.searchParams.get("toolset")),
      schemaProfile,
      mode,
      includePerItem: url.searchParams.has("include_per_item")
        ? connectionPerItem(url.searchParams.get("include_per_item"))
        : null,
    };
  } catch {
    // Never echo the supplied value: query parameters and userinfo may hold secrets.
    throw new EndpointError();
  }
}

/** `claudeEndpoint`, or null when the endpoint is invalid. */
export function claudeEndpointOrNull(env = process.env) {
  try {
    return claudeEndpoint(env);
  } catch {
    return null;
  }
}

/** Defaults expand LOOM_BASE_URL in the manifest; explicit install values win. */
export function claudeEndpoint(env = process.env) {
  return parseEndpoint(
    env.CLAUDE_PLUGIN_OPTION_SERVER_URL ??
      env.CLAUDE_CODE_MCP_SERVER_URL ??
      `${env.LOOM_BASE_URL || "http://localhost:7777"}${DEFAULT_ENDPOINT_SUFFIX}`,
  );
}
