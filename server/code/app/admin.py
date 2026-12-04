"""code.reindex / code.calibrate handlers (ADMIN, audited)."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Literal

from server.code.api.models_ingest import (
    CodeCalibrateInput,
    CodeCalibrateOutput,
    CodeReindexInput,
    CodeReindexOutput,
)
from server.code.app.common import require_code_intel, resolve_code_identity
from server.code.domain.calibration_probes import Probes, Unit, sample_probes
from server.code.domain.index.repos import repo_for_namespace
from server.code.store.index import CodeRepo
from server.core.errors import NotFoundError, ValidationError
from server.core.paths import REPO_ROOT
from server.observability import degradations
from server.settings import settings

if TYPE_CHECKING:
    from server.memory.app.embedder_calibration import CalibrationResult

logger = logging.getLogger(__name__)

_PROBES_PATH = REPO_ROOT / "bench" / "fixtures" / "code_calibration_probes.jsonl"
# not a setting: below this many probes the distractors' 90th percentile rests on one
# or two pairs, and the fixed corpus is the better estimate
MIN_NAMESPACE_PROBES = 20


async def handle_code_reindex(input: CodeReindexInput) -> CodeReindexOutput:
    """Operator repair: move the git watermark (e.g. back N commits after a
    bad pass, or to a specific sha). The ingest worker re-walks from there;
    all writes are idempotent upserts, so re-walking is always safe. A
    namespace no repository entry indexes is refused: no ingest walks it."""
    require_code_intel()
    org, ns = resolve_code_identity(input.org, input.namespace)
    if not input.git_head or len(input.git_head) != 40:
        raise ValidationError("git_head must be a full 40-char commit sha")
    if repo_for_namespace(org, ns) is None:  # as code.refresh: not configured is a 404
        raise NotFoundError(
            f"namespace {org}/{ns} has no repository entry, so no ingest walks it; "
            "code.repos lists the indexed namespaces"
        )
    repo = CodeRepo()
    previous = await repo.get_state(org, ns, "git_head")
    await repo.set_state(
        org,
        ns,
        "git_head",
        input.git_head,
        detail=f"code.reindex (was {previous[:12]})",
    )
    return CodeReindexOutput(previous_head=previous, new_head=input.git_head)


def _fixture_probes() -> Probes:
    """The fixed query/positive/distractor corpus, for a namespace too small to sample."""
    if not _PROBES_PATH.exists():
        raise ValidationError(f"probe corpus missing: {_PROBES_PATH}")
    probes = Probes()
    for line in _PROBES_PATH.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("//"):
            continue
        probe = json.loads(line)
        q = str(probe["query"])
        probes.positives.append((q, str(probe["positive"])))
        if probe.get("distractor"):
            probes.distractors.append((q, str(probe["distractor"])))
    return probes


async def _namespace_probes(org: str, ns: str) -> Probes:
    """Probes sampled from the namespace's documented functions under the served
    embedding model; empty when the embedder is unavailable, noted in `degraded` so the
    reply names the fixed corpus rather than a namespace read that did not happen."""
    from server.embedding.embedder import get_embedder

    try:
        model = str(get_embedder().model_name)
    except Exception as e:  # noqa: BLE001 — no embedder: the probes come from the fixture
        logger.info("code.calibrate: embedder unavailable (%s)", e)
        degradations.partial("embedder", "calibration_probes_unread", e)
        return Probes()
    size = settings.code_calibrate_probes
    # Most doc comments pass the query filter; five candidates per probe keep a
    # namespace with a few documented strata from running dry.
    documented, pool = await CodeRepo().calibration_units(
        org, ns, model, documented=size * 5, pool=size * 5
    )
    return sample_probes(
        ns,
        [Unit(r["path"], r["context_text"], r["doc"]) for r in documented],
        [Unit(r["path"], r["context_text"]) for r in pool],
        size=size,
    )


def _bounded_by_answers(calibration: CalibrationResult) -> CalibrationResult:
    """`calibration` with its abstain threshold at most the probes' 10th-percentile
    query-to-answer cosine, and the noise floor kept 0.05 under it. Units of one
    repository share its vocabulary, so an unrelated unit scores close to the right one
    and the distractors' 90th percentile alone would abstain on many right answers."""
    abstain = min(calibration.abstain_threshold, calibration.question_fact_p10)
    if abstain >= calibration.abstain_threshold:
        return calibration
    return replace(
        calibration,
        abstain_threshold=abstain,
        noise_floor=min(calibration.noise_floor, abstain - 0.05),
    )


async def handle_code_calibrate(input: CodeCalibrateInput) -> CodeCalibrateOutput:
    """Derive this namespace's calibration and persist it: the code-specific
    abstention thresholds and the confident-hit cosine at the top of the
    `retrieval_confidence` scale. The probes are the namespace's own documented
    functions (the doc comment's first paragraph as the query, the unit without it as
    the positive, a unit from another directory or language as the distractor); a
    namespace with fewer than `MIN_NAMESPACE_PROBES` of them is calibrated on the fixed
    corpus. Cosine distributions for code differ from prose, and from one repository
    to the next: the namespace must not inherit another corpus's gates."""
    require_code_intel()
    org, ns = resolve_code_identity(input.org, input.namespace)
    return await calibrate_namespace(org, ns)


async def calibrate_namespace(org: str, ns: str) -> CodeCalibrateOutput:
    """Derive and persist one code namespace's calibration, for the handler (after its
    auth and identity) and the `code_calibration` worker (under the namespace's own
    customer). The probes are the namespace's own documented functions, or the fixed
    corpus when it has fewer than `MIN_NAMESPACE_PROBES` of them. Raises
    `ValidationError` when the probes are too few or the embedder cannot be probed;
    the stored row stays."""
    from server.memory.app.embedder_calibration import (
        calibrate_embedder,
        persist_namespace_calibration,
    )

    probes = await _namespace_probes(org, ns)
    source: Literal["namespace", "fixture"] = "namespace"
    if min(len(probes.positives), len(probes.distractors)) < MIN_NAMESPACE_PROBES:
        probes, source = _fixture_probes(), "fixture"
    positives, distractors = probes.positives, probes.distractors
    if len(positives) < 5 or len(distractors) < 3:
        raise ValidationError(
            f"probe corpus too small: {len(positives)} positives, "
            f"{len(distractors)} distractors (need >=5 / >=3)"
        )

    calibration = await calibrate_embedder(
        # code question->chunk pairs play both the paraphrase and the
        # question-fact roles: retrieval here IS query->code, there is no
        # separate paraphrase register.
        paraphrase_pairs=positives,
        distractor_pairs=distractors,
        question_fact_pairs=positives,
        paraphrase_pair_purpose="query_document",
    )
    if calibration is None:
        raise ValidationError(
            "calibration probe failed (fake embedder or provider error) — thresholds unchanged"
        )

    calibration = _bounded_by_answers(calibration)
    await persist_namespace_calibration(org, ns, calibration)
    return CodeCalibrateOutput(
        noise_floor=calibration.noise_floor,
        abstain_threshold=calibration.abstain_threshold,
        rerank_skip_above=calibration.rerank_skip_above,
        embedder_model=calibration.embedder_model,
        positives=len(positives),
        distractors=len(distractors),
        probe_source=source,
        strata=probes.strata,
    )
