/**
 * The Access tab adds a person through grants.invite, and names the subject the server
 * granted, which may be another spelling than the one typed.
 */
import userEvent from "@testing-library/user-event";
import { cleanup, render, screen, waitFor } from "../test/rtl";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { toast } from "../components/Toast";
import * as invites from "../api/invites";
import { useStore } from "../lib/state";
import { AccessTab } from "./Code";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listGrants: vi.fn(async () => ({ rows: [{ subject: "alice", role: "admin", status: "active" }] })),
  getNamespace: async () => ({ namespace: "code-app", join_policy: "approval" }),
}));
vi.mock("../api/invites", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/invites")>()),
  invite: vi.fn(),
  listInvites: vi.fn(async () => ({ rows: [], truncated: false })),
}));
vi.mock("../lib/sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/sharedReads")>()),
  sharedIndexStatus: async () => ({ org_readable: false }),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));

beforeEach(() => {
  vi.mocked(invites.invite).mockReset();
  useStore.setState({ whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["ADMIN"] } });
});
afterEach(() => cleanup());

it("names the handle the server granted, not what was typed", async () => {
  vi.mocked(invites.invite).mockResolvedValue({
    outcome: "granted",
    role: "viewer",
    subject: "robin",
    invite_id: "",
    link_path: "",
    url: "",
    expires_at: null,
    emailed: false,
  });
  const user = userEvent.setup();
  render(<AccessTab id={{ org: "dev", namespace: "code-app" }} />);
  const field = await screen.findByRole("textbox", { name: "Login handle or email of the reader to add" });
  await waitFor(() => expect(field).toBeEnabled());
  await user.type(field, "Robin{Enter}");
  await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.stringMatching(/^robin is now a /), "ok"));
  expect(invites.invite).toHaveBeenCalledWith({ org: "dev", namespace: "code-app" }, "Robin", expect.any(String));
});

const invited = {
  outcome: "invited" as const,
  role: "viewer" as const,
  subject: "",
  invite_id: "abc",
  link_path: "/spaces#invite=s3cret&org=dev&namespace=code-app",
  url: "",
  expires_at: "2026-12-11T12:00:00Z",
  emailed: false,
};

it("makes one invitation for a submit while one is in flight", async () => {
  let answer: (v: typeof invited) => void = () => {};
  vi.mocked(invites.invite).mockImplementation(() => new Promise((r) => (answer = r)));
  const user = userEvent.setup();
  render(<AccessTab id={{ org: "dev", namespace: "code-app" }} />);
  const field = await screen.findByRole("textbox", { name: "Login handle or email of the reader to add" });
  await waitFor(() => expect(field).toBeEnabled());
  await user.type(field, "pat@example.com{Enter}");
  await user.type(field, "{Enter}");
  answer(invited);
  await screen.findByRole("status");
  expect(invites.invite).toHaveBeenCalledTimes(1);
});

it("shows a link only on the repository it was made for", async () => {
  vi.mocked(invites.invite).mockResolvedValue(invited);
  const user = userEvent.setup();
  const { rerender } = render(<AccessTab id={{ org: "dev", namespace: "code-app" }} />);
  const field = await screen.findByRole("textbox", { name: "Login handle or email of the reader to add" });
  await waitFor(() => expect(field).toBeEnabled());
  await user.type(field, "pat@example.com{Enter}");
  const link = /has verified pat@example\.com/;
  await screen.findByText(link);
  rerender(<AccessTab id={{ org: "dev", namespace: "code-web" }} />);
  expect(screen.queryByText(link)).toBeNull();
});
