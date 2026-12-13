import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AnchorOut } from "../../api/knowledge";
import { documentAnchors } from "../../api/livingDocs";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen } from "../../test/rtl";
import { CoversPanel, resolvedPlace, trackingLine } from "./CoversPanel";

vi.mock("../../api/livingDocs", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/livingDocs")>()),
  documentAnchors: vi.fn(),
}));

const PLACE = { org: "acme", namespace: "team" };

const anchor = (over: Partial<AnchorOut> = {}): AnchorOut => ({
  anchor_key: "a-1",
  section: "Setup > Config",
  channel: "frontmatter",
  kind: "symbol",
  declared: "parse_config",
  state: "fresh",
  tracks: true,
  code_details: true,
  path: "src/config.py",
  name: "parse_config",
  start_line: 10,
  end_line: 40,
  anchored_commit: "0123456789abcdef",
  ...over,
});

const openCovers = async () => {
  render(<CoversPanel place={PLACE} sourceUri="loom://docs/setup.md" />);
  await userEvent.click(screen.getByRole("button", { name: /Covers/ }));
};

describe("CoversPanel", () => {
  beforeEach(() => localStorage.clear());
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("lists each anchor with what it resolved to and whether it tracks, and the warnings, with no axe violation", async () => {
    vi.mocked(documentAnchors).mockResolvedValue({
      found: true,
      sections: [{ anchors: [anchor()] }],
      document_anchors: [
        anchor({
          anchor_key: "a-2",
          section: "",
          kind: "glob",
          declared: "src/**",
          tracks: false,
          coverage_only: "glob",
          path: "src/**",
          name: "",
          start_line: 0,
        }),
      ],
      anchor_warnings: [
        { code: "unknown_key", declared: "cover", text: "The frontmatter key cover is not an anchor key." },
      ],
      anchors_current: true,
      automatic: { allowed: true },
    });
    await openCovers();
    expect(await screen.findByText("src/config.py#parse_config:10-40")).toBeInTheDocument();
    expect(screen.getByText("tracks code changes since 0123456789ab")).toBeInTheDocument();
    expect(screen.getByText("coverage only: marks only when nothing matches")).toBeInTheDocument();
    expect(screen.getByText("The frontmatter key cover is not an anchor key.")).toBeInTheDocument();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("says how to anchor a document with no anchor", async () => {
    vi.mocked(documentAnchors).mockResolvedValue({ found: true, sections: [], document_anchors: [] });
    await openCovers();
    expect(await screen.findByText(/^This document has no anchors\./)).toBeInTheDocument();
  });

  it("says nothing of anchors a server does not serve", async () => {
    vi.mocked(documentAnchors).mockResolvedValue({ found: true, sections: [] });
    await openCovers();
    await vi.waitFor(() => expect(documentAnchors).toHaveBeenCalled());
    expect(screen.queryByText(/no anchors/)).toBeNull();
  });
});

describe("resolvedPlace and trackingLine", () => {
  it("hides the code details of a repository the caller cannot read", () => {
    expect(resolvedPlace(anchor({ code_details: false }))).toBe("code details hidden");
  });

  it("says why an automatic anchor only covers", () => {
    const off = anchor({ channel: "automatic", tracks: false, coverage_only: "auto_off" });
    expect(trackingLine(off, { allowed: false, off_by: "namespace" })).toBe("(automatic anchors off: this namespace)");
    expect(trackingLine(off, { allowed: false, off_by: "excluded_path" })).toBe("coverage only (excluded path)");
  });
});
