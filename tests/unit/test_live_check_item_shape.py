"""The dashboard's live source client (`frontend/src/api/live.ts`) names the fields the
server's models answer, both ways: a field the server drops, or one the client invents,
fails here before a page reads `undefined`. The client checks of the Live tab's add form
use the server's own patterns, and the defaults it shows and sends for a blank limit are
the server's."""

from __future__ import annotations

import re
from dataclasses import asdict
from pathlib import Path

import pytest
from pydantic import BaseModel

from server.knowledge.domain.catalogue_declaration import CatalogueColumns
from server.live.api import models_catalogues as cat
from server.live.api import models_sources as m
from server.live.domain import model
from server.live.domain.spec import LiveColumnIn

ROOT = Path(__file__).resolve().parents[2]
CLIENT = (ROOT / "frontend/src/api/live.ts").read_text()
WORDS = (ROOT / "frontend/src/lib/liveSources.ts").read_text()

# Each client interface and the model whose answer it reads.
PAIRS: dict[str, type[BaseModel]] = {
    "LiveCheckItem": m.LiveCheckItem,
    "LiveSourceRow": m.LiveSourceRow,
    "LivePendingSpec": m.LivePendingSpec,
    "LiveSpecDiff": m.LiveSpecDiff,
    "LiveOpChange": m.LiveOpChange,
    "LiveHeaderChange": m.LiveHeaderChange,
    "LiveOperationRow": m.LiveOperationCard,
    "LiveColumn": LiveColumnIn,
    "LiveSetSpecAnswer": m.LiveSourceSetSpecOutput,
    "LiveRemoveAnswer": m.LiveSourceRemoveOutput,
    "LiveLimits": m.LiveLimits,
    "PromqlOptions": m.PromqlOptions,
    "LiveMatcher": m.Matcher,
    "LiveCatalogueState": cat.LiveCatalogueState,
    "LiveCataloguePartition": cat.LiveCataloguePartition,
    "LiveCatalogueChange": cat.LiveCatalogueChange,
    "HeldView": cat.HeldView,
    "LiveCatalogueConfirmAnswer": cat.LiveCatalogueConfirmOutput,
    "CatalogueColumns": CatalogueColumns,
}


def _keys(interface: str) -> set[str]:
    found = re.search(rf"export interface {interface}\b[^{{]*\{{(.*?)\n\}}", CLIENT, re.S)
    assert found, f"{interface} is not in frontend/src/api/live.ts"
    body = re.sub(r"/\*.*?\*/|//[^\n]*", "", found.group(1), flags=re.S)
    return set(re.findall(r"^\s*(\w+)\??:", body, re.M))


@pytest.mark.parametrize("interface", sorted(PAIRS))
def test_each_interface_names_its_models_fields(interface: str) -> None:
    fields = set(PAIRS[interface].model_fields)
    keys = _keys(interface)
    assert fields - keys == set(), f"{interface} lacks what the server answers"
    assert keys - fields == set(), f"{interface} names what the server does not answer"


@pytest.mark.parametrize(
    ("name", "pattern"),
    [
        ("OBJECT_RE", model.OBJECT_PATTERN),
        ("VALUE_COLUMN_RE", model.VALUE_COLUMN_PATTERN),
        ("COLUMN_RE", model.COLUMN_PATTERN),
        ("LABEL_RE", m.LABEL_PATTERN),
    ],
)
def test_the_form_checks_each_line_as_the_server_does(name: str, pattern: str) -> None:
    found = re.search(rf"export const {name} =\s*/(.+)/;", WORDS)
    assert found, f"{name} is not in frontend/src/lib/liveSources.ts"
    assert found.group(1) == pattern


def test_the_form_takes_each_limit_default_as_the_server_does() -> None:
    """The form sends a blank limit at `LIMIT_DEFAULTS`, and an add sends no limits while
    they all equal it: a default the server changes would otherwise be stored at the old
    value."""
    found = re.search(r"export const LIMIT_DEFAULTS: LiveLimits = \{(.*?)\n\};", WORDS, re.S)
    assert found, "LIMIT_DEFAULTS is not in frontend/src/lib/liveSources.ts"
    client = {
        name: float(value.replace("_", ""))
        for name, value in re.findall(r"^\s*(\w+): ([\d_.]+),$", found.group(1), re.M)
    }
    assert client == asdict(model.Limits())
