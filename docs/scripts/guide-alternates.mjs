import { existsSync, readFileSync, writeFileSync } from "node:fs";

// Public hreflang clusters for the Turkish and Indonesian answer pages.
// Blume pairs translations by path, so these slugs are not docs locales.
// The build copies the cluster into each English guide's head and the sitemap.
export const GUIDE_ALTERNATE_GROUPS = [
  {
    en: "/docs/guides/shared-code-index-and-code-graph-mcp",
    tr: "/tr/paylasilan-kod-dizini",
    id: "/id/indeks-kode-bersama",
  },
  {
    en: "/docs/guides/context-plane-for-enterprise-ai-agents",
    tr: "/tr/kurumsal-ajanlar-icin-context-plane",
    id: "/id/context-plane-untuk-agen-ai-perusahaan",
  },
  {
    en: "/docs/guides/best-context-engineering-platform-for-ai-agents",
    tr: "/tr/kurumsal-ajanlar-icin-context-plane",
    id: "/id/context-plane-untuk-agen-ai-perusahaan",
  },
];

const ORIGIN = "https://loom.clickhouse.com";

export function groupsFor(pathname) {
  return GUIDE_ALTERNATE_GROUPS.filter((group) => Object.values(group).includes(pathname));
}

// x-default is this page when it is an English guide, otherwise the first
// English guide in the cluster. A localized page can list two English guides.
export function headAlternates(pathname) {
  const groups = groupsFor(pathname);
  if (groups.length === 0) return [];
  const seen = new Set();
  const links = [];
  for (const group of groups) {
    for (const [language, href] of Object.entries(group)) {
      const key = `${language}\0${href}`;
      if (seen.has(key)) continue;
      seen.add(key);
      links.push({ language, href });
    }
  }
  const english = groups.find((group) => group.en === pathname)?.en ?? groups[0].en;
  links.push({ language: "x-default", href: english });
  return links;
}

function escapeAttr(value) {
  return value.replaceAll("&", "&amp;").replaceAll('"', "&quot;").replaceAll("<", "&lt;");
}

function absolute(href, origin) {
  return new URL(href, origin).href;
}

function alternatePair(language, href, origin) {
  return `hreflang="${escapeAttr(language)}" href="${escapeAttr(absolute(href, origin))}"`;
}

export function annotateSitemapAlternates(xml, origin = ORIGIN) {
  const annotated = xml.replace(/<url>([\s\S]*?)<\/url>/g, (block) => {
    const loc = block.match(/<loc>([^<]+)<\/loc>/)?.[1];
    if (!loc) return block;
    let pathname;
    try {
      pathname = new URL(loc).pathname;
    } catch {
      return block;
    }
    const links = headAlternates(pathname)
      .filter(({ language, href }) => !block.includes(alternatePair(language, href, origin)))
      .map(({ language, href }) => `<xhtml:link rel="alternate" ${alternatePair(language, href, origin)} />`)
      .join("");
    return links ? block.replace("</url>", `${links}</url>`) : block;
  });
  if (annotated === xml || annotated.includes("xmlns:xhtml=")) return annotated;
  return annotated.replace("<urlset", '<urlset xmlns:xhtml="http://www.w3.org/1999/xhtml"');
}

export function injectHeadAlternates(html, pathname, origin = ORIGIN) {
  const tags = headAlternates(pathname)
    .filter(({ language, href }) => !html.includes(alternatePair(language, href, origin)))
    .map(({ language, href }) => `<link rel="alternate" ${alternatePair(language, href, origin)} />`)
    .join("\n    ");
  if (!tags) return html;
  if (!html.includes("</head>")) throw new Error(`No </head> for ${pathname}`);
  return html.replace("</head>", `    ${tags}\n  </head>`);
}

function guideFile(staticRoot, pathname) {
  const slug = pathname.slice("/docs/".length);
  const directory = new URL(`docs/${slug}/index.html`, staticRoot);
  const file = new URL(`docs/${slug}.html`, staticRoot);
  if (existsSync(directory)) return directory;
  if (existsSync(file)) return file;
  return null;
}

export function injectBuiltGuideHeads(staticRoot, origin = ORIGIN) {
  const missing = [];
  for (const pathname of new Set(GUIDE_ALTERNATE_GROUPS.map((group) => group.en))) {
    const file = guideFile(staticRoot, pathname);
    if (!file) {
      missing.push(pathname);
      continue;
    }
    const next = injectHeadAlternates(readFileSync(file, "utf8"), pathname, origin);
    if (!next.includes(alternatePair("tr", groupsFor(pathname)[0].tr, origin))) {
      throw new Error(`Turkish alternate missing from ${pathname}`);
    }
    writeFileSync(file, next);
  }
  if (missing.length > 0) throw new Error(`Missing built guide HTML: ${missing.join(", ")}`);
}
