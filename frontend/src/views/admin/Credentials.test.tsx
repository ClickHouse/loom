import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { WhoAmI } from "../../api";
import { listCredentials, type CredentialEntry, type CredentialsList } from "../../api/credentials";
import { ApiError } from "../../lib/errors";
import { cleanup, render, screen, waitFor } from "../../test/rtl";
import { Credentials, NOT_SERVED } from "./Credentials";

vi.mock("../../api/credentials", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/credentials")>()),
  listCredentials: vi.fn(),
}));

const list = vi.mocked(listCredentials);
const NOTE = "Uses are shown only within your view; a credential shown with no use may be used outside it.";

const who = (roles: string[]): WhoAmI =>
  ({ authenticated: true, subject: "op@example.com", org: "acme", roles, namespaces: [] }) as unknown as WhoAmI;

const row = (id: string): CredentialEntry => ({
  credential_id: id,
  kind: "connected_account",
  org: "acme",
  owner_scope: "org",
  namespace: "",
  holder: null,
  owner: "ana@example.com",
  held_by: "loom",
  reference: null,
  feed: null,
  scope: [],
  proof: "",
  verified_at: null,
  sealed_at: "2026-01-01T00:00:00Z",
  age_days: 2,
  overdue: false,
  root: "sealing",
  uses: [],
  uses_total: 0,
});

const answer = (rows: CredentialEntry[], over: Partial<CredentialsList> = {}): CredentialsList => ({
  credentials: rows,
  next_cursor: null,
  max_age_days: 0,
  uses_note: NOTE,
  as_of: "2026-01-03T00:00:00Z",
  ...over,
});

afterEach(() => {
  cleanup();
  list.mockReset();
});

describe("Users → Credentials", () => {
  // Fails when the line on uses is not the answer's, or the rows do not render.
  it("prints the answer's line on uses above its rows", async () => {
    list.mockResolvedValue(answer([row("a")]));
    render(<Credentials org="acme" whoami={who(["org_admin"])} />);
    expect(await screen.findByText(NOTE)).toBeInTheDocument();
    expect(screen.getByText("ana@example.com")).toBeInTheDocument();
    expect(list.mock.calls[0][1]).toEqual({ scope: "org", kinds: [], overdue_only: false, limit: 100 });
  });

  // Fails when an org admin is offered the deployment, or a platform admin's choice is not sent.
  it("offers the deployment to a platform admin alone", async () => {
    list.mockResolvedValue(answer([row("a")]));
    render(<Credentials org="acme" whoami={who(["org_admin"])} />);
    await screen.findByText(NOTE);
    expect(screen.queryByRole("button", { name: "Deployment" })).toBeNull();
    cleanup();
    list.mockClear();
    render(<Credentials org="acme" whoami={who(["org_admin", "platform_admin"])} />);
    await screen.findByText(NOTE);
    await userEvent.click(screen.getByRole("button", { name: "Deployment" }));
    await waitFor(() => expect(list).toHaveBeenCalledTimes(2));
    expect(list.mock.calls[1][1]).toMatchObject({ scope: "deployment" });
  });

  // Fails when a platform admin with no admin role first reads the org's list, which
  // credentials.list refuses it (the operations role counts at no tenant check).
  it("lists the deployment alone to a platform admin with no admin role", async () => {
    list.mockResolvedValue(answer([row("a")]));
    render(<Credentials org="acme" whoami={who(["writer", "platform_admin"])} />);
    await screen.findByText(NOTE);
    expect(list).toHaveBeenCalledTimes(1);
    expect(list.mock.calls[0][1]).toMatchObject({ scope: "deployment" });
    expect(screen.queryByRole("button", { name: "This org" })).toBeNull();
  });

  // Fails when a platform admin in an org it opened reads that org's list, which
  // credentials.list refuses a token of another org, whatever it holds in its own.
  it("lists the deployment alone to a platform admin in an org it opened", async () => {
    list.mockResolvedValue(answer([row("a")]));
    const opened = { ...who(["org_admin", "platform_admin"]), org: "ops" };
    render(<Credentials org="acme" whoami={opened} />);
    await screen.findByText(NOTE);
    expect(list.mock.calls.map((c) => c[1]?.scope)).toEqual(["deployment"]);
    expect(screen.queryByRole("button", { name: "This org" })).toBeNull();
  });

  // Fails when the kind filter is not sent, or reads anything but page one.
  it("sends the kind filter", async () => {
    list.mockResolvedValue(answer([row("a")], { next_cursor: "next-1" }));
    render(<Credentials org="acme" whoami={who(["org_admin"])} />);
    await screen.findByText(NOTE);
    await userEvent.click(screen.getByLabelText("Kind"));
    await userEvent.click(await screen.findByText("Repository"));
    await waitFor(() => expect(list).toHaveBeenCalledTimes(2));
    expect(list.mock.calls[1][1]).toEqual({ scope: "org", kinds: ["repository"], overdue_only: false, limit: 100 });
  });

  // Fails when the audit key, a stored deployment credential, cannot be filtered on.
  it("offers the audit key among the kinds", async () => {
    list.mockResolvedValue(answer([row("a")]));
    render(<Credentials org="acme" whoami={who(["org_admin"])} />);
    await screen.findByText(NOTE);
    await userEvent.click(screen.getByLabelText("Kind"));
    expect(await screen.findByText("Repository")).toBeInTheDocument();
    expect(screen.getByText("Audit key")).toBeInTheDocument();
  });

  // Fails when Overdue only leaves the screen, and the focus, during its own read.
  it("keeps Overdue only on screen while its read is in flight", async () => {
    list.mockResolvedValueOnce(answer([row("a")], { max_age_days: 30 }));
    list.mockReturnValueOnce(new Promise(() => {}));
    render(<Credentials org="acme" whoami={who(["org_admin"])} />);
    await userEvent.click(await screen.findByRole("checkbox", { name: "Overdue only" }));
    await waitFor(() => expect(list).toHaveBeenCalledTimes(2));
    expect(screen.getByRole("checkbox", { name: "Overdue only" })).toBeChecked();
  });

  // Fails when Overdue only shows with no age limit, or is not sent as one call.
  it("sends Overdue only once the answer has an age limit", async () => {
    list.mockResolvedValueOnce(answer([row("a")]));
    const first = render(<Credentials org="acme" whoami={who(["org_admin"])} />);
    await screen.findByText(NOTE);
    expect(screen.queryByRole("checkbox", { name: "Overdue only" })).toBeNull();
    first.unmount();
    list.mockResolvedValue(answer([row("a")], { max_age_days: 30 }));
    render(<Credentials org="acme" whoami={who(["org_admin"])} />);
    await userEvent.click(await screen.findByRole("checkbox", { name: "Overdue only" }));
    await waitFor(() => expect(list.mock.calls.at(-1)?.[1]).toMatchObject({ overdue_only: true }));
  });

  // Fails when the age limit goes while Overdue only is ticked and its filter stays on,
  // hidden, leaving an empty list.
  it("clears Overdue only once the age limit goes", async () => {
    list.mockResolvedValueOnce(answer([row("a")], { max_age_days: 30 }));
    list.mockResolvedValueOnce(answer([]));
    list.mockResolvedValue(answer([row("a")]));
    render(<Credentials org="acme" whoami={who(["org_admin"])} />);
    await userEvent.click(await screen.findByRole("checkbox", { name: "Overdue only" }));
    await waitFor(() => expect(list).toHaveBeenCalledTimes(3));
    expect(list.mock.calls[1][1]).toMatchObject({ overdue_only: true });
    expect(list.mock.calls[2][1]).toMatchObject({ overdue_only: false });
    expect(await screen.findByText("ana@example.com")).toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: "Overdue only" })).toBeNull();
  });

  // Fails when Load more drops the cursor or replaces the rows it adds to.
  it("loads the next page on its cursor", async () => {
    list.mockResolvedValueOnce(answer([row("a")], { next_cursor: "next-1" }));
    list.mockResolvedValueOnce(answer([{ ...row("b"), owner: "bo@example.com" }]));
    render(<Credentials org="acme" whoami={who(["org_admin"])} />);
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
    expect(await screen.findByText("bo@example.com")).toBeInTheDocument();
    expect(screen.getByText("ana@example.com")).toBeInTheDocument();
    expect(list.mock.calls[1][1]).toMatchObject({ cursor: "next-1" });
  });

  // Fails when a page of the old filter lands on the new filter's rows, even when both
  // reads' first pages end on the same row and so carry the same cursor.
  it("adds a late page only to the read it was asked in", async () => {
    let release: (v: CredentialsList) => void = () => {};
    list.mockResolvedValueOnce(answer([row("a")], { next_cursor: "next-1" }));
    list.mockReturnValueOnce(new Promise((resolve) => (release = resolve)));
    const repository = { ...row("r"), kind: "repository" as const, owner: "ro@example.com" };
    list.mockResolvedValueOnce(answer([repository], { next_cursor: "next-1" }));
    render(<Credentials org="acme" whoami={who(["org_admin"])} />);
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
    await userEvent.click(screen.getByLabelText("Kind"));
    await userEvent.click(await screen.findByText("Repository"));
    expect(await screen.findByText("ro@example.com")).toBeInTheDocument();
    release(answer([{ ...row("b"), owner: "bo@example.com" }]));
    await waitFor(() => expect(list).toHaveBeenCalledTimes(3));
    await new Promise((r) => setTimeout(r, 0));
    expect(screen.queryByText("bo@example.com")).toBeNull();
    expect(screen.getByText("ro@example.com")).toBeInTheDocument();
  });

  // Fails when a holder does not link to the page that manages it.
  it("links each holder to its page", async () => {
    list.mockResolvedValue(
      answer([
        {
          ...row("s"),
          kind: "source",
          owner_scope: "namespace",
          namespace: "team",
          holder: { kind: "source", namespace: "team", name: "wiki" },
        },
      ]),
    );
    render(<Credentials org="acme" whoami={who(["org_admin"])} />);
    expect(await screen.findByRole("link", { name: "team/wiki" })).toHaveAttribute(
      "href",
      expect.stringMatching(/sources=open/),
    );
  });

  // Fails when an empty answer reads as a failure.
  it("says when no credential is stored", async () => {
    list.mockResolvedValue(answer([]));
    render(<Credentials org="acme" whoami={who(["org_admin"])} />);
    expect(await screen.findByText("No stored credentials")).toBeInTheDocument();
  });

  // Fails when a failed read hides its request id or a refusal its reason.
  it("shows a failure with its request id, and a refusal", async () => {
    list.mockRejectedValue(
      new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: "admin required", requestId: "rid-7" }),
    );
    render(<Credentials org="acme" whoami={who(["org_admin"])} />);
    expect(await screen.findByText(/rid-7/)).toBeInTheDocument();
    expect(screen.getByText(/Couldn't load credentials/)).toBeInTheDocument();
  });

  // Fails when a server without the op shows an error banner.
  it("says the server does not list credentials yet", async () => {
    list.mockRejectedValue(new ApiError({ status: 404, code: "UNKNOWN_OP" }));
    render(<Credentials org="acme" whoami={who(["org_admin"])} />);
    expect(await screen.findByText(NOT_SERVED)).toBeInTheDocument();
  });
});
