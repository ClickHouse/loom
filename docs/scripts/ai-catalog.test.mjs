import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { application, softwareVersion } from "../lib/site-identity.mjs";
import {
  CONTEXT_PLANE,
  DOCS_MCP_DISPLAY_NAME,
  PRODUCT_DISPLAY_NAME,
  PRODUCT_QUERIES,
  registryEntryUrl,
  rewriteAiCatalog,
} from "./ai-catalog.mjs";

const HOST = "loom.clickhouse.com";
const DOCS_DESCRIPTION =
  "Model Context Protocol server over the ClickHouse Loom documentation: full-text search, page Markdown, the page index, and the navigation tree.";

const catalog = () => ({
  entries: [
    {
      capabilities: ["search_docs", "get_page", "list_pages", "get_navigation"],
      description: DOCS_DESCRIPTION,
      displayName: "ClickHouse Loom",
      identifier: `urn:air:${HOST}:mcp:clickhouse-loom`,
      representativeQueries: ["search the ClickHouse Loom documentation"],
      type: "application/mcp-server-card+json",
      url: `https://${HOST}/docs/.well-known/mcp/server-card.json`,
    },
    {
      description: "Read the ClickHouse Loom docs instead of answering from memory.",
      displayName: "clickhouse-loom",
      identifier: `urn:air:${HOST}:skill:clickhouse-loom`,
      representativeQueries: ["load the clickhouse-loom agent skill"],
      type: "application/agent-skills+md",
      url: `https://${HOST}/docs/.well-known/agent-skills/clickhouse-loom/SKILL.md`,
    },
    {
      description: "llms.txt index of the ClickHouse Loom documentation.",
      displayName: "ClickHouse Loom llms.txt",
      identifier: `urn:air:${HOST}:docs:llms-txt`,
      representativeQueries: ["what is ClickHouse Loom"],
      type: "text/plain",
      url: `https://${HOST}/docs/llms.txt`,
    },
  ],
  host: { displayName: "ClickHouse Loom", identifier: `did:web:${HOST}` },
  specVersion: "1.0",
});

test("the catalog uses the docs home context plane description", () => {
  assert.equal(
    CONTEXT_PLANE,
    "ClickHouse Loom is the context plane for coding agents: memory, code and docs linked on one self-hosted ClickHouse server. A lesson that names a function or file follows that code and is flagged when it changes.",
  );
});

test("the registry URL is the published server.json listing", () => {
  const listing = JSON.parse(readFileSync(new URL("../../server.json", import.meta.url), "utf8"));
  assert.equal(listing.name, "io.github.ClickHouse/loom");
  assert.equal(listing.version, softwareVersion);
  assert.equal(listing.remotes[0].url, "https://{loom_host}/mcp");
  assert.equal(
    registryEntryUrl(listing.name),
    "https://registry.modelcontextprotocol.io/v0.1/servers/io.github.ClickHouse%2Floom/versions/latest",
  );
  assert.ok(application.sameAs.includes(registryEntryUrl(listing.name)));
});

test("the catalog leads with the self-hosted server and names docs search separately", () => {
  const rewritten = rewriteAiCatalog(catalog(), "io.github.ClickHouse/loom");
  assert.equal(rewritten.entries[0].displayName, PRODUCT_DISPLAY_NAME);
  assert.equal(rewritten.entries[0].description, CONTEXT_PLANE);
  assert.deepEqual(rewritten.entries[0].representativeQueries, PRODUCT_QUERIES);
  assert.equal(rewritten.entries[0].type, "application/json");
  assert.equal(
    rewritten.entries[0].url,
    "https://registry.modelcontextprotocol.io/v0.1/servers/io.github.ClickHouse%2Floom/versions/latest",
  );
  assert.equal(rewritten.entries[0].identifier, `urn:air:${HOST}:mcp:clickhouse-loom`);

  const docs = rewritten.entries[1];
  assert.equal(docs.displayName, DOCS_MCP_DISPLAY_NAME);
  assert.equal(docs.description, DOCS_DESCRIPTION);
  assert.equal(docs.identifier, `urn:air:${HOST}:mcp:clickhouse-loom-docs-search`);
  assert.deepEqual(docs.representativeQueries, ["search the ClickHouse Loom documentation"]);
  assert.deepEqual(docs.capabilities, ["search_docs", "get_page", "list_pages", "get_navigation"]);

  assert.equal(rewritten.entries[2].description, CONTEXT_PLANE);
  assert.equal(rewritten.entries[2].displayName, "clickhouse-loom");
  assert.equal(rewritten.entries[3].displayName, "ClickHouse Loom llms.txt");
  assert.equal(rewritten.host.identifier, `did:web:${HOST}`);
});

test("rewriting the catalog again keeps one product entry", () => {
  const once = rewriteAiCatalog(catalog(), "io.github.ClickHouse/loom");
  const twice = rewriteAiCatalog(once, "io.github.ClickHouse/loom");
  assert.equal(twice.entries.filter((entry) => entry.identifier.endsWith(":mcp:clickhouse-loom")).length, 1);
  assert.equal(twice.entries[0].displayName, PRODUCT_DISPLAY_NAME);
  assert.equal(twice.entries[1].displayName, DOCS_MCP_DISPLAY_NAME);
  assert.equal(twice.entries[2].description, CONTEXT_PLANE);
});
