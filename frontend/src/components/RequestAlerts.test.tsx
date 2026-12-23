import { beforeEach, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { act, render, screen, waitFor } from "../test/rtl";
import { getRequestAlerts, type RequestAlertsResponse, type WhoAmI } from "../api";
import { RequestAlerts } from "./RequestAlerts";

vi.mock("../api", () => ({ getRequestAlerts: vi.fn() }));
vi.mock("../lib/afterPaint", async () => {
  const { useEffect } = await import("react");
  return { useAfterPaint: useEffect };
});

const read = vi.mocked(getRequestAlerts);
const owner: WhoAmI = { authenticated: true, subject: "alice", org: "one", roles: ["org_admin"] };
const other = { ...owner, org: "two" };
const incident = {
  alert_namespace: "same",
  requests: 30,
  faults: 5,
  ok: 25,
  over_budget: 4,
  failing: true,
  slow: true,
};
const response: RequestAlertsResponse = { org: "one", alerts: [incident], truncated: false };

beforeEach(() => {
  read.mockReset();
});

it("shows only an owner's own notices and removes the open details on switching orgs", async () => {
  read
    .mockResolvedValueOnce({ ...response, alerts: [{ ...incident, alert_namespace: null }, incident] })
    .mockResolvedValueOnce({ org: "two", alerts: [], truncated: false });
  const user = userEvent.setup();
  const view = render(<RequestAlerts whoami={owner} org="one" />);
  await user.click(await screen.findByRole("button", { name: "2 request alerts for one" }));
  expect(await screen.findByText("Organization total")).toBeInTheDocument();
  expect(screen.getByText("Namespace same")).toBeInTheDocument();
  expect(screen.getAllByText("5 of 30 requests failed on the server.")).toHaveLength(2);
  expect(screen.getAllByText("4 of 25 successful requests exceeded their latency budget.")).toHaveLength(2);
  view.rerender(<RequestAlerts whoami={other} org="two" />);
  expect(screen.queryByText("Namespace same")).toBeNull();
  await waitFor(() => expect(read).toHaveBeenCalledWith("two", expect.any(AbortSignal)));
  expect(screen.queryByRole("button")).toBeNull();
});

it("ignores a delayed answer and a mismatched response after changing organization", async () => {
  let finish!: (data: RequestAlertsResponse) => void;
  read
    .mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    )
    .mockResolvedValueOnce(response);
  const view = render(<RequestAlerts whoami={owner} org="one" />);
  const signal = read.mock.calls[0][1];
  view.rerender(<RequestAlerts whoami={other} org="two" />);
  expect(signal.aborted).toBe(true);
  await act(async () => finish(response));
  expect(screen.queryByRole("button")).toBeNull();
});

it("clears the previous answer when a new account signs in or loses its role", async () => {
  read.mockResolvedValueOnce(response).mockRejectedValueOnce(new Error("refused"));
  const view = render(<RequestAlerts whoami={owner} org="one" />);
  expect(await screen.findByRole("button")).toBeInTheDocument();
  view.rerender(<RequestAlerts whoami={{ ...owner, subject: "bob" }} org="one" />);
  expect(screen.queryByRole("button")).toBeNull();
  view.rerender(<RequestAlerts whoami={{ ...owner, roles: ["viewer"] }} org="one" />);
  expect(read).toHaveBeenCalledTimes(2);
  expect(screen.queryByRole("button")).toBeNull();
});

it("does not poll for a different org, a member or a narrowed session", () => {
  const view = render(<RequestAlerts whoami={{ ...owner, roles: ["platform_admin"] }} org="two" />);
  for (const change of [
    { roles: ["admin"] },
    { delegated: true },
    { ns_roles: { same: "admin" } },
    { authenticated: false },
    { is_service_account: true },
    { read_scope: "own_session" as const },
    { read_user_pinned: true },
  ])
    view.rerender(<RequestAlerts whoami={{ ...owner, ...change }} org="one" />);
  expect(read).not.toHaveBeenCalled();
  expect(screen.queryByRole("button")).toBeNull();
});
