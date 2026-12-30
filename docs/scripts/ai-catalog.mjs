import { readFileSync, writeFileSync } from "node:fs";
import { siteDescription } from "../lib/site-identity.mjs";

/**
 * Blume writes `/.well-known/ai-catalog.json` from the docs site, so its only
 * MCP entry takes the site title and describes docs search. Directories that
 * read the catalog then list ClickHouse Loom as a docs search tool.
 *
 * The rewrite names that entry for the docs search server, puts the
 * self-hosted server first, and sets the site skill's description to the
 * context plane wording in `docs/lib/site-identity.mjs`.
 *
 * `server.json` publishes the self-hosted server with a remote template,
 * `https://{loom_host}/mcp`, and no fixed host. The entry points at the MCP
 * Registry document for that listing's name, which the release job publishes.
 */

const DOCS_MCP_TYPE = "application/mcp-server-card+json";
const PRODUCT_KEY = "mcp:clickhouse-loom";
const DOCS_MCP_KEY = "mcp:clickhouse-loom-docs-search";
const SKILL_KEY = "skill:clickhouse-loom";

export const DOCS_MCP_DISPLAY_NAME = "ClickHouse Loom docs search";
export const PRODUCT_DISPLAY_NAME = "ClickHouse Loom";

export const PRODUCT_QUERIES = [
  "shared memory for Claude Code, Codex and Cursor",
  "flag agent memory when the code it names changes",
  "self-hosted code index for coding agents",
];

export const CONTEXT_PLANE = siteDescription;

export const registryEntryUrl = (serverName) => {
  if (typeof serverName !== "string" || !serverName.includes("/")) {
    throw new Error("server.json name is not an MCP Registry server name");
  }
  return `https://registry.modelcontextprotocol.io/v0.1/servers/${encodeURIComponent(serverName)}/versions/latest`;
};

const serverListingName = () => {
  const listing = JSON.parse(readFileSync(new URL("../../server.json", import.meta.url), "utf8"));
  registryEntryUrl(listing.name);
  return listing.name;
};

const publisherHost = (catalog) => {
  const identifier = catalog.host?.identifier;
  if (typeof identifier !== "string" || !identifier.startsWith("did:web:")) {
    throw new Error("AI catalog host is not a did:web identifier");
  }
  return identifier.slice("did:web:".length);
};

const isDocsMcp = (entry) =>
  entry.type === DOCS_MCP_TYPE || String(entry.url ?? "").endsWith("/.well-known/mcp/server-card.json");

const isSiteSkill = (entry, urn) =>
  entry.identifier === urn(SKILL_KEY) ||
  (entry.displayName === "clickhouse-loom" && String(entry.type ?? "").startsWith("application/agent-skills"));

export const rewriteAiCatalog = (catalog, serverName = serverListingName()) => {
  if (!catalog || !Array.isArray(catalog.entries)) throw new Error("AI catalog has no entries");
  const host = publisherHost(catalog);
  const urn = (key) => `urn:air:${host}:${key}`;
  const docs = catalog.entries.find(isDocsMcp);
  const skill = catalog.entries.find((entry) => isSiteSkill(entry, urn));
  if (!docs) throw new Error("AI catalog has no docs search MCP entry");
  if (!skill) throw new Error("AI catalog has no ClickHouse Loom skill entry");

  docs.displayName = DOCS_MCP_DISPLAY_NAME;
  if (docs.identifier === urn(PRODUCT_KEY)) docs.identifier = urn(DOCS_MCP_KEY);
  skill.description = CONTEXT_PLANE;

  const product = {
    displayName: PRODUCT_DISPLAY_NAME,
    identifier: urn(PRODUCT_KEY),
    representativeQueries: [...PRODUCT_QUERIES],
    type: "application/json",
    url: registryEntryUrl(serverName),
    description: CONTEXT_PLANE,
  };
  const rest = catalog.entries.filter((entry) => entry.identifier !== product.identifier);
  catalog.entries = [product, ...rest];
  return catalog;
};

export const rewriteAiCatalogText = (text, serverName) =>
  `${JSON.stringify(rewriteAiCatalog(JSON.parse(text), serverName), null, 2)}\n`;

export const rewriteAiCatalogFile = (file) => {
  writeFileSync(file, rewriteAiCatalogText(readFileSync(file, "utf8")));
};
