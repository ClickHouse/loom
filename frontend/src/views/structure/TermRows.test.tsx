/**
 * Settings → Structure → one term's row, rendered alone: the reason each of a decision
 * relation's actions is offered under is the one of the op it sends, and every row's last
 * change, naming the layer that made it, opens the term's Audit log.
 */
import { cleanup, render, screen } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { type AppliedFile, ORG_LAYER, RELATION_DEFAULTS, type OntologyEntry } from "../../api/structure";
import { keyedTarget } from "../../lib/place";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { must } from "../../test/must";
import { TermRow } from "./TermRows";

// The page shows `team`: a row's Audit log link opens there.
beforeEach(() => {
  window.history.replaceState(null, "", "/settings?namespace=team&tab=structure");
  useStore.setState({ identity: { org: "acme", namespace: "team", agent: "loom-ui" }, view: "setup" });
});
afterEach(() => {
  cleanup();
  useStore.setState({ identity: null });
});

// A decision relation over the namespace's own row of its name, which keeps a copy of
// relation fields links ignore.
const shadowed: OntologyEntry = {
  kind: "relation_verb",
  name: "supersedes",
  status: "accepted",
  description: "",
  cardinality: "",
  created_by: "ana@acme.com",
  updated_at: "2026-11-02T10:00:00Z",
  usage_notes: "",
  code_refs: [],
  code_refs_declared: [],
  code_refs_hidden: 0,
  code_refs_unread: false,
  transitive: false,
  rejected: false,
  ...RELATION_DEFAULTS,
  inverse: "superseded_by",
  origin: "seed",
  reserved: true,
  shadowed: true,
  copy_of: "seed",
  memory_facts: true,
  memory_facts_own: true,
  sha256: "d".repeat(64),
};

// Fails if Drop this namespace's copy, which sends namespace.set_inherited_ontology, is
// offered or withheld on the register's reason.
it("offers Drop this namespace's copy under the reason of the op it sends", async () => {
  render(
    <ul>
      <TermRow
        scope={{ org: "acme", namespace: "team" }}
        entry={shadowed}
        namesakes={new Set()}
        decisions={new Set(["supersedes", "superseded_by"])}
        registerReason={null}
        confirmReason={null}
        inheritedReason="Needs the inherited-term role."
        busy={false}
        expanded={false}
        settled={null}
        onEdit={vi.fn()}
        onEditKind={vi.fn()}
        onAct={vi.fn()}
        onInherited={vi.fn()}
        onToggle={vi.fn()}
        onConfirmed={vi.fn()}
        onChanged={vi.fn()}
        onDropCopy={vi.fn()}
      />
    </ul>,
  );
  await userEvent.click(screen.getByRole("button", { name: "Actions for supersedes" }));
  const drop = await screen.findByRole("menuitem", { name: "Drop this namespace's copy" });
  expect(drop).toHaveAttribute("aria-disabled", "true");
  expect(drop).toHaveAccessibleDescription("Needs the inherited-term role.");
});

// Fails if a subtype's row names it without its parent type, whose indent the eye alone sees.
it("names a subtype with its parent type and indents it by the parent types above it", () => {
  const subtype: OntologyEntry = {
    ...shadowed,
    kind: "entity_type",
    name: "microservice",
    parent_type: "service",
    origin: "namespace",
    reserved: false,
    shadowed: false,
    copy_of: undefined,
    memory_facts: undefined,
    inverse: "",
  };
  render(
    <ul>
      <TermRow
        scope={{ org: "acme", namespace: "team" }}
        entry={subtype}
        depth={2}
        namesakes={new Set()}
        decisions={new Set()}
        registerReason={null}
        confirmReason={null}
        inheritedReason={null}
        busy={false}
        expanded={false}
        settled={null}
        onEdit={vi.fn()}
        onEditKind={vi.fn()}
        onAct={vi.fn()}
        onInherited={vi.fn()}
        onToggle={vi.fn()}
        onConfirmed={vi.fn()}
        onChanged={vi.fn()}
        onDropCopy={vi.fn()}
      />
    </ul>,
  );
  expect(screen.getByRole("button", { name: "Edit microservice, a kind of service" })).toBeInTheDocument();
  expect(screen.getByText("a kind of service")).toBeInTheDocument();
  // Indented by the components layer's class, a step per parent type above it.
  const row = screen.getByRole("listitem");
  expect(row).toHaveClass("term-depth");
  expect(row.style.getPropertyValue("--depth")).toBe("2");
});

/** A term's row in `scope`, beside the list's applied `files`, every handler a spy. */
function renderRow(entry: OntologyEntry, scope = { org: "acme", namespace: "team" }, files: AppliedFile[] = []) {
  const onAct = vi.fn();
  const { container } = render(
    <ul>
      <TermRow
        scope={scope}
        entry={entry}
        files={files}
        namesakes={new Set()}
        decisions={new Set()}
        registerReason={null}
        confirmReason={null}
        inheritedReason={null}
        busy={false}
        expanded={false}
        settled={null}
        onEdit={vi.fn()}
        onEditKind={vi.fn()}
        onAct={onAct}
        onInherited={vi.fn()}
        onToggle={vi.fn()}
        onConfirmed={vi.fn()}
        onChanged={vi.fn()}
        onDropCopy={vi.fn()}
      />
    </ul>,
  );
  return { onAct, container };
}

const invoice: OntologyEntry = {
  ...shadowed,
  kind: "entity_type",
  name: "invoice",
  origin: "namespace",
  reserved: false,
  shadowed: false,
  copy_of: undefined,
  memory_facts: undefined,
  inverse: "",
};

// Fails if the org scope offers an entity kind, which an org term never holds: each
// namespace sets its own, and the org's register refuses one.
it("offers no entity kind on an org term at the org scope", async () => {
  renderRow({ ...invoice, status: "pending" }, { org: "acme", namespace: "_org" });
  await userEvent.click(screen.getByRole("button", { name: "Actions for invoice" }));
  expect(await screen.findByRole("menuitem", { name: "Reject" })).toBeInTheDocument();
  expect(screen.queryByRole("menuitem", { name: "Add entity kind" })).not.toBeInTheDocument();
});

// Fails if a list asked with reach does not say how many namespaces the term's change does
// not reach as it is, or says nothing when none copies, hides or shadows it.
it("counts the namespaces that copy, hide or shadow an org term listed with its reach", () => {
  const sample = (total: number) => ({ total, names: [] });
  renderRow(
    { ...invoice, copied_in: sample(2), hidden_in: sample(0), shadowed_in: sample(1) },
    { org: "acme", namespace: "_org" },
  );
  expect(screen.getByText("2 copied, 1 shadowed")).toBeInTheDocument();
});

it("says no namespace copies, hides or shadows an org term whose reach is all of them", () => {
  const none = { total: 0, names: [] };
  renderRow({ ...invoice, copied_in: none, hidden_in: none, shadowed_in: none }, { org: "acme", namespace: "_org" });
  expect(screen.getByText("No namespace copies, hides or shadows it")).toBeInTheDocument();
});

// Fails if the row of a seed relation the org hides offers an action, which the server
// refuses (`not_inherited`) until the org shows it, reads as retired, or says links use it.
it("offers no action on a seed relation the org hides and says it applies nowhere here", () => {
  const hiddenAtOrg: OntologyEntry = {
    ...shadowed,
    name: "fixes",
    inverse: "fixed_by",
    status: "tombstoned",
    reserved: false,
    shadowed: false,
    copy_of: null,
    memory_facts: false,
    memory_facts_own: false,
    off_at_org: "hidden",
  };
  for (const entry of [hiddenAtOrg, { ...hiddenAtOrg, hidden: true }]) {
    renderRow(entry);
    expect(screen.getByText("Hidden at org acme: it applies nowhere here")).toBeInTheDocument();
    expect(screen.getByText("Hidden")).toBeInTheDocument();
    expect(screen.queryByText(/Used for/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Actions for fixes" })).toBeNull();
    expect(screen.queryByRole("button", { name: /Show/ })).toBeNull();
    cleanup();
  }
});

// Fails if the row of a copy of a seed relation the org hides offers Follow the seed, which
// would leave the relation applying nowhere here and which the server refuses, or does not
// say that the org's hide stops at the copy.
it("says a copy of a seed relation the org hides keeps applying here, with no Follow the seed", async () => {
  const copy: OntologyEntry = {
    ...shadowed,
    name: "caused_by",
    inverse: "cause_of",
    reserved: false,
    shadowed: false,
    memory_facts: false,
    memory_facts_own: false,
    org_hidden: true,
  };
  renderRow(copy);
  expect(screen.getByText("Org acme hides caused_by; team's copy keeps applying here.")).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Actions for caused_by" }));
  expect((await screen.findAllByRole("menuitem")).map((i) => i.textContent)).toEqual([
    "Use for memory facts",
    "Hide in team",
  ]);
  cleanup();
  // Hidden here too, the copy applies nowhere: the row says only that it is a copy.
  renderRow({ ...copy, status: "tombstoned", hidden: true });
  expect(screen.queryByText(/keeps applying here/)).toBeNull();
  expect(screen.getByText("team's copy")).toBeInTheDocument();
});

// Fails if a follow of a term the org retired offers no way to keep it: a save of it makes
// the org's last version the namespace's own term.
it("offers making a term the org retired the namespace's own", async () => {
  const { onAct } = renderRow({ ...invoice, origin: "org", status: "tombstoned", off_at_org: "retired" });
  await userEvent.click(screen.getByRole("button", { name: "Actions for invoice" }));
  await userEvent.click(await screen.findByRole("menuitem", { name: "Make it team's own term" }));
  expect(onAct).toHaveBeenCalledWith(expect.objectContaining({ name: "invoice" }), "own");
});

describe("a row's last change", () => {
  const ORG_AT = "2026-12-20T10:00:00Z";
  const NAMESPACE_AT = "2026-12-22T10:00:00Z";
  // A followed org term the namespace stores no row of: the org row's change is the term's.
  const followed: OntologyEntry = {
    ...invoice,
    origin: "org",
    sha256: "absent",
    created_by: "ann@acme.com",
    updated_at: ORG_AT,
    inherited_sha256: "o".repeat(64),
    inherited_updated_at: ORG_AT,
    inherited_updated_by: "ann@acme.com",
  };
  // The same term with the namespace's code refs: its row holds them alone.
  const withRefs: OntologyEntry = {
    ...followed,
    sha256: "n".repeat(64),
    created_by: "bob@acme.com",
    updated_at: NAMESPACE_AT,
    own_fields: ["code_refs"],
  };
  const audit = (link: HTMLElement) => {
    const at = new URL(must(link.getAttribute("href"), "the link's address"), "http://loom.test");
    return { path: at.pathname, term: at.searchParams.get("term"), namespace: at.searchParams.get("namespace") };
  };

  // Fails if an entity type's or an attribute's row says nothing of its last change, the line
  // opens anything but this term's Audit log, or the time loses the absolute UTC time a
  // list's time keeps (its `<time>`, and the link's name).
  it("opens the term's Audit log from every kind's row", async () => {
    const { container } = renderRow({ ...invoice, updated_at: "2025-03-04 10:00:00" });
    const link = screen.getByRole("link", {
      name: "updated Mar 4, 2025 by ana@acme.com (Mar 4, 2025, 10:00 UTC): Audit log of invoice",
    });
    expect(link).toHaveTextContent(/^updated Mar 4, 2025.* by ana@acme\.com$/);
    expect(link.querySelector("time")).toHaveAttribute("dateTime", "2025-03-04T10:00:00.000Z");
    expect(audit(link)).toEqual({ path: "/admin/activity", term: "entity_type/invoice", namespace: "team" });
    // Back from the Audit log gives the focus back to the link it left from.
    expect(keyedTarget("audit:entity_type/invoice")).toBe(link);
    expect(await axeViolations(container)).toEqual([]);
    await userEvent.click(link);
    expect(useStore.getState().view).toBe("admin:activity");
    expect(new URLSearchParams(window.location.search).get("term")).toBe("entity_type/invoice");
    cleanup();
    renderRow({ ...invoice, kind: "attribute", name: "region" });
    const region = screen.getByRole("link", { name: /^updated .+ by ana@acme\.com \(.+ UTC\): Audit log of region$/ });
    expect(audit(region).term).toBe("attribute/region");
  });

  // Fails if a change stored with no author reads "by" with no one after it.
  it("names no one for a change stored with no author", () => {
    renderRow({ ...invoice, created_by: "" });
    const link = screen.getByRole("link", { name: /^updated [^(]+ \(.+ UTC\): Audit log of invoice$/ });
    expect(link.textContent).not.toMatch(/ by /);
  });

  // Fails if an org-scope row's link opens the reserved org namespace, which no page shows.
  it("opens the Audit log on the page's namespace at the org scope", () => {
    renderRow(invoice, { org: "acme", namespace: ORG_LAYER });
    expect(audit(screen.getByRole("link", { name: /Audit log of invoice$/ })).namespace).toBe("team");
  });

  // Fails if a followed org term's row credits its last change to the namespace, or lacks
  // the org's name when the org made it.
  it("names the org when the org's change is the later one", () => {
    renderRow(followed);
    expect(screen.getByRole("link", { name: /Audit log of invoice$/ })).toHaveTextContent(
      /^updated .+ by ann@acme\.com \(org acme\)$/,
    );
    expect(screen.queryByText("+ team's code refs and aliases")).toBeNull();
    cleanup();
    renderRow({ ...withRefs, inherited_updated_at: "2026-12-24T10:00:00Z" });
    expect(screen.getByRole("link", { name: /Audit log of invoice$/ })).toHaveTextContent(
      /^updated .+ by ann@acme\.com \(org acme\)$/,
    );
  });

  // Fails if a followed org term with fields of the namespace's own reads as the org's term
  // alone, or its later change here is not said to be those fields.
  it("names the namespace's own fields of a followed org term", () => {
    renderRow(withRefs);
    expect(screen.getByText("+ team's code refs and aliases")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Audit log of invoice$/ })).toHaveTextContent(
      /^updated .+ by bob@acme\.com \(team's code refs and aliases\)$/,
    );
    cleanup();
    // A copy holds every field itself, and a hidden term, one the org retired and one the
    // org still holds pending apply nowhere here.
    for (const entry of [
      { ...withRefs, copy_of: "org" as const },
      { ...withRefs, hidden: true, status: "tombstoned" as const },
      { ...withRefs, status: "tombstoned" as const, off_at_org: "retired" as const },
      { ...withRefs, status: "pending" as const },
    ]) {
      renderRow(entry);
      expect(screen.queryByText("+ team's code refs and aliases")).toBeNull();
      expect(screen.getByRole("link", { name: /Audit log of invoice$/ })).toHaveTextContent(
        /^updated .+ by bob@acme\.com$/,
      );
      cleanup();
    }
  });

  // Fails if a seed relation no layer changed shows a 1970 date or a link to an empty log,
  // or one the org changed or hid reads as never changed.
  it("says a seed relation no layer changed was never changed, and names the org that did", () => {
    const seed: OntologyEntry = {
      ...shadowed,
      name: "fixes",
      inverse: "fixed_by",
      reserved: false,
      shadowed: false,
      copy_of: null,
      memory_facts: false,
      memory_facts_own: false,
      created_by: "",
      updated_at: "1970-01-01T00:00:00Z",
      sha256: "absent",
    };
    renderRow(seed);
    expect(screen.getByText("—")).toBeInTheDocument();
    expect(screen.queryByRole("link")).toBeNull();
    cleanup();
    renderRow({
      ...seed,
      created_by: "ann@acme.com",
      updated_at: ORG_AT,
      inherited_sha256: "o".repeat(64),
      inherited_updated_at: ORG_AT,
      inherited_updated_by: "ann@acme.com",
    });
    expect(screen.queryByText("—")).toBeNull();
    expect(screen.getByRole("link", { name: /Audit log of fixes$/ })).toHaveTextContent(
      /^updated .+ by ann@acme\.com \(org acme\)$/,
    );
    cleanup();
    // One the org hides is listed as the seed, off at the org, with the org row's version.
    renderRow({
      ...seed,
      status: "tombstoned",
      off_at_org: "hidden",
      inherited_sha256: "o".repeat(64),
      inherited_updated_at: ORG_AT,
      inherited_updated_by: "ann@acme.com",
    });
    expect(screen.queryByText("—")).toBeNull();
    expect(screen.getByRole("link", { name: /Audit log of fixes$/ })).toHaveTextContent(
      /^updated .+ by ann@acme\.com \(org acme\)$/,
    );
  });

  // Fails if a row a file set does not say who applied it, or credits an earlier version
  // of the file, or a version with no commit, to whoever applied the latest one: `files`
  // keeps a label's latest apply alone, which may have left the term out.
  it("names who applied a file's version on the row it set", () => {
    const file: AppliedFile = {
      source: "acme/shop:ontology.yaml",
      commit: "3f2a1c9e4b7d9a1b",
      at: NAMESPACE_AT,
      by: "ci-bot",
      terms_written: 3,
    };
    renderRow({ ...invoice, source: "file:acme/shop:ontology.yaml@3f2a1c9e4b7d9a1b" }, undefined, [file]);
    expect(screen.getByText("Applied from acme/shop:ontology.yaml at 3f2a1c9e4b7d by ci-bot")).toBeInTheDocument();
    cleanup();
    renderRow({ ...invoice, source: "file:acme/shop:ontology.yaml@0123456789abcdef" }, undefined, [file]);
    expect(screen.getByText("Applied from acme/shop:ontology.yaml at 0123456789ab")).toBeInTheDocument();
    cleanup();
    renderRow({ ...invoice, source: "file:acme/shop:ontology.yaml" }, undefined, [{ ...file, commit: "" }]);
    expect(screen.getByText("Applied from acme/shop:ontology.yaml")).toBeInTheDocument();
  });
});
