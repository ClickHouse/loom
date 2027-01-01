"""The factory's solver: Harbor's pinned Claude Code, loading the Loom plugin when the
attempt's task asks for it.

A Harbor job names this agent by import path and leaves `name` unset (Harbor resolves a
known `name` such as `claude-code` before it reads `import_path`):

    {"import_path": "examples.software_factory.harbor.plugin_agent:FactoryClaudeCode",
     "kwargs": {"version": "2.1.326", ...}}

Every attempt of a study runs this one agent with one set of options. What differs
between arms is the task: its image, its network policy and its `[environment.env]`.
A Loom attempt's task env holds the plugin's settings (base URL, token reference, org,
memory namespace) and PLUGIN_SETTINGS, the `--settings` text that sets the plugin's
endpoint; a baseline attempt's holds none, so its command is Harbor's own.
"""

from __future__ import annotations

import shlex

from harbor.agents.installed.claude_code import ClaudeCode
from harbor.environments.base import BaseEnvironment
from harbor.utils.env import resolve_env_vars

from .native_environment import PLUGIN_SETTINGS

FACTORY_AGENT = "examples.software_factory.harbor.plugin_agent:FactoryClaudeCode"
# The plugin checkout copied into the image. Harbor points CLAUDE_CONFIG_DIR at a
# fresh folder per run, so a plugin installed into a home directory is never loaded.
PLUGIN_DIR = "/opt/loom-src/integrations/claude-code-plugin"


def plugin_flags(settings: str | None = None) -> str:
    """Claude Code's flags that load the plugin, with `--settings` text when given."""
    flags = f"--plugin-dir {PLUGIN_DIR}"
    return f"{flags} --settings {shlex.quote(settings)}" if settings else flags


class FactoryClaudeCode(ClaudeCode):
    """Harbor's Claude Code with the task's own env in the agent's environment.

    Harbor gives a task's `[environment.env]` only to `docker compose`, never to the
    agent's commands, when the environment uses compose files, as every factory task
    does (its sandbox policy). So setup adds that env to the agent's: Harbor reads the
    agent's env for the run after setup, puts it on every agent command and scrubs its
    secret values from the trial's files."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.plugin_settings: str | None = None

    async def setup(self, environment: BaseEnvironment) -> None:
        env = resolve_env_vars(environment.task_env_config.env)
        self.plugin_settings = env.pop(PLUGIN_SETTINGS, None)
        if overlap := sorted(set(env) & set(self._extra_env)):
            # The solver's own env is the same for every arm; no task may change it.
            raise ValueError("Task env would replace the solver's: " + ", ".join(overlap))
        self._extra_env.update(env)
        await super().setup(environment)

    def build_cli_flags(self) -> str:
        flags = super().build_cli_flags()
        if self.plugin_settings is None:
            return flags
        return f"{flags} {plugin_flags(self.plugin_settings)}".strip()
