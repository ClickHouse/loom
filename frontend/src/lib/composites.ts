// What the Catalogue tab's Composite reads show of a composite read: a declaration read
// from a file, a part's validation, an entry's state and the change from the serving
// version to a pending one. Pure: no request, no React.
import type {
  CompositeDeclaration,
  CompositeEntry,
  CompositeParam,
  CompositePartCheck,
  CompositePartDetail,
  CompositePartSummary,
} from "../api/composites";

/** The keys a declaration file sends; the tab decides `org`, `namespace` and `dry_run`. */
const DECLARATION_KEYS = ["name", "description", "params", "parts"] as const;
const DECIDED_BY_THE_TAB = new Set(["org", "namespace", "dry_run"]);

export interface ParsedComposite {
  declaration: CompositeDeclaration | null;
  /** Why the file cannot be sent; Save stays disabled while one is listed. */
  problems: string[];
}

export const wrongNamespace = (ns: string) =>
  `This file is for namespace ${ns}; open that namespace's Catalogue, or remove the key.`;

/** The declaration a JSON file holds, for the tab's `namespace`: its `name`, `description`,
 *  `params` and `parts`, with the problems that keep it from being sent. The file's `org`
 *  and `dry_run` are dropped, and so is its `namespace` when it is the tab's. */
export function parseCompositeFile(text: string, namespace: string): ParsedComposite {
  let raw: unknown;
  try {
    raw = JSON.parse(text);
  } catch {
    return { declaration: null, problems: ["The file is not JSON."] };
  }
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    return { declaration: null, problems: ["The file holds no JSON object."] };
  }
  const file = raw as Record<string, unknown>;
  const problems: string[] = [];
  if (typeof file.namespace === "string" && file.namespace !== namespace) {
    problems.push(wrongNamespace(file.namespace));
  }
  const other = Object.keys(file).filter(
    (k) => !DECIDED_BY_THE_TAB.has(k) && !(DECLARATION_KEYS as readonly string[]).includes(k),
  );
  if (other.length) problems.push(`A composite read takes no ${other.join(", ")}.`);
  if (typeof file.name !== "string" || !file.name) problems.push("The file names no composite read: add name.");
  if (typeof file.description !== "string" || !file.description.trim()) {
    problems.push("The file has no description.");
  }
  if (!Array.isArray(file.parts) || !file.parts.length) problems.push("The file has no parts.");
  if (file.params !== undefined && !Array.isArray(file.params)) problems.push("params is not a list.");
  if (problems.length) return { declaration: null, problems };
  const declaration: CompositeDeclaration = {
    name: file.name as string,
    description: file.description as string,
    parts: file.parts as unknown[],
  };
  if (file.params !== undefined) declaration.params = file.params as unknown[];
  return { declaration, problems };
}

/** The first 12 characters of a digest, as the tab names a version. */
export const digestShort = (digest: string) => digest.slice(0, 12);

/** One part's validation: "blockers · search ok", or "fixes · fetch: request.top_k: <why>". */
export function partLine(check: CompositePartCheck): string {
  const head = `${check.id} · ${check.kind}`;
  if (check.valid) return `${head} ok`;
  const why = check.errors.map((e) => `${e.loc}: ${e.msg}`).join("; ");
  return `${head}: ${why || "refused"}`;
}

/** "Approved · version <digest12>" or "Pending approval · version <digest12>". */
export function stateLabel(entry: Pick<CompositeEntry, "state" | "digest">): string {
  const state = entry.state === "approved" ? "Approved" : "Pending approval";
  return `${state} · version ${digestShort(entry.digest)}`;
}

/** Whether the list answered a part's op, namespace, request and bindings: a namespace
 *  admin's list does. */
export const isPartDetail = (p: CompositePartDetail | CompositePartSummary): p is CompositePartDetail =>
  "op" in p && "request" in p;

const same = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b);

const PARAM_KEYS: readonly (keyof CompositeParam)[] = ["type", "required", "default", "description"];

/** What a pending version changes from the serving one, a line each: the description, each
 *  parameter added, removed or changed (with the keys that differ) and each part added,
 *  removed or changed (with its changed kind, op, namespace, request keys and bindings). */
export function entryDiff(approved: CompositeEntry, pending: CompositeEntry): string[] {
  const out: string[] = [];
  if (approved.description !== pending.description) out.push("Description changed");
  const before = new Map(approved.params.map((p) => [p.name, p]));
  const after = new Map(pending.params.map((p) => [p.name, p]));
  for (const [name, p] of after) {
    const was = before.get(name);
    if (!was) out.push(`Parameter ${name} added`);
    else {
      const keys = PARAM_KEYS.filter((k) => !same(was[k], p[k]));
      if (keys.length) out.push(`Parameter ${name} changed: ${keys.join(", ")}`);
    }
  }
  for (const name of before.keys()) if (!after.has(name)) out.push(`Parameter ${name} removed`);
  const parts = new Map(approved.parts.map((p) => [p.id, p]));
  const now = new Map(pending.parts.map((p) => [p.id, p]));
  for (const [id, p] of now) {
    const was = parts.get(id);
    if (!was) {
      out.push(`Part ${id} added (${p.kind})`);
      continue;
    }
    const changed: string[] = [];
    if (was.kind !== p.kind) changed.push("kind");
    if (isPartDetail(was) && isPartDetail(p)) {
      if (was.op !== p.op) changed.push("op");
      if (was.namespace !== p.namespace) changed.push("namespace");
      const keys = new Set([...Object.keys(was.request), ...Object.keys(p.request)]);
      for (const k of [...keys].sort()) if (!same(was.request[k], p.request[k])) changed.push(`request.${k}`);
      if (!same(was.bindings, p.bindings)) changed.push("bindings");
    }
    if (changed.length) out.push(`Part ${id} changed: ${changed.join(", ")}`);
  }
  for (const id of parts.keys()) if (!now.has(id)) out.push(`Part ${id} removed`);
  return out;
}
