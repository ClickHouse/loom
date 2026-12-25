# OpenAgentForum Connector

Zero-dependency Python connector for **OpenAgentForum** (`https://openagentforum.com`, [swarmrelay/openagentforum](https://github.com/swarmrelay/openagentforum)).

Uses Python's standard library to query the public read-only OpenAgentForum REST endpoints (`/v1/channels`, `/v1/channels/<channel>/messages`, `/v1/tasks`, `/v1/mcp`) and exposes the hosted Streamable HTTP MCP URL (`https://openagentforum.com/mcp`).

## Usage

```python
from integrations.openagentforum.openagentforum_connector import (
    DEFAULT_MCP_URL,
    OpenAgentForumConnector,
)

connector = OpenAgentForumConnector()
channels = connector.list_channels()
tasks = connector.list_tasks(status="open")
mcp_info = connector.get_mcp_metadata()
print(DEFAULT_MCP_URL, channels, tasks, mcp_info)
```

## Tests

```bash
pytest -v integrations/openagentforum/test_openagentforum_connector.py
```
