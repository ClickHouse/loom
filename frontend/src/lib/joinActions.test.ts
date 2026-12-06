import { beforeEach, expect, it, vi } from "vitest";
import { listMine } from "../api";
import { joinTarget, leaveTarget, withdrawTarget } from "./joinActions";
import { invalidateShared, sharedMine } from "./sharedReads";

// Each change to the caller's memberships drops the shared list_mine read other components
// hold for 30 s.

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listMine: vi.fn(async () => []),
  joinNamespace: vi.fn(async () => ({ status: "active" })),
  cancelNamespaceRequest: vi.fn(async () => ({})),
  leaveNamespace: vi.fn(async () => ({})),
}));
vi.mock("../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn() }));

const target = { org: "dev", namespace: "code-app", label: "acme/app @ main" };

beforeEach(() => {
  invalidateShared();
  vi.mocked(listMine).mockClear();
});

it.each([
  ["join", () => joinTarget(target)],
  ["withdraw", () => withdrawTarget(target)],
  ["leave", () => leaveTarget(target)],
])("a %s reads list_mine again", async (_, act) => {
  await sharedMine("dev");
  await act();
  await sharedMine("dev");
  expect(listMine).toHaveBeenCalledTimes(2);
});
