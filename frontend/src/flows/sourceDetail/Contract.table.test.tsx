/** A source's Contract section: the contract line of a table or push source, the failed
 *  check under it, no line from a server that does not send the table contract, no section
 *  for a caller who is not the place's admin, and the request id of a failed read. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { KnowledgeSourceDetail, KnowledgeSourceTableContract, SourceCaller } from "../../lib/knowledgeSources";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { renderAsRoles, ROLE_NAMESPACE, roleState, type TestRole } from "../../test/renderAsRoles";
import { cleanup, render, screen } from "../../test/rtl";
import { SourceDetailsDialog } from "../SourceDetailsDialog";
import { CONTRACT_ABSENT, Contract } from "./Contract";

const TABLE: KnowledgeSourceTableContract = {
  contract: 1,
  kind: "table",
  access: "per_document",
  deletion_mode: "snapshot",
  permission_lag_s: 3600,
  checked_at: "2026-01-05T00:00:00+00:00",
  kit_passed: true,
  kit_check: "",
  kit_detail: "",
};

const DETAIL: KnowledgeSourceDetail = {
  name: "feed",
  kind: "mcp",
  credential_mode: "worker",
  access: "mirrored",
  config: {},
  created_by: "alice",
  created_at: "",
  sync: {
    requested_at: "",
    last_synced_at: "",
    status: "ok",
    documents_seen: 0,
    changed: 0,
    removed: 0,
    unconverted: 0,
    unconverted_reasons: {},
    skipped: 0,
    error: "",
  },
  documents: [],
  table_contract: TABLE,
};

/** The section for a source with the table contract `contract`, whose card holds no mode
 *  advice. */
const contractSection = (contract?: KnowledgeSourceTableContract | null) => (
  <Contract
    org="dev"
    namespace={ROLE_NAMESPACE}
    name={DETAIL.name}
    detail={{ ...DETAIL, table_contract: contract }}
    rolling={false}
    headingId="contract-heading"
    onChanged={() => {}}
    onReread={() => {}}
  />
);

let inspected: KnowledgeSourceDetail;
// The request id of a failed read of the source's details; '' answers them.
let failedWith = "";
const fetchMock = vi.fn(async (path: string) => {
  const json = (body: unknown, status = 200, headers: Record<string, string> = {}) =>
    new Response(JSON.stringify(body), { status, headers });
  if (path === "/v1/knowledge.source.inspect" && failedWith)
    return json({ detail: { code: "INTERNAL_ERROR", message: "" } }, 500, { "X-Request-Id": failedWith });
  if (path === "/v1/knowledge.source.inspect") return json(inspected);
  return json({ detail: { code: "UNKNOWN_OP", message: "no such operation" } }, 404);
});

const callerOf = (role: TestRole): SourceCaller => ({
  subject: `${role}@example.com`,
  admin: role === "admin",
  writer: role !== "viewer",
  platformAdmin: false,
  closed: false,
});

const dialog = (role: TestRole) => (
  <SourceDetailsDialog
    org="dev"
    namespace={ROLE_NAMESPACE}
    name={DETAIL.name}
    noun="namespace"
    caller={callerOf(role)}
    onChanged={() => {}}
    onClose={() => {}}
  />
);

beforeEach(() => {
  vi.clearAllMocks();
  inspected = DETAIL;
  failedWith = "";
  useStore.setState(roleState("admin"));
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Contract", () => {
  // Fails when the line leaves out the contract's kind, version, access or deletion mode,
  // or words a mode the server may send as anything but its words.
  it("says how a table source and a push source are read", async () => {
    const { container, rerender } = render(contractSection(TABLE));
    expect(container).toHaveTextContent("Table contract 1 · Access: per document · Deletion: snapshot");
    expect(screen.queryByText(/Contract check failed/)).toBeNull();
    const push = { ...TABLE, kind: "push", access: "namespace", deletion_mode: "listing" };
    rerender(contractSection(push));
    expect(container).toHaveTextContent("Push contract 1 · Access: namespace · Deletion: complete listing");
    rerender(contractSection({ ...TABLE, deletion_mode: "column" }));
    expect(container).toHaveTextContent("Deletion: marked rows");
    rerender(contractSection({ ...TABLE, deletion_mode: "feed" }));
    expect(container).toHaveTextContent("Deletion: feed");
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails when a failed check is not shown under the line with what it found, or when a
  // check that did not run reads as failed.
  it("shows the check that failed and what it found", () => {
    const failed = {
      ...TABLE,
      kit_passed: false,
      kit_check: "grants",
      kit_detail: "the user holds INSERT ON feed.documents; a table source reads with SELECT only",
    };
    const { container, rerender } = render(contractSection(failed));
    expect(container).toHaveTextContent(
      "Contract check failed: grants — the user holds INSERT ON feed.documents; a table source reads with SELECT only",
    );
    rerender(contractSection({ ...failed, kit_check: "", kit_detail: "" }));
    expect(screen.getByText("Contract check failed")).toBeInTheDocument();
    rerender(contractSection({ ...TABLE, kit_passed: null }));
    expect(screen.queryByText(/Contract check failed/)).toBeNull();
  });

  // Fails when a server that does not send the table contract, or a source with none,
  // shows a line.
  it("says nothing of a table contract the server did not send", () => {
    const { container, rerender } = render(contractSection());
    expect(container).toHaveTextContent(CONTRACT_ABSENT);
    expect(screen.queryByText(/contract 1/)).toBeNull();
    rerender(contractSection(null));
    expect(container).toHaveTextContent(CONTRACT_ABSENT);
    expect(screen.queryByText(/contract 1/)).toBeNull();
  });

  // Fails when the source's details leave the line out of an admin's Contract section, or
  // show a caller who is not the place's admin a Contract section.
  it("is shown in the source's details to the place's admin alone", async () => {
    for (const role of ["viewer", "writer", "admin"] as const) {
      await renderAsRoles(
        () => dialog(role),
        [role],
        async (_role, view) => {
          await view.findByRole("heading", { name: "Overview" });
          const section = view.queryByRole("region", { name: "Contract" });
          if (role !== "admin") {
            expect(section, role).toBeNull();
            expect(view.queryByText(/Table contract 1/), role).toBeNull();
            return;
          }
          expect(section).toHaveTextContent("Table contract 1 · Access: per document · Deletion: snapshot");
        },
      );
    }
  });

  // Fails when a failed read of the source's details shows a contract line, or leaves out
  // the request id the reader may be asked to send.
  it("shows the request id of a failed read and no contract", async () => {
    failedWith = "req-5c1d";
    render(dialog("admin"));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Request id req-5c1d.");
    expect(screen.queryByText(/Table contract 1/)).toBeNull();
  });
});
