"""The lite workflow is valid YAML with each key once, a final tag publishes both wheels
from the `publish` job, and the integration suite on Lite runs on a manual dispatch."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/lite.yml"


class _UniqueKeys(yaml.SafeLoader):
    """A loader that refuses a key repeated in one mapping, as GitHub does."""


def _mapping(loader: _UniqueKeys, node: yaml.MappingNode) -> dict[Any, Any]:
    seen: set[Any] = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node)
        if key in seen:
            raise yaml.constructor.ConstructorError(
                None, None, f"{key!r} is already defined", key_node.start_mark
            )
        seen.add(key)
    return loader.construct_mapping(node)


_UniqueKeys.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def _jobs() -> dict[str, Any]:
    return dict(yaml.load(WORKFLOW.read_text(), Loader=_UniqueKeys)["jobs"])


def test_a_final_tag_publishes_both_wheels_from_the_publish_job() -> None:
    publish = _jobs()["publish"]
    assert publish["environment"]["name"] == "pypi-lite"
    assert publish["permissions"] == {"id-token": "write"}
    assert publish["needs"] == ["build", "scan", "smoke"]
    assert "github.event_name == 'push'" in publish["if"]
    assert any(
        str(step.get("uses", "")).startswith("pypa/gh-action-pypi-publish@")
        for step in publish["steps"]
    )


def test_the_integration_suite_on_lite_runs_on_a_manual_dispatch_alone() -> None:
    integration = _jobs()["integration"]
    assert integration["if"] == "${{ github.event_name == 'workflow_dispatch' }}"
    assert "permissions" not in integration and "environment" not in integration
    assert [step.get("run") for step in integration["steps"]][-1] == "make test-integration-lite"
