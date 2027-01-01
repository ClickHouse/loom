import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { LinkAudit, LinkAuditSample } from "../../api/linkAudits";
import { toast, toastError } from "../../components/Toast";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { emptyWords, intervalWords, LinkAuditsPanel, promoteWords } from "./LinkAudits";

// The Review queue's Link audits tab: which extractor it audits, what a sample's card shows,
// the label a button sends and what the header says after it, Skip, the next draw, and what
// the tab shows with no extractor and on a server without the audit. The client is the real
// one over a stubbed network, so each test reads the request as the server gets it.

vi.mock("../../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));

const QUEUE = "/admin/review_queue?tab=link_audits";

const extractor = (id: string, serving: string) => ({
  id,
  version: 2,
  origin: "default",
  matched: 4,
  linked: 4,
  dropped: {},
  serving,
  labels: 0,
  lower_bound: null,
  labels_to_promote: 73,
});

/** The namespace's sources: `tickets` runs a strong extractor and one whose links are leads. */
const SOURCES = {
  sources: [
    { name: "tickets", extractors: [extractor("ticket_refs", "strong"), extractor("error_codes", "lead")] },
    { name: "wiki", extractors: [extractor("page_refs", "strong")] },
  ],
};

const end = (address: string, title: string | null, state = "live") => ({ address, title, state });

const sample = (n: number): LinkAuditSample => ({
  sample_id: `s${n}`,
  owner: end(`https://tracker.example.com/acme/${n}`, `Ticket ${n}`),
  owner_revision: 3,
  relation: "mentions",
  from: end(`https://tracker.example.com/acme/${n}`, `Ticket ${n}`),
  to: end(`entity:error_code/${60 + n}`, null, "unresolved"),
  span: { start: 30, end: 38, text: `error ${60 + n}`, before: "The deploy failed with ", after: "." },
  stale: false,
  label: "unlabelled",
});

const audit = (over: Partial<LinkAudit> = {}): LinkAudit => ({
  source: "tickets",
  extractor: "error_codes",
  version: 2,
  origin: "default",
  serving: "lead",
  verdict: "undecided",
  labels: 0,
  correct: 0,
  incorrect: 0,
  unlabelled: 2,
  lower_bound: null,
  upper_bound: null,
  floor: 0.95,
  min_labels: 50,
  labels_to_promote: 73,
  samples: [],
  ...over,
});

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

/** Answers the source list with `sources`, and each audit call with the next of `audits`
 *  (an empty audit past the last). */
function stubFetch(audits: Response[], sources: unknown = SOURCES) {
  const fetchMock = vi.fn(async (url: string, _init?: RequestInit) => {
    if (String(url).endsWith("/v1/knowledge.source.list")) return json(sources);
    return audits.shift() ?? json(audit());
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

/** The bodies of the audit calls made, in order. */
const auditCalls = (fetchMock: ReturnType<typeof stubFetch>) =>
  fetchMock.mock.calls
    .filter(([url]) => String(url).endsWith("/v1/knowledge.links.audit"))
    .map(([, init]) => JSON.parse(String(init?.body)) as Record<string, unknown>);

function seed() {
  act(() => {
    useStore.setState({
      identity: { org: "acme", namespace: "team", agent: "loom-ui" },
      view: "admin:review_queue",
    });
  });
}

const card = (n: number) => screen.getByRole("region", { name: `Sample from Ticket ${n}` });

describe("The Review queue's Link audits tab", () => {
  beforeEach(() => {
    window.history.replaceState(null, "", QUEUE);
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.clearAllMocks();
  });

  // Fails if the tab audits an extractor other than the first whose links are leads, asks
  // the namespace's samples with another body, or a card leaves out the text that matched,
  // the item it was found in, the relation or either end.
  it("draws samples of the first extractor whose links are leads", async () => {
    const fetchMock = stubFetch([json(audit({ samples: [sample(1), sample(2)] }))]);
    seed();
    const { container } = render(<LinkAuditsPanel />);
    const first = await screen.findByRole("region", { name: "Sample from Ticket 1" });
    expect(auditCalls(fetchMock)).toEqual([
      {
        consumer: "loom-ui",
        org: "acme",
        namespace: "team",
        source: "tickets",
        extractor: "error_codes",
        action: "sample",
        count: 10,
      },
    ]);
    expect(within(first).getByText("error 61").tagName).toBe("MARK");
    expect(within(first).getByText("mentions")).toBeInTheDocument();
    expect(within(first).getByText("entity:error_code/61")).toBeInTheDocument();
    expect(within(first).getByText("(entity)")).toBeInTheDocument();
    expect(within(first).getAllByText("Ticket 1")).toHaveLength(2);
    expect(screen.getByText("Links are leads")).toBeInTheDocument();
    expect(screen.getByText(/0 correct, 0 incorrect, 2 unlabelled/)).toHaveTextContent(
      "precision no labels yet, floor 95%",
    );
    expect(
      within(card(2))
        .getAllByRole("button")
        .map((b) => b.textContent),
    ).toEqual(["Correct", "Incorrect", "Skip"]);
    expect(screen.queryByText("No extractor needs labels.")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if Correct sends another sample or label, the header keeps the counts from before
  // the label, the card stays, or the focus is lost rather than moved to the next Correct.
  it("labels a sample and moves on to the next", async () => {
    const labelled = audit({ labels: 1, correct: 1, unlabelled: 1, lower_bound: 0.207, upper_bound: 1 });
    const fetchMock = stubFetch([json(audit({ samples: [sample(1), sample(2)] })), json(labelled)]);
    seed();
    render(<LinkAuditsPanel />);
    await screen.findByRole("region", { name: "Sample from Ticket 1" });
    await userEvent.click(within(card(1)).getByRole("button", { name: "Correct" }));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Sample from Ticket 1" })).toBeNull());
    expect(auditCalls(fetchMock)[1]).toEqual({
      consumer: "loom-ui",
      org: "acme",
      namespace: "team",
      source: "tickets",
      extractor: "error_codes",
      action: "label",
      sample_id: "s1",
      label: "correct",
    });
    expect(screen.getByText(/1 correct, 0 incorrect, 1 unlabelled/)).toHaveTextContent("precision 20.7% to 100%");
    await waitFor(() => expect(within(card(2)).getByRole("button", { name: "Correct" })).toHaveFocus());
  });

  // Fails if a label whose answer lands after another's puts the other's card back, or if
  // one answer frees the buttons of a card whose own label is still being sent.
  it("takes each card off when labels overlap", async () => {
    const answers: ((r: Response) => void)[] = [];
    const fetchMock = stubFetch([json(audit({ samples: [sample(1), sample(2), sample(3)] }))]);
    const drawn = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation(async (url: string, init?: RequestInit) =>
      String(init?.body ?? "").includes('"action":"label"')
        ? new Promise<Response>((resolve) => answers.push(resolve))
        : drawn(url, init),
    );
    seed();
    render(<LinkAuditsPanel />);
    await screen.findByRole("region", { name: "Sample from Ticket 1" });
    await userEvent.click(within(card(1)).getByRole("button", { name: "Correct" }));
    await userEvent.click(within(card(2)).getByRole("button", { name: "Incorrect" }));
    await waitFor(() => expect(answers).toHaveLength(2));
    answers[0](json(audit({ labels: 1, correct: 1, unlabelled: 2 })));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Sample from Ticket 1" })).toBeNull());
    expect(within(card(2)).getByRole("button", { name: "Skip" })).toBeDisabled();
    answers[1](json(audit({ labels: 2, correct: 1, incorrect: 1, unlabelled: 1 })));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Sample from Ticket 2" })).toBeNull());
    expect(screen.queryByRole("region", { name: "Sample from Ticket 1" })).toBeNull();
    expect(within(card(3)).getByRole("button", { name: "Correct" })).toBeEnabled();
  });

  // Fails if Skip sends a label, the tab draws again before every card has left, or the
  // next draw asks for no more than the skipped samples the server answers first.
  it("skips a sample without a label and draws past the skipped ones when none is left", async () => {
    const fetchMock = stubFetch([
      json(audit({ samples: [sample(1), sample(2)] })),
      json(audit({ samples: [sample(1), sample(2), sample(3)] })),
      json(audit()),
    ]);
    seed();
    render(<LinkAuditsPanel />);
    await screen.findByRole("region", { name: "Sample from Ticket 1" });
    await userEvent.click(within(card(1)).getByRole("button", { name: "Skip" }));
    expect(auditCalls(fetchMock)).toHaveLength(1);
    await userEvent.click(within(card(2)).getByRole("button", { name: "Skip" }));
    await waitFor(() => expect(auditCalls(fetchMock)).toHaveLength(2));
    expect(auditCalls(fetchMock)[1]).toMatchObject({ action: "sample", count: 12 });
    // The skipped samples come back first and stay hidden; the new one is shown.
    expect(await screen.findByRole("region", { name: "Sample from Ticket 3" })).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Sample from Ticket 1" })).toBeNull();
    await userEvent.click(within(card(3)).getByRole("button", { name: "Skip" }));
    await waitFor(() => expect(auditCalls(fetchMock)).toHaveLength(3));
    expect(auditCalls(fetchMock)[2]).toMatchObject({ action: "sample", count: 13 });
    expect(await screen.findByText("Every sample drawn is labelled or skipped.")).toBeInTheDocument();
  });

  // Fails if a label refused because the item changed since the draw keeps a card whose
  // every label fails, or skips it, so the next draw hides the sample it cuts again.
  it("takes off a card whose item changed since the draw, and a later draw shows it again", async () => {
    const changed = json(
      { detail: { code: "PRECONDITION_FAILED", message: "the item changed", reason: "audit_sample_stale" } },
      409,
    );
    const fetchMock = stubFetch([
      json(audit({ samples: [sample(1)] })),
      changed,
      json(audit({ samples: [{ ...sample(1), owner_revision: 4 }] })),
    ]);
    seed();
    render(<LinkAuditsPanel />);
    await screen.findByRole("region", { name: "Sample from Ticket 1" });
    await userEvent.click(within(card(1)).getByRole("button", { name: "Correct" }));
    await waitFor(() => expect(auditCalls(fetchMock)).toHaveLength(3));
    expect(toast).toHaveBeenCalledWith(expect.stringMatching(/changed since this sample was drawn/), "info");
    expect(toastError).not.toHaveBeenCalled();
    // Not skipped: the draw asks for no more than a fresh one, and shows the sample again.
    expect(auditCalls(fetchMock)[2]).toMatchObject({ action: "sample", count: 10 });
    expect(await screen.findByRole("region", { name: "Sample from Ticket 1" })).toBeInTheDocument();
    expect(within(card(1)).getByRole("button", { name: "Correct" })).toBeEnabled();
  });

  // Fails if a label answered as a missing sample keeps the card, shows it as a failure,
  // or loses the focus rather than moving it to the next card.
  it("takes off a card whose sample is gone", async () => {
    const missing = json({ detail: { code: "RESOURCE_NOT_FOUND", message: "no such audit sample" } }, 404);
    const fetchMock = stubFetch([json(audit({ samples: [sample(1), sample(2)] })), missing]);
    seed();
    render(<LinkAuditsPanel />);
    await screen.findByRole("region", { name: "Sample from Ticket 1" });
    await userEvent.click(within(card(1)).getByRole("button", { name: "Incorrect" }));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Sample from Ticket 1" })).toBeNull());
    expect(toast).toHaveBeenCalledWith("This sample can no longer be labelled.", "info");
    expect(toastError).not.toHaveBeenCalled();
    await waitFor(() => expect(within(card(2)).getByRole("button", { name: "Correct" })).toHaveFocus());
    expect(auditCalls(fetchMock)).toHaveLength(2);
  });

  // Fails if a 404 from a server that does not run the op, as a replica of the previous
  // build answers during a rolling upgrade, takes the card off as a missing sample.
  it("keeps a card whose label a server without the op refuses", async () => {
    const fetchMock = stubFetch([json(audit({ samples: [sample(1)] })), json({ detail: "Not Found" }, 404)]);
    seed();
    render(<LinkAuditsPanel />);
    await screen.findByRole("region", { name: "Sample from Ticket 1" });
    await userEvent.click(within(card(1)).getByRole("button", { name: "Correct" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Couldn't save the label", expect.anything()));
    expect(toast).not.toHaveBeenCalled();
    expect(card(1)).toBeInTheDocument();
    expect(auditCalls(fetchMock)).toHaveLength(2);
  });

  // Fails if the extractor the address names is not the one audited.
  it("audits the extractor the address names", async () => {
    window.history.replaceState(null, "", `${QUEUE}&audit_source=wiki&audit_extractor=page_refs`);
    const fetchMock = stubFetch([
      json(
        audit({ source: "wiki", extractor: "page_refs", serving: "strong", labels: 73, correct: 73, unlabelled: 0 }),
      ),
    ]);
    seed();
    render(<LinkAuditsPanel />);
    expect(await screen.findByText("Links are strong")).toBeInTheDocument();
    expect(auditCalls(fetchMock)[0]).toMatchObject({ source: "wiki", extractor: "page_refs" });
    expect(screen.getByText("Every sample you can read is labelled.")).toBeInTheDocument();
  });

  // Fails if a card of an owner changed since the draw shows text the span no longer counts,
  // or offers a label with no evidence on screen.
  it("shows no text for an owner changed since the draw, and only Skip", async () => {
    const changed = { ...sample(1), span: null, stale: true };
    stubFetch([json(audit({ samples: [changed] }))]);
    seed();
    render(<LinkAuditsPanel />);
    const first = await screen.findByRole("region", { name: "Sample from Ticket 1" });
    expect(within(first).getByText(/changed since this sample was drawn/)).toBeInTheDocument();
    expect(first.querySelector("mark")).toBeNull();
    expect(
      within(first)
        .getAllByRole("button")
        .map((b) => b.textContent),
    ).toEqual(["Skip"]);
  });

  // Fails if the tab adds a keyboard shortcut or shows a key hint: a letter typed on a
  // focused card labels nothing and skips nothing.
  it("adds no keyboard shortcut and shows no key hint", async () => {
    const fetchMock = stubFetch([json(audit({ samples: [sample(1), sample(2)] }))]);
    seed();
    const { container } = render(<LinkAuditsPanel />);
    await screen.findByRole("region", { name: "Sample from Ticket 1" });
    expect(container.querySelector("kbd")).toBeNull();
    expect(container.querySelector("[aria-keyshortcuts]")).toBeNull();
    expect(container).not.toHaveTextContent(/shortcut|press /i);
    within(card(1)).getByRole("button", { name: "Correct" }).focus();
    await userEvent.keyboard("cis");
    card(1).focus();
    await userEvent.keyboard("cis");
    expect(auditCalls(fetchMock)).toHaveLength(1);
    expect(card(1)).toBeInTheDocument();
  });

  // Fails if the tab shows no shapes while its samples load, or says there is nothing to
  // label while a draw after the last card is still under way.
  it("shows the cards' shapes while a draw is under way", async () => {
    const answers: ((r: Response) => void)[] = [];
    const later = () => new Promise<Response>((resolve) => answers.push(resolve));
    const fetchMock = stubFetch([]);
    fetchMock.mockImplementation(async (url: string) =>
      String(url).endsWith("/v1/knowledge.source.list") ? json(SOURCES) : later(),
    );
    seed();
    render(<LinkAuditsPanel />);
    await waitFor(() => expect(answers).toHaveLength(1));
    expect(screen.getByRole("status", { name: "Loading link audits" })).toBeInTheDocument();
    answers[0](json(audit({ samples: [sample(1)] })));
    await screen.findByRole("region", { name: "Sample from Ticket 1" });
    await userEvent.click(within(card(1)).getByRole("button", { name: "Correct" }));
    await waitFor(() => expect(answers).toHaveLength(2));
    answers[1](json(audit({ labels: 1, correct: 1, unlabelled: 0 })));
    // The label's answer leaves no card, and the next draw is under way.
    await waitFor(() => expect(answers).toHaveLength(3));
    expect(screen.getByRole("status", { name: "Loading samples" })).toBeInTheDocument();
    expect(screen.queryByText("Every sample you can read is labelled.")).toBeNull();
    answers[2](json(audit({ labels: 1, correct: 1, unlabelled: 0 })));
    expect(await screen.findByText("Every sample you can read is labelled.")).toBeInTheDocument();
    expect(screen.queryByRole("status", { name: "Loading samples" })).toBeNull();
  });

  // Fails if a failed draw shows no error state, leaves out its request id, or Retry does
  // not draw again.
  it("shows a failed draw with its request id and draws again on Retry", async () => {
    const failed = new Response(JSON.stringify({ detail: "boom" }), {
      status: 500,
      headers: { "X-Request-Id": "req-7" },
    });
    const fetchMock = stubFetch([failed, json(audit({ samples: [sample(1)] }))]);
    seed();
    render(<LinkAuditsPanel />);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Couldn't load link audits");
    expect(within(alert).getByText("req-7")).toBeInTheDocument();
    await userEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("region", { name: "Sample from Ticket 1" })).toBeInTheDocument();
    expect(auditCalls(fetchMock)).toHaveLength(2);
  });

  // Fails if a pick does not land in the address, or a reload of that address audits
  // another extractor.
  it("keeps a pick in the address", async () => {
    const fetchMock = stubFetch([json(audit({ samples: [sample(1)] }))]);
    seed();
    render(<LinkAuditsPanel />);
    await screen.findByRole("region", { name: "Sample from Ticket 1" });
    await userEvent.click(screen.getByLabelText("Extractor"));
    // Click UI's Select items carry no option role.
    const item = await waitFor(() => {
      const el = document.querySelector<HTMLElement>('[cui-select-item][data-value="wiki/page_refs"]');
      expect(el).not.toBeNull();
      return el as HTMLElement;
    });
    await userEvent.click(item);
    await waitFor(() => expect(auditCalls(fetchMock).at(-1)).toMatchObject({ source: "wiki", extractor: "page_refs" }));
    const address = new URLSearchParams(window.location.search);
    expect([address.get("tab"), address.get("audit_source"), address.get("audit_extractor")]).toEqual([
      "link_audits",
      "wiki",
      "page_refs",
    ]);
    cleanup();
    const reloaded = stubFetch([json(audit({ source: "wiki", extractor: "page_refs", serving: "strong" }))]);
    render(<LinkAuditsPanel />);
    expect(await screen.findByText("Links are strong")).toBeInTheDocument();
    expect(auditCalls(reloaded)).toEqual([expect.objectContaining({ source: "wiki", extractor: "page_refs" })]);
  });

  // Fails if a namespace whose sources run no extractor shows an error or a picker, or if a
  // server without the audit shows an error banner rather than saying so.
  it("says when nothing can be audited", async () => {
    const fetchMock = stubFetch([], { sources: [{ name: "wiki", extractors: [] }] });
    seed();
    render(<LinkAuditsPanel />);
    expect(await screen.findByText("No extractor needs labels.")).toBeInTheDocument();
    expect(auditCalls(fetchMock)).toEqual([]);
    cleanup();
    stubFetch([json({ detail: "Not Found" }, 404)]);
    render(<LinkAuditsPanel />);
    expect(await screen.findByText("Link audits are not available on this server yet.")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

describe("the audit's words", () => {
  // Fails if the interval or what the samples the admin can read need reads wrongly in any
  // state, or if it says the version is promoted by that many labels.
  it("names the interval and what the samples you can read would need to pass", () => {
    expect(intervalWords({ lower_bound: null, upper_bound: null })).toBe("no labels yet");
    expect(intervalWords({ lower_bound: 0.9286, upper_bound: 1 })).toBe("92.9% to 100%");
    expect(promoteWords({ serving: "strong", verdict: "passing", labels_to_promote: null })).toBeNull();
    expect(promoteWords({ serving: "lead", verdict: "undecided", labels_to_promote: 73 })).toBe(
      "73 more correct labels the samples you can read would need to pass",
    );
    expect(promoteWords({ serving: "lead", verdict: "below_floor", labels_to_promote: null })).toMatch(/new version/);
    // The admin's own labels would make the version's links strong while they serve leads.
    expect(promoteWords({ serving: "lead", verdict: "undecided", labels_to_promote: null })).toBeNull();
  });

  // Fails if a draw that answers no card calls a version with no label fully labelled.
  it("says why a draw shows no card", () => {
    expect(emptyWords({ labels: 3, unlabelled: 2 }, 2)).toBe("Every sample drawn is labelled or skipped.");
    expect(emptyWords({ labels: 3, unlabelled: 0 }, 0)).toBe("Every sample you can read is labelled.");
    expect(emptyWords({ labels: 0, unlabelled: 0 }, 0)).toBe("No link of this version can be sampled right now.");
    expect(emptyWords({ labels: 0, unlabelled: 2 }, 0)).toBe("No link of this version can be sampled right now.");
  });
});
