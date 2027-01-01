"""The factory's solver: Harbor's pinned Claude Code, loading the Loom plugin when the
attempt's task asks for it.

A Harbor job names this agent by import path and leaves `name` unset (Harbor resolves a
known `name` such as `claude-code` before it reads `import_path`):

    {"import_path": "examples.software_factory.harbor.plugin_agent:FactoryClaudeCode",
     "kwargs": {"version": <agent.json's version>, ...}}

Every attempt of a study runs this one agent with one set of options. What differs
between arms is the task: its image, its network policy and its `[environment.env]`.
A Loom attempt's task env holds the plugin's settings (`attempt_env`), PLUGIN_SETTINGS
among them, the `--settings` text that sets the plugin's endpoint; a baseline attempt's
holds none, so its command is Harbor's own.
"""

from __future__ import annotations

import shlex

from harbor.agents.installed.claude_code import ClaudeCode
from harbor.environments.base import BaseEnvironment
from harbor.utils.env import resolve_env_vars

from .native_environment import PLUGIN_SETTINGS

# The plugin checkout copied into the image. Harbor points CLAUDE_CONFIG_DIR at a
# fresh folder per run, so a plugin installed into a home directory is never loaded.
PLUGIN_DIR = "/opt/loom-src/integrations/claude-code-plugin"


def plugin_flags(settings: str | None = None) -> str:
    """Claude Code's flags that load the plugin, with `--settings` text when given."""
    flags = f"--plugin-dir {PLUGIN_DIR}"
    return f"{flags} --settings {shlex.quote(settings)}" if settings else flags


class FactoryClaudeCode(ClaudeCode):
    """Harbor's Claude Code with the task's own env in the agent's environment.

    Harbor starts the task's container with its `[environment.env]`, but scrubs secret
    values from the trial's files only by the agent's and the verifiers' env. So setup
    adds the task env to the agent's, which Harbor reads after setup: the attempt's
    token is scrubbed, and the plugin's settings become the command's flags."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.plugin_settings: str | None = None

    def use_task_env(self, task_env: dict[str, str]) -> None:
        """Add a task's env to the agent's and take the plugin's settings from it. The
        hook measurement builds a Loom arm's session the same way."""
        env = resolve_env_vars(task_env)
        self.plugin_settings = env.pop(PLUGIN_SETTINGS, None)
        if overlap := sorted(set(env) & set(self._extra_env)):
            # The solver's configured env is the same for every arm; no task replaces it.
            raise ValueError("Task env would replace the solver's: " + ", ".join(overlap))
        self._extra_env.update(env)

    async def setup(self, environment: BaseEnvironment) -> None:
        self.use_task_env(environment.task_env_config.env)
        await super().setup(environment)

    def build_cli_flags(self) -> str:
        flags = super().build_cli_flags()
        if self.plugin_settings is None:
            return flags
        return f"{flags} {plugin_flags(self.plugin_settings)}".strip()
