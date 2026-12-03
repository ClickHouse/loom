import { describe, expect, it } from "vitest";
import { docsUrl } from "./docsLinks";

describe("docsUrl", () => {
  it("routes a docs page the way the docs site does", () => {
    expect(docsUrl("index.md")).toBe("https://loom.clickhouse.com/docs/");
    expect(docsUrl("guides/index.md")).toBe("https://loom.clickhouse.com/docs/guides/");
    expect(docsUrl("guides/tokens-and-grants.md", "mint-a-token")).toBe(
      "https://loom.clickhouse.com/docs/guides/tokens-and-grants#mint-a-token",
    );
    // Only a trailing index.md is a folder.
    expect(docsUrl("features/reindex.md")).toBe("https://loom.clickhouse.com/docs/features/reindex");
  });
});
