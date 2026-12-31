import { StrictMode } from "react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen, waitFor } from "../test/rtl";
import { axeViolations } from "../test/axe";
import * as api from "../api/connections";
import * as aliasApi from "../api/aliases";
import * as delegationApi from "../api/delegation";
import * as presenterApi from "../api/presenters";
import { confirmAction } from "../components/ConfirmDialog";
import { toast, toastError } from "../components/Toast";
import { canCallOwnConnections } from "../lib/ownConnections";
import { coveredWords } from "../lib/sourceCovering";
import { goToAliasProof } from "../lib/aliasProof";
import { ApiError } from "../lib/errors";
import { SIGN_IN_SESSION_LINES } from "../lib/errorWords";
import { NotAppliedError } from "../lib/notApplied";
import { goToConnectionConsent } from "../lib/navigation";
import { KEY_TOKEN } from "../lib/sessionKeys";
import { navigationHref, pathnameView, useStore } from "../lib/state";
import { renderAsRoles } from "../test/renderAsRoles";
import { ConnectedAccounts } from "./ConnectedAccounts";

vi.mock("../api/connections", async (original) => ({
  ...(await original<typeof import("../api/connections")>()),
  listConnections: vi.fn(),
  startConnection: vi.fn(),
  disconnectConnection: vi.fn(),
}));
const { authOff } = vi.hoisted(() => ({ authOff: { value: false } }));
vi.mock("../api", async (original) => ({
  ...(await original<typeof import("../api")>()),
  isAuthDisabled: () => authOff.value,
}));
vi.mock("../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn() }));
vi.mock("../api/aliases", async (original) => ({
  ...(await original<typeof import("../api/aliases")>()),
  listMyAliases: vi.fn(),
  aliasConfirmTicket: vi.fn(),
}));
vi.mock("../api/delegation", async (original) => ({
  ...(await original<typeof import("../api/delegation")>()),
  listDelegations: vi.fn(),
  revokeDelegation: vi.fn(),
}));
vi.mock("../api/presenters", async (original) => ({
  ...(await original<typeof import("../api/presenters")>()),
  listPresentable: vi.fn(),
  setPresenting: vi.fn(),
}));
vi.mock("../lib/navigation", () => ({ goToConnectionConsent: vi.fn() }));
vi.mock("../lib/aliasProof", () => ({ goToAliasProof: vi.fn() }));

function entries(email = "reader@example.com"): api.ConnectionEntry[] {
  return api.CONNECTION_KINDS.map((kind) => ({
    kind,
    connected: kind === "gdrive",
    // As the server answers: a usable connection is a stored one.
    stored: kind === "gdrive",
    account_email: kind === "gdrive" ? email : null,
    scopes: ["private-scope-proof"],
    connect_url: `/settings/connected-accounts?kind=${kind}`,
  }));
}

function consent(bot: string, more: Partial<delegationApi.DelegationRow> = {}): delegationApi.DelegationRow {
  return {
    consent_id: `${bot}-consent`.padEnd(32, "0"),
    bot,
    person: "reader",
    namespaces: ["support", "team-notes"],
    audiences: [],
    audience_names: [],
    granted_at: "2026-11-01T00:00:00.000Z",
    expires_at: "2027-01-30T00:00:00.000Z",
    last_used_at: "2026-12-20T09:00:00.000Z",
    renewable: false,
    ...more,
  };
}

function page(
  delegations: delegationApi.DelegationRow[],
  more: Partial<delegationApi.DelegationPage> = {},
): delegationApi.DelegationPage {
  return { org: "acme", scope: "own", delegations, next_cursor: "", last_use_unread: false, ...more };
}

function pending<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
}

/** Store the page's token with these claims: a sign-in session's token carries `sid`. */
function storeToken(claims: Record<string, unknown>) {
  localStorage.setItem(KEY_TOKEN, `h.${btoa(JSON.stringify(claims)).replace(/=+$/, "")}.s`);
}

function account(subject = "reader", org = "acme") {
  useStore.setState({
    authed: true,
    sessionExpired: false,
    identity: { org, namespace: "", agent: "loom-ui" },
    whoami: { authenticated: true, subject, org, roles: ["viewer"] },
    view: "connected-accounts",
    deniedNamespace: null,
  });
}

beforeEach(() => {
  vi.resetAllMocks();
  history.replaceState(null, "", "/settings/connected-accounts?kind=notion");
  account();
  vi.mocked(api.listConnections).mockResolvedValue({ connections: entries() });
  vi.mocked(api.startConnection).mockResolvedValue({
    authorization_url: "https://consent.example/authorize?state=consent-proof",
  });
  vi.mocked(api.disconnectConnection).mockResolvedValue({ disconnected: true });
  vi.mocked(confirmAction).mockResolvedValue(true);
  vi.mocked(aliasApi.listMyAliases).mockResolvedValue({ aliases: [] });
  vi.mocked(delegationApi.listDelegations).mockResolvedValue(page([]));
  vi.mocked(presenterApi.listPresentable).mockResolvedValue({ presentable: [], notice: "" });
});
afterEach(() => {
  cleanup();
  authOff.value = false;
  localStorage.removeItem(KEY_TOKEN);
  useStore.setState({ whoami: null, identity: null, authed: false });
});

describe("Connected accounts", () => {
  it("resolves the public deep link, drops unrelated keys, and focuses the requested provider", async () => {
    expect(pathnameView()).toBe("connected-accounts");
    history.replaceState(null, "", "/settings/connected-accounts?kind=notion&state=drop&code=drop");
    expect(navigationHref("connected-accounts")).toBe("/settings/connected-accounts?kind=notion");
    render(<ConnectedAccounts />);
    await screen.findByText("reader@example.com");
    await waitFor(() => expect(screen.getByRole("heading", { name: "Notion" })).toHaveFocus());
    expect(api.startConnection).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Back to settings" }));
    expect(useStore.getState().view).toBe("setup");
  });

  it("keeps the provider through boot while dropping unrelated query keys", async () => {
    useStore.setState({ identity: { org: "acme", namespace: "team", agent: "loom-ui" } });
    history.replaceState(
      null,
      "",
      "/settings/connected-accounts?kind=notion&from=source&state=drop&code=drop&return_url=https%3A%2F%2Felsewhere.example",
    );
    act(() => useStore.getState().bootView("connected-accounts"));
    expect(window.location.pathname + window.location.search).toBe(
      "/settings/connected-accounts?namespace=team&kind=notion",
    );
    render(<ConnectedAccounts />);
    await screen.findByText("reader@example.com");
    await waitFor(() => expect(screen.getByRole("heading", { name: "Notion" })).toHaveFocus());
    expect(api.startConnection).not.toHaveBeenCalled();
  });

  it("shows three statuses and only supplied emails, without scopes or credential controls", async () => {
    const { container } = render(<ConnectedAccounts />);
    await screen.findByText("reader@example.com");
    expect(screen.getAllByText("Connected", { exact: true })).toHaveLength(1);
    expect(screen.getAllByText("Not connected", { exact: true })).toHaveLength(2);
    expect(screen.queryByText("private-scope-proof")).toBeNull();
    expect(container.querySelector("input")).toBeNull();
    expect(api.listConnections).toHaveBeenCalledWith("acme", { signal: expect.any(AbortSignal) });
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails when the items a shared source already gives the person are not counted for the
  // provider whose sources left them, or are counted for a provider that is not connected.
  it("shows each connected provider's covered items", async () => {
    vi.mocked(api.listConnections).mockResolvedValue({
      connections: entries().map((entry) =>
        entry.kind === "gdrive" ? { ...entry, covered: 1200 } : { ...entry, covered: 7 },
      ),
    });
    render(<ConnectedAccounts />);
    await screen.findByText("reader@example.com");
    expect(screen.getByText(`Covered: ${coveredWords(1200)}`)).toBeInTheDocument();
    expect(screen.queryByText(`Covered: ${coveredWords(7)}`)).toBeNull();
  });

  it("keeps an unconfigured provider's reason keyboard reachable without starting consent", async () => {
    vi.mocked(api.listConnections).mockResolvedValue({
      connections: entries().map((entry) => (entry.kind === "notion" ? { ...entry, connect_available: false } : entry)),
    });
    const { container } = render(<ConnectedAccounts />);
    const connect = await screen.findByRole("button", { name: "Connect Notion" });
    expect(connect).toHaveAttribute("aria-disabled", "true");
    expect(connect).not.toBeDisabled();
    expect(connect).toHaveAccessibleDescription(
      "An operator must configure Notion connections before you can connect your account.",
    );
    connect.focus();
    expect(connect).toHaveFocus();
    await userEvent.keyboard("{Enter}");
    await userEvent.click(connect);
    expect(api.startConnection).not.toHaveBeenCalled();
    expect(goToConnectionConsent).not.toHaveBeenCalled();
    expect(container.querySelector("input")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("allows disconnect while reconnect needs operator configuration", async () => {
    vi.mocked(api.listConnections).mockResolvedValue({
      connections: entries().map((entry) => (entry.kind === "gdrive" ? { ...entry, connect_available: false } : entry)),
    });
    render(<ConnectedAccounts />);
    const reconnect = await screen.findByRole("button", { name: "Reconnect Google Drive" });
    expect(reconnect).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(screen.getByRole("button", { name: "Disconnect Google Drive" }));
    expect(api.disconnectConnection).toHaveBeenCalledWith("acme", "gdrive", { signal: expect.any(AbortSignal) });
    expect(api.startConnection).not.toHaveBeenCalled();
  });

  it("opens on a provider without starting consent or storing a draft", async () => {
    history.replaceState(null, "", "/settings/connected-accounts?kind=notion");
    const localBefore = JSON.stringify(localStorage);
    const sessionBefore = JSON.stringify(sessionStorage);
    render(<ConnectedAccounts />);
    await screen.findByRole("button", { name: "Connect Notion" });
    expect(api.startConnection).not.toHaveBeenCalled();
    expect(goToConnectionConsent).not.toHaveBeenCalled();
    expect(JSON.stringify(localStorage)).toBe(localBefore);
    expect(JSON.stringify(sessionStorage)).toBe(sessionBefore);
  });

  it("reads a personal viewer's connections without a namespace and refuses other known identities", () => {
    const whoami = useStore.getState().whoami;
    expect(canCallOwnConnections(whoami)).toBe(true);
    for (const identity of [
      null,
      { authenticated: false },
      { ...whoami, authenticated: true, is_service_account: true },
      { ...whoami, authenticated: true, org: "*" },
    ]) {
      expect(canCallOwnConnections(identity)).toBe(false);
    }
  });

  it("starts consent only after a click and keeps the URL out of dashboard history and storage", async () => {
    render(
      <StrictMode>
        <ConnectedAccounts />
      </StrictMode>,
    );
    await userEvent.click(await screen.findByRole("button", { name: "Connect Notion" }));
    await waitFor(() =>
      expect(goToConnectionConsent).toHaveBeenCalledWith("https://consent.example/authorize?state=consent-proof"),
    );
    const opts = vi.mocked(api.startConnection).mock.calls[0][1];
    expect(opts?.signal?.aborted).toBe(false);
    expect(location.search).toBe("?kind=notion");
    expect(JSON.stringify(localStorage)).not.toContain("consent-proof");
    expect(JSON.stringify(sessionStorage)).not.toContain("consent-proof");
    expect(screen.queryByText(/consent-proof/)).toBeNull();
  });

  it("confirms that reconnect retires the sources using the connection, then starts consent", async () => {
    render(<ConnectedAccounts />);
    await userEvent.click(await screen.findByRole("button", { name: "Reconnect Google Drive" }));
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({
        message:
          "Reconnecting replaces this connection, stops the document sources that use it and retires their imported copies. Add them again afterwards.",
        confirmLabel: "Reconnect",
      }),
    );
    expect(api.startConnection).toHaveBeenCalledWith("gdrive", { signal: expect.any(AbortSignal) });
  });

  it("confirms before replacing a stored connection the server cannot use", async () => {
    vi.mocked(api.listConnections).mockResolvedValue({
      connections: [
        {
          kind: "gdrive",
          connected: false,
          stored: true,
          account_email: null,
          scopes: [],
          connect_url: "/settings/connected-accounts?kind=gdrive",
        },
      ],
    });
    render(<ConnectedAccounts />);
    expect(await screen.findByText("Not usable")).toBeInTheDocument();
    expect(
      screen.getByText("This connection is stored but cannot be used now. Reconnect to replace it, or disconnect it."),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Reconnect Google Drive" }));
    expect(confirmAction).toHaveBeenCalledWith(expect.objectContaining({ confirmLabel: "Reconnect" }));
    // It can be removed as well as replaced.
    await userEvent.click(screen.getByRole("button", { name: "Disconnect Google Drive" }));
    expect(api.disconnectConnection).toHaveBeenCalledWith("acme", "gdrive", { signal: expect.any(AbortSignal) });
  });

  it("offers only Disconnect for a stored connection whose provider is not configured", async () => {
    vi.mocked(api.listConnections).mockResolvedValue({
      connections: [
        {
          kind: "gdrive",
          connected: false,
          stored: true,
          connect_available: false,
          account_email: null,
          scopes: [],
          connect_url: "/settings/connected-accounts?kind=gdrive",
        },
      ],
    });
    render(<ConnectedAccounts />);
    expect(
      await screen.findByText("This connection is stored but cannot be used now. You can disconnect it."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Reconnect Google Drive" })).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(screen.getByRole("button", { name: "Disconnect Google Drive" }));
    expect(api.disconnectConnection).toHaveBeenCalledWith("acme", "gdrive", { signal: expect.any(AbortSignal) });
  });

  it("starts no consent when the reconnect is not confirmed", async () => {
    vi.mocked(confirmAction).mockResolvedValue(false);
    render(<ConnectedAccounts />);
    await userEvent.click(await screen.findByRole("button", { name: "Reconnect Google Drive" }));
    expect(api.startConnection).not.toHaveBeenCalled();
  });

  it("confirms that disconnect stops owned sources, then refreshes status", async () => {
    render(<ConnectedAccounts />);
    await userEvent.click(await screen.findByRole("button", { name: "Disconnect Google Drive" }));
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({
        message: "This stops your document sources that use this connection and retires their imported copies.",
        confirmLabel: "Disconnect",
        danger: true,
      }),
    );
    expect(api.disconnectConnection).toHaveBeenCalledWith("acme", "gdrive", { signal: expect.any(AbortSignal) });
    await waitFor(() => expect(api.listConnections).toHaveBeenCalledTimes(2));
    expect(toast).toHaveBeenCalledWith("Google Drive disconnected", "ok");
  });

  it("shows a disconnected account as not connected while the list is read again", async () => {
    render(<ConnectedAccounts />);
    await screen.findByRole("button", { name: "Disconnect Google Drive" });
    vi.mocked(api.listConnections).mockReturnValueOnce(new Promise(() => {}));
    await userEvent.click(screen.getByRole("button", { name: "Disconnect Google Drive" }));
    // Google Drive joins the two providers that were never connected.
    await waitFor(() => expect(screen.getAllByText("Not connected", { exact: true })).toHaveLength(3));
    expect(screen.queryByText("Not usable")).not.toBeInTheDocument();
  });

  it("does not disconnect when confirmation is cancelled", async () => {
    vi.mocked(confirmAction).mockResolvedValue(false);
    render(<ConnectedAccounts />);
    await userEvent.click(await screen.findByRole("button", { name: "Disconnect Google Drive" }));
    expect(api.disconnectConnection).not.toHaveBeenCalled();
  });

  it("reports consent and disconnect failures through the shared error presentation", async () => {
    const failure = new Error("connection unavailable");
    vi.mocked(api.startConnection).mockRejectedValueOnce(failure);
    vi.mocked(api.disconnectConnection).mockRejectedValueOnce(failure);
    render(<ConnectedAccounts />);
    await userEvent.click(await screen.findByRole("button", { name: "Connect Notion" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Couldn't connect account", failure));
    await userEvent.click(screen.getByRole("button", { name: "Disconnect Google Drive" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Disconnect failed", failure));
    expect(screen.getByText("reader@example.com")).toBeInTheDocument();
    expect(goToConnectionConsent).not.toHaveBeenCalled();
  });

  it("keeps pending and failed reads distinct from disconnected accounts and supports Retry", async () => {
    const load = pending<{ connections: api.ConnectionEntry[] }>();
    vi.mocked(api.listConnections).mockReturnValueOnce(load.promise);
    render(<ConnectedAccounts />);
    expect(screen.queryByText("Not connected")).toBeNull();
    await act(async () => load.reject(new Error("read failed")));
    expect(await screen.findByText("Couldn't load connected accounts")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("reader@example.com")).toBeInTheDocument();
  });

  // Fails if a page holding a token with no sign-in session reads the refusal as a role it
  // lacks, or is sent to single sign-on where a password sign-in gives a session too.
  it("tells a page whose token is no sign-in session to sign in again, not that a role is missing", async () => {
    vi.mocked(api.listConnections).mockRejectedValue(
      new ApiError({
        status: 403,
        code: "AUTH_INSUFFICIENT",
        message: "connected accounts need your own sign-in session",
        detail: { reason: "sign_in_session_required", category: "auth", retryable: false },
      }),
    );
    window.__LOOM_SSO = true;
    try {
      const { container } = render(<ConnectedAccounts />);
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent("Couldn't load connected accounts");
      expect(alert).toHaveTextContent(
        "Connected accounts need your own sign-in session, which this page's token is not. Sign out, then sign in again.",
      );
      expect(alert).not.toHaveTextContent(/role|single sign-on/i);
      expect(await axeViolations(container)).toEqual([]);
    } finally {
      delete window.__LOOM_SSO;
    }
  });

  // Fails if the page sends a read the server refuses for every token without a sign-in
  // session (a minted token, one opened from a link, a password token issued without a
  // session), or says so only after the refusal.
  it("a token with no sign-in session reads no connection, bot or alias list and says to sign out and sign in again", async () => {
    storeToken({ sub: "reader", org: "acme", roles: ["writer"] });
    useStore.setState({ whoami: { authenticated: true, subject: "reader", org: "acme", roles: ["writer"] } });
    const { container } = render(<ConnectedAccounts />);
    expect(screen.getByText(SIGN_IN_SESSION_LINES.signIn)).toHaveAttribute("role", "status");
    await act(async () => {});
    expect(api.listConnections).not.toHaveBeenCalled();
    expect(delegationApi.listDelegations).not.toHaveBeenCalled();
    // The alias list answers such a token empty, which would say the person has none.
    expect(aliasApi.listMyAliases).not.toHaveBeenCalled();
    expect(screen.queryByRole("region", { name: "Your email aliases" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Bots that read as you" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Refresh" })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Connect/ })).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("reads the list once, with the org, for a sign-in session's token", async () => {
    storeToken({ sub: "reader", org: "acme", roles: ["viewer"], sid: "s1" });
    render(<ConnectedAccounts />);
    await screen.findByText("reader@example.com");
    expect(api.listConnections).toHaveBeenCalledTimes(1);
    expect(api.listConnections).toHaveBeenCalledWith("acme", { signal: expect.any(AbortSignal) });
  });

  it("keeps keyboard focus on Refresh and ignores another press while its read is pending", async () => {
    const user = userEvent.setup();
    render(<ConnectedAccounts />);
    await screen.findByText("reader@example.com");
    const load = pending<{ connections: api.ConnectionEntry[] }>();
    vi.mocked(api.listConnections).mockReturnValueOnce(load.promise);
    const refresh = screen.getByRole("button", { name: "Refresh" });
    screen.getByRole("button", { name: "Back to settings" }).focus();
    await user.tab();
    expect(refresh).toHaveFocus();
    await user.keyboard("{Enter}");
    await waitFor(() => expect(refresh).toHaveAttribute("aria-busy", "true"));
    expect(refresh).not.toBeDisabled();
    expect(refresh).toHaveFocus();
    expect(screen.getByText("reader@example.com")).toBeInTheDocument();
    await user.keyboard("{Enter}");
    expect(api.listConnections).toHaveBeenCalledTimes(2);
    await act(async () => load.resolve({ connections: entries("refreshed@example.com") }));
    expect(await screen.findByText("refreshed@example.com")).toBeInTheDocument();
    expect(refresh).not.toHaveAttribute("aria-busy");
    expect(refresh).not.toBeDisabled();
    expect(refresh).toHaveFocus();
  });

  it.each(["person", "organization"])("clears displayed and late data on a change of %s", async (change) => {
    render(<ConnectedAccounts />);
    await screen.findByText("reader@example.com");
    const old = pending<{ connections: api.ConnectionEntry[] }>();
    vi.mocked(api.listConnections).mockReturnValueOnce(old.promise);
    await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
    const oldSignal = vi.mocked(api.listConnections).mock.calls.at(-1)?.[1]?.signal;
    const next = pending<{ connections: api.ConnectionEntry[] }>();
    vi.mocked(api.listConnections).mockReturnValueOnce(next.promise);
    act(() => account(change === "person" ? "next-reader" : "reader", change === "organization" ? "next-org" : "acme"));
    expect(screen.queryByText("reader@example.com")).toBeNull();
    expect(oldSignal?.aborted).toBe(true);
    await act(async () => old.resolve({ connections: entries("old-private@example.com") }));
    expect(screen.queryByText("old-private@example.com")).toBeNull();
    await act(async () => next.resolve({ connections: entries("next@example.com") }));
    expect(await screen.findByText("next@example.com")).toBeInTheDocument();
  });

  it("drops late consent navigation and aborts the action after an owner change", async () => {
    const consent = pending<{ authorization_url: string }>();
    vi.mocked(api.startConnection).mockReturnValueOnce(consent.promise);
    render(<ConnectedAccounts />);
    await userEvent.click(await screen.findByRole("button", { name: "Connect Linear" }));
    const signal = vi.mocked(api.startConnection).mock.calls[0][1]?.signal;
    act(() => account("next-reader"));
    expect(signal?.aborted).toBe(true);
    await act(async () => consent.resolve({ authorization_url: "https://consent.example/private" }));
    expect(goToConnectionConsent).not.toHaveBeenCalled();
  });

  it("does not send an old owner's disconnect after confirmation", async () => {
    const confirm = pending<boolean>();
    vi.mocked(confirmAction).mockReturnValueOnce(confirm.promise);
    render(<ConnectedAccounts />);
    await userEvent.click(await screen.findByRole("button", { name: "Disconnect Google Drive" }));
    act(() => account("next-reader"));
    await act(async () => confirm.resolve(true));
    expect(api.disconnectConnection).not.toHaveBeenCalled();
    expect(toastError).not.toHaveBeenCalled();
  });

  it("does not show a previous owner's late action failure", async () => {
    const stop = pending<{ disconnected: boolean }>();
    vi.mocked(api.disconnectConnection).mockReturnValueOnce(stop.promise);
    render(<ConnectedAccounts />);
    await userEvent.click(await screen.findByRole("button", { name: "Disconnect Google Drive" }));
    act(() => account("next-reader"));
    await act(async () => stop.reject(new Error("old owner's failure")));
    expect(toastError).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
  });

  // The server refuses a connection without a signed-in person: with auth off the page
  // says sign-in is off and how to turn it on, and asks nothing.
  it("makes no connection request with auth off, and says connected accounts need sign-in", () => {
    authOff.value = true;
    useStore.setState({
      whoami: { authenticated: true, subject: "you", org: "acme", roles: ["PLATFORM_ADMIN"], namespaces: ["local"] },
    });
    expect(canCallOwnConnections(useStore.getState().whoami)).toBe(false);
    render(<ConnectedAccounts />);
    expect(screen.getByRole("status")).toHaveTextContent(
      "Sign-in is off on this server. Connected accounts need a sign-in, and a password sign-in is enough: an operator sets LOOM_AUTH_REQUIRED=true, with LOOM_IDENTITY_PROVIDER unset or not single-user.",
    );
    expect(api.listConnections).not.toHaveBeenCalled();
    // Boot forgets a stored token with auth off, so none counts here either.
    localStorage.setItem("loom_token_v1", "leftover.token.sig");
    try {
      expect(canCallOwnConnections(useStore.getState().whoami)).toBe(false);
    } finally {
      localStorage.removeItem("loom_token_v1");
    }
  });

  it("makes no connection request for a service account", () => {
    const whoami = useStore.getState().whoami;
    useStore.setState({ whoami: { ...whoami, authenticated: true, is_service_account: true } });
    render(<ConnectedAccounts />);
    expect(screen.getByRole("status")).toHaveTextContent("Sign in with a personal account");
    expect(api.listConnections).not.toHaveBeenCalled();
  });

  it("shows no previous account data or actions after session expiry", async () => {
    render(<ConnectedAccounts />);
    await screen.findByText("reader@example.com");
    act(() => useStore.setState({ sessionExpired: true }));
    expect(screen.queryByText("reader@example.com")).toBeNull();
    expect(screen.queryByRole("button", { name: "Disconnect Google Drive" })).toBeNull();
  });
});

describe("A provider's refusal of the consent", () => {
  const leave = (refusal: unknown) => {
    document.cookie = `loom_connection_refusal=${encodeURIComponent(JSON.stringify(refusal))}; Path=/settings/connected-accounts`;
  };
  beforeEach(() => history.replaceState(null, "", "/settings/connected-accounts?kind=notion"));
  afterEach(() => {
    document.cookie = "loom_connection_refusal=; Max-Age=0; Path=/settings/connected-accounts";
  });

  // Fails when the reason the callback left is not on its provider's row, with the code and
  // the hint, when it shows on another row, when it is read as markup, when the heading that
  // takes the focus does not read it and its hint, when it is also an alert that the focus
  // move cuts off, or when it outlives the page load (its cookie kept).
  it("says on the provider's row why it refused, once, as plain text", async () => {
    leave({ kind: "notion", error: "access_denied", description: "<b>Denied</b> by <script>x()</script>" });
    const { container } = render(<ConnectedAccounts />);
    const words = "Notion refused the connection: <b>Denied</b> by <script>x()</script> (access_denied)";
    const line = await screen.findByText(words);
    const heading = screen.getByRole("heading", { name: "Notion" });
    expect(line.closest("li")).toContainElement(heading);
    expect(heading).toHaveFocus();
    expect(heading).toHaveAccessibleDescription(
      `${words} You, an admin or the provider may have declined the request.`,
    );
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByRole("heading", { name: "Google Drive" })).not.toHaveAttribute("aria-describedby");
    expect(container.querySelector("script, b")).toBeNull();
    expect(screen.getAllByText(/refused the connection/)).toHaveLength(1);
    expect(document.cookie).not.toContain("loom_connection_refusal");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("names a workspace admin for an app it does not allow, and the code alone without a description", async () => {
    leave({ kind: "gdrive", error: "unauthorized_client", description: "" });
    render(<ConnectedAccounts />);
    await screen.findByText("Google Drive refused the connection: unauthorized_client");
    expect(
      screen.getByText(
        "A workspace admin may need to allow this app, or an operator may need to check its OAuth application.",
      ),
    ).toBeInTheDocument();
    // A refused reconnect: the stored connection still reads as connected, and the refusal stays.
    await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(api.listConnections).toHaveBeenCalledTimes(2));
    expect(screen.getByText("Google Drive refused the connection: unauthorized_client")).toBeInTheDocument();
  });

  // Fails when a provider that failed to finish the sign-in reads as having refused it.
  it.each([
    ["server_error", "", "Notion could not finish the sign-in: server_error"],
    [
      "temporarily_unavailable",
      "Down for maintenance",
      "Notion could not finish the sign-in: Down for maintenance (temporarily_unavailable)",
    ],
  ])("says the provider could not finish the sign-in on %s", async (error, description, words) => {
    leave({ kind: "notion", error, description });
    render(<ConnectedAccounts />);
    await screen.findByText(words);
    expect(screen.getByRole("heading", { name: "Notion" })).toHaveAccessibleDescription(`${words} Try again later.`);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByText(/refused/)).toBeNull();
  });

  // Fails when the list drawn again by Retry after a failed Refresh announces the line as an
  // alert, or loses it from the heading's description.
  it("keeps the line on the heading's description, not an alert, after Retry", async () => {
    leave({ kind: "linear", error: "other", description: "Blocked by policy" });
    render(<ConnectedAccounts />);
    const words = "Linear refused the connection: Blocked by policy";
    await screen.findByText(words);
    vi.mocked(api.listConnections).mockRejectedValueOnce(new Error("read failed"));
    await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(await screen.findByText("Couldn't load connected accounts")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await screen.findByText(words);
    expect(screen.getByRole("heading", { name: "Linear" })).toHaveAccessibleDescription(words);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // Fails when the refusal shows again on a later visit in the same page load.
  it("shows the refusal on the visit it returned to, not on a later one", async () => {
    leave({ kind: "notion", error: "access_denied", description: "" });
    render(<ConnectedAccounts />);
    await screen.findByText("Notion refused the connection: access_denied");
    cleanup();
    render(<ConnectedAccounts />);
    await screen.findByText("reader@example.com");
    expect(screen.queryByText(/refused the connection/)).toBeNull();
  });

  // Fails when another person's list, mounted in place of the one that showed the refusal
  // in the same render, shows it too.
  it("shows no refusal on another person's list mounted in its place", async () => {
    leave({ kind: "notion", error: "access_denied", description: "" });
    render(<ConnectedAccounts />);
    await screen.findByText("Notion refused the connection: access_denied");
    act(() => account("another-reader"));
    await waitFor(() => expect(api.listConnections).toHaveBeenCalledTimes(2));
    await screen.findByText("reader@example.com");
    expect(screen.queryByText(/refused the connection/)).toBeNull();
  });

  // Fails when a strict-mode replay of the mount loses the line it read once.
  it("keeps the line through a strict-mode replay of the mount", async () => {
    leave({ kind: "notion", error: "access_denied", description: "" });
    render(
      <StrictMode>
        <ConnectedAccounts />
      </StrictMode>,
    );
    await screen.findByText("Notion refused the connection: access_denied");
  });

  // Fails when the refusal stays beside a row a later read finds connected since.
  it("ends the refusal when a later read finds that provider connected", async () => {
    leave({ kind: "notion", error: "access_denied", description: "" });
    render(<ConnectedAccounts />);
    await screen.findByText("Notion refused the connection: access_denied");
    vi.mocked(api.listConnections).mockResolvedValue({
      connections: entries().map((entry) =>
        entry.kind === "notion" ? { ...entry, connected: true, stored: true } : entry,
      ),
    });
    await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(screen.queryByText(/refused the connection/)).toBeNull());
  });

  // Fails when a code outside the registry is shown as if the provider named it.
  it("shows the description of a code outside the registry without a code or hint", async () => {
    leave({ kind: "linear", error: "other", description: "Blocked by policy" });
    render(<ConnectedAccounts />);
    await screen.findByText("Linear refused the connection: Blocked by policy");
    cleanup();
    leave({ kind: "linear", error: "other", description: "" });
    render(<ConnectedAccounts />);
    await screen.findByText("Linear refused the connection.");
  });

  // Fails when a cookie the server could not have set (another kind, an unbounded or
  // non-text description, a code that is no word) puts text on a row.
  it.each([
    "not json",
    encodeURIComponent(JSON.stringify({ kind: "elsewhere", error: "access_denied", description: "x" })),
    encodeURIComponent(JSON.stringify({ kind: "notion", error: "access denied!", description: "x" })),
    encodeURIComponent(JSON.stringify({ kind: "notion", error: "access_denied", description: "x".repeat(201) })),
    encodeURIComponent(JSON.stringify({ kind: "notion", error: "access_denied", description: 7 })),
  ])("shows nothing for a malformed refusal %#", async (value) => {
    document.cookie = `loom_connection_refusal=${value}; Path=/settings/connected-accounts`;
    render(<ConnectedAccounts />);
    await screen.findByText("reader@example.com");
    expect(screen.queryByText(/refused the connection/)).toBeNull();
    expect(document.cookie).not.toContain("loom_connection_refusal");
  });

  it("drops the refusal when the person connects that provider again", async () => {
    leave({ kind: "notion", error: "access_denied", description: "" });
    render(<ConnectedAccounts />);
    await screen.findByText("Notion refused the connection: access_denied");
    await userEvent.click(screen.getByRole("button", { name: "Connect Notion" }));
    await waitFor(() => expect(goToConnectionConsent).toHaveBeenCalled());
    expect(screen.queryByText(/refused the connection/)).toBeNull();
  });
});

describe("Your email aliases", () => {
  const pendingAlias: aliasApi.PersonAlias = {
    alias_id: "a1",
    address: "reader@acme.example.com",
    state: "pending",
    origin: "admin",
    proved_at: null,
  };

  // Every signed-in person opens the page: a viewer with no admin claim confirms their own.
  it("shows a viewer their pending alias, and Confirm posts its ticket to the proof page", async () => {
    vi.mocked(aliasApi.listMyAliases).mockResolvedValue({ aliases: [pendingAlias] });
    vi.mocked(aliasApi.aliasConfirmTicket).mockResolvedValue({ ticket: "sealed-ticket", expires_in_s: 120 });
    useStore.setState({ identity: { org: "dev", namespace: "", agent: "loom-ui" } });
    await renderAsRoles(
      () => <ConnectedAccounts />,
      ["viewer"],
      async (_role, view) => {
        const section = await view.findByRole("region", { name: "Your email aliases" });
        expect(section).toHaveTextContent("reader@acme.example.com");
        expect(section).toHaveTextContent("entered by an admin");
        expect(section).toHaveTextContent("Sign in with this address as its own account");
        await userEvent.click(view.getByRole("button", { name: "Confirm reader@acme.example.com" }));
        await waitFor(() => expect(goToAliasProof).toHaveBeenCalledWith("sealed-ticket"));
        expect(aliasApi.aliasConfirmTicket).toHaveBeenCalledWith("dev", "a1");
      },
    );
  });

  it("offers no Confirm on a confirmed alias, and says where a directory alias came from", async () => {
    vi.mocked(aliasApi.listMyAliases).mockResolvedValue({
      aliases: [{ ...pendingAlias, state: "verified", origin: "directory", proved_at: "2026-01-01T00:00:00" }],
    });
    render(<ConnectedAccounts />);
    const section = await screen.findByRole("region", { name: "Your email aliases" });
    await waitFor(() => expect(section).toHaveTextContent("Confirmed"));
    expect(section).toHaveTextContent("from your directory");
    expect(screen.queryByRole("button", { name: /^Confirm / })).toBeNull();
  });

  it("shows no aliases and no error when a replica a release behind serves no alias list", async () => {
    vi.mocked(aliasApi.listMyAliases).mockRejectedValue(new ApiError({ status: 404 }));
    render(<ConnectedAccounts />);
    const section = await screen.findByRole("region", { name: "Your email aliases" });
    await waitFor(() => expect(section).toHaveTextContent("You have no email aliases."));
    expect(screen.queryByText(/Couldn't load email aliases/)).toBeNull();
  });

  it("keeps the alias waiting and says so when the ticket cannot be had", async () => {
    vi.mocked(aliasApi.listMyAliases).mockResolvedValue({ aliases: [pendingAlias] });
    vi.mocked(aliasApi.aliasConfirmTicket).mockRejectedValue(new Error("rollout_incomplete"));
    render(<ConnectedAccounts />);
    await userEvent.click(await screen.findByRole("button", { name: "Confirm reader@acme.example.com" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Couldn't start the confirmation", expect.any(Error)));
    expect(goToAliasProof).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Confirm reader@acme.example.com" })).toBeEnabled();
  });
});

describe("Bots that read as you", () => {
  const section = () => screen.findByRole("region", { name: "Bots that read as you" });

  it("says no bot reads as you when the person approved none", async () => {
    const { container } = render(<ConnectedAccounts />);
    await waitFor(async () => expect(await section()).toHaveTextContent("No bot reads as you."));
    expect(await section()).toHaveTextContent("A bot asks first, on an authorization page.");
    expect(delegationApi.listDelegations).toHaveBeenCalledWith(
      { org: "acme", scope: "own" },
      { signal: expect.any(AbortSignal) },
    );
    expect(await axeViolations(container)).toEqual([]);
  });

  it("shows a failed read with its request id", async () => {
    vi.mocked(delegationApi.listDelegations).mockRejectedValue(
      new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "upstream down", requestId: "req-31" }),
    );
    render(<ConnectedAccounts />);
    await waitFor(async () => expect(await section()).toHaveTextContent("Couldn't load bots"));
    expect(await section()).toHaveTextContent("req-31");
  });

  it("lists each bot's namespaces, end and last use", async () => {
    vi.mocked(delegationApi.listDelegations).mockResolvedValue(
      page([
        consent("triage-bot"),
        consent("notes-bot", {
          namespaces: ["support"],
          audiences: ["everyone", "group:g1"],
          audience_names: ["everyone in the org", "group Support"],
          last_used_at: null,
          renewable: true,
        }),
      ]),
    );
    const { container } = render(<ConnectedAccounts />);
    const rows = await screen.findAllByRole("button", { name: /^Revoke / });
    expect(rows).toHaveLength(2);
    const text = (await section()).textContent ?? "";
    expect(text).toContain("Reads support, team-notes");
    expect(text).toContain("Reads support");
    expect(text).toContain("Reads what you can read, within the bot's own access");
    expect(text).toContain("Reads for you only what everyone in the org or group Support may also read");
    expect(text).not.toContain("group:g1");
    expect(text).toContain("last used Dec 20, 2026");
    expect(text).toContain("not in 30 days");
    expect(text).toContain("Expires Jan 30, 2027; the bot asks you again before then");
    expect(text).not.toContain("delegation.");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("says the last use is unknown on every row of a page that could not read it", async () => {
    vi.mocked(delegationApi.listDelegations).mockResolvedValue(
      page([consent("triage-bot"), consent("notes-bot", { last_used_at: null })], { last_use_unread: true }),
    );
    render(<ConnectedAccounts />);
    await screen.findByRole("button", { name: "Revoke triage-bot" });
    expect(screen.getAllByText("last use unknown")).toHaveLength(2);
  });

  it("shows more with the answer's cursor and appends that page until none follows", async () => {
    vi.mocked(delegationApi.listDelegations)
      .mockResolvedValueOnce(page([consent("a-bot")], { next_cursor: "cursor-2" }))
      .mockResolvedValueOnce(page([consent("b-bot")]));
    render(<ConnectedAccounts />);
    await userEvent.click(await screen.findByRole("button", { name: "Show more" }));
    await screen.findByRole("button", { name: "Revoke b-bot" });
    expect(screen.getByRole("button", { name: "Revoke a-bot" })).toBeInTheDocument();
    expect(delegationApi.listDelegations).toHaveBeenLastCalledWith(
      { org: "acme", scope: "own", cursor: "cursor-2" },
      { signal: expect.any(AbortSignal) },
    );
    expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
  });

  it("revokes after the confirmation, says when it takes effect and reads the list again", async () => {
    vi.mocked(delegationApi.listDelegations)
      .mockResolvedValueOnce(page([consent("triage-bot")]))
      .mockResolvedValueOnce(page([]));
    vi.mocked(delegationApi.revokeDelegation).mockResolvedValue({
      consent_id: consent("triage-bot").consent_id,
      revoked: true,
      effective_within_s: 30,
    });
    render(<ConnectedAccounts />);
    await userEvent.click(await screen.findByRole("button", { name: "Revoke triage-bot" }));
    expect(confirmAction).toHaveBeenCalledWith({
      title: "Stop triage-bot reading as you?",
      message: "Its next request with this consent is refused.",
      confirmLabel: "Revoke",
      danger: true,
    });
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "triage-bot no longer reads as you; its next request is refused within 30 seconds",
        "ok",
      ),
    );
    expect(delegationApi.revokeDelegation).toHaveBeenCalledWith(
      { org: "acme", consentId: consent("triage-bot").consent_id },
      { signal: expect.any(AbortSignal) },
    );
    await waitFor(async () => expect(await section()).toHaveTextContent("No bot reads as you."));
    expect(screen.queryByRole("button", { name: "Revoke triage-bot" })).toBeNull();
  });

  it("says a bot was already stopped, and revokes nothing when the confirmation is cancelled", async () => {
    vi.mocked(delegationApi.listDelegations).mockResolvedValue(page([consent("triage-bot")]));
    vi.mocked(delegationApi.revokeDelegation).mockResolvedValue({
      consent_id: consent("triage-bot").consent_id,
      revoked: false,
      effective_within_s: 30,
    });
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    render(<ConnectedAccounts />);
    const revoke = await screen.findByRole("button", { name: "Revoke triage-bot" });
    await userEvent.click(revoke);
    expect(delegationApi.revokeDelegation).not.toHaveBeenCalled();
    await userEvent.click(revoke);
    await waitFor(() => expect(toast).toHaveBeenCalledWith("triage-bot was already stopped", "ok"));
  });

  const grouped = (bot: string, more: Partial<delegationApi.DelegationRow> = {}) =>
    consent(bot, { kind: "admin_group", group: "support-team", last_used_at: null, ...more });

  it("lists a group consent that holds the person with Opt out, and an opt-out alone", async () => {
    vi.mocked(delegationApi.listDelegations).mockResolvedValue(
      page([consent("triage-bot"), grouped("desk-bot"), grouped("notes-bot", { opted_out: true })]),
    );
    const { container } = render(<ConnectedAccounts />);
    await screen.findByRole("button", { name: "Opt out of desk-bot" });
    const text = (await section()).textContent ?? "";
    expect(text).toContain("desk-bot reads as you through your group support-team, until Jan 30, 2027");
    expect(text).toContain("You opted out of notes-bot reading as you through a group");
    expect(screen.queryByRole("button", { name: "Opt out of notes-bot" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Revoke desk-bot" })).toBeNull();
    expect(screen.getByRole("button", { name: "Revoke triage-bot" })).toBeInTheDocument();
    expect(text).not.toContain("delegation.");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("shows an opt-out once for a bot whose consents for two groups hold the person", async () => {
    vi.mocked(delegationApi.listDelegations).mockResolvedValue(
      page([
        grouped("notes-bot", { opted_out: true }),
        grouped("notes-bot", { opted_out: true, consent_id: "f".repeat(32), group: "sales" }),
        grouped("desk-bot"),
        grouped("desk-bot", { consent_id: "e".repeat(32), group: "sales" }),
      ]),
    );
    render(<ConnectedAccounts />);
    await screen.findAllByRole("button", { name: "Opt out of desk-bot" });
    const text = (await section()).textContent ?? "";
    expect(text.split("You opted out of notes-bot reading as you through a group")).toHaveLength(2);
    // Before the opt-out, each group the bot reads through has its own row.
    expect(screen.getAllByRole("button", { name: "Opt out of desk-bot" })).toHaveLength(2);
  });

  it("opts out after the confirmation and says when it takes effect", async () => {
    vi.mocked(delegationApi.listDelegations)
      .mockResolvedValueOnce(page([grouped("desk-bot")]))
      .mockResolvedValueOnce(page([grouped("desk-bot", { opted_out: true })]));
    vi.mocked(delegationApi.revokeDelegation).mockResolvedValue({
      consent_id: grouped("desk-bot").consent_id,
      revoked: false,
      opted_out: true,
      effective_within_s: 30,
    });
    render(<ConnectedAccounts />);
    await userEvent.click(await screen.findByRole("button", { name: "Opt out of desk-bot" }));
    expect(confirmAction).toHaveBeenCalledWith({
      title: "Opt out of desk-bot?",
      message: "It will stop reading as you through any group. To let it read as you again, approve it when it asks.",
      confirmLabel: "Opt out",
      danger: true,
    });
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "desk-bot no longer reads as you through a group; its next request is refused within 30 seconds",
        "ok",
      ),
    );
    await waitFor(async () =>
      expect(await section()).toHaveTextContent("You opted out of desk-bot reading as you through a group"),
    );
  });

  it("lists nothing for a service account", () => {
    useStore.setState({
      whoami: { authenticated: true, subject: "sa:ci", org: "acme", roles: ["viewer"], is_service_account: true },
    });
    render(<ConnectedAccounts />);
    expect(screen.queryByRole("region", { name: "Bots that read as you" })).toBeNull();
    expect(delegationApi.listDelegations).not.toHaveBeenCalled();
  });
});

describe("Present to", () => {
  const NOTICE = "Loom lists the items your account can open in this source with your account.";
  const wiki = (more: Partial<presenterApi.PresentableSource> = {}): presenterApi.PresentableSource => ({
    id: "5d1b7c1e-8f0a-4d63-9a51-0d1f2b3c4d5e",
    name: "team-wiki",
    kind: "notion",
    namespace: "support",
    presenter_state: "",
    notice_version: 1,
    ...more,
  });
  const section = () => screen.findByRole("region", { name: "Present to" });
  // The person's connections, with the page store's connected or not and, when it is, the
  // items their own sources of it left covered (a number once they keep copies of it).
  const withNotion = (connected: boolean, covered: number | null = null): api.ConnectionEntry[] =>
    entries().map((entry) =>
      entry.kind === "notion" ? { ...entry, connected, stored: connected, covered, connect_available: true } : entry,
    );
  const presented = {
    source_id: "5d1b7c1e-8f0a-4d63-9a51-0d1f2b3c4d5e",
    namespace: "support",
    presenter_state: "presenting" as const,
    notice_version: 1,
    consented_at: "2026-12-20T09:00:00.000Z",
    changed: true,
  };

  beforeEach(() => {
    useStore.setState({ identity: { org: "acme", namespace: "support", agent: "loom-ui" } });
    vi.mocked(api.listConnections).mockResolvedValue({ connections: withNotion(true) });
    sessionStorage.clear();
  });
  afterEach(() => sessionStorage.clear());

  it("presents after the notice is confirmed, under the version the list named", async () => {
    vi.mocked(presenterApi.listPresentable)
      .mockResolvedValueOnce({ presentable: [wiki()], notice: NOTICE })
      .mockResolvedValueOnce({ presentable: [wiki({ presenter_state: "presenting" })], notice: NOTICE });
    vi.mocked(presenterApi.setPresenting).mockResolvedValue({
      source_id: wiki().id,
      namespace: "support",
      presenter_state: "presenting",
      notice_version: 1,
      consented_at: "2026-12-20T09:00:00.000Z",
      changed: true,
    });
    const { container } = render(<ConnectedAccounts />);
    expect(await section()).toHaveTextContent("Not presenting");
    expect(presenterApi.listPresentable).toHaveBeenCalledWith("acme", "support", { signal: expect.any(AbortSignal) });
    expect(await axeViolations(container)).toEqual([]);
    await userEvent.click(await screen.findByRole("button", { name: "Present to team-wiki" }));
    expect(confirmAction).toHaveBeenCalledWith({
      title: "Present your account to team-wiki?",
      message: NOTICE,
      confirmLabel: "Present",
    });
    expect(presenterApi.setPresenting).toHaveBeenCalledWith("acme", wiki().id, true, 1, {
      signal: expect.any(AbortSignal),
      singlePresenterOptIn: false,
    });
    await waitFor(() => expect(toast).toHaveBeenCalledWith("You present to team-wiki", "ok"));
    await screen.findByRole("button", { name: "Stop presenting to team-wiki" });
  });

  it("sends the opt-in to storing the items only the person can see once they tick it", async () => {
    vi.mocked(presenterApi.listPresentable).mockResolvedValue({ presentable: [wiki()], notice: NOTICE });
    vi.mocked(presenterApi.setPresenting).mockResolvedValue(presented);
    render(<ConnectedAccounts />);
    await userEvent.click(
      await screen.findByRole("checkbox", {
        name: "Store the items of team-wiki that no other presenter lists",
      }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Present to team-wiki" }));
    await waitFor(() =>
      expect(presenterApi.setPresenting).toHaveBeenCalledWith("acme", wiki().id, true, 1, {
        signal: expect.any(AbortSignal),
        singlePresenterOptIn: true,
      }),
    );
    cleanup();
    // A source that does not offer the opt-in shows none.
    vi.mocked(presenterApi.listPresentable).mockResolvedValue({
      presentable: [wiki({ single_presenter_offered: false })],
      notice: NOTICE,
    });
    render(<ConnectedAccounts />);
    await screen.findByRole("button", { name: "Present to team-wiki" });
    expect(screen.queryByRole("checkbox", { name: /no other presenter lists/ })).toBeNull();
  });

  it("tells a person who keeps their own copies of the kind that presenting to a source of their workspace stops that", async () => {
    vi.mocked(presenterApi.listPresentable).mockResolvedValue({ presentable: [wiki()], notice: NOTICE });
    vi.mocked(api.listConnections).mockResolvedValue({ connections: withNotion(true, 0) });
    render(<ConnectedAccounts />);
    expect(await section()).toHaveTextContent(
      "Present to team-wiki to stop keeping your own copy, if it reads the workspace your account is connected to",
    );
    cleanup();
    // Not once they present, nor for a person who keeps no copy of the kind.
    vi.mocked(presenterApi.listPresentable).mockResolvedValue({
      presentable: [wiki({ presenter_state: "presenting" })],
      notice: NOTICE,
    });
    render(<ConnectedAccounts />);
    await screen.findByRole("button", { name: "Stop presenting to team-wiki" });
    expect(await section()).not.toHaveTextContent("stop keeping your own copy");
    cleanup();
    vi.mocked(presenterApi.listPresentable).mockResolvedValue({ presentable: [wiki()], notice: NOTICE });
    vi.mocked(api.listConnections).mockResolvedValue({ connections: withNotion(true) });
    render(<ConnectedAccounts />);
    await screen.findByRole("button", { name: "Present to team-wiki" });
    expect(await section()).not.toHaveTextContent("stop keeping your own copy");
  });

  it("connects then presents in one flow, sending the present the person confirmed on their return", async () => {
    vi.mocked(presenterApi.listPresentable).mockResolvedValue({ presentable: [wiki()], notice: NOTICE });
    vi.mocked(api.listConnections).mockResolvedValue({ connections: withNotion(false) });
    vi.mocked(presenterApi.setPresenting).mockResolvedValue(presented);
    render(<ConnectedAccounts />);
    await userEvent.click(
      await screen.findByRole("checkbox", {
        name: "Store the items of team-wiki that no other presenter lists",
      }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Connect and present to team-wiki" }));
    expect(confirmAction).toHaveBeenCalledWith({
      title: "Connect Notion and present to team-wiki?",
      message: NOTICE,
      confirmLabel: "Connect and present",
    });
    await waitFor(() =>
      expect(goToConnectionConsent).toHaveBeenCalledWith("https://consent.example/authorize?state=consent-proof"),
    );
    expect(api.startConnection).toHaveBeenCalledWith("notion", { signal: expect.any(AbortSignal) });
    expect(presenterApi.setPresenting).not.toHaveBeenCalled();
    cleanup();
    // The consent brings the person back with the account connected: the present is sent once.
    vi.mocked(api.listConnections).mockResolvedValue({ connections: withNotion(true) });
    render(<ConnectedAccounts />);
    await waitFor(() =>
      expect(presenterApi.setPresenting).toHaveBeenCalledWith("acme", wiki().id, true, 1, {
        signal: expect.any(AbortSignal),
        singlePresenterOptIn: true,
      }),
    );
    await waitFor(() => expect(toast).toHaveBeenCalledWith("You present to team-wiki", "ok"));
    cleanup();
    render(<ConnectedAccounts />);
    await screen.findByRole("button", { name: "Present to team-wiki" });
    expect(presenterApi.setPresenting).toHaveBeenCalledTimes(1);
  });

  it("presents nothing on return under a changed notice, without the account, or for another person", async () => {
    vi.mocked(presenterApi.listPresentable).mockResolvedValue({ presentable: [wiki()], notice: NOTICE });
    vi.mocked(api.listConnections).mockResolvedValue({ connections: withNotion(false) });
    const connectThenLeave = async () => {
      render(<ConnectedAccounts />);
      await userEvent.click(await screen.findByRole("button", { name: "Connect and present to team-wiki" }));
      await waitFor(() => expect(goToConnectionConsent).toHaveBeenCalled());
      cleanup();
    };
    await connectThenLeave();
    vi.mocked(presenterApi.listPresentable).mockResolvedValue({
      presentable: [wiki({ notice_version: 2 })],
      notice: NOTICE,
    });
    vi.mocked(api.listConnections).mockResolvedValue({ connections: withNotion(true) });
    render(<ConnectedAccounts />);
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("The notice for team-wiki changed: read it and present again", "error"),
    );
    cleanup();
    vi.mocked(presenterApi.listPresentable).mockResolvedValue({ presentable: [wiki()], notice: NOTICE });
    vi.mocked(api.listConnections).mockResolvedValue({ connections: withNotion(false) });
    await connectThenLeave();
    render(<ConnectedAccounts />);
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("Your account is not connected, so you do not present to team-wiki", "error"),
    );
    cleanup();
    await connectThenLeave();
    account("someone-else");
    useStore.setState({ identity: { org: "acme", namespace: "support", agent: "loom-ui" } });
    vi.mocked(api.listConnections).mockResolvedValue({ connections: withNotion(true) });
    render(<ConnectedAccounts />);
    await screen.findByRole("button", { name: "Present to team-wiki" });
    expect(presenterApi.setPresenting).not.toHaveBeenCalled();
  });

  it("says so on return when the source the person chose is no longer listed", async () => {
    vi.mocked(presenterApi.listPresentable).mockResolvedValue({ presentable: [wiki()], notice: NOTICE });
    vi.mocked(api.listConnections).mockResolvedValue({ connections: withNotion(false) });
    render(<ConnectedAccounts />);
    await userEvent.click(await screen.findByRole("button", { name: "Connect and present to team-wiki" }));
    await waitFor(() => expect(goToConnectionConsent).toHaveBeenCalled());
    cleanup();
    vi.mocked(presenterApi.listPresentable).mockResolvedValue({
      presentable: [wiki({ id: "0b6c2f6e-1d4a-4f7b-8c3e-2a9d5e7f1b40", name: "design-docs" })],
      notice: NOTICE,
    });
    vi.mocked(api.listConnections).mockResolvedValue({ connections: withNotion(true) });
    render(<ConnectedAccounts />);
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("team-wiki is no longer listed here, so you do not present to it", "error"),
    );
    expect(presenterApi.setPresenting).not.toHaveBeenCalled();
  });

  it("keeps the present when the connections do not read on return, and sends it once they do", async () => {
    vi.mocked(presenterApi.listPresentable).mockResolvedValue({ presentable: [wiki()], notice: NOTICE });
    vi.mocked(api.listConnections).mockResolvedValue({ connections: withNotion(false) });
    vi.mocked(presenterApi.setPresenting).mockResolvedValue(presented);
    render(<ConnectedAccounts />);
    await userEvent.click(await screen.findByRole("button", { name: "Connect and present to team-wiki" }));
    await waitFor(() => expect(goToConnectionConsent).toHaveBeenCalled());
    cleanup();
    // A failed read is no answer about the account: nothing is said of it, and nothing sent.
    vi.mocked(api.listConnections)
      .mockRejectedValueOnce(new Error("read failed"))
      .mockResolvedValue({ connections: withNotion(true) });
    render(<ConnectedAccounts />);
    expect(await screen.findByText("Couldn't load connected accounts")).toBeInTheDocument();
    await screen.findByRole("button", { name: "Present to team-wiki" });
    expect(toast).not.toHaveBeenCalledWith(
      "Your account is not connected, so you do not present to team-wiki",
      "error",
    );
    expect(presenterApi.setPresenting).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() =>
      expect(presenterApi.setPresenting).toHaveBeenCalledWith("acme", wiki().id, true, 1, {
        signal: expect.any(AbortSignal),
        singlePresenterOptIn: false,
      }),
    );
    await waitFor(() => expect(toast).toHaveBeenCalledWith("You present to team-wiki", "ok"));
  });

  // Fails if the page offers a present the server refuses to every token without a
  // sign-in session.
  it("offers no Present to a token with no sign-in session", async () => {
    storeToken({ sub: "reader", org: "acme", roles: ["viewer"] });
    vi.mocked(presenterApi.listPresentable).mockResolvedValue({ presentable: [wiki()], notice: NOTICE });
    render(<ConnectedAccounts />);
    expect(screen.getByText(SIGN_IN_SESSION_LINES.signIn)).toHaveAttribute("role", "status");
    await act(async () => {});
    expect(screen.queryByRole("region", { name: "Present to" })).toBeNull();
    expect(screen.queryByRole("button", { name: /team-wiki/ })).toBeNull();
    expect(presenterApi.listPresentable).not.toHaveBeenCalled();
    expect(aliasApi.listMyAliases).not.toHaveBeenCalled();
    expect(screen.queryByRole("region", { name: "Your email aliases" })).toBeNull();
  });

  it("reads the person's connections once for the page", async () => {
    vi.mocked(presenterApi.listPresentable).mockResolvedValue({ presentable: [wiki()], notice: NOTICE });
    render(<ConnectedAccounts />);
    await screen.findByRole("button", { name: "Present to team-wiki" });
    expect(api.listConnections).toHaveBeenCalledTimes(1);
  });

  it("stops without presenting again, and sends nothing when the stop is cancelled", async () => {
    vi.mocked(presenterApi.listPresentable).mockResolvedValue({
      presentable: [wiki({ presenter_state: "waiting" })],
      notice: NOTICE,
    });
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    render(<ConnectedAccounts />);
    expect(await section()).toHaveTextContent("Presented, waiting to be listed");
    const stop = await screen.findByRole("button", { name: "Stop presenting to team-wiki" });
    await userEvent.click(stop);
    expect(presenterApi.setPresenting).not.toHaveBeenCalled();
    await userEvent.click(stop);
    await waitFor(() =>
      expect(presenterApi.setPresenting).toHaveBeenCalledWith("acme", wiki().id, false, 1, {
        signal: expect.any(AbortSignal),
      }),
    );
  });

  it("shows a presenter's first listing, then when their last listing started and what was stored or held back", async () => {
    vi.mocked(presenterApi.listPresentable).mockResolvedValue({
      presentable: [
        wiki({ presenter_state: "presenting", first_listing_state: "in_progress" }),
        wiki({
          id: "6e2c8d2f-9a1b-4e74-8b62-1e2f3a4b5c6d",
          name: "eng-wiki",
          presenter_state: "presenting",
          first_listing_state: "complete",
          readable_from: "2026-12-20T08:00:00Z",
          readable_count: 120,
          held_back_count: 3,
        }),
        wiki({
          id: "8a4e0f41-bc3d-4096-8d84-30415c6d7e8f",
          name: "hr-wiki",
          presenter_state: "presenting",
          first_listing_state: "complete",
          readable_from: "2026-12-21T09:30:00Z",
          readable_count: 40,
          held_back_count: 2,
          single_presenter_offered: false,
        }),
        wiki({ id: "7f3d9e30-ab2c-4f85-9c73-2f304b5c6d7e", name: "ops-wiki", presenter_state: "waiting" }),
      ],
      notice: NOTICE,
    });
    render(<ConnectedAccounts />);
    const shown = await section();
    expect(shown).toHaveTextContent("Listing your account for the first time");
    expect(shown).toHaveTextContent(
      "Listed Dec 20, 08:00 UTC · 120 stored · 3 held back: no other presenter lists them, and you did not opt in to storing them",
    );
    expect(shown).toHaveTextContent(
      "Listed Dec 21, 09:30 UTC · 40 stored · 2 held back: no other presenter lists them, and this source stores none of those",
    );
    expect(shown).not.toHaveTextContent("readable");
    expect(shown).toHaveTextContent("Presented, waiting to be listed");
  });

  it("shows no section when no observed source is listed, or the server ignores presentable", async () => {
    render(<ConnectedAccounts />);
    await waitFor(() => expect(presenterApi.listPresentable).toHaveBeenCalled());
    expect(screen.queryByRole("region", { name: "Present to" })).toBeNull();
    cleanup();
    vi.mocked(presenterApi.listPresentable).mockRejectedValue(
      new NotAppliedError("knowledge.source.list", ["presentable"]),
    );
    render(<ConnectedAccounts />);
    await waitFor(() => expect(presenterApi.listPresentable).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole("region", { name: "Present to" })).toBeNull();
    expect(toastError).not.toHaveBeenCalled();
  });

  it("reports a refused present and reads the list again", async () => {
    vi.mocked(presenterApi.listPresentable).mockResolvedValue({ presentable: [wiki()], notice: NOTICE });
    const refused = new ApiError({ status: 409, code: "PRECONDITION_FAILED", message: "the notice changed" });
    vi.mocked(presenterApi.setPresenting).mockRejectedValue(refused);
    render(<ConnectedAccounts />);
    await userEvent.click(await screen.findByRole("button", { name: "Present to team-wiki" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Couldn't present", refused));
    await waitFor(() => expect(presenterApi.listPresentable).toHaveBeenCalledTimes(2));
  });
});
