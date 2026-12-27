#!/usr/bin/env node
// What the Claude Code plugin reads of answers and settings a real Loom server
// served, for tests/integration/test_plugin_per_item.py to compare with what
// the server meant.
//
//   node per-item-readings.mjs < {"endpoints": [{url, setting}], "writes": [answer]}
//
// For each endpoint, the `include_per_item` the plugin reads from that MCP URL
// (parseEndpoint's `includePerItem`: "own", true, false, null for none or
// "invalid") and the line the SessionStart primer says of it under
// `automatic_per_item: setting` (endpointPerItemNotice, "" for none). For each
// write's answer, the keys a save report counts as kept in the person's own
// memories alone (asideKeys) and where it lists them (keptHomes). The report,
// on standard output, is {"endpoints": [{url, setting, reading, notice}],
// "aside": [[key]], "homes": [[{namespace, user_id}]]}.
import { fileURLToPath } from "node:url";

import { parseEndpoint } from "../../lib/mcp-endpoint.mjs";
import { endpointPerItemNotice } from "../../lib/plugin-options.mjs";
import { asideKeys, keptHomes } from "../../lib/save-report.mjs";

const CC = fileURLToPath(new URL("../..", import.meta.url));

let raw = "";
for await (const chunk of process.stdin) raw += chunk;
const { endpoints = [], writes = [] } = JSON.parse(raw);
// Claude Code's install of the plugin, its option set and no config file.
const install = (url, setting) => ({
  CLAUDE_PLUGIN_ROOT: CC,
  CLAUDE_PLUGIN_OPTION_SERVER_URL: url,
  CLAUDE_PLUGIN_OPTION_AUTOMATIC_PER_ITEM: setting,
});
process.stdout.write(
  JSON.stringify({
    endpoints: endpoints.map(({ url, setting }) => ({
      url,
      setting,
      reading: parseEndpoint(url).includePerItem,
      notice: endpointPerItemNotice(install(url, setting), {}),
    })),
    aside: writes.map((answer) => asideKeys(answer)),
    homes: writes.map((answer) => keptHomes(answer)),
  }),
);
