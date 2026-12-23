import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { LinkAudit, LinkAuditSample } from "../../api/linkAudits";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { intervalWords, LinkAuditsPanel, promoteWords } from "./LinkAudits";

// The Review queue's Link audits tab: which extractor it audits, what a sample's card shows,
// the label a button sends and what the header says after it, Skip, the next draw, and what
// the tab shows with no extractor and on a server without the audit. The client is the real
// one over a stubbed network, so each test reads the request as the server gets it.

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
  labels_to_pass: 73,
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
  labels_to_pass: 73,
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

  // Fails if Skip sends a label, or if the tab draws again before every card has left.
  it("skips a sample without a label and draws again when none is left", async () => {
    const fetchMock = stubFetch([json(audit({ samples: [sample(1), sample(2)] })), json(audit())]);
    seed();
    render(<LinkAuditsPanel />);
    await screen.findByRole("region", { name: "Sample from Ticket 1" });
    await userEvent.click(within(card(1)).getByRole("button", { name: "Skip" }));
    expect(auditCalls(fetchMock)).toHaveLength(1);
    await userEvent.click(within(card(2)).getByRole("button", { name: "Skip" }));
    await waitFor(() => expect(auditCalls(fetchMock)).toHaveLength(2));
    expect(auditCalls(fetchMock)[1]).toMatchObject({ action: "sample", count: 10 });
    expect(await screen.findByText("Every sample drawn is labelled or skipped.")).toBeInTheDocument();
  });

  // Fails if the extractor the address names is not the one audited.
  it("audits the extractor the address names", async () => {
    window.history.replaceState(null, "", `${QUEUE}&audit_source=wiki&audit_extractor=page_refs`);
    const fetchMock = stubFetch([
      json(audit({ source: "wiki", extractor: "page_refs", serving: "strong", unlabelled: 0 })),
    ]);
    seed();
    render(<LinkAuditsPanel />);
    expect(await screen.findByText("Links are strong")).toBeInTheDocument();
    expect(auditCalls(fetchMock)[0]).toMatchObject({ source: "wiki", extractor: "page_refs" });
    expect(screen.getByText("Every sample of this version is labelled.")).toBeInTheDocument();
  });

  // Fails if a card of an owner changed since the draw shows text the span no longer counts.
  it("shows no text for an owner changed since the draw", async () => {
    const changed = { ...sample(1), span: null, stale: true };
    stubFetch([json(audit({ samples: [changed] }))]);
    seed();
    render(<LinkAuditsPanel />);
    const first = await screen.findByRole("region", { name: "Sample from Ticket 1" });
    expect(within(first).getByText(/changed since this sample was drawn/)).toBeInTheDocument();
    expect(first.querySelector("mark")).toBeNull();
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
  // Fails if the interval or what promotes a version reads wrongly in any state.
  it("names the interval and what promotes the version", () => {
    expect(intervalWords({ lower_bound: null, upper_bound: null })).toBe("no labels yet");
    expect(intervalWords({ lower_bound: 0.9286, upper_bound: 1 })).toBe("92.9% to 100%");
    expect(promoteWords({ serving: "strong", verdict: "passing", labels_to_pass: null })).toBeNull();
    expect(promoteWords({ serving: "lead", verdict: "undecided", labels_to_pass: 73 })).toMatch(/73/);
    expect(promoteWords({ serving: "lead", verdict: "below_floor", labels_to_pass: null })).toMatch(/new version/);
    expect(promoteWords({ serving: "lead", verdict: "undecided", labels_to_pass: null })).toBeNull();
  });
});
