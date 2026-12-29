import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import { CODE_REPO, codeReposFixture, installApi } from "./fixtures";

// A repository's card lists its trunk's audience grants to every reader. A maintainer adds
// and removes groups, each change one `code.repo.set_access` call that sends the whole list;
// readable outside the org is a dry run with its counts, then its confirm with the dry
// run's hash. A server a release behind refuses the call, and the card says the change was
// not applied. While the org's public grants are off, readable outside the org is offered
// disabled, saying why.

const HASH = "a".repeat(64);
const COUNTS = { namespaces: ["code-clickhouse", "code-clickhouse-25-8"], chunks: 1200, files: 340, rows: 7 };
const ACTION = "Grant readable outside the org…";
const TITLE = "Make this readable outside the org?";
const OFF = "Public grants are off for this org. An org admin turns them on in Guardrails.";

type Body = Record<string, unknown>;

async function open(
  page: Page,
  opts: { role: "viewer" | "admin"; viewer?: boolean; releaseBehind?: boolean; switchOff?: boolean },
): Promise<{ grants: ReturnType<Page["getByRole"]>; posted: Body[] }> {
  let held = ["group:eng"];
  const rows = () =>
    codeReposFixture().map((r) => ({
      ...r,
      my_status: "member" as const,
      my_role: opts.role,
      trunk_namespace: r.primary_namespace,
      ...(r.namespace === r.primary_namespace ? { audience_grants: held, audience_grants_source: "op" } : {}),
    }));
  await installApi(page, { codeRepos: rows(), viewer: opts.viewer });
  // `code.repos` as a server with audience grants answers it, the trunk named on every row,
  // whatever `fields` names.
  await page.route("**/v1/code.repos", (route) => route.fulfill({ json: { repos: rows() } }));
  if (opts.switchOff)
    await page.route("**/v1/org.public_grants", (route) =>
      route.fulfill({
        json: {
          org: "dev",
          enabled: false,
          reason: "",
          updated_by: "",
          updated_at: null,
          collections: 0,
          repositories: 0,
        },
      }),
    );
  const posted: Body[] = [];
  await page.route("**/v1/code.repo.set_access", async (route) => {
    const body = route.request().postDataJSON() as Body;
    posted.push(body);
    // A server a release behind has no audience grants: its access call asks for the rest.
    if (opts.releaseBehind)
      return route.fulfill({
        status: 422,
        json: {
          detail: {
            code: "VALIDATION_FAILED",
            message: "code.repo.set_access: invalid arguments.",
            errors: [
              { loc: ["classification"], msg: "Field required" },
              { loc: ["join_policy"], msg: "Field required" },
            ],
          },
        },
      });
    const previous = held;
    const next = body.audience_grants as string[];
    if (body.dry_run === true)
      return route.fulfill({
        json: {
          audience_grants: previous,
          previous_audience_grants: previous,
          audience_grants_source: "op",
          audience_preview: { ...COUNTS, preview_sha256: HASH },
        },
      });
    held = next;
    return route.fulfill({
      json: {
        audience_grants: next,
        previous_audience_grants: previous,
        audience_grants_source: "op",
        ...(body.preview_sha256 ? { audience_applied: COUNTS } : {}),
      },
    });
  });
  await page.goto("/repositories");
  const region = page.getByRole("region", { name: CODE_REPO, exact: true });
  await region.getByRole("button", { name: CODE_REPO, exact: true }).click();
  return { grants: region.getByRole("group", { name: "Audience grants" }), posted };
}

test("a maintainer adds a group, then makes the repository readable outside the org after its dry run", async ({
  page,
}) => {
  const { grants, posted } = await open(page, { role: "admin" });
  await expect(grants.getByText("group:eng", { exact: true })).toBeVisible();
  await grants.getByLabel("Group", { exact: true }).fill("group:qa");
  await grants.getByRole("button", { name: "Add group" }).click();
  await expect(grants.getByText("group:qa", { exact: true })).toBeVisible();
  expect(posted[0]).toEqual({
    consumer: "loom-ui",
    org: "dev",
    namespace: "code-clickhouse",
    audience_grants: ["group:eng", "group:qa"],
  });

  await grants.getByRole("button", { name: ACTION }).click();
  const step = grants.getByRole("region", { name: TITLE });
  await expect(step.getByText("Code chunks: 1,200")).toBeVisible();
  await expect(step.getByText("Rows written for no one user: 7")).toBeVisible();
  expect(posted[1]).toEqual({
    consumer: "loom-ui",
    org: "dev",
    namespace: "code-clickhouse",
    audience_grants: ["group:eng", "group:qa", "public"],
    dry_run: true,
  });
  expect(await violations(page)).toEqual([]);

  await step.getByRole("button", { name: "Confirm" }).click();
  await expect(grants.getByText("Public: readable outside the org")).toBeVisible();
  await expect(step).toHaveCount(0);
  // The list had not moved, so the card names nothing the confirm put back.
  await expect(grants.getByRole("status")).toHaveCount(0);
  expect(posted[2]).toEqual({
    consumer: "loom-ui",
    org: "dev",
    namespace: "code-clickhouse",
    audience_grants: ["group:eng", "group:qa", "public"],
    preview_sha256: HASH,
  });
  expect(posted).toHaveLength(3);
});

test("a viewer reads the list with no control to change it", async ({ page }) => {
  const { grants, posted } = await open(page, { role: "viewer", viewer: true });
  await expect(grants.getByText("group:eng", { exact: true })).toBeVisible();
  await expect(grants.getByRole("button")).toHaveCount(0);
  await expect(grants.getByRole("textbox")).toHaveCount(0);
  expect(await violations(page)).toEqual([]);
  expect(posted).toHaveLength(0);
});

test("a server a release behind refuses a group, and the card says the change was not applied", async ({ page }) => {
  const { grants } = await open(page, { role: "admin", releaseBehind: true });
  await grants.getByLabel("Group", { exact: true }).fill("group:qa");
  await grants.getByRole("button", { name: "Add group" }).click();
  await expect(grants.getByRole("alert")).toHaveText(
    "Not applied by this server: audience grants. Try again after the upgrade.",
  );
  await expect(grants.getByText("group:qa", { exact: true })).toHaveCount(0);
});

test("while the org's public grants are off a maintainer is offered readable outside the org disabled, with why", async ({
  page,
}) => {
  const { grants, posted } = await open(page, { role: "admin", switchOff: true });
  const action = grants.getByRole("button", { name: ACTION });
  await expect(action).toHaveAttribute("aria-disabled", "true");
  await expect(action).toHaveAccessibleDescription(OFF);
  await action.click({ force: true });
  await expect(grants.getByRole("region", { name: TITLE })).toHaveCount(0);
  expect(await violations(page)).toEqual([]);
  expect(posted).toHaveLength(0);
});
