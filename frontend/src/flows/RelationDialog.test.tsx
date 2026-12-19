/**
 * Settings → Structure → a relation's form: Save sends the relation fields the admin changed,
 * a refusal shows the server's words, a seed relation says a changed field makes the
 * namespace's copy, and a namespace entry of a seed name can follow the seed again.
 */
import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { RELATION_DEFAULTS, registerRelation, type OntologyEntry } from "../api/structure";
import { confirmAction } from "../components/ConfirmDialog";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { axeViolations } from "../test/axe";
import { RelationDialog } from "./RelationDialog";

vi.mock("../api/structure", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/structure")>()),
  registerRelation: vi.fn(),
}));
vi.mock("../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));

const scope = { org: "acme", namespace: "team" };
const seedFixes: OntologyEntry = {
  kind: "relation_verb",
  name: "fixes",
  status: "accepted",
  description: "A change that fixes an issue.",
  cardinality: "",
  origin: "seed",
  inverse: "fixed_by",
  direction: "",
  authority_class: "",
  from_types: ["item"],
  to_types: ["item"],
  attributes: [],
  aliases: [],
  created_by: "",
  updated_at: "1970-01-01T00:00:00Z",
};

/** Opens the select named `label` and picks `option` from its list. */
async function choose(label: string, option: string) {
  await userEvent.click(screen.getByLabelText(label));
  const list = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
  await userEvent.click(within(list).getByText(option));
}

function open(entry: OntologyEntry | null) {
  const onClose = vi.fn();
  const onSaved = vi.fn();
  render(<RelationDialog scope={scope} entry={entry} onClose={onClose} onSaved={onSaved} />);
  return { onClose, onSaved };
}

beforeEach(() => vi.mocked(registerRelation).mockResolvedValue({ registered: true }));
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("RelationDialog", () => {
  it("sends every field of a new relation", async () => {
    const { onClose, onSaved } = open(null);
    await userEvent.type(screen.getByLabelText("Name"), "supersedes");
    await userEvent.type(screen.getByLabelText("Description"), "A newer item replaces an older one.");
    await userEvent.type(screen.getByLabelText("Inverse"), "superseded_by");
    await userEvent.type(screen.getByLabelText("From types"), "item:change");
    await userEvent.type(screen.getByLabelText("To types"), "item:change, item:issue");
    await choose("Direction from", "item:change");
    await choose("Direction to", "item:issue");
    await choose("Authority", "Always a lead");
    await choose("Cardinality", "Many");
    await userEvent.type(screen.getByLabelText("Aliases"), "replaces_old, obsoletes,");
    await userEvent.click(screen.getByRole("button", { name: "Add attribute" }));
    await userEvent.type(screen.getByLabelText("Attribute 1 name"), "reason");
    await choose("Attribute 1 type", "enum");
    await userEvent.type(screen.getByLabelText("Attribute 1 values"), "manual, automatic");
    await userEvent.click(screen.getByRole("checkbox", { name: "Required" }));
    await userEvent.click(screen.getByRole("button", { name: "Save relation" }));
    await waitFor(() =>
      expect(registerRelation).toHaveBeenCalledWith(scope, {
        name: "supersedes",
        description: "A newer item replaces an older one.",
        cardinality: "many",
        status: "accepted",
        inverse: "superseded_by",
        direction: "item:change->item:issue",
        authority_class: "lead",
        from_types: ["item:change"],
        to_types: ["item:change", "item:issue"],
        attributes: [{ name: "reason", type: "enum", enum: ["manual", "automatic"], required: true }],
        aliases: ["replaces_old", "obsoletes"],
      }),
    );
    expect(toast).toHaveBeenCalledWith("Saved supersedes", "ok");
    expect(onSaved).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("shows a refusal's words and stays open", async () => {
    vi.mocked(registerRelation).mockRejectedValueOnce(
      new ApiError({
        status: 422,
        code: "VALIDATION_ERROR",
        message: "Alias closes is already a spelling of resolves.",
      }),
    );
    const { onClose } = open(null);
    await userEvent.type(screen.getByLabelText("Name"), "supersedes");
    await userEvent.type(screen.getByLabelText("Aliases"), "closes");
    await userEvent.click(screen.getByRole("button", { name: "Save relation" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Alias closes is already a spelling of resolves.");
    expect(onClose).not.toHaveBeenCalled();
  });

  it("says a changed field makes the namespace's copy of a seed relation, and sends that field", async () => {
    open(seedFixes);
    const dialog = screen.getByRole("dialog", { name: "Relation fixes" });
    expect(dialog).toHaveTextContent("makes a namespace copy of this seed relation.");
    expect(within(dialog).getByLabelText("Name")).toHaveAttribute("readonly");
    expect(within(dialog).getByLabelText("Inverse")).toHaveValue("fixed_by");
    // A seed relation already follows the seed.
    expect(within(dialog).queryByRole("button", { name: "Follow the seed" })).toBeNull();
    await userEvent.type(within(dialog).getByLabelText("Aliases"), "resolves");
    await userEvent.click(within(dialog).getByRole("button", { name: "Save relation" }));
    await waitFor(() =>
      expect(registerRelation).toHaveBeenCalledWith(scope, {
        name: "fixes",
        description: "A change that fixes an issue.",
        cardinality: "",
        status: "accepted",
        // The server copies the seed's other fields.
        aliases: ["resolves"],
      }),
    );
  });

  it("sends no relation field for a description edit, so an entry that follows the seed keeps following it", async () => {
    open({
      ...seedFixes,
      origin: "namespace",
      attributes: [{ name: "reason", type: "keyword", enum: [], required: false }],
    });
    const description = screen.getByLabelText("Description");
    await userEvent.clear(description);
    await userEvent.type(description, "Ours.");
    await userEvent.click(screen.getByRole("button", { name: "Save relation" }));
    await waitFor(() =>
      expect(registerRelation).toHaveBeenCalledWith(scope, {
        name: "fixes",
        description: "Ours.",
        cardinality: "",
        status: "accepted",
      }),
    );
  });

  it("follows the seed again by sending the relation fields at their defaults", async () => {
    const { onClose } = open({
      ...seedFixes,
      origin: "namespace",
      inverse: "fixed_in",
      direction: "item:change->item:issue",
      authority_class: "strong",
      aliases: ["resolves"],
      cardinality: "one",
    });
    await userEvent.click(screen.getByRole("button", { name: "Follow the seed" }));
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({ confirmLabel: "Follow the seed", message: expect.stringContaining("fixes") }),
    );
    await waitFor(() =>
      expect(registerRelation).toHaveBeenCalledWith(scope, {
        ...RELATION_DEFAULTS,
        name: "fixes",
        description: "A change that fixes an issue.",
        // Its own description, cardinality and status stay.
        cardinality: "one",
        status: "accepted",
      }),
    );
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("keeps a pending relation pending unless the admin picks another status", async () => {
    open({ ...seedFixes, name: "supersedes", origin: "namespace", status: "pending" });
    expect(screen.getByLabelText("Status")).toHaveTextContent("Pending");
    await userEvent.click(screen.getByRole("button", { name: "Save relation" }));
    await waitFor(() =>
      expect(registerRelation).toHaveBeenCalledWith(scope, expect.objectContaining({ status: "pending" })),
    );
  });

  it("offers no follow-the-seed for a namespace relation of its own name", () => {
    open({ ...seedFixes, name: "supersedes", origin: "namespace" });
    expect(screen.queryByRole("button", { name: "Follow the seed" })).toBeNull();
  });

  it("says when the server that answered does not store the relation fields", async () => {
    vi.mocked(registerRelation).mockResolvedValueOnce({ registered: true, ignored_args: ["aliases"] });
    const { onClose, onSaved } = open(seedFixes);
    await userEvent.type(screen.getByLabelText("Aliases"), "resolves");
    await userEvent.click(screen.getByRole("button", { name: "Save relation" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("the server that answered runs an older version");
    // It stored the rest, so the list reloads, and the dialog stays open for another try.
    expect(onSaved).toHaveBeenCalledTimes(1);
    expect(onClose).not.toHaveBeenCalled();
  });

  it("has no axe violations with an attribute row", async () => {
    open({
      ...seedFixes,
      origin: "namespace",
      attributes: [{ name: "reason", type: "enum", enum: ["manual"], required: false }],
    });
    const dialog = screen.getByRole("dialog", { name: "Relation fixes" });
    expect(within(dialog).getByLabelText("Attribute 1 values")).toHaveValue("manual");
    expect(await axeViolations(dialog)).toEqual([]);
  });
});
