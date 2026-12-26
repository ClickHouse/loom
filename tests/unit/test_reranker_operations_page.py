"""The reranker operations page against the code: its measured CPU profile in the
harness's columns, each row a measurement, the head rule at the index bound the search
computes, the timeout rule at the setting's default, an example entry the settings
accept, and the gate a default reranker waits for.

A defect these fail on: a table edited by hand past what a run gives (a timeout that is
not 1.5 × its p95, a row under the harness's query floor), a head rule whose bound or
figures no longer match the vector leg's candidate chain, a default timeout or excerpt
length the page states that the settings changed, an example the settings refuse or whose
timeout is not its row's, a gate margin the page quotes that the gate changed, a default
reranker set without a paired run, and a page the site does not reach."""

from __future__ import annotations

import re

from bench import rerank_profile, retrieval_gate
from server.knowledge.app import knowledge_search
from server.knowledge.app.search_legs import fused_rows
from server.settings import Settings, rerank_endpoints, rerank_unmatched
from tests.unit._docs_tables import ROOT, section, table

PAGE = ROOT / "docs" / "operations" / "reranker.md"
DEFAULT = "(default CPU profile)"
HEAD = Settings.model_fields["knowledge_search_rerank_top"].default
_MEASURED = ("Queries", "p50 ms", "p95 ms", "Pairs/s", "Timeout s")
# The settings `## Configure an endpoint` sets, in the order `rerank_endpoints` takes them.
ENTRY = ("rerank_endpoints_json", "rerank_endpoint_options_json")
_NUMBER = re.compile(r"\d+(\.\d+)?")
_RUN = "the measured cells come only from a bench/rerank_profile.py --markdown run"


def _rows() -> list[dict[str, str]]:
    return table(PAGE, "### Measured CPU profile", list(rerank_profile.COLUMNS))


def _text(heading: str) -> str:
    """The section's text with its line breaks as spaces, so a wrapped phrase matches."""
    return " ".join(section(PAGE, heading).split())


def page_entry() -> dict[str, str]:
    """Each value of `ENTRY` as the page's `loom settings set` line sets it."""
    text = section(PAGE, "## Configure an endpoint")
    entry: dict[str, str] = {}
    for name in ENTRY:
        [entry[name]] = re.findall(rf"{name} '(\{{.*\}})'", text)
    return entry


def _default_row() -> dict[str, str]:
    """The default class's row at the shipped head, its largest core count, dedicated,
    one call at a time: the row the example entry's timeout comes from."""
    rows = [
        r
        for r in _rows()
        if r["Model"].endswith(DEFAULT)
        and int(r["Head"]) == HEAD
        and r["Placement"] == "dedicated"
        and r["Concurrency"] == "1"
    ]
    return max(rows, key=lambda r: int(r["Cores"]))


def test_the_page_has_the_measured_table() -> None:
    assert _rows(), "the measured CPU profile has no rows"


def test_each_row_is_a_measurement() -> None:
    for row in _rows():
        assert all(_NUMBER.fullmatch(row[c]) for c in _MEASURED), f"{row}: {_RUN}"
        assert int(row["Queries"]) >= rerank_profile.MIN_QUERIES, row
        assert int(row["p50 ms"]) <= int(row["p95 ms"]), row
        assert float(row["Timeout s"]) == rerank_profile.timeout_for(int(row["p95 ms"])), row
        assert row["Placement"] in rerank_profile.PLACEMENTS, row
        assert rerank_profile.HEAD_MIN <= int(row["Head"]) <= rerank_profile.HEAD_MAX, row
        assert int(row["Concurrency"]) >= 1 and int(row["Pairs/s"]) > 0, row


def test_rows_cover_sizes_and_core_counts() -> None:
    rows = _rows()
    sizes = {r["Parameters"] for r in rows}
    assert len(sizes) >= 2, "the profile measures at least two model sizes"
    for size in sizes:
        assert any(r["Parameters"] == size and int(r["Head"]) == HEAD for r in rows), size
    default = [
        r
        for r in rows
        if r["Model"].endswith(DEFAULT)
        and r["Placement"] == "dedicated"
        and r["Concurrency"] == "1"
    ]
    assert len({r["Cores"] for r in default if int(r["Head"]) == HEAD}) >= 2
    widest = max(int(r["Cores"]) for r in default)
    assert len({r["Head"] for r in default if int(r["Cores"]) == widest}) >= 2


def test_head_rule() -> None:
    # The page states the bound at the candidate settings' defaults.
    per_row = Settings.model_fields["vector_hnsw_rescore_multiplier"].default
    ceiling = Settings.model_fields["vector_index_candidate_ceiling"].default
    text = _text("### Head rule")
    bound = knowledge_search.index_head_bound(per_row, ceiling)
    assert "head ≤ budget × pairs per second" in text
    assert f"head ≤ {bound}" in text and "LOOM_KNOWLEDGE_SEARCH_RERANK_TOP" in text
    # the candidate chain the bound comes from, as the page states it
    assert f"fetch {fused_rows(100) // 100} rows for each head row" in text
    assert f"`LOOM_VECTOR_HNSW_RESCORE_MULTIPLIER` ({per_row:g}) candidates for each" in text
    assert f"at most `LOOM_VECTOR_INDEX_CANDIDATE_CEILING` ({ceiling:,})" in text
    assert f"LOOM_KNOWLEDGE_SEARCH_RERANK_TOP` is {HEAD}" in text
    assert HEAD <= bound, "the shipped head takes the vector leg off its index read"


def test_timeout_rule() -> None:
    text = _text("### Timeout rule")
    default = Settings.model_fields["knowledge_search_rerank_timeout_s"].default
    assert "1.5 × p95" in text and "LOOM_RERANK_ENDPOINT_OPTIONS_JSON" in text
    assert f"LOOM_KNOWLEDGE_SEARCH_RERANK_TIMEOUT_S` ({default:g} s)" in text


def test_profile_text_names_the_excerpt_and_harness() -> None:
    text = _text("### Measured CPU profile")
    chars = Settings.model_fields["knowledge_search_rerank_excerpt_chars"].default
    assert f"LOOM_KNOWLEDGE_SEARCH_RERANK_EXCERPT_CHARS` ({chars})" in text
    assert "bench/rerank_profile.py" in text


def test_measure_section_names_the_deployments_excerpt_length() -> None:
    # a deployment with another excerpt length measures at its own
    chars = Settings.model_fields["knowledge_search_rerank_excerpt_chars"].default
    setting_clause = "`LOOM_KNOWLEDGE_SEARCH_RERANK_EXCERPT_CHARS` when it is not"
    assert f"`--excerpt-chars` equal to the deployment's {setting_clause} {chars}:" in _text(
        "## Measure your node"
    )


def test_example_entry() -> None:
    text = section(PAGE, "## Configure an endpoint")
    urls, options = page_entry().values()
    values = Settings(
        _env_file=None, rerank_endpoints_json=urls, rerank_endpoint_options_json=options
    )
    assert rerank_unmatched(values) == []
    [entry] = rerank_endpoints(urls, options).values()
    assert entry.shape == "common"
    row = _default_row()
    timeout = "" if entry.timeout_s is None else f"{entry.timeout_s:g}"
    assert timeout == row["Timeout s"], f"timeout_s is the Timeout s of {row}; {_RUN}"
    assert "LOOM_RERANK_ENDPOINT_TOKENS_JSON" in text
    assert not re.search(r"https?://[^\s\"'`]*[@?]", text), "a URL that carries a credential"


def test_gate_section() -> None:
    text = _text("## Change the default reranker")
    assert "bench/retrieval_gate.py" in text and "--arm-field rerank" in text
    assert f"{abs(retrieval_gate.MARGIN_PP):g} points" in text
    assert f"{retrieval_gate.MIN_QUERIES} queries" in text


def test_no_default_reranker_without_a_report() -> None:
    assert Settings.model_fields["knowledge_search_rerank_default"].default == "", (
        "a default reranker ships only with a passing paired run: "
        "docs/operations/reranker.md, Change the default reranker"
    )


def test_the_page_is_reachable() -> None:
    operations = ROOT / "docs" / "operations"
    assert '"reranker"' in (operations / "meta.ts").read_text(encoding="utf-8")
    assert "(reranker.md)" in (operations / "index.md").read_text(encoding="utf-8")
    for page in ("features/knowledge.md", "features/unified-search.md", "benchmarks/running.md"):
        assert "operations/reranker.md" in (ROOT / "docs" / page).read_text(encoding="utf-8")
