export const siteUrl = "https://loom.clickhouse.com/";
export const repositoryUrl = "https://github.com/ClickHouse/loom";
export const siteDescription =
  "ClickHouse Loom is the context plane for coding agents: memory, code and docs linked on one self-hosted ClickHouse server. A lesson that names a function or file follows that code and is flagged when it changes.";

// The docs bundle cannot read server.json: Vite treats a relative URL import as
// an asset and the prerender then looks for it under dist. The catalog test
// checks this version against server.json.
export const softwareVersion = "1.4.1";

export const application = {
  "@type": "SoftwareApplication",
  "@id": `${siteUrl}#application`,
  name: "ClickHouse Loom",
  applicationCategory: "DeveloperApplication",
  description: siteDescription,
  url: siteUrl,
  license: "https://www.apache.org/licenses/LICENSE-2.0",
  isAccessibleForFree: true,
  softwareVersion,
  sameAs: [
    repositoryUrl,
    "https://pypi.org/project/clickhouse-loom/",
    "https://www.npmjs.com/package/@clickhouse/loom",
    "https://glama.ai/mcp/servers/ClickHouse/loom",
    "https://registry.modelcontextprotocol.io/v0.1/servers/io.github.ClickHouse%2Floom/versions/latest",
    "https://context7.com/clickhouse/loom",
  ],
  publisher: { "@id": `${siteUrl}#publisher` },
};

export const publisher = {
  "@type": "Organization",
  "@id": `${siteUrl}#publisher`,
  name: "ClickHouse",
  url: "https://clickhouse.com/",
};

export const website = {
  "@type": "WebSite",
  "@id": `${siteUrl}#website`,
  name: "ClickHouse Loom",
  alternateName: "Loom by ClickHouse",
  url: siteUrl,
  publisher: { "@id": publisher["@id"] },
};

export const software = {
  "@type": "SoftwareSourceCode",
  "@id": `${siteUrl}#software`,
  name: website.name,
  description: siteDescription,
  url: siteUrl,
  codeRepository: repositoryUrl,
  license: "https://www.apache.org/licenses/LICENSE-2.0",
  publisher: { "@id": publisher["@id"] },
  mainEntityOfPage: { "@id": `${siteUrl}#page` },
  subjectOf: { "@id": `${siteUrl}docs#page` },
};
