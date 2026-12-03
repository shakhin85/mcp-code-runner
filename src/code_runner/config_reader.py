"""
Reads Claude Code's global config and extracts MCP server configurations.

Supports:
- Global servers from ~/.claude/.config.json (Claude Code ≥2.1.276),
  falling back to ~/.claude.json when the former is absent
- Project servers from .claude/settings.json AND .mcp.json
- Auto-detection of project dir via CLAUDE_PROJECT_DIR env var
  or by walking the process tree on Linux (/proc)
"""

import json
import logging
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

logger = logging.getLogger(__name__)

HEADERS_HELPER_TIMEOUT = 10  # seconds
EXCLUSIVE_INDEX_FLAGS = frozenset({"cache-dir", "dump"})


@dataclass
class ServerConfig:
    name: str
    transport: Literal["stdio", "http"]
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    url: str = ""  # for HTTP servers


def get_claude_config_path() -> Path:
    # Same file Claude Code reads: ~/.claude.json is only a rollback copy
    # once ~/.claude/.config.json exists (SHA-492).
    live = Path.home() / ".claude" / ".config.json"
    return live if live.exists() else Path.home() / ".claude.json"


def _detect_project_dir() -> Path:
    """Detect the Claude Code session project directory.

    Priority:
    1. CLAUDE_PROJECT_DIR env var (explicit override)
    2. Walk process tree on Linux — find first ancestor whose cwd
       contains .claude/settings.json or .mcp.json
    3. Fall back to Path.cwd()
    """
    if env_dir := os.environ.get("CLAUDE_PROJECT_DIR"):
        path = Path(env_dir)
        if path.is_dir():
            logger.info(f"Project dir from CLAUDE_PROJECT_DIR: {path}")
            return path

    # Walk process tree on Linux
    try:
        pid = os.getpid()
        seen: set[int] = set()
        while pid > 1 and pid not in seen:
            seen.add(pid)
            proc_cwd = Path(f"/proc/{pid}/cwd").resolve()
            if (
                (proc_cwd / ".claude" / "settings.json").exists()
                or (proc_cwd / ".mcp.json").exists()
            ):
                logger.info(f"Project dir detected from pid {pid}: {proc_cwd}")
                return proc_cwd
            # Read parent PID from /proc/pid/status
            for line in Path(f"/proc/{pid}/status").read_text().splitlines():
                if line.startswith("PPid:"):
                    pid = int(line.split()[1])
                    break
            else:
                break
    except (OSError, ValueError):
        pass

    fallback = Path.cwd()
    logger.debug(f"Project dir fallback to cwd: {fallback}")
    return fallback


def _get_project_config_paths() -> list[Path]:
    """Return paths to project-level MCP config files."""
    project_dir = _detect_project_dir()
    return [
        project_dir / ".claude" / "settings.json",
        project_dir / ".mcp.json",
    ]


def _expand_env(env: dict) -> dict[str, str]:
    """Expand ${VAR}/$VAR references in env values from the current environment.

    Claude Code expands these when spawning servers directly; code-runner spawns
    child servers itself, so it must do the same or children receive the literal
    "${VAR}" string (e.g. postgres -> 'missing "=" after "${POSTGRES_..._URI}"').
    Unknown vars are left as-is by expandvars (current broken behaviour, no worse).
    """
    return {k: os.path.expandvars(v) if isinstance(v, str) else v for k, v in env.items()}


def _helper_headers(name: str, command: str) -> dict[str, str]:
    """Run a Claude Code `headersHelper`: a shell command printing a JSON object of headers.

    Без него http-сервер с токеном в helper получал 401, а клиент MCP ждал его
    до CONNECTION_TIMEOUT — stdio-запуск не укладывался в 30 с (SHA-1082).
    """
    try:
        out = subprocess.run(
            command, shell=True, capture_output=True, text=True,
            timeout=HEADERS_HELPER_TIMEOUT, check=True,
        ).stdout
        headers = json.loads(out)
    except (subprocess.SubprocessError, OSError, json.JSONDecodeError) as e:
        logger.warning(f"headersHelper of '{name}' failed: {type(e).__name__}")
        return {}
    if not isinstance(headers, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in headers.items()
    ):
        logger.warning(f"headersHelper of '{name}' printed no JSON object of strings")
        return {}
    return headers


def _holds_exclusive_index(args: list[str]) -> bool:
    flags = {arg.split("=", 1)[0].lstrip("-") for arg in args if arg.startswith("-")}
    return not EXCLUSIVE_INDEX_FLAGS.isdisjoint(flags)


def _parse_servers(
    data: dict,
    skip: set[str],
    servers: dict[str, ServerConfig],
) -> None:
    """Parse mcpServers from a config dict into servers. Skips already-present names."""
    raw_servers: dict = data.get("mcpServers", {})

    for name, cfg in raw_servers.items():
        if name in skip or name in servers:
            continue

        if cfg.get("disabled", False):
            continue

        transport = cfg.get("type", "stdio")

        if transport == "http":
            helper = cfg.get("headersHelper")
            servers[name] = ServerConfig(
                name=name,
                transport="http",
                url=cfg.get("url", ""),
                # Claude Code хранит заголовки http-сервера в "headers";
                # "env" — старый путь этого конфига.
                # "headersHelper" — команда, печатающая заголовки; перекрывает статические.
                env={
                    **_expand_env({**cfg.get("env", {}), **cfg.get("headers", {})}),
                    **(_helper_headers(name, helper) if helper else {}),
                },
            )
        elif _holds_exclusive_index(cfg.get("args", [])):
            logger.info(f"Server '{name}' holds an exclusive index, call it directly")
        else:
            servers[name] = ServerConfig(
                name=name,
                transport="stdio",
                command=cfg.get("command", ""),
                args=cfg.get("args", []),
                env=_expand_env(cfg.get("env", {})),
            )


def load_server_configs(skip_servers: set[str] | None = None) -> dict[str, ServerConfig]:
    """
    Load MCP server configs from the global config (see get_claude_config_path)
    and project configs.

    Global servers take priority — project servers only add new names.
    Project configs: .claude/settings.json + .mcp.json (both supported).
    """
    skip = skip_servers or set()
    servers: dict[str, ServerConfig] = {}

    # 1. Global config first (highest priority)
    global_path = get_claude_config_path()
    if global_path.exists():
        with open(global_path, encoding="utf-8") as f:
            _parse_servers(json.load(f), skip, servers)

    # 2. Project configs — only add servers not already present.
    # В daemon-режиме (общий HTTP-процесс) cwd-детект бессмыслен: проект
    # определяется per-request через MCP roots, поэтому merge отключается.
    if os.environ.get("CODE_RUNNER_NO_PROJECT_CONFIG"):
        return servers

    for config_path in _get_project_config_paths():
        if config_path.exists():
            with open(config_path, encoding="utf-8") as f:
                project_data = json.load(f)
            before = set(servers)
            _parse_servers(project_data, skip, servers)
            added = set(servers) - before
            if added:
                logger.info(
                    f"Added project-level servers from {config_path.name}: {sorted(added)}"
                )

    return servers


def load_project_server_configs(
    project_dir: Path,
    skip_servers: set[str] | None = None,
    exclude: set[str] | None = None,
) -> dict[str, ServerConfig]:
    """Servers from ONE project's configs only (.claude/settings.json + .mcp.json).

    exclude: names already served by the global pool — a project-level
    duplicate of a global server is ignored, global wins.
    """
    skip = (skip_servers or set()) | (exclude or set())
    servers: dict[str, ServerConfig] = {}
    for config_path in (
        project_dir / ".claude" / "settings.json",
        project_dir / ".mcp.json",
    ):
        if config_path.exists():
            with open(config_path, encoding="utf-8") as f:
                _parse_servers(json.load(f), skip, servers)
    return servers


def server_name_to_py(name: str) -> str:
    """Convert server name to a valid Python identifier."""
    return name.replace("-", "_").replace(".", "_").replace(" ", "_")
