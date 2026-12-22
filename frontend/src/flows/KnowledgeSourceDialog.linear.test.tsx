/**
 * Teams and the whole workspace on a tracker add: the choice is offered with a shared
 * credential, takes team keys and the data sets to read, and offers customer requests only
 * once `namespace.get` answers the place restricted.
 */
import { cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getNamespace } from "../api";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { AddSourceDialog } from "./KnowledgeSourceDialog";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  getNamespace: vi.fn(),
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
    whoami: { authenticated: true, subject: "ada", org: "acme", roles: ["admin"] },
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

function open() {
  const view = render(
    <AddSourceDialog open onOpenChange={() => {}} {...NS} label="Research" noun="namespace" onAdded={vi.fn()} />,
  );
  fireEvent.click(screen.getByRole("radio", { name: "Linear" }));
  fireEvent.click(screen.getByRole("radio", { name: "Shared credential" }));
  return view;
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
