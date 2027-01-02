"""What a Loom arm's project instructions, plugin and hooks add to a session's first
request, read from that request without a provider call, and the baseline's neutral
CLAUDE.md cut to the same length.

For each task, the factory runs its solver's own command in the task's agent images:
once in the image without project instructions (`common`), once per Loom arm in the Loom
image (the arm's plugin flags and task env, on the scope setup made for the measurement)
and once in the baseline image when its neutral text is in place. The container's
`ANTHROPIC_BASE_URL` is `fake_api.py` on its own loopback and its provider key a
placeholder: no provider credential reaches it. The fake saves the session's first main
request and never answers it, so the session stops there, before any end-of-session
hook; the controller copies the request and the session transcript out and removes the
container.

Sizes are characters, since nothing counts tokens offline: the text of the request's
system prompt and message blocks, tools excluded. The neutral text is the vendored
PEP 8 prose cut at the sentence nearest to the Loom arms' mean less the common
image's request. The baseline's request must then be within 2% of that mean, after
at most one more cut that leaves out the text Claude Code wraps around a CLAUDE.md.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path
from statistics import fmean

from .engagement import injections
from .fairness import native_mcp_available, treatment_shown
from .fake_api import user_text
from .native_environment import attempt_env
from .native_metrics import initialization
from .neutral_guidance import cut, source
from .plugin_agent import FactoryClaudeCode
from .project_guidance import task_instruction
from .runtime import task_inputs, write

FAKE_API = Path(__file__).with_name("fake_api.py")
# Any request that left the container would fail authentication, unbilled.
PLACEHOLDER_KEY = "factory-measurement-no-credential"
WORKDIR = "/tmp/factory-measure"
PORT = 18765
WAIT_S = 120
TOLERANCE = 0.02
# Harbor's own setup and command (ClaudeCode.run), with the fake API started first.
SCRIPT = """set -eu
d="$FACTORY_MEASURE_DIR"
mkdir -p "$d/agent"
for folder in debug projects/-app shell-snapshots statsig todos skills; do
  mkdir -p "$CLAUDE_CONFIG_DIR/$folder"
done
python3 -I -c "$FACTORY_MEASURE_API" &
while [ ! -e "$d/ready" ]; do sleep 0.2; done
instruction=$FACTORY_MEASURE_INSTRUCTION
unset FACTORY_MEASURE_API FACTORY_MEASURE_INSTRUCTION
export PATH="$HOME/.local/bin:$PATH"
exec >"$d/agent/claude-code.txt" 2>&1
printf "%s" "$instruction" | claude --verbose --output-format=stream-json {flags} --print || true
touch "$d/exited"
exec sleep 600
"""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def text_chars(content) -> int:
    """The characters of a system prompt or message content: a string, or its text blocks."""
    if isinstance(content, str):
        return len(content)
    return sum(
        len(block.get("text", ""))
        for block in content or []
        if isinstance(block, dict) and block.get("type") == "text"
    )


def request_chars(body: dict) -> int:
    """The characters the model reads in a Messages request, tool definitions excluded."""
    return text_chars(body.get("system")) + sum(
        text_chars(message.get("content")) for message in body.get("messages", [])
    )


def first_request(folder: Path, instruction: str, model: str, *, slot=None) -> dict:
    """The size of the one main request the fake API saved in `folder`, with the hook
    context the session transcript shows. Refuses anything but exactly one request for
    `model` that carries the instruction and the solver's tools and, for a Loom arm's
    `slot`, a session that shows the plugin loaded with both Loom skills, a memory arm's
    primer delivered and the Loom server connected with its tools."""
    found = sorted(folder.glob("main-*.json"))
    if len(found) != 1:
        log = folder / "agent/claude-code.txt"
        tail = log.read_text()[-500:] if log.is_file() else "no session output"
        raise PermissionError(
            f"The measured session made {len(found)} main requests, not one: {tail}"
        )
    raw = found[0].read_bytes()
    body = json.loads(raw)
    if instruction not in user_text(body) or body.get("model") != model or not body.get("tools"):
        raise PermissionError("The saved request is not the session's main request")
    # A session the audit would refuse for an attempt, one without the plugin, a skill,
    # a memory arm's primer or the Loom server, adds less than the arm's attempts do, and
    # the baseline would be cut short.
    if slot is not None:
        shown = initialization(folder)
        if not (
            treatment_shown(shown, loaded=True, memory=slot["memory_enabled"])
            and native_mcp_available(shown, configured=True)
        ):
            raise PermissionError(
                "The measured Loom session lacks the plugin, a skill, the primer or the server"
            )
    side = folder / "side-requests"
    return {
        "request_chars": request_chars(body),
        "system_chars": text_chars(body.get("system")),
        # Not sized, but every arm's provider input count includes them, and a Loom
        # arm's includes the Loom server's.
        "tool_chars": len(json.dumps(body["tools"])),
        "request_file": str(found[0]),
        "request_sha256": sha256(raw),
        "side_requests": int(side.read_text()) if side.exists() else 0,
        "hook_context": injections(folder),
    }


class HookMeasurement:
    """One study's measurement: `agent` is the study's solver (`study.solver_agent`) and
    `runner` runs a measurement container (`provision.Provisioner.run_measurement`)."""

    def __init__(self, plan, agent, output: Path, *, runner):
        self.plan, self.agent, self.runner, self.output = plan, agent, runner, output
        self.neutral = source()
        self.records = {}

    def loom_arms(self, task_id):
        """The task's Loom arms, each with its first scheduled slot."""
        slots = {}
        for slot in self.plan["schedule"]:
            if slot["task_id"] == task_id and slot["mode"] != "baseline":
                slots.setdefault(slot["arm"], slot)
        return slots

    def session(self, slot, instruction):
        """The solver's CLI flags and the container env for one measured session: a Loom
        arm's task env on its measurement scope, or none for the other images."""
        task_env = {}
        if slot is not None:
            scope = self.plan["measurement_scopes"][slot["task_id"]][slot["arm"]]
            task_env = attempt_env(self.plan, slot)
            if task_env["LOOM_ORG"] != scope["org"]:
                raise PermissionError("The measurement scope is in another org")
            task_env["LOOM_API_KEY"] = Path(scope["token_file"]).read_text().strip()
            if scope["memory_namespace"] is not None:
                if any(
                    (binding["org"], binding.get("memory_namespace"))
                    == (scope["org"], scope["memory_namespace"])
                    for binding in self.plan["attempt_scopes"].values()
                ):
                    raise PermissionError("The measurement would write to an attempt's namespace")
                task_env["LOOM_NAMESPACE"] = scope["memory_namespace"]
        # Harbor keeps the logs folder for a trial; this agent only renders its command.
        with tempfile.TemporaryDirectory() as logs:
            agent = FactoryClaudeCode(
                logs_dir=Path(logs),
                model_name=self.agent["model_name"],
                extra_env=self.agent["env"],
                **self.agent["kwargs"],
            )
            agent.use_task_env(task_env)
            flags = agent.build_cli_flags()
            env = {
                **agent.extra_env,
                **agent.resolve_env_vars(),
                # The model Harbor's run command sets; no auth value of Harbor's is read.
                "ANTHROPIC_MODEL": agent._resolved_model_name(),
                "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{PORT}",
                "ANTHROPIC_API_KEY": PLACEHOLDER_KEY,
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                "IS_SANDBOX": "1",
                "CLAUDE_CONFIG_DIR": WORKDIR + "/agent/sessions",
                "FACTORY_MEASURE_DIR": WORKDIR,
                "FACTORY_MEASURE_PORT": str(PORT),
                "FACTORY_MEASURE_INSTRUCTION": instruction,
                "FACTORY_MEASURE_API": FAKE_API.read_text(),
            }
        return flags, env

    def measure(self, task_id, name, image, instruction, slot=None):
        """One session's first request in `image`: a Loom arm's when `slot` is given,
        on the runtime network; otherwise with no network."""
        flags, env = self.session(slot, instruction)
        folder = self.output / task_id / name
        folder.mkdir(parents=True)
        self.runner.run_measurement(
            image,
            env,
            SCRIPT.replace("{flags}", flags),
            network=self.plan["runtime_network"] if slot else "none",
            workdir=WORKDIR,
            folder=folder,
            timeout=WAIT_S,
        )
        row = first_request(folder, instruction, env["ANTHROPIC_MODEL"], slot=slot)
        return {"image": image, **row}

    def match(self, task_id, images, build_baseline):
        """Measure the task's common image and Loom arms, build the baseline image with
        the neutral text cut to their mean (`build_baseline(text)` returns its id) and
        check that its request is within TOLERANCE; returns that image."""
        _, _, task, _ = task_inputs(self.plan, task_id)
        instruction = task_instruction(task.problem)
        common = self.measure(task_id, "common", images["common"], instruction)
        arms = {
            arm: self.measure(task_id, arm, images["loom"], instruction, slot)
            for arm, slot in self.loom_arms(task_id).items()
        }
        target = fmean(row["request_chars"] for row in arms.values())
        wrapper = 0
        for builds in (1, 2):
            text = cut(self.neutral["text"], round(target - common["request_chars"] - wrapper))
            image = build_baseline(text)
            baseline = self.measure(task_id, f"baseline-{builds}", image, instruction)
            difference = baseline["request_chars"] / target - 1
            if abs(difference) <= TOLERANCE:
                break
            # Claude Code wraps a CLAUDE.md in text of its own; cut once more without it.
            wrapper = baseline["request_chars"] - common["request_chars"] - len(text)
        else:
            raise PermissionError(
                f"The baseline's first request for {task_id} is {difference:+.1%} off the "
                "Loom arms' mean"
            )
        self.records[task_id] = {
            "common": common,
            "arms": arms,
            "target_request_chars": target,
            "injected_chars": {
                arm: row["request_chars"] - common["request_chars"] for arm, row in arms.items()
            },
            "baseline": {
                **baseline,
                "neutral_chars": len(text),
                "neutral_sha256": sha256(text.encode()),
                "builds": builds,
            },
            "difference": difference,
        }
        return image

    def freeze(self) -> dict:
        """The measurement's record for the plan."""
        record = {
            "source": {key: value for key, value in self.neutral.items() if key != "text"},
            "unit": "characters of the first request's system prompt and messages",
            "tolerance": TOLERANCE,
            "tasks": self.records,
        }
        write(self.output / "hook-measurement.json", record)
        return record


def public_record(record: dict) -> dict:
    """The measurement's public part: the neutral text's source and, per task, the
    sizes that matched and the tool definitions' characters, which were not sized."""
    return {
        "source": record["source"],
        "unit": record["unit"],
        "tolerance": record["tolerance"],
        "tasks": {
            task_id: {
                "target_request_chars": row["target_request_chars"],
                "baseline_request_chars": row["baseline"]["request_chars"],
                "loom_tool_chars": fmean(arm["tool_chars"] for arm in row["arms"].values()),
                "baseline_tool_chars": row["baseline"]["tool_chars"],
                "neutral_chars": row["baseline"]["neutral_chars"],
                "neutral_sha256": row["baseline"]["neutral_sha256"],
                "difference": row["difference"],
            }
            for task_id, row in record["tasks"].items()
        },
    }
