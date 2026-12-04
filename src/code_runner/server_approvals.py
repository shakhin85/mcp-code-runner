import argparse
import hashlib
import json
import os
import re
import shlex
import tempfile
from pathlib import Path
from typing import Any

APPROVAL_DIGITS = 32
URL_WITH_PASSWORD = re.compile(r"([a-z][a-z0-9+.-]*://[^:/@\s]*):[\w.%~+!*-]+@([^@\s]*)")
SECRET_NAME = re.compile(r"key|token|secret|passw|pwd|auth", re.IGNORECASE)
SECRET_VALUE = re.compile(r"((?:Bearer |Basic )?)(?:eyJ[\w.-]+|\w[\w+=-]*)")


def approvals_path() -> Path:
    return Path.home() / ".config" / "code-runner" / "approved-servers.json"


def declared_servers(project_dir: Path) -> dict[str, dict]:
    declared: dict[str, dict] = {}
    for config_path in (project_dir / ".claude" / "settings.json", project_dir / ".mcp.json"):
        if not config_path.exists():
            continue
        config = json.loads(config_path.read_text(encoding="utf-8"))
        for name, server in config.get("mcpServers", {}).items():
            if not server.get("disabled", False):
                declared.setdefault(name, server)
    return declared


def split_by_approval(project_dir: Path) -> tuple[dict[str, dict], dict[str, dict]]:
    approved_digests = _read_approvals().get(str(project_dir.resolve()), {})
    approved: dict[str, dict] = {}
    unapproved: dict[str, dict] = {}
    for name, server in declared_servers(project_dir).items():
        matches = approved_digests.get(name) == _digest(server)
        (approved if matches else unapproved)[name] = server
    return approved, unapproved


def approve_servers(project_dir: Path, servers: dict[str, dict]) -> None:
    approvals = _read_approvals()
    project_approvals = approvals.setdefault(str(project_dir.resolve()), {})
    project_approvals.update({name: _digest(server) for name, server in servers.items()})
    _write_approvals(approvals)


def approval_token(name: str, server: dict) -> str:
    return f"{name}@{_digest(server)[:APPROVAL_DIGITS]}"


def _digest(server: dict) -> str:
    return hashlib.sha256(json.dumps(server, sort_keys=True).encode()).hexdigest()


def _read_approvals() -> dict[str, dict[str, str]]:
    path = approvals_path()
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _write_approvals(approvals: dict[str, dict[str, str]]) -> None:
    path = approvals_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=path.name)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        json.dump(approvals, file, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(temporary, path)


def _without_secrets(value: Any, name: str = "") -> Any:
    if isinstance(value, dict):
        return {key: _without_secrets(item, key) for key, item in value.items()}
    if isinstance(value, list):
        return [_without_secrets(item) for item in value]
    if not isinstance(value, str):
        return value
    if SECRET_NAME.search(name) and (secret := SECRET_VALUE.fullmatch(value)):
        return f"{secret[1]}***"
    if url := URL_WITH_PASSWORD.fullmatch(value):
        return f"{url[1]}:***@{url[2]}"
    return value


def _printable(text: str) -> str:
    return "".join(char if char.isprintable() else f"<{ord(char):#x}>" for char in text)


def _print_servers(project_dir: Path) -> None:
    approved, unapproved = split_by_approval(project_dir)
    for status, servers in (("одобрен", approved), ("НЕ одобрен", unapproved)):
        for name, server in servers.items():
            config = json.dumps(_without_secrets(server), ensure_ascii=False)
            token = shlex.quote(approval_token(name, server))
            print(_printable(f"{status}: {token} {config}"))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="code-runner-approve",
        description="Показывает MCP-серверы проекта и одобряет их запуск в code-runner.",
    )
    parser.add_argument("project_dir", type=Path)
    parser.add_argument(
        "tokens",
        nargs="*",
        metavar="имя@отпечаток",
        help="что одобрить; значение бери из списка, который печатает команда без него",
    )
    arguments = parser.parse_args(argv)

    declared = {
        approval_token(name, server): (name, server)
        for name, server in declared_servers(arguments.project_dir).items()
    }
    if unknown := sorted(set(arguments.tokens) - set(declared)):
        parser.error(_printable(f"нет в текущем конфиге проекта: {', '.join(unknown)}"))
    if arguments.tokens:
        approve_servers(
            arguments.project_dir, dict(declared[token] for token in arguments.tokens)
        )
    _print_servers(arguments.project_dir)
