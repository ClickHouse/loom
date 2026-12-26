/**
 * Settings → Structure → an entity type's entity kind editor: a stored spec fills the form,
 * a save registers the type with `entity` and nothing else changed, never the kind's live
 * binding, which the server keeps; a 422 shows each refusal at its field, and a refusal while
 * the servers finish an upgrade shows one line and keeps the form's values.
 */
import { cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { EntitySpec, OntologyEntry } from "../api/structure";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { ROLLOUT_LINE } from "../lib/errorWords";
import { axeViolations } from "../test/axe";
import { EntityKindEditor, entitySummary } from "./EntityKindEditor";

const post = vi.hoisted(() => vi.fn());
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), post }));
vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));

const scope = { org: "acme", namespace: "team" };
const SPEC: EntitySpec = {
  key_pattern: "[a-z][a-z0-9-]{1,62}",
  names: ["title"],
  match_keys: [
    { name: "repo_url", contact: false },
    { name: "owner_email", contact: true },
  ],
  context: ["team"],
  identity_attributes: ["tier"],
  tie_rule: { context: "team", window_s: 0 },
  suggest_min_score: 0.8,
  person: true,
};

function term(entity: EntitySpec | null = null): OntologyEntry {
  return {
    kind: "entity_type",
    name: "service",
    status: "accepted",
    description: "A deployable service.",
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
    reserved: false,
    shadowed: false,
    entity,
  };
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("EntityKindEditor", () => {
  it("fills the form from the stored spec and saves only the spec", async () => {
    post.mockResolvedValue({ registered: true });
    const onClose = vi.fn();
    const { container } = render(<EntityKindEditor scope={scope} term={term(SPEC)} onClose={onClose} />);
    expect(screen.getByRole("dialog", { name: "Edit entity kind: service" })).toBeInTheDocument();
    expect(screen.getByLabelText("Key pattern (RE2, matched in full)")).toHaveValue(SPEC.key_pattern);
    expect(screen.getByLabelText("Match key 2")).toHaveValue("owner_email");
    expect(screen.getByLabelText("Context attributes (comma-separated)")).toHaveValue("team");
    expect(await axeViolations(container)).toEqual([]);
    await userEvent.type(screen.getByLabelText("Identity attributes (comma-separated)"), ", region");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(onClose).toHaveBeenCalledWith(true));
    expect(toast).toHaveBeenCalledExactlyOnceWith("Saved service.", "ok");
    const [path, body] = post.mock.calls[0];
    expect(path).toBe("/v1/namespace.register_ontology");
    expect(body).toMatchObject({
      org: "acme",
      namespace: "team",
      kind: "entity_type",
      name: "service",
      description: "A deployable service.",
      status: "accepted",
      entity: { ...SPEC, identity_attributes: ["tier", "region"] },
    });
    expect(Object.keys(body)).not.toContain("usage_notes");
    // A server before live bindings refuses the key, even as null.
    expect(Object.keys(body.entity)).not.toContain("live");
  });

  it("shows a stored live binding and leaves it out of a save, which keeps it", async () => {
    post.mockResolvedValue({ registered: true });
    const live = { registration: "deploys", operation: "service_state", key_param: "service" };
    const onClose = vi.fn();
    render(<EntityKindEditor scope={scope} term={term({ ...SPEC, live })} onClose={onClose} />);
    expect(screen.getByText(/^Live binding: service_state of deploys, called with the key as service\./)).toBeVisible();
    const names = screen.getByLabelText("Name fields (comma-separated)");
    await userEvent.clear(names);
    await userEvent.type(names, "name");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(onClose).toHaveBeenCalledWith(true));
    const { entity } = post.mock.calls[0][1];
    expect(entity).toEqual({ ...SPEC, names: ["name"] });
    expect(Object.keys(entity)).not.toContain("live");
  });

  it("opens empty on a type without a spec and saves once a key pattern is written", async () => {
    post.mockResolvedValue({ registered: true });
    render(<EntityKindEditor scope={scope} term={term()} onClose={vi.fn()} />);
    expect(screen.getByRole("dialog", { name: "Add entity kind: service" })).toBeInTheDocument();
    const save = screen.getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();
    await userEvent.type(screen.getByLabelText("Key pattern (RE2, matched in full)"), ".+");
    await userEvent.click(screen.getByRole("button", { name: "Add a match key" }));
    await userEvent.type(screen.getByLabelText("Match key 1"), "ticket");
    await userEvent.click(save);
    await waitFor(() => expect(post).toHaveBeenCalled());
    expect(post.mock.calls[0][1].entity).toMatchObject({
      key_pattern: ".+",
      match_keys: [{ name: "ticket", contact: false }],
      tie_rule: { context: null, window_s: 0 },
    });
  });

  it("shows each refusal of a 422 at its field", async () => {
    post.mockRejectedValue(
      new ApiError({
        status: 422,
        code: "VALIDATION_FAILED",
        message: "key_pattern is not a valid RE2 pattern",
        detail: {
          reason: "key_pattern_invalid",
          field: "entity.key_pattern",
          refusals: [
            {
              field: "entity.key_pattern",
              reason: "key_pattern_invalid",
              message: "key_pattern is not a valid RE2 pattern",
            },
            {
              field: "entity.match_keys[1]",
              reason: "contact_needs_person_kind",
              message: "a contact key is allowed only on a person kind",
            },
          ],
        },
      }),
    );
    const onClose = vi.fn();
    render(<EntityKindEditor scope={scope} term={term(SPEC)} onClose={onClose} />);
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("key_pattern is not a valid RE2 pattern")).toBeInTheDocument();
    expect(screen.getByLabelText("Key pattern (RE2, matched in full)")).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByRole("alert")).toHaveTextContent("a contact key is allowed only on a person kind");
    expect(onClose).not.toHaveBeenCalled();
  });

  it("sends nothing while a number field holds no number, and sends a typed number as typed", async () => {
    post.mockRejectedValue(
      new ApiError({
        status: 422,
        code: "VALIDATION_FAILED",
        message: "invalid input",
        detail: {
          errors: [
            { loc: ["body", "entity", "suggest_min_score"], msg: "Input should be greater than or equal to 0.5" },
          ],
        },
      }),
    );
    render(<EntityKindEditor scope={scope} term={term(SPEC)} onClose={vi.fn()} />);
    const lead = screen.getByLabelText("Recency lead to win a tie (seconds)");
    const floor = screen.getByLabelText("Lowest suggestion score (0.5 to 1)");
    await userEvent.clear(lead);
    await userEvent.type(lead, "ten");
    await userEvent.clear(floor);
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("Enter a number of seconds.")).toBeInTheDocument();
    expect(lead).toHaveAttribute("aria-invalid", "true");
    expect(floor).toHaveAttribute("aria-invalid", "true");
    expect(post).not.toHaveBeenCalled();
    await userEvent.clear(lead);
    await userEvent.type(lead, "60");
    await userEvent.type(floor, "0");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("Input should be greater than or equal to 0.5")).toBeInTheDocument();
    expect(post.mock.calls[0][1].entity).toMatchObject({ tie_rule: { window_s: 60 }, suggest_min_score: 0 });
    expect(lead).not.toHaveAttribute("aria-invalid", "true");
  });

  it("keeps the form's values and sends nothing again when the servers are mid-upgrade", async () => {
    post.mockRejectedValue(
      new ApiError({
        status: 503,
        code: "OVERLOADED",
        message: "every live replica must run this release first",
        detail: { reason: "rollout_incomplete", retry_after_s: 30 },
      }),
    );
    render(<EntityKindEditor scope={scope} term={term()} onClose={vi.fn()} />);
    const pattern = screen.getByLabelText("Key pattern (RE2, matched in full)");
    await userEvent.type(pattern, "[[a-z]+");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(ROLLOUT_LINE);
    expect(pattern).toHaveValue("[a-z]+");
    expect(post).toHaveBeenCalledTimes(1);
  });

  // Fails if the save sends the type's old description back over a change made since the
  // list was read.
  it("saves only over the type as listed, and closes for the list to be read again when it changed", async () => {
    post.mockRejectedValue(
      new ApiError({
        status: 409,
        code: "PRECONDITION_FAILED",
        message: "service changed since it was read",
        detail: {
          reason: "ontology_entry_moved",
          current_sha256: "b".repeat(64),
          changed_by: "ann@acme.com",
          changed_at: new Date(Date.now() - 2 * 3600_000).toISOString(),
        },
      }),
    );
    const onClose = vi.fn();
    render(<EntityKindEditor scope={scope} term={{ ...term(), sha256: "a".repeat(64) }} onClose={onClose} />);
    await userEvent.type(screen.getByLabelText("Key pattern (RE2, matched in full)"), "svc");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(onClose).toHaveBeenCalledWith(true));
    expect(post.mock.calls[0][1]).toMatchObject({ if_match_sha256: "a".repeat(64) });
    expect(toast).toHaveBeenCalledWith(
      "ann@acme.com changed service 2h ago, after this list was read; try again on the updated row.",
      "info",
    );
  });

  // Fails if a save of the spec the type already holds, which stores nothing, says it saved.
  it("says a save changed nothing when the type already held the spec", async () => {
    post.mockResolvedValueOnce({ registered: true, written: false });
    const onClose = vi.fn();
    render(<EntityKindEditor scope={scope} term={term(SPEC)} onClose={onClose} />);
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(onClose).toHaveBeenCalledWith(true));
    expect(toast).toHaveBeenCalledExactlyOnceWith("service is already stored this way; nothing changed.", "info");
  });

  it("summarises a spec by key pattern, match keys and context", () => {
    expect(entitySummary(SPEC)).toBe(
      "Key [a-z][a-z0-9-]{1,62} · match keys repo_url, owner_email (contact) · context team",
    );
    expect(entitySummary({ ...SPEC, match_keys: [], context: [] })).toBe("Key [a-z][a-z0-9-]{1,62}");
  });
});
