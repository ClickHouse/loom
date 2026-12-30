import { expect, test, type Page } from "@playwright/test";

const subject = "reader";
const org = "dev";
const namespaces = ["team"];
const identity = { authenticated: true, subject, org, namespaces, roles: ["VIEWER"] };
const token = `header.${Buffer.from(JSON.stringify({ sub: subject, org, namespaces, sid: "session" })).toString("base64url")}.signature`;
const refresh = "dashboard-refresh-fixture";

async function serve(page: Page) {
  await page.route("**/v1/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/v1/auth/login") return route.fulfill({ json: { token, refresh_token: refresh } });
    if (path === "/v1/whoami") {
      const signedIn = route.request().headers().authorization === `Bearer ${token}`;
      return route.fulfill({ json: signedIn ? identity : { authenticated: false } });
    }
    return route.fulfill({ json: { rows: [], entries: [], next_cursor: null } });
  });
}

async function signIn(page: Page) {
  await serve(page);
  await page.goto("/");
  await page.locator("#gate-signin-ident").fill(subject);
  await page.locator("#gate-signin-password").fill("fixture-password");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(page.locator("#main")).toBeVisible();
  const storage = await page.evaluate(() => JSON.stringify({ ...localStorage, ...sessionStorage }));
  expect(storage).not.toContain(token);
  expect(storage).not.toContain(refresh);
}

test("a password session survives reload, opens in a second tab and ends in both", async ({ page, context }) => {
  await signIn(page);
  await page.reload();
  await expect(page.locator("#main")).toBeVisible();
  const other = await context.newPage();
  await serve(other);
  await other.goto("/");
  await expect(other.locator("#main")).toBeVisible();
  await other.evaluate(() => {
    localStorage.setItem("loom_signed_out_v1", "1");
    localStorage.removeItem("loom_session_v1");
  });
  await expect(page.locator("#gate-signin-ident")).toBeVisible();
  await other.reload();
  await expect(other.locator("#gate-signin-ident")).toBeVisible();
});

test("without key storage a password session ends on reload", async ({ page }) => {
  await page.addInitScript(() => Object.defineProperty(window, "indexedDB", { value: undefined }));
  await signIn(page);
  await page.reload();
  await expect(page.locator("#gate-signin-ident")).toBeVisible();
});
