import { describe, expect, it } from "vitest";
import {
  CLEARED_CREDENTIAL,
  CONTAINER_STATE_WORDS,
  emptySourceForm,
  LINEAR_DATA_SETS,
  LINEAR_DEFAULT_INCLUDE,
  linearApp,
  linearItems,
  linearTeams,
  rotateCredentialLabel,
  sourceAddBody,
  sourceCredential,
  sourceFormFingerprint,
  sourceFormProblems,
  sourceFormTouched,
  teamLine,
  teamRefs,
  toggleLinearInclude,
  trackerItemSets,
  trackerOptions,
  trackerItemText,
  trackerSetChanges,
  type SourceForm,
} from "./knowledgeSources";

const TEAM_ID = "0f4c8a9e-1b2d-4e5f-8a7b-6c5d4e3f2a1b";

function trackerForm(over: Partial<SourceForm> = {}): SourceForm {
  return {
    ...emptySourceForm(),
    name: "tracker",
    kind: "linear",
    credentialMode: "shared",
    credential: "lin_api_example_key",
    linearScope: "teams",
    teams: "eng\nops",
    ...over,
  };
}

describe("a tracker source of teams", () => {
  it("reads teams only with a shared credential", () => {
    expect(linearTeams(trackerForm())).toBe(true);
    expect(linearTeams(trackerForm({ linearScope: "projects" }))).toBe(false);
    expect(linearTeams(trackerForm({ credentialMode: "connected" }))).toBe(false);
  });

  it("upper-cases a key, lower-cases an id and drops a repeat", () => {
    expect(teamRefs(`eng, ENG ${TEAM_ID.toUpperCase()}`)).toEqual(["ENG", TEAM_ID]);
  });

  it("sends a key as a key and an id as an id, with the default data sets left out", () => {
    expect(linearItems(trackerForm({ teams: `eng\n${TEAM_ID}` }))).toEqual([
      { type: "team", key: "ENG" },
      { type: "team", id: TEAM_ID },
    ]);
  });

  it("sends the data sets picked in each item", () => {
    const f = trackerForm({ teams: "eng", linearInclude: ["issues", "documents"] });
    expect(linearItems(f)).toEqual([{ type: "team", key: "ENG", include: ["issues", "documents"] }]);
  });

  it("sends the whole workspace as one item", () => {
    expect(linearItems(trackerForm({ linearScope: "workspace", teams: "" }))).toEqual([{ type: "workspace" }]);
  });

  it("adds the items instead of a config or links", () => {
    const body = sourceAddBody(
      "acme",
      "eng",
      trackerForm({ inputMode: "links", links: "https://example.com/x" }),
      true,
    );
    expect(body).toMatchObject({
      kind: "linear",
      items: [
        { type: "team", key: "ENG" },
        { type: "team", key: "OPS" },
      ],
    });
    expect(body).not.toHaveProperty("config");
    expect(body).not.toHaveProperty("links");
  });

  it("names what keeps the form from being checked", () => {
    expect(sourceFormProblems(trackerForm({ teams: "" }))).toContain("Add at least one team.");
    expect(sourceFormProblems(trackerForm({ teams: "eng team!" }))).toContain("Not a team key or id: TEAM!.");
    expect(sourceFormProblems(trackerForm({ linearInclude: [] }))).toContain("Pick at least one data set.");
    expect(sourceFormProblems(trackerForm())).toEqual([]);
    expect(sourceFormProblems(trackerForm({ linearScope: "workspace", teams: "" }))).toEqual([]);
  });

  it("keeps the data sets in the server's order, so a box ticked again gives the checked form", () => {
    const f = trackerForm();
    const again = {
      ...f,
      linearInclude: toggleLinearInclude(toggleLinearInclude(f.linearInclude, "issues"), "issues"),
    };
    expect(again.linearInclude).toEqual([...LINEAR_DEFAULT_INCLUDE]);
    expect(sourceFormFingerprint(again)).toBe(sourceFormFingerprint(f));
  });

  it("leaves customer requests out of the default data sets", () => {
    expect(LINEAR_DEFAULT_INCLUDE).toEqual(
      LINEAR_DATA_SETS.map((d) => d.value).filter((d) => d !== "customer_requests"),
    );
  });

  it("words a team's status and counts", () => {
    const team = { id: TEAM_ID, key: "ENG", name: "Engineering", private: false, status: "ok" };
    expect(teamLine({ ...team, documents: 12 })).toBe("Read; 12 copies");
    expect(teamLine({ ...team, private: true, status: "private_withheld", withheld: 1 })).toBe(
      "Private: its issues are left out; 1 issue withheld",
    );
  });

  it("words a private team kept for its members with the read of its members", () => {
    const team = { id: TEAM_ID, key: "SEC", name: "Security", status: "ok", private: true };
    expect(teamLine({ ...team, documents: 2, acl_state: "ok", listing_state: "fresh" })).toBe(
      "Private: its issues are read; 2 copies; Members read",
    );
    expect(teamLine({ ...team, acl_state: "members_over_limit", listing_state: "stale" })).toBe(
      ["Private: its issues are read", CONTAINER_STATE_WORDS.members_over_limit, CONTAINER_STATE_WORDS.stale].join(
        "; ",
      ),
    );
  });

  it("words a team the key no longer sees by whether it is taken as private", () => {
    const team = { id: TEAM_ID, key: "ENG", name: "Engineering", status: "not_visible", documents: 3 };
    expect(teamLine({ ...team, private: false })).toBe("Not visible to the key: its copies stay; 3 copies");
    expect(teamLine({ ...team, private: true })).toBe(
      "Not visible to the key: taken as private; its copies are removed; 3 copies",
    );
  });
});

describe("a tracker source's private teams and archived issues", () => {
  const options = (f: SourceForm) => (sourceAddBody("acme", "eng", f, true) as { kind_options?: unknown }).kind_options;

  it("sends each choice only when it is not the default", () => {
    expect(options(trackerForm())).toBeUndefined();
    expect(options(trackerForm({ archived: "retire", privateTeams: "members" }))).toEqual({
      archived: "retire",
      private_teams: { access: "members" },
    });
    expect(options(trackerForm({ privateTeams: "namespace" }))).toEqual({ private_teams: { access: "namespace" } });
    expect(options(trackerForm({ privateTeams: "namespace", privateTeamsAttested: true }))).toEqual({
      private_teams: { access: "namespace" },
      private_teams_attested: true,
    });
    // The attestation goes with namespace access alone.
    expect(options(trackerForm({ privateTeams: "members", privateTeamsAttested: true }))).toEqual({
      private_teams: { access: "members" },
    });
  });

  it("sends none of them for a source of projects", () => {
    const f = trackerForm({ linearScope: "projects", projects: TEAM_ID, archived: "retire", privateTeams: "members" });
    expect(options(f)).toBeUndefined();
    expect(sourceFormFingerprint(f)).toBe(
      sourceFormFingerprint(trackerForm({ linearScope: "projects", projects: TEAM_ID })),
    );
  });

  it("checks again for another private teams choice, which changes who reads the copies", () => {
    const f = trackerForm();
    expect(sourceFormFingerprint(trackerForm({ privateTeams: "members" }))).not.toBe(sourceFormFingerprint(f));
    expect(sourceFormFingerprint(trackerForm({ archived: "retire" }))).toBe(sourceFormFingerprint(f));
  });

  it("waits for the attestation before namespace access is checked", () => {
    const problem = "Tick the statement under Private teams, or choose another option.";
    expect(sourceFormProblems(trackerForm({ privateTeams: "namespace" }))).toContain(problem);
    expect(sourceFormProblems(trackerForm({ privateTeams: "namespace", privateTeamsAttested: true }))).toEqual([]);
    expect(sourceFormProblems(trackerForm({ privateTeams: "members" }))).toEqual([]);
  });

  it("reads the stored choices of a source of teams, and none of another", () => {
    const linear = { kind: "linear" };
    expect(trackerOptions({ ...linear, kind_options: { archived: "retire", private_teams: null } })).toEqual({
      archived: "retire",
      privateTeams: "",
    });
    expect(
      trackerOptions({ ...linear, kind_options: { archived: "keep", private_teams: { access: "members" } } }),
    ).toEqual({ archived: "keep", privateTeams: "members" });
    // A source of projects, or an older server, answers no archived choice.
    expect(trackerOptions({ ...linear, kind_options: { author_tags: true } })).toBeNull();
    expect(trackerOptions({ ...linear, kind_options: null })).toBeNull();
    expect(trackerOptions({ kind: "slack", kind_options: { archived: "keep" } })).toBeNull();
  });
});

describe("a tracker source's held items in the edit dialog", () => {
  const team = { type: "team", id: TEAM_ID };
  const customers = { type: "workspace", include: ["issues", "customer_requests"] };

  it("reads an item without include as the default data sets", () => {
    expect(trackerItemSets(team)).toEqual([...LINEAR_DEFAULT_INCLUDE]);
    expect(trackerItemSets(customers)).toEqual(["issues", "customer_requests"]);
  });

  it("names a team by the source's teams, else by its id", () => {
    const teams = [{ id: TEAM_ID, key: "ENG", name: "Engineering", status: "ok", private: false }];
    expect(trackerItemText(team, teams)).toBe("Team Engineering (ENG)");
    expect(trackerItemText({ ...team, include: ["issues"] })).toBe(`Team ${TEAM_ID}`);
    expect(trackerItemText(customers)).toBe("Whole workspace");
  });

  it("sends only changed rows not picked for removal, without customer requests on a standard place", () => {
    const items = [team, customers, { type: "team", id: "other" }];
    const sets = { 0: ["issues"], 1: ["issues", "projects", "customer_requests"], 2: ["issues"] };
    expect(trackerSetChanges(items, sets, [2], false)).toEqual([
      { ...team, include: ["issues"] },
      { ...customers, include: ["issues", "projects", "customer_requests"] },
    ]);
    expect(trackerSetChanges(items, sets, [2], true)[1]).toEqual({ ...customers, include: ["issues", "projects"] });
    expect(trackerSetChanges(items, { 0: [...LINEAR_DEFAULT_INCLUDE] }, [], false)).toEqual([]);
  });
});

describe("a tracker source's app client credentials", () => {
  const app = (over: Partial<SourceForm> = {}) =>
    trackerForm({
      credential: "",
      linearCredential: "app",
      clientId: " app-id ",
      clientSecret: "app-secret\n",
      ...over,
    });

  it("sends the two fields as the JSON credential the server reads", () => {
    expect(sourceCredential(app())).toBe('{"client_id":"app-id","client_secret":"app-secret"}');
    expect(sourceAddBody("acme", "eng", app(), true)).toMatchObject({
      credential: '{"client_id":"app-id","client_secret":"app-secret"}',
    });
    // The API key choice sends the key as typed, trimmed.
    expect(sourceCredential(trackerForm({ credential: " lin_api_example_key\n" }))).toBe("lin_api_example_key");
  });

  it("takes the app's fields only on a shared tracker source", () => {
    expect(linearApp(app())).toBe(true);
    expect(linearApp(app({ credentialMode: "connected" }))).toBe(false);
    expect(linearApp(app({ kind: "notion" }))).toBe(false);
    expect(sourceCredential(app({ kind: "notion", credential: "secret_token" }))).toBe("secret_token");
  });

  it("asks for both fields and no API key", () => {
    expect(sourceFormProblems(app())).toEqual([]);
    for (const missing of [{ clientId: " " }, { clientSecret: "" }]) {
      expect(sourceFormProblems(app(missing))).toEqual(["Paste the app's client ID and client secret."]);
    }
  });

  it("checks again when a field changes, and is cleared with the credential", () => {
    expect(sourceFormFingerprint(app())).not.toBe(sourceFormFingerprint(app({ clientSecret: "other" })));
    expect(sourceFormTouched({ ...emptySourceForm(), clientId: "app-id" })).toBe(true);
    expect({ ...app(), ...CLEARED_CREDENTIAL }).toMatchObject({ credential: "", clientId: "", clientSecret: "" });
  });

  it("names both forms on the rotate form", () => {
    expect(rotateCredentialLabel("linear")).toContain('{"client_id", "client_secret"}');
    expect(rotateCredentialLabel("notion")).toBe("Integration token (stored encrypted, never shown again)");
  });
});
