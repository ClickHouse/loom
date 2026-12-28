"""Load a committed operator configuration before serving or starting workers."""

import asyncio
import json
import logging
from typing import Any

from server.core import deployment_config, embedding_space, settings_overrides
from server.core.background import drain_task_sets
from server.core.ch import get_client, set_query_tag
from server.core.llm_provider import provider_of
from server.core.model_work_gate import get_model_work_gate
from server.core.provider_keys import install_provider_keys
from server.core.secrets_at_rest import SealingUnavailable
from server.embedding import embedder
from server.insights.api.models_provider_setup import ProviderSetupInput
from server.insights.app.provider_credentials import open_configuration, unopened_refusal
from server.insights.domain.provider_rebuild_manifest import RebuildManifest
from server.insights.domain.provider_serving_policy import serving_vector_settings
from server.insights.domain.provider_setup import (
    committed_configuration,
    committed_descendant,
    llm_setup_settings,
    pending_configuration,
)
from server.insights.store.provider_configuration import configurations, generation
from server.llm import client as llm_client
from server.settings import settings

log = logging.getLogger(__name__)

_applied_version = ""
_LLM_FIELDS = set(llm_setup_settings("", "", {}, []))
_environment_settings: dict[str, Any] | None = None
# The stored configuration the gateway check refused (None when it was applied), worded
# when read (`refused_configuration`): /v1/health names its hosts to a platform admin alone.
_refused: ProviderSetupInput | None = None
# The refusal this process last logged, so a pass logs a refusal only when its reason
# changes, as a live setting can change it. No answer reads this value.
_refusal_logged = ""
_maintenance_config_id: str | None = None
# Whether the committed configuration is held unopened, sealed under a sealing root this
# process does not hold: `sealed_configuration_held`.
_sealed_held = False
# Whether a configuration held so opens under none of the roots since answered:
# `held_configuration_unopened`.
_held_unopened = False


def environment_settings() -> dict[str, Any]:
    """Capture only model settings before any dashboard configuration is applied.

    Secrets remain in the deployment environment. Returning a copy prevents
    callers from mutating the reset target accidentally.
    """
    global _environment_settings
    if _environment_settings is None:
        fields = _LLM_FIELDS | {
            *embedding_space.FIELDS,
            "require_real_providers",
            "code_vector_tables",
            "code_search_vector_models",
            "code_search_vector_model_default",
        }
        _environment_settings = settings.model_dump(include=fields)
        _environment_settings["_llm_provider_source"] = settings.llm_provider_source()
    return dict(_environment_settings)


def _environment_embedding() -> dict[str, Any] | None:
    """The env's embedding settings once captured: a dashboard configuration may
    have replaced the live ones since."""
    if _environment_settings is None:
        return None
    return {name: _environment_settings[name] for name in embedding_space.FIELDS}


deployment_config.set_environment_source(_environment_embedding)


def _dashboard_fields() -> list[str]:
    """The model settings a dashboard configuration holds at another value than
    the environment's, for `loom settings list`."""
    if _environment_settings is None:
        return []
    return [
        name
        for name, value in _environment_settings.items()
        if not name.startswith("_") and getattr(settings, name) != value
    ]


settings_overrides.register_source("dashboard", _dashboard_fields)


def _follow_llm_configuration(environment_provider: str) -> None:
    """What follows the LLM an applied configuration puts in force, on every apply path
    (the saved one, the reset to the environment, each process's refresh): the conflict
    resolver's unset switch (`Settings.follow_llm_configuration`) and, under
    LOOM_LLM_PROVIDER=none, a zero failure streak for each worker this process supervises
    that `none` holds (`WorkerSupervisor.publish_llm_holds`), published at once rather
    than at the worker's next look at the setting."""
    from server.workers.supervisor import get_supervisor

    settings.follow_llm_configuration(environment_provider)
    get_supervisor().publish_llm_holds()


def apply_environment_configuration() -> None:
    """Clear dashboard overrides; embedding transitions must already be rebuilt."""
    global _refused, _refusal_logged
    _refused = None  # the environment's settings passed the gateway check at load
    _refusal_logged = ""
    environment = environment_settings()
    for name, value in environment.items():
        setattr(settings, name, value)
    settings._dashboard_embedding = False
    settings._dashboard_local_llm_root = ""
    settings._dashboard_llm_fields = frozenset()
    _follow_llm_configuration(environment["llm_provider"])
    install_provider_keys({})
    llm_client.reset()
    embedder.reset(keep_local=True)


def setup_embedder(setup: ProviderSetupInput) -> embedder.SavedEmbedder:
    """The embedder of the opened saved configuration `setup`, graded over the keys it
    holds, one saved empty too, and then the environment's, as applying it serves it
    (`embedder.saved_embedder`). `loom doctor` and the boot's embedder check before
    enrolling read it; no key's value leaves this function."""
    held: dict[str, bool] = {p: bool(key.get_secret_value()) for p, key in setup.keys.items()}
    return embedder.saved_embedder(setup.embedding.model, setup.embedding.provider, held)


def environment_embedding() -> embedding_space.Identity:
    return embedding_space.identity(environment_settings())


def current_embedding() -> embedding_space.Identity:
    return embedding_space.identity(settings.model_dump())


def gateway_refusal(setup: ProviderSetupInput, *, hosts: bool = True) -> str:
    """Apply the gateway policy to every route in the proposed saved setup. Without
    `hosts`, a refusal names the setting and not the host it found."""
    llm, embedding = setup.llm, setup.embedding
    if llm and llm.provider == "local" and not settings.local_llm_allowed(llm.base_url):
        return (
            "Use a loopback host or list the local LLM host in LOOM_MODEL_ENDPOINT_INSECURE_ALLOWED"
        )
    refusal = settings.gateway_refusal(
        {
            "llm_provider": llm.provider if llm else environment_settings()["llm_provider"],
            "embedding_provider": embedding.provider,
            "embedding_model": embedding.model,
            "embedding_base_url": embedding.base_url,
        },
        local_llm_root=llm.base_url if llm else "",
        hosts=hosts,
    )
    if refusal or not settings.gateway_required() or llm is None:
        return refusal
    models = [*llm.overrides.values(), *(llm.verification_models or [])]
    if any(provider_of(model, llm.model, llm.provider) == "bedrock" for model in models):
        return (
            f"{settings.gateway_required_by()} refuses native Bedrock model overrides: "
            "use the inference gateway"
        )
    return ""


def refused_configuration(*, hosts: bool = False) -> str:
    """Why the stored configuration is not applied; "" when it is. The endpoint host the
    gateway check found is named only with `hosts`: `/v1/health` answers without a token,
    and names it to a platform admin alone."""
    return gateway_refusal(_refused, hosts=hosts) if _refused is not None else ""


def apply_configuration(setup: ProviderSetupInput) -> None:
    """Apply a validated snapshot with no await points or environment mutation.

    Call at startup, or only after admission and workers have drained for a model
    transition. Embedding changes must not be applied to a live old-model index.
    Its callers have run the gateway check (`_refuse`, `_save_locked`).
    """
    environment = environment_settings()
    llm = setup.llm
    if llm is None:
        values = {name: environment[name] for name in _LLM_FIELDS}
        settings._llm_provider_source = environment["_llm_provider_source"]
        settings._dashboard_llm_fields = frozenset()
    else:
        values = llm_setup_settings(
            llm.provider,
            llm.model,
            {str(name): model for name, model in llm.overrides.items()},
            llm.verification_models,
        )
        settings._llm_provider_source = "dashboard"
        settings._dashboard_llm_fields = frozenset(values)
    settings._dashboard_local_llm_root = llm.base_url if llm else ""
    for name, value in values.items():
        setattr(settings, name, value)
    settings.embedding_provider = setup.embedding.provider
    settings.embedding_model = setup.embedding.model
    settings.embedding_dim = setup.embedding.dimensions
    settings.embedding_base_url = setup.embedding.base_url
    settings.embedding_send_dimensions = setup.embedding.send_dimensions
    settings._dashboard_embedding = True
    settings.require_real_providers = True
    _follow_llm_configuration(environment["llm_provider"])
    install_provider_keys(
        {provider: secret.get_secret_value() for provider, secret in setup.keys.items()}
    )
    llm_client.reset()
    embedder.reset(keep_local=True)


def committed_setup(active: dict[str, Any]) -> ProviderSetupInput | None:
    """The setup of the committed configuration `active`, opened from its envelope; None
    for a reset to the environment's. A RuntimeError where the server refuses to start on
    it: an envelope no root this process holds opens, or a reset whose embedding space
    differs from the environment's. SealingUnavailable for an envelope sealed under a
    sealing root this process does not hold: the key manager has not unwrapped it, or the
    root it answered is refused. The load, `served_settings` and the boot's embedder
    check before enrolling (`boot.require_embedder_before_enrolling`) read it."""
    if active["state"] == "environment":
        expected = json.loads(active.get("progress", "{}")).get("environment")
        if expected and embedding_space.identity(json.loads(expected)) != environment_embedding():
            raise RuntimeError(
                "Environment embedding settings differ from the committed reset; "
                "restore the prior environment or rebuild before switching embedding spaces."
            )
        return None
    try:
        return open_configuration(active["envelope"])
    except ValueError:
        raise RuntimeError(f"{unopened_refusal()} before starting Loom.") from None


def sealed_configuration_held() -> bool:
    """Whether this process holds the committed configuration unopened, as it is sealed
    under a sealing root this process does not hold (the key manager has not unwrapped
    it, or the root it answered is refused). Its load holds model work (`hold_sealed`),
    and the refresh loop applies it once the root opens, so which embedder serves is not
    known before; the boot's embedder check after the load (`boot.require_embedder`)
    skips meanwhile."""
    return _sealed_held


def held_configuration_unopened() -> bool:
    """Whether the committed configuration this process held sealed opens under none of its
    sealing roots now one answered (a key rotated without the previous root kept): model
    work stays held and nothing of it applies. `/v1/health` grades it as a saved
    configuration that serves and does not open, as `loom doctor` does
    (`configuration_served`), and `ops.health`'s session line names the hold
    (`ops.unopened_hold_gap`)."""
    return _held_unopened


def configuration_served() -> bool | None:
    """Whether the settings this process loaded are the ones it serves, as
    `HealthState.models_served` grades them: False while the committed configuration is
    held and opens under no root (`held_configuration_unopened`), None while it is held
    sealed (`sealed_configuration_held`), True otherwise."""
    if _held_unopened:
        return False
    return None if _sealed_held else True


def sealed_configuration_unread() -> str:
    """Why which configuration serves is not known here while the committed one is held
    sealed (`sealed_configuration_held`), as `loom doctor` words it: the sealing
    configuration's refusal (`sealing.configuration_refusal`), where there is one, as
    `sealing_root` names it, else that the root is not available; '' otherwise.
    `/v1/health` grades the embedder as the doctor grades that answer: a process held so
    has started, and the saved configuration may serve another embedder once it opens.
    `ops.health`'s session line names the hold itself (`ops.sealed_hold_gap`)."""
    if not _sealed_held:
        return ""
    from server.auth import sealing

    return sealing.configuration_refusal() or str(SealingUnavailable())


def _hold_admission(config_id: str, refusal: str = "") -> None:
    """Close admission for `config_id`; a transition already holding it (a
    refused configuration's hold, an earlier change) hands it over. `refusal`
    is set for a refused configuration's hold and empty for a transition's."""
    global _maintenance_config_id
    gate = get_model_work_gate()
    if _maintenance_config_id is not None and _maintenance_config_id != config_id:
        gate.transfer(_maintenance_config_id, config_id, refusal=refusal)
    else:
        gate.close(config_id, refusal=refusal)
    _maintenance_config_id = config_id


async def _refresh_calibration() -> None:
    """Never reuse the previous embedding space's similarity thresholds."""
    from server.core.vectors import code_tables, codes_state
    from server.memory.app import embedder_calibration

    code_tables.reset()
    codes_state.reset()
    # Read again even when a reading landed meanwhile: a background probe that
    # started before the rebuild may have published the old widths.
    await codes_state.ensure_probed(get_client(), reread=True)

    embedder_calibration.set_calibration(None)
    embedder_calibration.clear_ns_overrides()
    if settings.adaptive_thresholds:
        # The new embedder's shared row when one exists, else a probe.
        await embedder_calibration.adopt_or_probe()
        embedder_calibration.start_refresh_loop()


def _embedding_target(setup: ProviderSetupInput | None) -> tuple[str, str, int, str, bool]:
    """The embedding space a committed configuration serves; None is a reset to the
    environment's."""
    if setup is None:
        return environment_embedding()
    embedding = setup.embedding
    return (
        embedding.provider,
        embedding.model,
        embedding.dimensions,
        embedding.base_url,
        embedding.send_dimensions,
    )


def _serving_settings(
    rows: list[dict[str, Any]], active: dict[str, Any], target: tuple[str, str, int, str, bool]
) -> dict[str, str]:
    """Key rotations inherit the nearest completed embedding recipe in their chain."""
    by_id = {str(row["config_id"]): row for row in rows}
    seen = set()
    row: dict[str, Any] | None = active
    while row is not None:
        identity = str(row["config_id"])
        if identity in seen:
            raise ValueError("Cyclic provider serving configuration")
        seen.add(identity)
        progress = json.loads(row.get("progress", "{}"))
        if "manifest" in progress:
            manifest = RebuildManifest.from_dict(progress["manifest"])
            manifest.require_prepared()
            if (
                str(manifest.job_id) != identity
                or row["state"] not in ("active", "environment")
                or progress.get("phase") != "activate"
                or manifest.embedding_fingerprint != embedding_space.fingerprint(*target)
            ):
                raise ValueError("Serving recipe differs from committed embedding space")
            return serving_vector_settings(
                target[1],
                target[2],
                manifest.prefix_dimensions,
                prior_default=settings.code_search_vector_model_default,
            )
        row = by_id.get(str(row.get("parent_id", "")))
    return {}


def _opened_setup(active: dict[str, Any]) -> ProviderSetupInput | None:
    """`committed_setup(active)` for the load, which ends a hold of model work on a sealed
    configuration once it opens. Where the load refuses to start on it instead, one held
    sealed is held unopened (`held_configuration_unopened`), unless the refusal is a
    reset's to other embedding settings. SealingUnavailable leaves both as they are, for
    the load to decide."""
    global _sealed_held, _held_unopened
    try:
        setup = committed_setup(active)
    except RuntimeError:
        # The load refuses to start on the committed row, so the sealing root is not why it
        # is held: an envelope no root opens, or a reset to other embedding settings.
        _held_unopened = (_sealed_held or _held_unopened) and active["state"] != "environment"
        _sealed_held = False
        raise
    _sealed_held = _held_unopened = False
    return setup


async def load_active_configuration(
    rows: list[dict[str, Any]] | None = None, *, hold_sealed: bool = False
) -> None:
    """Keep unfinished rebuilds closed across refreshes and process restarts.

    `rows` are the configurations the refresh pass read; None reads them here.
    `hold_sealed`, at a serving process's start: a configuration sealed under the sealing
    root, which the key manager has not unwrapped yet, holds model work (503, retried)
    instead of raising SealingUnavailable, and the refresh loop applies it and resumes
    once the root opens.

    This local reconciliation is not a distributed drain acknowledgement. The
    coordinator must separately await deferred writes and all other replicas.
    """
    environment_settings()
    if rows is None:
        rows = await configurations()
    pending = pending_configuration(rows)
    if pending is not None:
        _hold_admission(str(pending["config_id"]))
    active = committed_configuration(rows)
    global _applied_version, _maintenance_config_id, _sealed_held
    if active is None:
        return
    if str(active["version"]) == _applied_version:
        # A live host exception can change without a new provider revision.
        root = settings._dashboard_local_llm_root
        if not root or settings.local_llm_allowed(root):
            return
        _applied_version = ""  # retry this revision until the host is allowed again
    try:
        setup = _opened_setup(active)
    except SealingUnavailable:
        if not hold_sealed:
            raise
        _sealed_held = True
        if pending is None and _maintenance_config_id is None:
            _hold_admission(str(active["config_id"]))
        return
    target = _embedding_target(setup)
    changed = target != current_embedding()
    if setup is not None and _refuse(setup, pending is None, str(active["config_id"])):
        return  # held or kept, retried at the next refresh
    if changed and pending is None and _maintenance_config_id is None:
        _hold_admission(str(active["config_id"]))
    serving = _serving_settings(rows, active, target)
    gate = get_model_work_gate()
    if _maintenance_config_id is not None:
        if gate.active or not await drain_task_sets(timeout_s=0):
            return  # Existing work finishes with its old clients; retry next refresh.
        if pending is None and not committed_descendant(
            rows, str(active["config_id"]), _maintenance_config_id
        ):
            raise RuntimeError("Model transition has no matching committed configuration")
    if setup is None:
        apply_environment_configuration()
    else:
        apply_configuration(setup)
    for name, value in serving.items():
        setattr(settings, name, value)
    if pending is None and _maintenance_config_id is not None:
        from server.embedding._cache import clear_for_model_transition

        clear_for_model_transition()
        # Retry calibration even if a previous attempt already installed the
        # target clients before failing. Admission remains closed meanwhile.
        await _refresh_calibration()
        gate.resume(_maintenance_config_id)
        _maintenance_config_id = None
    _applied_version = str(active["version"])


class ServedSettingsRefused(RuntimeError):
    """The stored configuration holds model work: no read is served under a model."""


# The embedding and serving vector fields a committed configuration sets.
SERVED_FIELDS = (
    *embedding_space.FIELDS,
    "code_vector_tables",
    "code_search_vector_models",
    "code_search_vector_model_default",
)


def served_settings(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The values of SERVED_FIELDS that `load_active_configuration` sets for `rows`,
    the environment's where no configuration is committed. Read-only: it takes no gate,
    drains nothing, installs no key and calibrates nothing, so an operator tool can read
    under the model the server serves. ServedSettingsRefused where the server holds model
    work (a pending configuration, a setup the gateway check refuses); the RuntimeError
    or ValueError `load_active_configuration` raises where the server refuses to start
    (an envelope it cannot open, a reset or recipe that differs from the space)."""
    served = {name: environment_settings()[name] for name in SERVED_FIELDS}
    pending = pending_configuration(rows)
    if pending is not None:
        raise ServedSettingsRefused(
            f"model configuration {pending['config_id']} is {pending['state']}: model work is held"
        )
    active = committed_configuration(rows)
    if active is None:
        return served
    setup = committed_setup(active)
    target = _embedding_target(setup)
    if setup is not None:
        if refusal := gateway_refusal(setup):
            raise ServedSettingsRefused(f"saved model configuration not applied: {refusal}")
        # A reset serves the environment's values as they are, not their identity.
        served.update(zip(embedding_space.FIELDS, target, strict=True))
    served.update(_serving_settings(rows, active, target))
    return served


def _refuse(setup: ProviderSetupInput, hold: bool, config_id: str) -> bool:
    """Whether the gateway check refuses the committed `setup`, as it refuses
    it at load. Then nothing of it applies, its serving vector settings
    included. A refused setup never takes effect: the index may use its space.
    Unless a queued row holds requests already (`hold` false), model work
    stays held until a configuration the check accepts replaces it."""
    global _refused, _refusal_logged
    refusal = gateway_refusal(setup, hosts=True)
    if refusal and refusal != _refusal_logged:
        log.error("saved model configuration not applied: %s", refusal)
    _refusal_logged = refusal
    # The routes alone: the gateway check reads no key, so none is kept past this pass.
    _refused = setup.model_copy(update={"keys": {}}) if refusal else None
    if refusal and hold:
        # An ordinary transition hold (taken over from any change still holding
        # it): what replaces it takes it over, and its commit resumes it. Until
        # then requests are refused, not asked to retry.
        _hold_admission(config_id, refusal)
    return bool(refusal)


async def refresh_loop() -> None:
    """Every web/worker process sees committed key and model rotations. Under Postgres a
    pass reads the `providers` generation and the rows only once it moved; the rows held
    are applied and coordinated every pass all the same, since a setup held back or a
    drain still running is retried at the next one."""
    set_query_tag("boot.provider_configuration_refresh")
    held: tuple[int | None, list[dict[str, Any]]] | None = None
    while True:
        await asyncio.sleep(3)
        try:
            # The generation before the rows: a write between the two is read next pass.
            # ClickHouse-only keeps none and reads the rows every pass.
            seen = await generation()
            if held is None or seen is None or held[0] != seen:
                held = (seen, await configurations())
            rows = held[1]
            await load_active_configuration(rows)
            from server.insights.app.provider_coordinator import coordinate_once

            await coordinate_once(rows)
        except SealingUnavailable:
            pass  # Health's `sealing_root` names it; the pass after the unwrap applies it
        except Exception:  # noqa: BLE001 — retain last good settings on transient DB/decryption failures
            log.warning(
                "Model configuration refresh failed; retaining last successfully loaded settings"
            )
