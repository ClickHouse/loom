import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../../api/knowledgeSources";
import type { KnowledgeSourceDetail, SourceCaller } from "../../lib/knowledgeSources";
import { renderAsRoles, type TestRole } from "../../test/renderAsRoles";
import { cleanup, render, screen } from "../../test/rtl";
import { SourceDetailsDialog } from "../SourceDetailsDialog";

vi.mock("../../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/knowledgeSources")>()),
  inspectKnowledgeSource: vi.fn(),
}));

const DETAIL: KnowledgeSourceDetail = {
  name: "tickets",
  kind: "github",
  credential_mode: "shared",
  access: "namespace",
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
  profile: { link_edges: true, person_edges: false, links: [], trust: [] },
  profile_version: 0,
};

/** The source's standing for each role of the matrix. */
const CALLERS: Record<TestRole, SourceCaller> = {
  viewer: { subject: "viewer", admin: false, writer: false, platformAdmin: false, closed: false },
  writer: { subject: "writer", admin: false, writer: true, platformAdmin: false, closed: false },
  admin: { subject: "admin", admin: true, writer: true, platformAdmin: false, closed: false },
  org_admin: { subject: "org", admin: true, writer: true, platformAdmin: false, closed: false },
  platform_admin: { subject: "platform", admin: true, writer: true, platformAdmin: true, closed: false },
};

const dialog = (caller: SourceCaller, detail = DETAIL) => {
  vi.mocked(api.inspectKnowledgeSource).mockResolvedValue(detail);
  return (
    <SourceDetailsDialog
      org="acme"
      namespace="team"
      name={detail.name}
      noun="namespace"
      caller={caller}
      onChanged={() => {}}
      onClose={() => {}}
    />
  );
};

beforeEach(() => {
  vi.mocked(api.inspectKnowledgeSource).mockReset();
});
afterEach(() => cleanup());

describe("Content", () => {
  it("holds the link profile for the namespace admin and no section for a writer or a viewer", async () => {
    await renderAsRoles(
      () => dialog(CALLERS.admin),
      ["admin"],
      async (_role, view) => {
        expect(await view.findByRole("heading", { name: "Link profile" })).toBeInTheDocument();
      },
    );
    for (const role of ["writer", "viewer"] as const) {
      await renderAsRoles(
        () => dialog(CALLERS[role]),
        [role],
        async (_role, view) => {
          // Drawn once the details load: the sections a caller does not see are decided.
          expect(await view.findByRole("heading", { name: "Overview" })).toBeInTheDocument();
          expect(view.queryByRole("heading", { name: "Content" })).not.toBeInTheDocument();
          expect(view.queryByRole("heading", { name: "Link profile" })).not.toBeInTheDocument();
        },
      );
    }
  });

  it("holds no profile for a worker source", async () => {
    render(dialog(CALLERS.admin, { ...DETAIL, kind: "mcp", credential_mode: "worker", profile: undefined }));
    expect(await screen.findByRole("heading", { name: "Content" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Link profile" })).not.toBeInTheDocument();
  });
});
