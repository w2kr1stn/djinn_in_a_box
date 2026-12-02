"""Default values and constants for Djinn in a Box configuration."""

from __future__ import annotations

from typing import Final

from djinn_in_a_box.config.declarations import VolumeDeclaration, declaration_error
from djinn_in_a_box.config.models import AgentConfig, AppConfig
from djinn_in_a_box.config.volumes import PROTECTED_INTERNAL_VOLUMES
from djinn_in_a_box.core.exceptions import ConfigValidationError

DESKTOP_RUNTIME_VOLUMES: Final = ("djinn-desktop-dbus", "djinn-desktop-audio")

VOLUME_CATEGORIES: Final[dict[str, list[str]]] = {
    "none": list(DESKTOP_RUNTIME_VOLUMES),
    "cache": [
        "djinn-agent-docker",
        "djinn-uv-cache",
        "djinn-tools-cache",
        "djinn-vscode-server",
    ],
    "data": [
        "djinn-opencode-data",
        "djinn-vscode-workspaces",
        "djinn-packages",
    ],
}
"""Named-volume categories (host-local, not synced across machines)."""


def volume_categories(config: AppConfig | None = None) -> dict[str, list[str]]:
    """Copy the built-ins and add declared volumes without inspecting bind sources."""
    categories = {category: list(names) for category, names in VOLUME_CATEGORIES.items()}
    builtins = {name for names in VOLUME_CATEGORIES.values() for name in names}
    builtins |= PROTECTED_INTERNAL_VOLUMES
    if config is not None:
        for name, declaration in config.mounts.items():
            if isinstance(declaration, VolumeDeclaration):
                actual_name = f"djinn-{name}"
                if actual_name in builtins:
                    raise ConfigValidationError(
                        declaration_error(
                            "mounts",
                            name,
                            f"volume '{actual_name}' conflicts with built-in "
                            f"volume '{actual_name}'",
                        )
                    )
                categories.setdefault(declaration.backup, []).append(actual_name)
    return categories


SYNC_PATHS: Final[dict[str, list[str]]] = {
    "credentials": [
        "claude",
        "codex",
        "opencode",
        "gh",
        # "age" persists age encryption identities at ~/.config/age (age -i);
        # SOPS users point SOPS_AGE_KEY_FILE here. A key store, not a coding CLI.
        "age",
    ],
    "repo-dotfiles": [
        "repo-dotfiles",
    ],
}
"""Bind-mount subdirectories under ${DJINN_CONFIG_ROOT} (optionally mirrored across
machines by the user)."""


DEFAULT_ZONES: Final[dict[str, dict[str, list[str]]]] = {
    "claude": {
        "local": [
            "jobs",
            "cache",
            "file-history",
            "ide",
            "paste-cache",
            "session-env",
            "shell-snapshots",
            "tasks",
            "telemetry",
            "work",
            "sessions",
            "daemon",
            "plugins/marketplaces",
            "plugins/cache",
            "state",
            "feedback",
        ],
        "shared": ["projects", "transcripts"],
    },
    "codex": {
        "local": [
            ".tmp",
            "tmp",
            "cache",
            "log",
            "mcp-oauth-locks",
            "shell_snapshots",
            "plugins/cache",
            "packages",
            "app-server-daemon",
            "app-server-control",
            "thread-writer-locks",
            "tui-thread-reference-capabilities",
            "sqlite",
        ],
        "shared": ["sessions"],
    },
    "opencode": {
        "local": ["node_modules", "native"],
        "shared": [],
    },
    "gh": {
        "local": [],
        "shared": [],
    },
    "age": {
        "local": [],
        "shared": [],
    },
}


KNOWN_CONFIG_ROOT_ENTRIES: Final[dict[str, frozenset[str]]] = {
    "claude": frozenset(
        {
            ".credentials.json",
            "claude.json",
            "settings.json",
            "secrets",
            "plugins",
            "agents",
            "commands",
            "context",
            "scripts",
            "skills",
            "AGENTS.md",
            "CLAUDE.md",
            "backups",
            "history.jsonl",
            "bin-shellcheck",
            "daemon.log",
            "daemon.lock",
            "daemon.status.json",
            "stats-cache.json",
            "gh-pr-status-cache.json",
            "mcp-needs-auth-cache.json",
            ".last-cleanup",
            ".last-update-result.json",
            "plugin-catalog-cache.json",
            "daemon-auth-cooldown",
            "daemon-auth-status.json",
            "policy-limits.json",
            "policy-limits.json.stamp.json",
            "remote-settings.json",
            "security_warnings_state_*.json",
        }
    ),
    "codex": frozenset(
        {
            "auth.json",
            "config.toml",
            "config.example.toml",
            "hooks.json",
            "hooks",
            "rules",
            "memories",
            "version.json",
            ".djinn-workflow-state.json",
            ".personality_migration",
            ".sandbox_migration",
            "agents",
            "context",
            "scripts",
            "skills",
            "AGENTS.md",
            "backups",
            "models_cache.json",
            "history.jsonl",
            "session_index.jsonl",
            "installation_id",
        }
    ),
    "opencode": frozenset(
        {
            "credentials.json",
            "credentials.removed.json",
            "credentials.sync-conflict-*.json",
            "credentials.removed.sync-conflict-*.json",
            ".credentials*.tmp",
            "opencode.json",
            "cli.json",
            "themes",
            "package.json",
            "package-lock.json",
            "seed",
            ".gitignore",
        }
    ),
    "gh": frozenset({"hosts.yml", "config.yml"}),
    "age": frozenset({"keys.txt"}),
}
"""Known top-level config-zone entries as exact names or shell-style patterns."""


CLAUDE_ISOLATION_FLAGS: Final[list[str]] = [
    "--safe-mode",
    "--setting-sources=",
    "--strict-mcp-config",
    "--disable-slash-commands",
    "--tools=",
]


DEFAULT_AGENTS: Final[dict[str, AgentConfig]] = {
    "claude": AgentConfig(
        binary="claude",
        description="Anthropic Claude Code CLI",
        headless_flags=["-p"],
        read_only_flags=["--permission-mode", "plan"],
        write_flags=["--dangerously-skip-permissions"],
        json_flags=["--output-format", "json"],
        model_flag="--model",
        prompt_template='-- "$AGENT_PROMPT"',
    ),
    "codex": AgentConfig(
        binary="codex",
        description="OpenAI Codex CLI",
        headless_flags=["exec"],
        read_only_flags=["--sandbox", "read-only"],
        write_flags=["--dangerously-bypass-approvals-and-sandbox"],
        json_flags=["--json"],
        model_flag="--model",
        prompt_template='-- "$AGENT_PROMPT"',
    ),
    "opencode": AgentConfig(
        binary="opencode",
        description="OpenCode CLI",
        headless_flags=["run"],
        read_only_flags=["--agent", "plan"],
        json_flags=["--format", "json"],
        model_flag="-m",
        prompt_template='-- "$AGENT_PROMPT"',
    ),
    "claude-isolated": AgentConfig(
        binary="claude",
        description=(
            "Claude Code without user or project context: no tools, MCP, hooks, settings or memory"
        ),
        headless_flags=["-p", "--no-session-persistence"],
        read_only_flags=list(CLAUDE_ISOLATION_FLAGS),
        write_flags=list(CLAUDE_ISOLATION_FLAGS),
        json_flags=["--output-format", "json"],
        model_flag="--model",
        prompt_template='-- "$AGENT_PROMPT"',
    ),
}
"""Default agent configurations (used when no user agents.toml exists)."""
