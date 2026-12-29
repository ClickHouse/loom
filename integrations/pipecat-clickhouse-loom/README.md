# ClickHouse Loom for Pipecat

`pipecat-clickhouse-loom` places ClickHouse Loom recall and capture in a Pipecat
pipeline. `LoomMemoryService` is the adapter in the ClickHouse Loom Python SDK
(`loom.integrations.pipecat`). This package re-exports that adapter under the
`pipecat-{vendor}` name Pipecat's community listing requires. It does not carry
a second implementation. Memory stays in your ClickHouse Loom deployment. The
package adds no store.

`pip install 'clickhouse-loom[pipecat]'` still imports the same classes from
`loom.integrations.pipecat`.

ClickHouse, Inc. maintains this package in the
[ClickHouse Loom repository](https://github.com/ClickHouse/loom). This is not an
officially supported ClickHouse product.
[Details](https://github.com/ClickHouse/loom/blob/main/README.md#support)

## Install

Python 3.11 or later.

```bash
uv add pipecat-clickhouse-loom
```

`pip install pipecat-clickhouse-loom` is the same package. It depends on
`clickhouse-loom[pipecat]>=1.4.1,<2`, and that extra installs `pipecat-ai`.

## Use it in a pipeline

Recall sits after the user context aggregator and before the LLM. Capture sits
after the assistant aggregator. Pass the application's existing
`SessionProtection` when you create the agent. One service covers one
conversation.

```python
from pipecat.pipeline.pipeline import Pipeline
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair
from loom import Agent
from pipecat_clickhouse_loom import LoomMemoryService

async with Agent(org="acme", namespace="support", session_protection=protection) as loom_agent:
    memory = LoomMemoryService(loom_agent, user_id="alice")
    context = LLMContext([{"role": "system", "content": "Be helpful."}])
    user, assistant = LLMContextAggregatorPair(context)
    pipeline = Pipeline(
        [
            transport.input(),
            stt,
            user,
            memory.recall_processor(),
            llm,
            tts,
            transport.output(),
            assistant,
            memory.capture_processor(),
        ]
    )
```

`recall_processor` runs `memory.search` on a committed `LLMContextFrame` and
inserts the matches into the shared `LLMContext`. `capture_processor` sends the
turn's user and assistant text to `memory.set_from_messages` when it sees
`LLMContextAssistantTurnFrame`. Audio frames pass through with no ClickHouse
Loom call. The constructor arguments are the SDK adapter's: `user_id`,
`session_id`, `top_k` (default 5), `honour_abstain` (default `True`), and
`defer` (default `True`). The
[frameworks page](https://loom.clickhouse.com/docs/features/integrations/frameworks/#pipecat)
is the contract.

## Run the example

[`examples/text_memory.py`](examples/text_memory.py) is a single file. It runs
one text turn with a fixed reply, so Pipecat needs no audio or model provider.
Recall runs before that reply, and capture receives the completed assistant
turn after it. ClickHouse Loom can still call its configured embedding and
extraction providers.

From a checkout of this repository, with the package installed:

```bash
uv venv .venv-pipecat-clickhouse-loom
uv pip install --python .venv-pipecat-clickhouse-loom/bin/python pipecat-clickhouse-loom
```

Until the package is on PyPI, install the checkout instead:

```bash
uv pip install --python .venv-pipecat-clickhouse-loom/bin/python \
  "./integrations/pipecat-clickhouse-loom"
```

The example opens an existing trusted session pointer. It does not create or
repair one. Set `LOOM_API_KEY` through your application's secret workflow, then:

```bash
export LOOM_BASE_URL="https://loom.example"
export LOOM_ORG="app-org"
export LOOM_NAMESPACE="app-memory"
export LOOM_AGENT="pipecat-text"
export LOOM_USER_ID="user-42"
export LOOM_CONVERSATION_ID="conversation-42"
export LOOM_SESSION_POINTER_FILE="$PWD/application-pointer.json"
.venv-pipecat-clickhouse-loom/bin/python integrations/pipecat-clickhouse-loom/examples/text_memory.py
```

The pointer must already exist and belong to the application. To observe
recall, store a relevant memory for the same user in the permitted namespace
before running. The example does not seed one. Its printed completion message
does not prove recall or storage. The package tests call `run_turn` with a
stand-in agent and do not launch this command against a live deployment.

## Compatibility

Tested with Pipecat 1.16.0. That is the Pipecat version in the SDK example's
recorded native text check
(`sdk/python/examples/pipecat/README.md`). `clickhouse-loom` 1.4.1 requires
`pipecat-ai>=1.16,<1.20`, excluding 1.17 and 1.18, so 1.19.x is in range.
The package job installs Pipecat 1.16.0 and 1.19.0, the published releases
that range allows, and runs this package's tests on each. Those tests do not
repeat the hosted native check. Audio, interruption handling, and a live
deployment run of `examples/text_memory.py` are outside that evidence.

## Maintainer and listing

The Pipecat supported-services row uses maintainer `Community`. The service
page badge names a GitHub account the maintainers choose, that account's
profile URL, and `https://github.com/ClickHouse/loom` (this package lives at
`integrations/pipecat-clickhouse-loom`). After the package is on PyPI, listing
it is a pull request to the Pipecat docs repository:

- Add a row to `api-reference/server/services/supported-services.mdx`. The
  service links to the new page. The setup command is
  `uv add pipecat-clickhouse-loom`. The maintainer cell is `Community`.
- Add a service page with the community-maintained badge, a short overview,
  the install command, prerequisites (a ClickHouse Loom deployment, a writer
  token, and the application's session pointer), the constructor arguments
  above, a pipeline example, and this compatibility note.
- Register the page in `docs.json`, including a redirect.
- Link a 30 to 60 second demo video in the pull request. The processors pass
  audio frames through and do not handle interruptions.
- Post the pull request in Pipecat's `#community-integrations` channel:
  <https://discord.gg/pipecat>.

## Publish

The ClickHouse Loom release workflow publishes `clickhouse-loom`. It does not
publish `pipecat-clickhouse-loom`. Maintainers publish this package after the
change is on `main`.

Build from the repository root:

```bash
uv build integrations/pipecat-clickhouse-loom --out-dir dist/pipecat-clickhouse-loom
```

The version in `pyproject.toml` is the version to publish. A tag
`pipecat-clickhouse-loom-vX.Y.Z` must match that version and point at the
merged commit. PyPI trusted publishing for the project
`pipecat-clickhouse-loom` must allow the `ClickHouse/loom` repository. When
the project does not exist yet, configure a pending publisher in the PyPI
account that will own it. The Langflow extension workflow
(`.github/workflows/langflow-publish.yml`) is the pattern: a GitHub
environment for that publisher, then `pypa/gh-action-pypi-publish` uploads the
wheel and sdist from the tag. This repository does not define that workflow
for this package. Until a maintainer adds it, they publish the built files
from a checkout of that tag with the project's trusted publisher, then check
the public version and an install from PyPI. This change does not upload the
package.

## Changelog

[CHANGELOG.md](CHANGELOG.md)

## License

[Apache-2.0](LICENSE)
