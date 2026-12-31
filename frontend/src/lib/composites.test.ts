// A composite read in words: a declaration file's problems, a part's validation, an entry's
// state and the change from the serving version to a pending one.
import { describe, expect, it } from "vitest";
import type { CompositeEntry, CompositePartCheck, CompositePartDetail } from "../api/composites";
import { digestShort, entryDiff, parseCompositeFile, partLine, stateLabel, wrongNamespace } from "./composites";

const DIGEST = "c122e1712d68da12ce1c78673daadce90b62c673870bc3624e73b34f21b32792";

const part = (id: string, request: Record<string, unknown>, bindings: Record<string, string>[] = []) =>
  ({ id, kind: "search", op: "search.query", namespace: "eng", request, bindings }) as CompositePartDetail;

const entry = (changes: Partial<CompositeEntry> = {}): CompositeEntry => ({
  name: "blocker_fixes",
  digest: DIGEST,
  state: "approved",
  description: "Blocker issues matching a topic.",
  params: [{ name: "topic", type: "string", required: true, default: null, description: "Words." }],
  parts: [part("blockers", { top_k: 20 }, [{ path: "query", param: "topic" }]), part("branches", {})],
  waves: [["blockers", "branches"]],
  example: { op: "eng/composite/blocker_fixes", params: { topic: "<topic>" } },
  ...changes,
});

describe("parseCompositeFile", () => {
  const file = { name: "blocker_fixes", description: "Blockers.", parts: [{ id: "a", kind: "search" }] };

  // Fails when the tab's own namespace or a dry_run key reaches the body, which the tab and
  // its buttons decide.
  it("drops the tab's own namespace and a dry_run key", () => {
    const text = JSON.stringify({ ...file, namespace: "eng", dry_run: true, org: "acme" });
    expect(parseCompositeFile(text, "eng")).toEqual({ declaration: file, problems: [] });
  });

  // Fails when a file written for another namespace could be saved into this one.
  it("lists a namespace other than the tab's as a problem", () => {
    const parsed = parseCompositeFile(JSON.stringify({ ...file, namespace: "ops" }), "eng");
    expect(parsed.declaration).toBeNull();
    expect(parsed.problems).toEqual([wrongNamespace("ops")]);
  });

  // Fails when a file the server would refuse whole is offered for a check.
  it("lists what a file lacks or holds besides a declaration", () => {
    expect(parseCompositeFile("{", "eng").problems).toEqual(["The file is not JSON."]);
    expect(parseCompositeFile("[]", "eng").problems).toEqual(["The file holds no JSON object."]);
    expect(parseCompositeFile(JSON.stringify({ name: "x", extra: 1 }), "eng").problems).toEqual([
      "A composite read takes no extra.",
      "The file has no description.",
      "The file has no parts.",
    ]);
  });
});

describe("partLine, stateLabel and digestShort", () => {
  // Fails when a part's line loses its id, its kind or the field the op refused.
  it("names the part, its kind and each refused field", () => {
    const ok: CompositePartCheck = { id: "blockers", kind: "search", op: "search.query", valid: true, errors: [] };
    expect(partLine(ok)).toBe("blockers · search ok");
    const bad: CompositePartCheck = {
      ...ok,
      id: "fixes",
      kind: "fetch",
      valid: false,
      errors: [{ loc: "request.items", msg: "List should have at most 50 items" }],
    };
    expect(partLine(bad)).toBe("fixes · fetch: request.items: List should have at most 50 items");
  });

  // Fails when a version is named by other than its digest's first 12 characters.
  it("names a version by its digest's first 12 characters", () => {
    expect(digestShort(DIGEST)).toBe("c122e1712d68");
    expect(stateLabel(entry())).toBe("Approved · version c122e1712d68");
    expect(stateLabel(entry({ state: "pending" }))).toBe("Pending approval · version c122e1712d68");
  });
});

describe("entryDiff", () => {
  // Fails when an approver is not shown a change the pending version makes.
  it("lists the description, parameters and parts that change", () => {
    const pending = entry({
      state: "pending",
      description: "Blocker issues of a topic.",
      params: [...entry().params, { name: "limit", type: "int", required: false, default: 5, description: "" }],
      parts: [part("blockers", { top_k: 50 }, [{ path: "query", param: "limit" }])],
    });
    expect(entryDiff(entry(), pending)).toEqual([
      "Description changed",
      "Parameter limit added",
      "Part blockers changed: request.top_k, bindings",
      "Part branches removed",
    ]);
  });

  // Fails when a version that changes nothing reads as a change.
  it("lists nothing for the same declaration", () => {
    expect(entryDiff(entry(), entry({ state: "pending" }))).toEqual([]);
  });
});
