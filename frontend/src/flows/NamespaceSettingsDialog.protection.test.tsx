/** Protected memories in the settings dialog: what a pick of People only says before it is
 *  saved, the turn-on that waits until every server runs the release, and who cannot change
 *  the rule. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { act, cleanup, fireEvent, render, screen, within } from "../test/rtl";
import { NamespaceSettingsDialog } from "./NamespaceSettingsDialog";
import { toast, toastError } from "../components/Toast";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { NOT_SERVED } from "./namespaceSettings/tabs";
import type { MyNamespaceEntry, NamespaceInfo, ProtectedCounts, WhoAmI } from "../api";

vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));

const PROTECTED = "Protected memories";
const TURNING_ON =
  "Turning on. Agents can still change these memories until every server runs this release. Keep this page open.";
const AGENTS_CANNOT =
  "Agents cannot change, unpin or remove them. What they want to change waits in the Review queue. People edit as before.";
const COUNTS: ProtectedCounts = { pinned: 36, verified: 5 };
const PERSON: WhoAmI = {
  authenticated: true,
  subject: "me@example.com",
  org: "dev",
  roles: ["USER"],
  is_service_account: false,
};
const grant: MyNamespaceEntry = {
  namespace: "team",
  role: "admin",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
};

type Answer = [status: number, body: unknown];
const STORED: Answer = [200, { registered: true, namespace: "team", updated_at: "" }];
const ROLLING_OUT: Answer = [
  503,
  { detail: { code: "OVERLOADED", reason: "rollout_incomplete", message: "not every replica keeps the rule" } },
];
// An older server's: it stores the call without the rule.
const IGNORED: Answer = [200, { registered: true, ignored_args: ["memory_protection"] }];
const REFUSED: Answer = [403, { detail: { code: "AUTH_INSUFFICIENT", message: "only a person changes this rule" } }];

// The dialog runs on the real clients over a fake `fetch`. A register call gets the next of
// `answers`, and the rule is stored once none is left; `counted` answers the read of the counts.
// While `hangs`, a read of the namespace answers nothing until its signal ends it.
let stored: NamespaceInfo;
let answers: (Answer | (() => Promise<Answer>))[];
let counted: Promise<ProtectedCounts | null>;
let hangs: boolean;
const fetchMock = vi.fn(async (path: string, init: { body: string; signal: AbortSignal }) => {
  const answer = ([status, body]: Answer) => new Response(JSON.stringify(body), { status });
  const body = JSON.parse(init.body) as { protected_counts?: boolean; memory_protection?: string };
  if (path === "/v1/namespace.get") {
    if (hangs)
      await new Promise((_, reject) => init.signal.addEventListener("abort", () => reject(init.signal.reason)));
    const counts = body.protected_counts ? { protected_counts: await counted } : {};
    return answer([200, { found: true, ...stored, ...counts }]);
  }
  if (path === "/v1/insights.sql_access")
    return answer([404, { detail: { code: "UNKNOWN_OP", message: "no such operation" } }]);
  if (path !== "/v1/namespace.register") throw new Error(`unexpected call: ${path}`);
  const next = answers.shift();
  if (next) return answer(typeof next === "function" ? await next() : next);
  stored = { ...stored, memory_protection: body.memory_protection };
  return answer(STORED);
});
const sent = () =>
  fetchMock.mock.calls
    .filter(([path]) => path === "/v1/namespace.register")
    .map(([, init]) => JSON.parse(init.body) as Record<string, unknown>);

// The clock also runs by itself, which a click needs: a test leaves a second or more between
// a time it passes and the retry.
const pass = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));

const dialog = () => <NamespaceSettingsDialog open onOpenChange={() => undefined} org="dev" namespace="team" />;
async function open(rule = "off", whoami = PERSON, role = grant.role) {
  stored = {
    namespace: "team",
    owner_email: "owner@example.com",
    description: "",
    tags: ["traffic_class:agent"],
    active: true,
    consolidation_enabled: false,
    conflict_threshold: null,
    created_at: "",
    updated_at: "",
    memory_protection: rule,
    memory_protection_ready: true,
  };
  useStore.setState({ whoami, myNamespaces: [{ ...grant, role }] });
  render(dialog());
  await pass(0);
}

const rule = () => screen.getByLabelText(PROTECTED);
// The refusal under the control: other blocks of the dialog have alerts of their own.
const refusal = () =>
  within(document.getElementById("ns-memory-protection-hint")?.parentElement as HTMLElement).queryByRole("alert");
const box = () => screen.getByTestId("ns-memory-protection-on");
const saveButton = () => within(box()).getByRole("button", { name: "Save" });
async function pick(option: string) {
  await userEvent.click(rule());
  const options = screen.getAllByRole("dialog").at(-1) as HTMLElement;
  await userEvent.click(within(options).getByText(option));
  await pass(0);
}
async function turnOn() {
  await pick("People only");
  fireEvent.click(saveButton());
  await pass(0);
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.useFakeTimers({ shouldAdvanceTime: true });
  resetNamespaceRoleCache();
  answers = [];
  counted = Promise.resolve(COUNTS);
  hangs = false;
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  useStore.setState({ protectionTurnOns: undefined });
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("Protected memories", () => {
  it("nothing is sent before Save", async () => {
    await open();
    expect(rule()).toHaveTextContent("Off");
    await pick("People only");
    expect(box()).toHaveTextContent(
      `41 memories will be protected: 36 pinned, 5 verified by a person. ${AGENTS_CANNOT}`,
    );
    fireEvent.click(within(box()).getByRole("button", { name: "Cancel" }));
    expect(rule()).toHaveTextContent("Off");
    expect(sent()).toEqual([]);

    const lists = useStore.getState().memoriesVersion;
    await turnOn();
    // The rule alone, with the tags an older server clears when they are left out.
    expect(sent()).toEqual([
      {
        org: "dev",
        namespace: "team",
        owner_email: "owner@example.com",
        tags: ["traffic_class:agent"],
        memory_protection: "people",
        consumer: "loom-ui",
      },
    ]);
    expect(rule()).toHaveTextContent("People only");
    expect(toast).toHaveBeenCalledWith("Protected memories is on in team.", "ok");

    // The lists read their rows again, whose Protected badge the rule decides.
    expect(useStore.getState().memoriesVersion).toBe(lists + 1);
    await pick("Off");
    expect(sent()[1]).toMatchObject({ memory_protection: "off", tags: ["traffic_class:agent"] });
    expect(useStore.getState().memoriesVersion).toBe(lists + 2);
  });

  it("counting, and none to protect", async () => {
    let count: (counts: ProtectedCounts | null) => void = () => undefined;
    counted = new Promise((resolve) => (count = resolve));
    await open();
    await pick("People only");
    expect(within(box()).getByRole("status")).toHaveTextContent("Counting the memories this protects…");
    expect(saveButton()).toBeDisabled();
    count({ pinned: 0, verified: 0 });
    await pass(0);
    expect(within(box()).getByRole("status")).toHaveTextContent(
      `No memory here is pinned or verified by a person yet. Each one will be protected when it is. ${AGENTS_CANNOT}`,
    );
    expect(saveButton()).toBeEnabled();
  });

  it.each<[ProtectedCounts | null, string]>([
    [{ pinned: 1, verified: 0 }, "1 memory will be protected: 1 pinned."],
    [{ pinned: 0, verified: 2 }, "2 memories will be protected: 2 verified by a person."],
    [null, "Pinned memories and memories a person verified will be protected."],
  ])("says what %j covers", async (counts, said) => {
    counted = Promise.resolve(counts);
    await open();
    await pick("People only");
    expect(box()).toHaveTextContent(`${said} ${AGENTS_CANNOT}`);
  });

  it("503 shows Turning on", async () => {
    answers = [ROLLING_OUT, IGNORED];
    await open();
    await turnOn();
    expect(rule()).toHaveTextContent("Turning on");
    expect(rule()).toHaveAccessibleDescription(expect.stringContaining(TURNING_ON));
    expect(screen.getByText(TURNING_ON)).toHaveAttribute("role", "status");
    expect(toast).not.toHaveBeenCalled();

    await pass(25_000);
    expect(sent()).toHaveLength(1);
    await pass(5_000);
    expect(sent()).toHaveLength(2);
    expect(rule()).toHaveTextContent("Turning on");

    // The owner and the tags changed meanwhile: the next try sends what it reads.
    stored.owner_email = "next@example.com";
    stored.tags = ["traffic_class:bench"];
    const lists = useStore.getState().memoriesVersion;
    await pass(30_000);
    expect(sent()[2]).toMatchObject({
      owner_email: "next@example.com",
      tags: ["traffic_class:bench"],
      memory_protection: "people",
    });
    expect(useStore.getState().memoriesVersion).toBe(lists + 1);
    expect(rule()).toHaveTextContent("People only");
    expect(screen.queryByText(TURNING_ON)).toBeNull();
    expect(toast).toHaveBeenCalledWith("Protected memories is on in team.", "ok");
    await pass(60_000);
    expect(sent()).toHaveLength(3);
  });

  it.each<[string, boolean | undefined]>([
    ["a server says that not every one is ready", false],
    ["an older server answers the read", undefined],
  ])("sends nothing while %s", async (_, ready) => {
    answers = [ROLLING_OUT];
    await open();
    await turnOn();
    stored.memory_protection_ready = ready;
    await pass(60_000);
    expect(sent()).toHaveLength(1);
    expect(rule()).toHaveTextContent("Turning on");
    stored.memory_protection_ready = true;
    await pass(30_000);
    expect(sent()).toHaveLength(2);
    expect(rule()).toHaveTextContent("People only");
  });

  it("a stored turn-on shows before the namespace is read again", async () => {
    answers = [
      ROLLING_OUT,
      async () => {
        hangs = true;
        return STORED;
      },
    ];
    await open();
    await turnOn();
    await pass(30_000);
    expect(sent()).toHaveLength(2);
    expect(fetchMock.mock.lastCall?.[0]).toBe("/v1/namespace.get");
    expect(rule()).toHaveTextContent("People only");
  });

  it("closing the dialog keeps the retry", async () => {
    answers = [ROLLING_OUT, ROLLING_OUT];
    await open();
    await turnOn();
    cleanup();
    await pass(30_000);
    expect(sent()).toHaveLength(2);

    render(dialog());
    await pass(0);
    expect(rule()).toHaveTextContent("Turning on");
    cleanup();
    await pass(30_000);
    expect(sent()).toHaveLength(3);
    expect(toast).toHaveBeenCalledWith("Protected memories is on in team.", "ok");
  });

  it("another refusal ends it and says why", async () => {
    answers = [ROLLING_OUT, REFUSED];
    await open();
    await turnOn();
    await pass(30_000);
    expect(rule()).toHaveTextContent("Off");
    expect(refusal()).toHaveTextContent("only a person changes this rule.");
    await pass(60_000);
    expect(sent()).toHaveLength(2);

    // With the dialog closed a toast says it.
    answers = [ROLLING_OUT, REFUSED];
    await turnOn();
    cleanup();
    await pass(30_000);
    expect(toastError).toHaveBeenCalledWith("Turning on Protected memories in team failed", expect.any(Error));
  });

  it.each<[string, Answer | (() => Promise<Answer>)]>([
    ["a lost connection", () => Promise.reject(new TypeError("Failed to fetch"))],
    ["a proxy's 502", [502, "<html>Bad Gateway</html>"]],
    ["an ok answer that cannot be read", [200, undefined]],
    ["a store that did not answer", [503, { detail: { code: "BACKEND_UNAVAILABLE", retryable: false } }]],
  ])("the wait goes on after %s", async (_, lost) => {
    answers = [ROLLING_OUT, lost];
    await open();
    await turnOn();
    await pass(30_000);
    expect(sent()).toHaveLength(2);
    expect(rule()).toHaveTextContent("Turning on");
    expect(refusal()).toBeNull();
    await pass(30_000);
    expect(sent()).toHaveLength(3);
    expect(rule()).toHaveTextContent("People only");
  });

  it("the wait goes on after a read that hangs", async () => {
    // The fake clock does not drive the platform's own timeout signal.
    const timeout = vi.spyOn(AbortSignal, "timeout").mockImplementation((ms) => {
      const bound = new AbortController();
      setTimeout(() => bound.abort(new DOMException("", "TimeoutError")), ms);
      return bound.signal;
    });
    answers = [ROLLING_OUT];
    await open();
    await turnOn();
    hangs = true;
    await pass(31_000);
    hangs = false;
    await pass(28_000);
    expect(sent()).toHaveLength(1);
    // 30 s for the read to end, and 30 s to the next try.
    await pass(33_000);
    expect(sent()).toHaveLength(2);
    expect(rule()).toHaveTextContent("People only");
    timeout.mockRestore();
  });

  it("Off ends a wait that stored nothing, and sends nothing", async () => {
    // The older server would ignore the field: there is nothing to turn off, and no error.
    answers = [ROLLING_OUT, IGNORED];
    await open();
    await turnOn();
    // It also answers the reads, without the field, which locks no control of a wait.
    const locked = screen.getAllByText(NOT_SERVED).length;
    stored.memory_protection = undefined;
    cleanup();
    render(dialog());
    await pass(0);
    expect(rule()).toHaveTextContent("Turning on");
    expect(rule()).toBeEnabled();
    expect(screen.getAllByText(NOT_SERVED)).toHaveLength(locked);
    await pick("Off");
    expect(rule()).toHaveTextContent("Off");
    expect(refusal()).toBeNull();
    await pass(60_000);
    expect(sent().map((body) => body.memory_protection)).toEqual(["people"]);
  });

  it.each<[string, () => Answer | Promise<Answer>]>([
    ["stored the rule", () => STORED],
    ["was lost", () => Promise.reject(new TypeError("Failed to fetch"))],
  ])("Off waits for a try already sent, and turns the rule off when it %s", async (_, outcome) => {
    let answered: () => void = () => undefined;
    const held = new Promise<void>((resolve) => (answered = resolve));
    answers = [ROLLING_OUT, () => held.then(outcome)];
    await open();
    await turnOn();
    await pass(30_000);
    expect(sent()).toHaveLength(2);
    await pick("Off");
    await pass(5_000);
    expect(sent()).toHaveLength(2);
    answered();
    await pass(0);
    expect(sent().map((body) => body.memory_protection)).toEqual(["people", "people", "off"]);
    expect(rule()).toHaveTextContent("Off");
    await pass(60_000);
    expect(sent()).toHaveLength(3);
  });

  it.each<[string, string, WhoAmI, MyNamespaceEntry["role"], string]>([
    [
      "a token made for an agent",
      "off",
      { ...PERSON, delegated: true },
      "admin",
      "Only a person can change this. Sign in as a person.",
    ],
    [
      "a service account",
      "people",
      { ...PERSON, is_service_account: true },
      "admin",
      "Only a person can change this. Sign in as a person.",
    ],
    ["a person who is no admin", "off", PERSON, "writer", "Needs admin on team. An admin of it can grant that."],
    [
      "nobody signed in",
      "off",
      { ...PERSON, authenticated: false },
      "admin",
      "Sign-in is off on this server, so memories cannot be protected.",
    ],
    [
      "nobody signed in, over a stored rule",
      "people",
      { ...PERSON, authenticated: false },
      "admin",
      "Not in force while this server does not require sign-in.",
    ],
  ])("an agent's token sees why it cannot: %s", async (_, value, whoami, role, reason) => {
    await open(value, whoami, role);
    expect(rule()).toBeDisabled();
    expect(rule()).toHaveTextContent(value === "off" ? "Off" : "People only");
    expect(rule()).toHaveAccessibleDescription(expect.stringContaining(reason));
  });
});
