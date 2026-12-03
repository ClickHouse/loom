export const DOCS_URL = "https://loom.clickhouse.com/docs";

export const DOCS_TOKENS_URL = `${DOCS_URL}/guides/tokens-and-grants`;
export const DOCS_QUICKSTART_URL = `${DOCS_URL}/getting-started/quickstart`;
export const DOCS_MCP_URL = `${DOCS_URL}/features/integrations/mcp-clients`;

/** A docs page (`guides/x.md`) on the site, at a section's anchor when given: the route
 *  drops `.md`, and an `index.md` is its folder (`publishedDocUrl` in
 *  docs/scripts/prepare-content.mjs). */
export function docsUrl(page: string, anchor = ""): string {
  const route = page.replace(/\.md$/, "").replace(/(^|\/)index$/, "");
  return `${DOCS_URL}${route ? `/${route}` : ""}${anchor ? `#${anchor}` : ""}`;
}

/** The docs-site page a bookmarked `/help?page=<page>#<anchor>` address names, or null for
 *  any other address. The server still serves the `help` segment so these reach the site. */
export function helpAddressDocs({ pathname, search, hash }: Pick<Location, "pathname" | "search" | "hash">) {
  const query = new URLSearchParams(search);
  if (!/^\/help(\/|$)/.test(pathname) && query.get("view") !== "help") return null;
  return docsUrl(query.get("page") || "index.md", hash.slice(1));
}
