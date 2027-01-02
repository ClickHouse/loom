import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import {
  GUIDE_ALTERNATE_GROUPS,
  annotateSitemapAlternates,
  headAlternates,
  injectHeadAlternates,
} from "./guide-alternates.mjs";

const origin = "https://loom.clickhouse.com";

test("every localized answer points back at its English guides", () => {
  const paths = new Set(GUIDE_ALTERNATE_GROUPS.flatMap((group) => Object.values(group)));
  for (const pathname of paths) {
    const alternates = headAlternates(pathname);
    assert.equal(alternates.at(-1).language, "x-default");
    for (const alternate of alternates) {
      if (alternate.language === "x-default") continue;
      const back = headAlternates(alternate.href);
      assert.ok(
        back.some((entry) => entry.href === pathname),
        `${alternate.href} does not list ${pathname}`,
      );
    }
  }
});

test("sitemap and guide head gain the Turkish and Indonesian URLs", () => {
  const guide = "/docs/guides/shared-code-index-and-code-graph-mcp";
  const sitemap = annotateSitemapAlternates(`<urlset><url><loc>${origin}${guide}</loc></url></urlset>`);
  assert.match(sitemap, /xmlns:xhtml=/);
  assert.match(sitemap, new RegExp(`hreflang="tr" href="${origin}/tr/paylasilan-kod-dizini"`));
  assert.match(sitemap, new RegExp(`hreflang="id" href="${origin}/id/indeks-kode-bersama"`));
  const html = injectHeadAlternates(`<head><title>Guide</title></head>`, guide);
  assert.match(html, new RegExp(`<link rel="alternate" hreflang="id" href="${origin}/id/indeks-kode-bersama" />`));
  assert.equal(injectHeadAlternates(html, guide), html);
});

test("English guide frontmatter lists the same localized pages", () => {
  for (const group of GUIDE_ALTERNATE_GROUPS) {
    const file = new URL(`..${group.en.replace(/^\/docs/, "")}.md`, import.meta.url);
    const text = readFileSync(file, "utf8");
    for (const [language, href] of Object.entries(group)) {
      if (language === "en") continue;
      assert.match(text, new RegExp(`hreflang: ${language}\\n\\s+href: ${href}`));
    }
  }
});

test("public routes mount each localized answer", () => {
  const pages = JSON.parse(readFileSync(new URL("./public-pages.json", import.meta.url), "utf8"));
  for (const group of GUIDE_ALTERNATE_GROUPS) {
    for (const href of [group.tr, group.id]) {
      assert.equal(pages[href], `/docs${href}`);
    }
  }
});

test("answer pages do not use dash punctuation", () => {
  const files = [
    "../pages/tr/paylasilan-kod-dizini.astro",
    "../pages/tr/kurumsal-ajanlar-icin-context-plane.astro",
    "../pages/id/indeks-kode-bersama.astro",
    "../pages/id/context-plane-untuk-agen-ai-perusahaan.astro",
    "../pages/tr/home.astro",
    "../pages/id/home.astro",
  ];
  for (const file of files) {
    const text = readFileSync(new URL(file, import.meta.url), "utf8").replace(/^---\r?\n[\s\S]*?\r?\n---\r?\n/, "");
    assert.equal(/[—–]|(?<!-)-{2}(?!-)/.test(text), false, file);
  }
});
