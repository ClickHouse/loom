"""Audit native task inputs and passive receipts without changing agent behavior."""

from __future__ import annotations

import hashlib
import tomllib
from pathlib import Path

from examples.software_factory.factory.model import digest

from .index import select_snapshot
from .mcp_qualification import verify_catalog
from .memory import validate_history_certificate
from .native_environment import FACTORY_AGENT, attempt_env, claude_code_options
from .project_guidance import agent_image, task_instruction
from .runtime import read, tree_sha256, verify, write
from .scopes import selected_scopes


def native_mcp_available(result, *, configured):
    status = result.get("loom_connection_at_start")
    tools = result.get("loom_tools_advertised")
    if type(tools) is not int:
        return False
    if configured:
        return status == "connected" and tools > 0
    return status == "disabled" and tools == 0


def treatment_shown(result, *, loaded, memory):
    """A Loom session shows the plugin loaded with both Loom skills listed and, in a
    memory arm, its SessionStart primer delivered; a baseline session none of it. A
    code-only arm's primer is not checked: the plugin prints none when the MCP connection
    already carries the code scope, and a scope line when its lookup was slower."""
    flags = ("loom_plugin_loaded", "loom_code_skill_loaded", "loom_memory_skill_loaded")
    if memory or not loaded:
        flags += ("loom_primer_delivered",)
    return all(result.get(flag) is loaded for flag in flags)


def plugin_treatment(result, tree, frozen, *, loaded, memory):
    """A Loom attempt ran the frozen plugin (`treatment_shown`), and a baseline attempt
    none of it. Both images were built from the same context, whose plugin tree must be
    the frozen one."""
    return (
        treatment_shown(result, loaded=loaded, memory=memory)
        and tree_sha256(tree) == frozen["tree_sha256"]
    )


def plugin_plane(result, qualified):
    """The Loom tools the session listed at start are all in the catalog setup qualified
    for the attempt's plane: a code-only session that listed a memory tool ran the
    plugin on the wrong plane. An empty list passes here; `native_mcp_available` refuses
    a Loom session that listed no Loom tool."""
    names = result.get("loom_tool_names")
    return names is not None and set(names) <= set(qualified.get("tool_names") or ())


def fairness_status(protocol):
    path = Path(protocol["output_root"]) / "fairness-audit.json"
    if not path.exists():
        return None
    audit = read(path)
    return (
        audit.get("protocol_sha256") == digest(protocol)
        and len(audit["attempts"]) == len(protocol["schedule"])
        and audit.get("passed") is True
    )


def index_certificate_matches(protocol):
    certificate = Path(protocol["index_certificate_file"])
    frozen = read(certificate)
    expected = [
        (binding["task_id"] + ":" + binding["index_tier"], binding)
        for binding in protocol["attempt_scopes"].values()
        if binding["index_tier"] is not None
    ]
    return (
        hashlib.sha256(certificate.read_bytes()).hexdigest() == protocol["index_certificate_sha256"]
        and frozen.get("schema_version") == 1
        and set(frozen["scopes"]) == {key for key, _ in expected}
        and digest(read(protocol["index_content_file"])) == protocol["index_content_sha256"]
        and all(
            all(
                frozen["scopes"][key].get(field) == value
                for field, value in {
                    "org": binding["org"],
                    "namespace": binding["code_namespace"],
                    "repo": protocol["tasks"][binding["task_id"]]["repository"],
                    "git_head": binding["base_commit"],
                    "build_commit": protocol["server_commit"],
                    "source_scope": binding["source_scope"],
                    "compiler_rows": binding["compiler_rows"],
                }.items()
            )
            for key, binding in expected
        )
    )


def audit_fairness(protocol, entries, *, billing=None):
    verify(protocol)
    root = Path(protocol["output_root"])
    checks, seen = [], set()
    certificate = index_certificate_matches(protocol)
    qualified = verify_catalog(protocol)
    for entry in entries:
        order, result = entry["order"], entry["result"]
        slot = protocol["schedule"][order]
        task = root / "tasks" / f"slot-{order:02d}"
        config = tomllib.loads((task / "task.toml").read_text())
        public = next(
            row
            for row in read(protocol["historical_manifest"])["tasks"]
            if row["task_id"] == slot["task_id"]
        )
        if slot["memory_enabled"]:
            validate_history_certificate(protocol, slot, protocol["attempt_scopes"][str(order)])
        scopes = selected_scopes(protocol, slot)
        expected = select_snapshot(read(root / "index-content.json"), scopes)
        trial = Path(result["harbor_trial"])
        raw = read(trial / "result.json")
        agent = raw["config"]["agent"]
        loom = slot["mode"] != "baseline"
        build = root / "builds" / slot["task_id"] / "agent"
        baseline_guidance = build / "workspace/CLAUDE.md"
        neutral = protocol["neutral_guidance"]
        matched = neutral["tasks"][slot["task_id"]]
        row = {
            "order": order,
            "unique_attempt": order not in seen,
            "public_prompt": (task / "instruction.md").read_bytes()
            == task_instruction(public["problem"]).encode("utf-8"),
            "frozen_solver": agent.get("import_path") == FACTORY_AGENT and not agent.get("name"),
            "same_model": agent.get("model_name") == protocol["model_id"],
            "same_solver_options": agent.get("kwargs")
            == claude_code_options(protocol["solver"], protocol["attempt_budget_usd"]),
            "expected_agent_image": config["environment"]["docker_image"]
            == agent_image(protocol["harbor_images"], slot),
            # The repository has no CLAUDE.md of its own; Loom's instructions and the
            # baseline's neutral text are the frozen ones.
            "project_guidance_scope": (
                not baseline_guidance.exists()
                and not baseline_guidance.is_symlink()
                and hashlib.sha256((build / "loom-guidance/CLAUDE.md").read_bytes()).hexdigest()
                == protocol["project_guidance"]["sha256"]
                and hashlib.sha256((build / "neutral-guidance/CLAUDE.md").read_bytes()).hexdigest()
                == matched["baseline"]["neutral_sha256"]
            ),
            "baseline_length_matched": abs(matched["difference"]) <= neutral["tolerance"],
            "native_mcp_available": native_mcp_available(result, configured=loom),
            # The plugin brings the one Loom MCP entry; the task declares none.
            "plugin_env": "mcp_servers" not in config["environment"]
            and config["environment"].get("env", {}) == attempt_env(protocol, slot),
            "plugin_treatment": plugin_treatment(
                result,
                build / "loom-plugin",
                protocol["loom_plugin"],
                loaded=loom,
                memory=slot["memory_enabled"],
            ),
            "plugin_plane": not loom or plugin_plane(result, qualified.get(str(order), {})),
            "source_certificate": certificate,
            "index_immutable": all(
                read(root / f"live-index-{when}-{order:02d}.json") == expected
                for when in ("before", "after")
            ),
            "native_trajectory": (trial / "agent/trajectory.json").exists(),
            "no_factory_loop": not (trial / "agent/factory-result.json").exists(),
            "billing_evidence": (billing or {})
            .get("attempts", {})
            .get(str(order), {})
            .get("proof_status")
            == "known",
        }
        seen.add(order)
        row["passed"] = all(value is True for key, value in row.items() if key != "order")
        checks.append(row)
    receipt = {
        "protocol_sha256": digest(protocol),
        "auditor_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "attempts": checks,
        "passed": len(checks) == len(protocol["schedule"]) and all(row["passed"] for row in checks),
    }
    write(root / "fairness-audit.json", receipt)
    return receipt
