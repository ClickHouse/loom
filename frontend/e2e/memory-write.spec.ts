import { expect, test } from "@playwright/test";
import { installApi, NAMESPACE, posted } from "./fixtures";

test("a repeated save opens the retained memory and leaves its message readable on a phone", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await installApi(page, { memoryRows: 1 });
  const memory_id = "00000000-0000-0000-0000-000000000001";
  const namespace = NAMESPACE;
  const retained = "billing/howto/check-retries";
  const submitted = "billing/howto/again";
  const value = "Open failed jobs before retrying.";
  await page.route("**/v1/namespace.get", (r) =>
    r.fulfill({ json: { found: true, namespace, writer_proposals: "required", writer_proposals_exempt: true } }),
  );
  await page.route("**/v1/memory.set", (r) =>
    r.fulfill({ json: { memory_id, memory_key: submitted, namespace, conflict_verdict: "merge", status: "" } }),
  );
  const row = {
    found: true,
    memory_id,
    namespace,
    memory_key: retained,
    agent: "invoices",
    user_id: "-",
    session_id: "-",
    memory_type: "semantic",
    status: "active",
    tags: [],
    value,
    version: 1,
  };
  await page.route("**/v1/memory.get_by_id", (r) =>
    r.fulfill({ json: posted(r).memory_id === memory_id ? row : { found: false } }),
  );
  await page.route("**/v1/memory.get", (r) => {
    const body = posted(r);
    const same = body.namespace === namespace && body.memory_key === retained && body.agent === row.agent;
    return r.fulfill({ json: same ? row : { found: false } });
  });
  await page.goto("/memories");
  await page.getByRole("button", { name: "Add memory", exact: true }).first().click();
  const form = page.getByRole("dialog", { name: "Add memory" });
  await expect(form.getByRole("switch", { name: "Request review" })).not.toBeChecked();
  await form.getByLabel("Key", { exact: true }).fill(submitted);
  await form.getByLabel("Value", { exact: true }).fill(value);
  await form.getByRole("button", { name: "Add memory", exact: true }).click();
  const receipt = page.locator("[data-toast-kind]").filter({ hasText: "No new copy" });
  const message = receipt.getByText(/No new copy/);
  const action = receipt.getByRole("button", { name: "Open existing memory" });
  await expect(action).toBeInViewport();
  const text = await message.boundingBox();
  const button = await action.boundingBox();
  if (!text || !button) throw new Error("The receipt is missing");
  expect(button.y).toBeGreaterThanOrEqual(text.y + text.height - 1);
  await action.click();
  await expect(page).toHaveURL((url) => url.searchParams.get("memory") === retained);
  await expect(page.getByRole("dialog").getByText(value, { exact: true })).toBeVisible();
});
