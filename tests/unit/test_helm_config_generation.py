"""The chart's configuration generation: `configGeneration` sets LOOM_CONFIG_GENERATION,
the release revision under an upgrade when it is 0 and `configGenerationFromRevision` is
on (never otherwise, so an upgrade that changes no value restarts no pod), and the setting
named anywhere else fails the render."""

from __future__ import annotations

import shutil
import subprocess

import pytest

from scripts.gates.helm_metadata_egress import CHART, render, required, sets

pytestmark = pytest.mark.skipif(
    not shutil.which("helm"), reason="needs helm (CI's unit runners carry it)"
)


def _generation(*args: str) -> str:
    docs = render(*args)
    web = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "loom")
    env = {
        e["name"]: e.get("value") for e in web["spec"]["template"]["spec"]["containers"][0]["env"]
    }
    return str(env["LOOM_CONFIG_GENERATION"])


def test_the_value_sets_the_generation() -> None:
    assert _generation(*sets("configGeneration=7")) == "7"


def test_the_revision_is_the_generation_only_where_the_operator_turns_it_on() -> None:
    assert _generation() == "0"
    assert _generation("--is-upgrade") == "0"
    by_revision = sets("configGenerationFromRevision=true")
    assert _generation(*by_revision) == "0"  # an install
    # `helm template` renders revision 1
    assert _generation("--is-upgrade", *by_revision) == "1"
    assert _generation("--is-upgrade", *by_revision, *sets("configGeneration=9")) == "9"


@pytest.mark.parametrize(
    "elsewhere",
    [
        ("env.LOOM_CONFIG_GENERATION=3",),
        ("secrets.extra.LOOM_CONFIG_GENERATION=3",),
        ("extraEnv[0].name=LOOM_CONFIG_GENERATION", "extraEnv[0].value=3"),
        ("settingsFile.config_generation=3",),
    ],
)
def test_the_setting_named_elsewhere_fails_the_render(elsewhere: tuple[str, ...]) -> None:
    cmd = ["helm", "template", "loom", str(CHART), *required(), *sets(*elsewhere)]
    done = subprocess.run(cmd, capture_output=True, text=True)
    assert done.returncode != 0
    assert "through configGeneration" in done.stderr
