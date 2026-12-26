---
title: ClickHouse Loom with Continue, Cline, Zed, and Goose
description: Connect Continue, Cline, Zed, or Goose to ClickHouse Loom over MCP so coding agents share memory linked to your code, the code index, and documents.
seo:
  title: Memory MCP server for Continue, Cline, Zed, and Goose — ClickHouse Loom
---

# Connect Continue, Cline, Zed, and Goose to ClickHouse Loom

ClickHouse Loom is the context plane for coding agents: memory, the code index, and documents on one self-hosted server, so a lesson that names code is flagged when that code changes.

Any MCP client can connect over Streamable HTTP at `<loom>/mcp?toolset=coding`. A single-user server on this machine is `http://localhost:7777/mcp?toolset=coding` and takes no token. A team server is `https://loom.example.com/mcp?toolset=coding` with an `Authorization: Bearer <JWT>` header. Clients on the same server and namespace share memories, code links, decisions, and document search. The `coding` toolset is the one a coding client lists ([choosing a toolset](mcp-clients.md#choosing-a-toolset)).

## Continue

Add ClickHouse Loom to Continue's `config.yaml` (`~/.continue/config.yaml`, or `%USERPROFILE%\.continue\config.yaml` on Windows):

```yaml
mcpServers:
  - name: ClickHouse Loom
    type: streamable-http
    url: https://loom.example.com/mcp?toolset=coding
    requestOptions:
      headers:
        Authorization: "Bearer ${{ secrets.LOOM_TOKEN }}"
```

`type: streamable-http` is Continue's Streamable HTTP transport. `requestOptions.headers` sends the same header map a model entry uses, and `${{ secrets.LOOM_TOKEN }}` is a Continue secret. For a local single-user server, set `url` to `http://localhost:7777/mcp?toolset=coding` and omit `requestOptions`.

A block file in `.continue/mcpServers/` needs `name`, `version`, and `schema` at the top of the file, then the same `mcpServers` list.

## Cline

In Cline's MCP settings (`cline_mcp_settings.json`), add a Streamable HTTP server. The CLI reads `~/.cline/data/settings/cline_mcp_settings.json` (or the file `CLINE_MCP_SETTINGS_PATH` names). In the IDE, **Configure MCP Servers** opens the extension's `cline_mcp_settings.json`.

```json
{
  "mcpServers": {
    "loom": {
      "type": "streamableHttp",
      "url": "https://loom.example.com/mcp?toolset=coding",
      "headers": {
        "Authorization": "Bearer <JWT>"
      }
    }
  }
}
```

`type` is `streamableHttp`. Leaving it out selects Cline's legacy SSE transport. For a local single-user server, use `http://localhost:7777/mcp?toolset=coding` and omit `headers`.

The same entry from the CLI:

```bash
cline mcp add loom "https://loom.example.com/mcp?toolset=coding" --transport http --header "Authorization: Bearer <JWT>" --yes
```

`--transport http` is the Streamable HTTP transport. Drop `--header` for a local single-user server.

`loom install --client cline` writes a different entry: an `mcp-remote` command in the VS Code extension file (`~/.config/Code/User/globalStorage/saoudrizwan.claude-dev/settings/cline_mcp_settings.json` on Linux). The JSON above is the native Streamable HTTP shape for either settings file.

If you also use Cline hooks, see the instruction block note in [AGENTS.md and CLAUDE.md](agent-instructions.md#the-block).

## Zed

In Zed `settings.json`, add ClickHouse Loom under `context_servers`. On macOS and Linux that file is `~/.config/zed/settings.json`. On Windows it is `%APPDATA%\Zed\settings.json`. Zed's remote server entry is `url` plus `headers`:

```json
{
  "context_servers": {
    "loom": {
      "url": "https://loom.example.com/mcp?toolset=coding",
      "headers": {
        "Authorization": "Bearer <JWT>"
      }
    }
  }
}
```

For a local single-user server, set `url` to `http://localhost:7777/mcp?toolset=coding`. Zed starts its MCP OAuth flow when a remote server has no `Authorization` header, so omit `headers` only when that server signs in by browser. A single-user server accepts a bearer token in the header. `loom install --client zed` writes this entry. The file may contain comments and trailing commas.

## Goose

Add ClickHouse Loom as a Goose extension. Run `goose configure`, choose **Add Extension**, then **Remote Extension (Streamable HTTP)**, and set the `Authorization` header when asked. Or add this under `extensions` in `~/.config/goose/config.yaml` (`%APPDATA%\Block\goose\config\config.yaml` on Windows):

```yaml
extensions:
  loom:
    name: loom
    type: streamable_http
    enabled: true
    uri: https://loom.example.com/mcp?toolset=coding
    headers:
      Authorization: "Bearer <JWT>"
    timeout: 300
```

The endpoint field is `uri` and the type is `streamable_http`. For a local single-user server, set `uri` to `http://localhost:7777/mcp?toolset=coding` and omit `headers`.

A stdio extension reaches the same URL through `mcp-remote`. Goose's stdio entry uses `cmd` and `args`:

```yaml
extensions:
  loom:
    name: loom
    type: stdio
    enabled: true
    cmd: npx
    args:
      - -y
      - mcp-remote
      - https://loom.example.com/mcp?toolset=coding
      - --header
      - "Authorization: Bearer <JWT>"
    timeout: 300
```

For a plain-HTTP server on this machine, add `--allow-http` before `--header`.

## Check shared recall

1. Save a lesson that names a function or file from one client.
2. Open a second client pointed at the same server and a token that can read that namespace.
3. Ask it for lessons about that file. A lesson that comes back carries `code_state`: `fresh`, `moved`, `changed`, `unresolved`, or `missing`.

Those states are defined in [memory linked to code](../../use-cases/memory-linked-to-code.md). To check save and recall through two sessions, follow [verify shared memory through MCP](mcp-clients.md#verify-shared-memory-through-mcp).

## When not to pick ClickHouse Loom

Do not pick ClickHouse Loom when memories never name code symbols or files, or when you want a managed memory API inside an application you ship rather than a self-hosted server for coding agents.

## Related

- [MCP clients](mcp-clients.md)
- [Agent instructions](agent-instructions.md)
- [Memory linked to code](../../use-cases/memory-linked-to-code.md)
