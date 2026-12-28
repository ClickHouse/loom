/**
 * Teams and the whole workspace on a tracker add: the choice is offered with a shared
 * credential, takes team keys and the data sets to read, and offers customer requests only
 * once `namespace.get` answers the place restricted. Such a source chooses who reads its
 * private teams, members of each one only where the list offers it, and every reader of the
 * namespace only with the attestation ticked; and whether an archived issue is kept.
 */
import { cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getNamespace } from "../api";
import { addKnowledgeSource, parseKnowledgeSourceLinks } from "../api/knowledgeSources";
import { DEFAULT_EVENT_FIELDS, EVENT_FIELDS } from "../lib/discussion";
import {
  ARCHIVED_WORDS,
  customerRequestsForm,
  emptySourceForm,
  PRIVATE_TEAMS_ATTESTATION,
  PRIVATE_TEAMS_WORDS,
  sourceAddBody,
  type SourceForm,
} from "../lib/knowledgeSources";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { AddSourceDialog, requestsUnread, requestsWait } from "./KnowledgeSourceDialog";
import { ROUTE_CUSTOMER_REQUESTS } from "./sourceKinds/linear";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  getNamespace: vi.fn(),
}));
vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  addKnowledgeSource: vi.fn(),
  parseKnowledgeSourceLinks: vi.fn(),
}));
vi.mock("../lib/sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/sharedReads")>()),
  sharedCodeRepos: vi.fn(async () => []),
}));

const NS = { org: "acme", namespace: "research" };

beforeEach(() => {
  vi.resetAllMocks();
  useStore.setState({
    authed: true,
    sessionExpired: false,
    identity: { ...NS, agent: "loom-ui" },
    whoami: { authenticated: true, subject: "ada", org: "acme", roles: ["admin"], namespaces: ["*"], reads_org: true },
  });
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null });
});

function classified(classification: "standard" | "restricted") {
  vi.mocked(getNamespace).mockResolvedValue({ namespace: NS.namespace, classification } as Awaited<
    ReturnType<typeof getNamespace>
  >);
}

function open(linearPrivateTeamMembers = false) {
  const view = render(
    <AddSourceDialog
      open
      onOpenChange={() => {}}
      {...NS}
      label="Research"
      noun="namespace"
      onAdded={vi.fn()}
      linearPrivateTeamMembers={linearPrivateTeamMembers}
    />,
  );
  fireEvent.click(screen.getByRole("radio", { name: "Linear" }));
  fireEvent.click(screen.getByRole("radio", { name: "Shared credential" }));
  return view;
}

/** A tracker add of team ENG with a key, ready to check. */
function teams(linearPrivateTeamMembers = false) {
  const view = open(linearPrivateTeamMembers);
  fireEvent.click(screen.getByRole("radio", { name: "Teams" }));
  fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "tracker" } });
  fireEvent.change(screen.getByRole("textbox", { name: /^Teams/ }), { target: { value: "ENG" } });
  fireEvent.change(screen.getByLabelText(/^Read-only API key/), { target: { value: "lin_api_example_key" } });
  return view;
}

/** The `kind_options` the `n`th add call sends. */
function sentOptions(n: number): unknown {
  const call = vi.mocked(addKnowledgeSource).mock.calls[n];
  if (!call) throw new Error(`no add call ${n}`);
  const body = sourceAddBody(call[0].org, call[0].namespace, call[1] as SourceForm, call[2]);
  return "kind_options" in body ? body.kind_options : undefined;
}

async function check(n: number) {
  fireEvent.click(screen.getByRole("button", { name: "Check" }));
  await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(n));
}

describe("teams on a tracker add", () => {
  it("takes team keys and the data sets, with customer requests left out of a standard place", async () => {
    classified("standard");
    const { container } = open();
    fireEvent.click(screen.getByRole("radio", { name: "Teams" }));
    expect(screen.queryByRole("radio", { name: "Paste links" })).toBeNull();
    expect(screen.getByRole("textbox", { name: /^Teams/ })).toBeTruthy();
    expect(screen.getByRole("checkbox", { name: "Issues and their comments" })).toBeTruthy();
    await waitFor(() => expect(getNamespace).toHaveBeenCalled());
    expect(screen.queryByRole("checkbox", { name: "Customer requests" })).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("offers customer requests on a restricted place", async () => {
    classified("restricted");
    open();
    fireEvent.click(screen.getByRole("radio", { name: "Whole workspace" }));
    expect(screen.queryByRole("textbox", { name: /^Teams/ })).toBeNull();
    expect(await screen.findByRole("checkbox", { name: "Customer requests" })).toBeTruthy();
  });

  it("reads projects as before", () => {
    classified("restricted");
    open();
    expect(screen.getByRole("radio", { name: "Paste links" })).toBeTruthy();
    expect(getNamespace).not.toHaveBeenCalled();
  });
});

describe("customer requests routed to a second source", () => {
  // Fails when a standard place offers no way to the customer requests it does not read,
  // or the second add's form reads more than them, or loses the first form's teams and key.
  it("routes customer requests from a standard place with the teams and key, and nothing else", async () => {
    classified("standard");
    const route = vi.fn();
    render(
      <AddSourceDialog
        open
        onOpenChange={() => {}}
        {...NS}
        label="Research"
        noun="namespace"
        onAdded={vi.fn()}
        onRouteCustomerRequests={route}
      />,
    );
    fireEvent.click(screen.getByRole("radio", { name: "Linear" }));
    fireEvent.click(screen.getByRole("radio", { name: "Shared credential" }));
    fireEvent.click(screen.getByRole("radio", { name: "Teams" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "tracker" } });
    fireEvent.change(screen.getByRole("textbox", { name: /^Teams/ }), { target: { value: "ENG" } });
    fireEvent.change(screen.getByLabelText(/^Read-only API key/), { target: { value: "lin_api_example_key" } });
    await waitFor(() => expect(getNamespace).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: ROUTE_CUSTOMER_REQUESTS }));
    expect(route).toHaveBeenCalledWith(
      expect.objectContaining({
        kind: "linear",
        name: "tracker-requests",
        linearScope: "teams",
        teams: "ENG",
        credential: "lin_api_example_key",
        linearInclude: ["customer_requests"],
      }),
    );
  });

  // Fails when a routed form sends customer requests before the place is read as
  // restricted, or drops them once it is.
  it("checks a routed form only once the place is read as restricted, with customer requests ticked", async () => {
    let answer: (v: Awaited<ReturnType<typeof getNamespace>>) => void = () => {};
    vi.mocked(getNamespace).mockReturnValue(new Promise((resolve) => (answer = resolve)));
    vi.mocked(addKnowledgeSource).mockRejectedValue(new Error("not answered here"));
    const seed = customerRequestsForm({
      ...emptySourceForm(),
      kind: "linear",
      name: "tracker",
      linearScope: "workspace",
      credential: "lin_api_example_key",
    });
    render(
      <AddSourceDialog
        open
        onOpenChange={() => {}}
        {...NS}
        label="Research"
        noun="collection"
        onAdded={vi.fn()}
        seed={seed}
      />,
    );
    expect(screen.getByText(requestsWait("collection"))).toBeTruthy();
    expect(screen.getByRole("button", { name: "Check" })).toBeDisabled();
    answer({ namespace: NS.namespace, classification: "restricted" } as Awaited<ReturnType<typeof getNamespace>>);
    expect(await screen.findByRole("checkbox", { name: "Customer requests" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Issues and their comments" })).not.toBeChecked();
    expect(screen.queryByText(requestsWait("collection"))).toBeNull();
    await check(1);
    expect(vi.mocked(addKnowledgeSource).mock.calls[0]?.[1]).toMatchObject({ linearInclude: ["customer_requests"] });
  });

  // Fails when a failed read of the place leaves a routed form waiting with no way on, or
  // still says the read is out.
  it("says a routed form's place could not be read, and Retry reads it again", async () => {
    vi.mocked(getNamespace).mockRejectedValueOnce(new Error("Lost connection to Loom."));
    classified("restricted");
    vi.mocked(addKnowledgeSource).mockRejectedValue(new Error("not answered here"));
    const seed = customerRequestsForm({
      ...emptySourceForm(),
      kind: "linear",
      name: "tracker",
      linearScope: "workspace",
      credential: "lin_api_example_key",
    });
    render(
      <AddSourceDialog
        open
        onOpenChange={() => {}}
        {...NS}
        label="Research"
        noun="collection"
        onAdded={vi.fn()}
        seed={seed}
      />,
    );
    expect(await screen.findByText(`${requestsUnread("collection")} Lost connection to Loom.`)).toBeTruthy();
    expect(screen.queryByText(requestsWait("collection"))).toBeNull();
    expect(screen.getByRole("button", { name: "Check" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("checkbox", { name: "Customer requests" })).toBeChecked();
    expect(getNamespace).toHaveBeenCalledTimes(2);
    expect(screen.queryByText(/could not be read/)).toBeNull();
    await check(1);
  });
});

describe("private teams on a tracker add", () => {
  beforeEach(() => {
    classified("standard");
    vi.mocked(addKnowledgeSource).mockRejectedValue(new Error("stop"));
  });

  it("leaves private teams out by default and hides members access where the list does not offer it", async () => {
    const { container } = teams(false);
    expect(screen.getByRole("radio", { name: PRIVATE_TEAMS_WORDS.leaveOut })).toBeChecked();
    expect(screen.queryByRole("radio", { name: PRIVATE_TEAMS_WORDS.members })).toBeNull();
    expect(screen.getByRole("radio", { name: PRIVATE_TEAMS_WORDS.namespace })).toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: PRIVATE_TEAMS_ATTESTATION })).toBeNull();
    await check(1);
    expect(sentOptions(0)).toBeUndefined();
    // The form opened on a connected account's links: teams are items, with no links to read.
    expect(parseKnowledgeSourceLinks).not.toHaveBeenCalled();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("offers members access where the list does and sends it with the check", async () => {
    const { container } = teams(true);
    fireEvent.click(screen.getByRole("radio", { name: PRIVATE_TEAMS_WORDS.members }));
    expect(screen.queryByRole("checkbox", { name: PRIVATE_TEAMS_ATTESTATION })).toBeNull();
    await check(1);
    expect(sentOptions(0)).toEqual({ private_teams: { access: "members" } });
    expect(await axeViolations(container)).toEqual([]);
  });

  it("checks namespace access only once the attestation is ticked, and sends it", async () => {
    const { container } = teams(false);
    fireEvent.click(screen.getByRole("radio", { name: PRIVATE_TEAMS_WORDS.namespace }));
    const attest = screen.getByRole("checkbox", { name: PRIVATE_TEAMS_ATTESTATION });
    expect(attest).not.toBeChecked();
    expect(screen.getByRole("button", { name: "Check" })).toBeDisabled();
    expect(screen.getByText("Tick the statement under Private teams, or choose another option.")).toBeInTheDocument();
    fireEvent.click(attest);
    await check(1);
    expect(sentOptions(0)).toEqual({ private_teams: { access: "namespace" }, private_teams_attested: true });
    expect(await axeViolations(container)).toEqual([]);
    // Another choice takes the statement back: it is given again for namespace access.
    fireEvent.click(screen.getByRole("radio", { name: PRIVATE_TEAMS_WORDS.leaveOut }));
    fireEvent.click(screen.getByRole("radio", { name: PRIVATE_TEAMS_WORDS.namespace }));
    expect(screen.getByRole("checkbox", { name: PRIVATE_TEAMS_ATTESTATION })).not.toBeChecked();
  });

  it("offers no private teams choice to a source of projects", () => {
    open(true);
    expect(screen.queryByRole("radio", { name: PRIVATE_TEAMS_WORDS.leaveOut })).toBeNull();
    expect(screen.queryByRole("radio", { name: ARCHIVED_WORDS.keep })).toBeNull();
  });
});

describe("archived issues on a tracker add", () => {
  it("keeps archived issues by default, sending nothing, and sends retire when chosen", async () => {
    classified("standard");
    vi.mocked(addKnowledgeSource).mockRejectedValue(new Error("stop"));
    const { container } = teams();
    expect(screen.getByRole("radio", { name: ARCHIVED_WORDS.keep })).toBeChecked();
    await check(1);
    expect(sentOptions(0)).toBeUndefined();
    fireEvent.click(screen.getByRole("radio", { name: ARCHIVED_WORDS.retire }));
    await check(2);
    expect(sentOptions(1)).toEqual({ archived: "retire" });
    expect(await axeViolations(container)).toEqual([]);
  });
});

describe("the history fields of a tracker add", () => {
  it("ticks the kind's default and sends the fields only once they change", async () => {
    classified("standard");
    vi.mocked(addKnowledgeSource).mockRejectedValue(new Error("stop"));
    const { container } = teams();
    const group = screen.getByRole("group", { name: "History fields" });
    const boxes = Array.from(group.querySelectorAll("button[role=checkbox]"));
    expect(boxes.map((b) => b.getAttribute("aria-checked"))).toEqual(
      EVENT_FIELDS.linear.map((f) => String((DEFAULT_EVENT_FIELDS.linear as readonly string[]).includes(f))),
    );
    await check(1);
    expect(sentOptions(0)).toBeUndefined();
    fireEvent.click(screen.getByRole("checkbox", { name: "Priority" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "Status" }));
    await check(2);
    expect(sentOptions(1)).toEqual({ issue_event_fields: ["assignee", "priority"] });
    expect(await axeViolations(container)).toEqual([]);
  });

  it("offers no history fields to a source of projects", () => {
    open();
    expect(screen.queryByRole("group", { name: "History fields" })).toBeNull();
  });
});

describe("an app's client credentials on a tracker add", () => {
  it("offers the app's client id and secret in place of the API key", async () => {
    classified("standard");
    const { container } = open();
    expect(screen.getByLabelText(/^Read-only API key/)).toBeTruthy();
    fireEvent.click(screen.getByRole("radio", { name: "App client credentials" }));
    expect(screen.queryByLabelText(/^Read-only API key/)).toBeNull();
    expect(screen.getByRole("textbox", { name: "Client ID" })).toBeTruthy();
    expect(screen.getByLabelText(/^Client secret/)).toBeTruthy();
    expect(await axeViolations(container)).toEqual([]);
  });
});
