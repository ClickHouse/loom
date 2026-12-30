// Request publication in the memory drawer: offered from the row's own label view on a memory
// kept for its person that they cannot publish, with the request's state from a dry run of the
// row's own target on open and one naming none, whose request to another target is shown too,
// the people who could publish it, and a dialog whose target picker sends one dry run for each
// target picked.
import { cleanup, render, screen, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getMemory, type MemoryDetail, type MyNamespaceEntry, type WhoAmI } from "../api";
import type { LabelView } from "../api/labels";
import { publicationRequest, type PublicationRequest, type PublishRequestAnswer } from "../api/publication";
import { ApiError } from "../lib/errors";
import { keptRowLine, REQUEST_PUBLICATION } from "../lib/labelWords";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { invalidateShared } from "../lib/sharedReads";
import { must } from "../test/must";
import { renderAsRoles, ROLE_NAMESPACE } from "../test/renderAsRoles";
import { MemoryInspector } from "./MemoryInspector";
import {
  elsewhereLine,
  noPublisherLine,
  TYPED,
  TYPED_LABEL,
  WITHDRAWN_LINE,
  whoCanLine,
} from "./RequestPublicationDialog";
// Loaded with the file: the drawer imports both on first use, and a test's time bound is not
// for that first load.
import "./PublishDialog";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  getMemory: vi.fn(),
  conflictKeys: vi.fn(async (): Promise<string[]> => []),
  listMine: vi.fn(async () => []),
}));
vi.mock("../api/publication", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/publication")>()),
  publicationRequest: vi.fn(),
}));

const ID = "0190f3b4-5d1c-7e2a-9b3c-4d5e6f708192";
const COLLECTION = "col-me-ada";
const OPENED = "2026-03-02T09:00:00Z";
const CLOSED = "2026-03-04T09:00:00Z";
const label = (over: Partial<LabelView> = {}): LabelView => ({
  namespaces: [],
  person_only: true,
  lapsed: [],
  ...over,
});
const memory = (l: LabelView) =>
  ({
    found: true,
    memory_id: ID,
    memory_key: "launch_plan",
    value: "The launch moves to May.",
    memory_type: "semantic",
    confidence: 1,
    version: 1,
    pinned: false,
    tags: [],
    agent: "-",
    created_at: "2026-03-01T10:00:00Z",
    updated_at: "2026-03-01T10:00:00Z",
    label: l,
  }) as MemoryDetail;
const who: WhoAmI = { authenticated: true, subject: "ada@example.com", org: "dev", roles: ["USER"] };
const member = (namespace: string): MyNamespaceEntry => ({
  namespace,
  role: "viewer",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});
const request = (over: Partial<PublicationRequest>): PublicationRequest => ({
  request_id: "req-1",
  state: "open",
  target: ROLE_NAMESPACE,
  opened_at: OPENED,
  closed_at: null,
  holders: ["grace@example.com"],
  ...over,
});
const answer = (over: Partial<PublishRequestAnswer> = {}): PublishRequestAnswer => ({
  found: true,
  requested: false,
  holders: ["grace@example.com", "alan@example.com"],
  request: null,
  ...over,
});
const noPublisher = () =>
  new ApiError({ status: 409, code: "PRECONDITION_FAILED", detail: { reason: "no_publisher" } });

function drawer(namespace = ROLE_NAMESPACE) {
  return (
    <MemoryInspector
      identity={{ org: "dev", namespace, agent: "loom-ui" }}
      memoryKey="launch_plan"
      onClose={() => {}}
      onChanged={() => {}}
    />
  );
}

function seed(namespace = ROLE_NAMESPACE, mine: MyNamespaceEntry[] = [member(ROLE_NAMESPACE)]) {
  useStore.setState({
    authed: true,
    whoami: who,
    identity: { org: "dev", namespace, agent: "loom-ui" },
    myNamespaces: mine,
  });
}

// Click UI's Select items carry no option role; they are addressed by value.
async function pick(select: string, value: string) {
  await userEvent.click(screen.getByRole("button", { name: select }));
  await userEvent.click(must(document.querySelector<HTMLElement>(`[cui-select-item][data-value="${value}"]`), value));
}

const dryRuns = () => vi.mocked(publicationRequest).mock.calls.filter((c) => c[3] === true);

describe("Request publication in the memory drawer", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    invalidateShared();
    sessionStorage.clear();
  });
  afterEach(() => cleanup());

  // Fails when a state is shown in other words, or when a state that allows another request
  // does not offer one: an open request only once the people who could publish the memory
  // are not those it names.
  it.each([
    [null, whoCanLine(["grace@example.com", "alan@example.com"]), true],
    [request({ holders: ["alan@example.com", "Grace@example.com"] }), "Waiting for", false],
    [request({}), "Waiting for grace@example.com since", true],
    [request({ state: "declined", closed_at: CLOSED }), "Declined on", true],
    [request({ state: "published", closed_at: CLOSED }), `Published to ${ROLE_NAMESPACE} on`, false],
    [request({ state: "withdrawn", closed_at: CLOSED }), WITHDRAWN_LINE, true],
  ])("shows the request %# in words", async (req, line, offer) => {
    vi.mocked(getMemory).mockResolvedValue(memory(label({ can_request_publication: true })));
    vi.mocked(publicationRequest).mockResolvedValue(answer({ request: req }));
    seed();
    render(drawer());
    const status = await screen.findByLabelText("Publication");
    // The drawer says once that the row is kept; the status adds no second line of it.
    expect(screen.getByText(keptRowLine(ROLE_NAMESPACE))).toBeVisible();
    expect(await within(status).findByText((t) => t.startsWith(line))).toBeVisible();
    expect(!!within(status).queryByRole("button", { name: REQUEST_PUBLICATION })).toBe(offer);
    expect(dryRuns()).toEqual([
      ["dev", ID, ROLE_NAMESPACE, true, expect.anything()],
      ["dev", ID, null, true, expect.anything()],
    ]);
  });

  it.each(["no publisher", "available"] as const)(
    "can retry a failed check for another destination while the own target is %s",
    async (home) => {
      vi.mocked(getMemory).mockResolvedValue(memory(label({ can_request_publication: true })));
      let checks = 0;
      vi.mocked(publicationRequest).mockImplementation(async (_org, _id, target) => {
        if (target === ROLE_NAMESPACE) {
          if (home === "no publisher") throw noPublisher();
          return answer();
        }
        checks++;
        if (checks === 2) throw new Error("offline");
        return answer({
          request: request(checks === 1 ? { target: "eng" } : { target: "eng", state: "published", closed_at: CLOSED }),
          holders: ["grace@example.com"],
        });
      });
      seed();
      render(drawer());
      const check = { name: "Check request status" };
      await userEvent.click(await screen.findByRole("button", check));
      const failure = "Could not check requests to other namespaces.";
      expect(await screen.findByText(failure)).toBeVisible();
      expect(
        screen.getByText(home === "no publisher" ? noPublisherLine(ROLE_NAMESPACE) : whoCanLine(answer().holders)),
      ).toBeVisible();
      await userEvent.click(screen.getByRole("button", check));
      expect(await screen.findByText(/^Published to eng on/)).toBeVisible();
      expect(screen.queryByText(failure)).toBeNull();
      expect(screen.queryByRole("button", check)).toBeNull();
      expect(checks).toBe(3);
      expect(vi.mocked(publicationRequest).mock.calls.every((args) => args[3])).toBe(true);
    },
  );

  it.each(["published", "declined"] as const)(
    "keeps a %s decision in view when the home request remains open",
    async (state) => {
      vi.mocked(getMemory).mockResolvedValue(memory(label({ can_request_publication: true })));
      const destination = state === "published" ? "eng" : "design";
      const other = request({ target: destination });
      let decided = false;
      vi.mocked(publicationRequest).mockImplementation(async (_org, _id, target) => {
        // Once the other request closes, the default lookup returns the open request at home.
        const remote = target === destination || (target === null && !decided);
        const result = decided ? { ...other, state, closed_at: CLOSED } : other;
        return answer({ request: remote ? result : request({}), holders: ["grace@example.com"] });
      });
      seed(ROLE_NAMESPACE, [member(ROLE_NAMESPACE), member("eng")]);
      render(drawer());
      expect(await screen.findByText(elsewhereLine(other))).toBeVisible();
      decided = true;
      await userEvent.click(screen.getByRole("button", { name: "Check request status" }));
      expect(await screen.findByText(elsewhereLine({ ...other, state, closed_at: CLOSED }))).toBeVisible();
      expect(screen.getByText(/^Waiting for grace@example.com since/)).toBeVisible();
      expect(
        dryRuns()
          .slice(-2)
          .map((call) => call[2]),
      ).toEqual([ROLE_NAMESPACE, destination]);
      expect(vi.mocked(publicationRequest).mock.calls.every((args) => args[3])).toBe(true);
    },
  );

  it("checks the original request after the team receives a copy under the same key", async () => {
    vi.mocked(getMemory).mockResolvedValue(memory(label({ can_request_publication: true })));
    vi.mocked(publicationRequest).mockResolvedValue(answer({ request: request({}), holders: ["grace@example.com"] }));
    seed();
    render(drawer());
    const check = { name: "Check request status" };
    const action = await screen.findByRole("button", check);
    vi.mocked(publicationRequest).mockResolvedValue(
      answer({ request: request({ state: "published", closed_at: CLOSED }) }),
    );
    await userEvent.click(action);
    expect(await screen.findByText((line) => line.startsWith(`Published to ${ROLE_NAMESPACE} on`))).toBeVisible();
    expect(screen.queryByRole("button", check)).toBeNull();
    expect(screen.queryByRole("button", { name: REQUEST_PUBLICATION })).toBeNull();
    expect(dryRuns().slice(2)).toEqual([
      ["dev", ID, ROLE_NAMESPACE, true, expect.anything()],
      ["dev", ID, null, true, expect.anything()],
    ]);
    expect(vi.mocked(publicationRequest).mock.calls.every((args) => args[3])).toBe(true);
  });

  // Fails when a request the person sent from the dialog to another target than the row's own
  // is not shown in the drawer, which reads the row's own target: they would see nothing of it
  // until a holder declined it.
  it("shows a request sent to another target beside the row's own", async () => {
    vi.mocked(getMemory).mockResolvedValue(memory(label({ can_request_publication: true })));
    const sent: string[] = [];
    vi.mocked(publicationRequest).mockImplementation(async (_o, _m, target, dryRun) => {
      if (!dryRun && target) sent.push(target);
      if (target === null) return answer({ request: sent.includes("eng") ? request({ target: "eng" }) : null });
      return answer();
    });
    seed(ROLE_NAMESPACE, [member(ROLE_NAMESPACE), member("eng")]);
    render(drawer());
    await userEvent.click(await screen.findByRole("button", { name: REQUEST_PUBLICATION }));
    const dialog = await screen.findByRole("dialog", { name: "Request publication" });
    await pick("Publish to", "eng");
    const send = within(dialog).getByRole("button", { name: "Request publication" });
    await vi.waitFor(() => expect(send).toBeEnabled());
    await userEvent.click(send);
    await vi.waitFor(() => expect(sent).toEqual(["eng"]));
    const status = await screen.findByLabelText("Publication");
    expect(await within(status).findByText(elsewhereLine(request({ target: "eng" })))).toBeVisible();
    // The row's own target's lines stay, with its offer.
    expect(within(status).getByText(whoCanLine(["grace@example.com", "alan@example.com"]))).toBeVisible();
    expect(within(status).getByRole("button", { name: REQUEST_PUBLICATION })).toBeVisible();
  });

  it.each([
    ["open", "Open since"],
    ["declined", "Declined on"],
    ["withdrawn", "The memory changed"],
  ] as const)("keeps the %s request visible after the last publisher leaves", async (state, text) => {
    vi.mocked(getMemory).mockResolvedValue(memory(label({ can_request_publication: true })));
    vi.mocked(publicationRequest).mockResolvedValue(
      answer({ request: request({ state, closed_at: state === "open" ? null : CLOSED }), holders: [] }),
    );
    seed();
    render(drawer());
    const status = within(await screen.findByLabelText("Publication"));
    expect(await status.findByText((t) => t.startsWith(text))).toBeVisible();
    expect(status.getByText(noPublisherLine(ROLE_NAMESPACE))).toBeVisible();
    expect(status.queryByText(/Waiting for|Request publication again/)).toBeNull();
    expect(status.queryByRole("button", { name: REQUEST_PUBLICATION })).toBeNull();
  });

  it.each([
    [
      ["alan@example.com"],
      "The original reviewers can no longer publish. Request publication again to ask alan@example.com.",
    ],
    [["grace@example.com", "alan@example.com"], "Waiting for grace@example.com since"],
  ] as const)("names only reviewers who can act on the open request %#", async (holders, expected) => {
    vi.mocked(getMemory).mockResolvedValue(memory(label({ can_request_publication: true })));
    vi.mocked(publicationRequest).mockResolvedValue(
      answer({
        request: request({ holders: ["former@example.com", "grace@example.com"] }),
        holders: [...holders],
      }),
    );
    seed();
    render(drawer());
    const status = within(await screen.findByLabelText("Publication"));
    expect(await status.findByText((s) => s.includes(expected))).toBeVisible();
    expect(status.queryByText(/former@example.com/)).toBeNull();
    await userEvent.click(status.getByRole("button", { name: REQUEST_PUBLICATION }));
    const dialog = within(await screen.findByRole("dialog", { name: "Request publication" }));
    expect(await dialog.findByText(whoCanLine(holders))).toBeVisible();
    expect(dialog.getByRole("button", { name: "Request publication" })).toBeEnabled();
  });

  it("does not offer to send the same request twice after switching targets", async () => {
    vi.mocked(getMemory).mockResolvedValue(memory(label({ can_request_publication: true })));
    vi.mocked(publicationRequest).mockImplementation(async (_org, _id, target) =>
      target === "eng" ? answer({ request: request({ target: "eng" }), holders: ["Grace@example.com"] }) : answer(),
    );
    seed(ROLE_NAMESPACE, [member(ROLE_NAMESPACE), member("eng")]);
    render(drawer());
    await userEvent.click(await screen.findByRole("button", { name: REQUEST_PUBLICATION }));
    const dialog = within(await screen.findByRole("dialog", { name: "Request publication" }));
    await pick("Publish to", "eng");
    expect(await dialog.findByText("A request to publish this memory to eng is already open.")).toBeVisible();
    const send = dialog.getByRole("button", { name: "Request publication" });
    expect(send).toBeDisabled();
    await pick("Publish to", ROLE_NAMESPACE);
    expect(await dialog.findByText(whoCanLine(answer().holders))).toBeVisible();
    expect(dialog.queryByText(/already open/)).toBeNull();
    expect(send).toBeEnabled();
    expect(vi.mocked(publicationRequest).mock.calls.every((c) => c[3])).toBe(true);
  });

  it("keeps the destination fixed while the request is being sent", async () => {
    vi.mocked(getMemory).mockResolvedValue(memory(label({ can_request_publication: true })));
    let finish = () => {};
    vi.mocked(publicationRequest).mockImplementation(async (_org, _id, _target, preview) =>
      preview
        ? answer()
        : new Promise<PublishRequestAnswer>((resolve) => {
            finish = () => resolve(answer({ found: false, holders: [] }));
          }),
    );
    seed();
    render(drawer());
    await userEvent.click(await screen.findByRole("button", { name: REQUEST_PUBLICATION }));
    const dialog = within(await screen.findByRole("dialog", { name: "Request publication" }));
    await pick("Publish to", TYPED);
    const input = dialog.getByRole("textbox", { name: TYPED_LABEL });
    await userEvent.type(input, "ops");
    await dialog.findByText(whoCanLine(answer().holders));
    await userEvent.click(dialog.getByRole("button", { name: "Request publication" }));
    const dest = dialog.getByRole("button", { name: "Publish to" });
    expect(dest).toBeDisabled();
    expect(input).toBeDisabled();
    finish();
    await dialog.findByText("This memory is no longer available for publication.");
    expect(dest).toBeEnabled();
    expect(input).toBeEnabled();
  });

  it.each([
    ["no publisher", "eng", true],
    ["no publisher", "typed-team", false],
    ["already open", "eng", true],
    ["closed", "eng", true],
  ] as const)(
    "lets the author reach the replacement in another namespace with %s at home (%s)",
    async (home, other, listed) => {
      vi.mocked(getMemory).mockResolvedValue(memory(label({ can_request_publication: true })));
      const sent: string[] = [];
      const replacement = ["alan@example.com"];
      vi.mocked(publicationRequest).mockImplementation(async (_org, _id, target, dryRun) => {
        if (!dryRun && target) sent.push(target);
        if (target === ROLE_NAMESPACE) {
          if (home === "no publisher") throw noPublisher();
          return answer({
            holders: home === "closed" ? [] : ["grace@example.com"],
            request: request(home === "closed" ? { state: "declined", closed_at: CLOSED } : {}),
          });
        }
        return answer({
          holders: replacement,
          request: request({
            target: other,
            holders: sent.length ? replacement : ["former@example.com"],
          }),
        });
      });
      seed(ROLE_NAMESPACE, listed ? [member(ROLE_NAMESPACE), member(other)] : [member(ROLE_NAMESPACE)]);
      render(drawer());
      const status = within(await screen.findByLabelText("Publication"));
      const update = await status.findByRole("button", { name: `Update request for ${other}…` });
      expect(await status.findByText(/Request publication again to ask alan@example.com/)).toBeVisible();
      expect(status.queryByText(/former@example.com/)).toBeNull();
      await userEvent.click(update);
      const dialog = within(await screen.findByRole("dialog", { name: "Request publication" }));
      if (!listed) expect(dialog.getByRole("textbox", { name: TYPED_LABEL })).toHaveValue(other);
      expect(await dialog.findByText(whoCanLine(replacement))).toBeVisible();
      expect(dryRuns().at(-1)?.[2]).toBe(other);
      expect(sent).toEqual([]);
      await userEvent.click(dialog.getByRole("button", { name: "Request publication" }));
      await vi.waitFor(() => expect(sent).toEqual([other]));
      const refreshed = within(await screen.findByLabelText("Publication"));
      expect(await refreshed.findByText(/Waiting for alan@example.com/)).toBeVisible();
      expect(refreshed.queryByRole("button", { name: /Update request for/ })).toBeNull();
    },
  );

  it("keeps a published result after the last publisher leaves", async () => {
    vi.mocked(getMemory).mockResolvedValue(memory(label({ can_request_publication: true })));
    vi.mocked(publicationRequest).mockResolvedValue(
      answer({ request: request({ state: "published", closed_at: CLOSED }), holders: [] }),
    );
    seed();
    render(drawer());
    const status = within(await screen.findByLabelText("Publication"));
    expect(await status.findByText(/Published to/)).toBeVisible();
    expect(status.queryByText(noPublisherLine(ROLE_NAMESPACE))).toBeNull();
  });

  it("explains why the dialog cannot send a request when a reviewer loses access", async () => {
    vi.mocked(getMemory).mockResolvedValue(memory(label({ can_request_publication: true })));
    vi.mocked(publicationRequest)
      .mockResolvedValueOnce(answer())
      .mockResolvedValueOnce(answer())
      .mockResolvedValue(answer({ request: request({}), holders: [] }));
    seed();
    render(drawer());
    await userEvent.click(await screen.findByRole("button", { name: REQUEST_PUBLICATION }));
    const dialog = within(await screen.findByRole("dialog", { name: "Request publication" }));
    expect(await dialog.findByText(noPublisherLine(ROLE_NAMESPACE))).toBeVisible();
    expect(dialog.getByRole("button", { name: "Request publication" })).toBeDisabled();
  });

  it("keeps the dialog open if the memory is no longer available when sending", async () => {
    vi.mocked(getMemory).mockResolvedValue(memory(label({ can_request_publication: true })));
    vi.mocked(publicationRequest).mockImplementation(async (_org, _id, _target, dryRun) =>
      dryRun ? answer() : answer({ found: false, holders: [] }),
    );
    seed();
    render(drawer());
    await userEvent.click(await screen.findByRole("button", { name: REQUEST_PUBLICATION }));
    const dialog = within(await screen.findByRole("dialog", { name: "Request publication" }));
    await dialog.findByText(/Who can publish it/);
    const send = dialog.getByRole("button", { name: "Request publication" });
    await userEvent.click(send);
    expect(await dialog.findByText("This memory is no longer available for publication.")).toBeVisible();
    expect(send).toBeDisabled();
    expect(dialog.queryByText(noPublisherLine(ROLE_NAMESPACE))).toBeNull();
  });

  // Fails when a target no one can publish to is shown as a request to make.
  it("says no one can publish it to the target on no_publisher", async () => {
    vi.mocked(getMemory).mockResolvedValue(memory(label({ can_request_publication: true })));
    vi.mocked(publicationRequest).mockRejectedValue(noPublisher());
    seed();
    render(drawer());
    expect(await screen.findByText(noPublisherLine(ROLE_NAMESPACE))).toBeVisible();
    expect(screen.queryByRole("button", { name: REQUEST_PUBLICATION })).toBeNull();
  });

  // Fails when the drawer reads a request for a row whose view does not offer one.
  it("reads nothing and offers nothing when the row's view does not offer it", async () => {
    vi.mocked(getMemory).mockResolvedValue(memory(label({ can_request_publication: false })));
    seed();
    render(drawer());
    await screen.findByText("The launch moves to May.");
    expect(screen.queryByLabelText("Publication")).toBeNull();
    expect(publicationRequest).not.toHaveBeenCalled();
  });

  // Fails when a person whose own request names them, and who can therefore publish the row,
  // is offered Request publication instead of Publish.
  it("offers Publish to the target and no request on a row its person can publish", async () => {
    vi.mocked(getMemory).mockResolvedValue(
      memory(label({ can_disclose: true, disclosure_target: "t", can_request_publication: false })),
    );
    seed(COLLECTION, [member(COLLECTION), member("t")]);
    render(drawer(COLLECTION));
    await screen.findByText("The launch moves to May.");
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    const menu = await screen.findByRole("menu", { name: "More actions" });
    expect(within(menu).getByRole("menuitem", { name: "Publish to t…" })).toBeVisible();
    expect(screen.queryByRole("button", { name: REQUEST_PUBLICATION })).toBeNull();
    expect(publicationRequest).not.toHaveBeenCalled();
  });

  // Fails when the dialog of a row kept in a target's shadow does not start on that target, or
  // a request is sent before its dry run named someone.
  it("starts the picker on the row's own target and requests it", async () => {
    vi.mocked(getMemory).mockResolvedValue(memory(label({ can_request_publication: true })));
    vi.mocked(publicationRequest).mockResolvedValue(answer());
    seed(ROLE_NAMESPACE, [member(ROLE_NAMESPACE), member("eng")]);
    render(drawer());
    await userEvent.click(await screen.findByRole("button", { name: REQUEST_PUBLICATION }));
    const dialog = await screen.findByRole("dialog", { name: "Request publication" });
    expect(await within(dialog).findByText(whoCanLine(["grace@example.com", "alan@example.com"]))).toBeVisible();
    // The drawer's dry runs, of the row's target and of none, and one of the dialog's first
    // pick, of the row's target.
    expect(dryRuns().map((c) => c[2])).toEqual([ROLE_NAMESPACE, null, ROLE_NAMESPACE]);
    await userEvent.click(within(dialog).getByRole("button", { name: "Request publication" }));
    await vi.waitFor(() => expect(publicationRequest).toHaveBeenCalledWith("dev", ID, ROLE_NAMESPACE, false));
  });

  // Fails when a row kept in a personal collection gets a default target, when the picker
  // lists the collection, or when a pick sends more or fewer than one dry run.
  it("picks no target for a personal-collection row and sends one dry run per pick", async () => {
    vi.mocked(getMemory).mockResolvedValue(memory(label({ can_request_publication: true })));
    vi.mocked(publicationRequest).mockImplementation(async (_o, _m, target) => {
      if (target === "hr") throw noPublisher();
      return answer({ request: target === null ? request({ state: "declined", closed_at: CLOSED }) : null });
    });
    seed(COLLECTION, [member(COLLECTION), member("eng"), member("hr")]);
    render(drawer(COLLECTION));
    await userEvent.click(await screen.findByRole("button", { name: REQUEST_PUBLICATION }));
    // The drawer's dry run names no target: the collection has none of its own.
    expect(dryRuns().map((c) => c[2])).toEqual([null]);
    const dialog = await screen.findByRole("dialog", { name: "Request publication" });
    expect(within(dialog).getByRole("button", { name: "Request publication" })).toBeDisabled();
    expect(document.querySelector(`[cui-select-item][data-value="${COLLECTION}"]`)).toBeNull();
    await pick("Publish to", "eng");
    expect(await within(dialog).findByText(/Who can publish it/)).toBeVisible();
    await pick("Publish to", "hr");
    expect(await within(dialog).findByText(noPublisherLine("hr"))).toBeVisible();
    await pick("Publish to", TYPED);
    await userEvent.type(within(dialog).getByRole("textbox", { name: TYPED_LABEL }), "ops");
    await vi.waitFor(() => expect(dryRuns().map((c) => c[2])).toEqual([null, "eng", "hr", "ops"]));
  });

  // The action follows the row, not the role: each role sees it exactly when the row offers it.
  it("offers Request publication to every role whose row's view says so", async () => {
    vi.mocked(getMemory).mockResolvedValue(memory(label({ can_request_publication: true })));
    vi.mocked(publicationRequest).mockResolvedValue(answer());
    await renderAsRoles(drawer, ["viewer", "writer", "admin"], async () => {
      expect(await screen.findByRole("button", { name: REQUEST_PUBLICATION })).toBeVisible();
    });
  });
});
