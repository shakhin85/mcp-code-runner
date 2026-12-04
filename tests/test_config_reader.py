import json
from pathlib import Path

import pytest

from code_runner.config_reader import load_project_server_configs, load_server_configs
from code_runner.server_approvals import approve_servers, declared_servers


def _write_config(tmp_path: Path, servers: dict) -> Path:
    config_path = tmp_path / ".claude.json"
    config_path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
    return config_path


def test_skip_disabled_server(tmp_path, monkeypatch):
    config = _write_config(tmp_path, {
        "active": {"command": "echo", "args": ["hi"]},
        "disabled-one": {"command": "echo", "args": ["no"], "disabled": True},
    })
    monkeypatch.setattr("code_runner.config_reader.get_claude_config_path", lambda: config)

    result = load_server_configs()
    assert "active" in result
    assert "disabled-one" not in result


def test_http_server_without_env_loads(tmp_path, monkeypatch):
    """HTTP MCP servers without an env dict must still be loaded.

    Cloud MCP servers (claude.ai Crypto.com, Figma, Zapier, etc.) authenticate
    via OAuth through Claude's proxy, not via env vars. An earlier filter that
    skipped HTTP servers lacking env was dropping all of them.
    """
    config = _write_config(tmp_path, {
        "no-auth-http": {"type": "http", "url": "https://example.com/mcp"},
        "with-auth-http": {
            "type": "http",
            "url": "https://example.com/mcp",
            "env": {"Authorization": "Bearer token123"},
        },
        "stdio-server": {"command": "echo", "args": ["hi"]},
    })
    monkeypatch.setattr("code_runner.config_reader.get_claude_config_path", lambda: config)

    result = load_server_configs()
    assert "no-auth-http" in result
    assert result["no-auth-http"].url == "https://example.com/mcp"
    assert "with-auth-http" in result
    assert "stdio-server" in result


def test_mcp_json_project_config_loaded(tmp_path, monkeypatch):
    """.mcp.json in the project dir must add its servers to the result."""
    global_config = _write_config(tmp_path, {
        "global-server": {"command": "echo", "args": ["global"]},
    })
    monkeypatch.setattr("code_runner.config_reader.get_claude_config_path", lambda: global_config)

    project_dir = tmp_path / "project"
    project_dir.mkdir()
    mcp_json = project_dir / ".mcp.json"
    mcp_json.write_text(json.dumps({
        "mcpServers": {
            "project-db": {"command": "echo", "args": ["db"]},
        }
    }), encoding="utf-8")
    approve_servers(project_dir, declared_servers(project_dir))

    monkeypatch.setattr(
        "code_runner.config_reader._detect_project_dir", lambda: project_dir
    )

    result = load_server_configs()
    assert "global-server" in result
    assert "project-db" in result


def test_global_server_wins_over_project(tmp_path, monkeypatch):
    """If a name exists in both global and project, global takes priority."""
    global_config = _write_config(tmp_path, {
        "shared": {"command": "echo", "args": ["global"]},
    })
    monkeypatch.setattr("code_runner.config_reader.get_claude_config_path", lambda: global_config)

    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / ".mcp.json").write_text(json.dumps({
        "mcpServers": {
            "shared": {"command": "echo", "args": ["project"]},
        }
    }), encoding="utf-8")
    approve_servers(project_dir, declared_servers(project_dir))

    monkeypatch.setattr(
        "code_runner.config_reader._detect_project_dir", lambda: project_dir
    )

    result = load_server_configs()
    assert result["shared"].args == ["global"]


def test_skip_servers_parameter(tmp_path, monkeypatch):
    config = _write_config(tmp_path, {
        "keep": {"command": "echo", "args": ["hi"]},
        "skip-me": {"command": "echo", "args": ["no"]},
    })
    monkeypatch.setattr("code_runner.config_reader.get_claude_config_path", lambda: config)

    result = load_server_configs(skip_servers={"skip-me"})
    assert "keep" in result
    assert "skip-me" not in result


@pytest.mark.parametrize(
    "index_args",
    [
        ["--dump", "/dump", "--cache-dir", "/cache"],
        ["--cache-dir=/cache"],
        ["-cache-dir", "/cache"],
        ["--dump", "/dump"],
    ],
)
def test_project_server_with_exclusive_index_is_not_started(tmp_path, index_args):
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "bp-1c": {"command": "run.sh", "args": ["--base", "https://1c/hs", *index_args]},
        "mssql": {"command": "mssql"},
    }}))
    approve_servers(tmp_path, declared_servers(tmp_path))

    assert set(load_project_server_configs(tmp_path)) == {"mssql"}


def test_project_server_without_index_is_started(tmp_path):
    args = ["--base", "https://1c/hs", "--user", "reader", "-skills"]
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "bp-1c": {"command": "run.sh", "args": args},
    }}))
    approve_servers(tmp_path, declared_servers(tmp_path))

    assert load_project_server_configs(tmp_path)["bp-1c"].args == args


def test_global_config_prefers_dot_config_json(tmp_path, monkeypatch):
    """Claude Code ≥2.1.276 keeps global mcpServers in ~/.claude/.config.json;
    ~/.claude.json stays only as a rollback copy (SHA-492)."""
    from code_runner.config_reader import get_claude_config_path

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / ".claude").mkdir()
    live = tmp_path / ".claude" / ".config.json"
    live.write_text(
        json.dumps({"mcpServers": {"only-live": {"command": "echo"}}}), encoding="utf-8"
    )
    (tmp_path / ".claude.json").write_text(
        json.dumps({"mcpServers": {"only-legacy": {"command": "echo"}}}), encoding="utf-8"
    )

    assert get_claude_config_path() == live
    result = load_server_configs()
    assert "only-live" in result
    assert "only-legacy" not in result


def test_global_config_falls_back_to_claude_json(tmp_path, monkeypatch):
    from code_runner.config_reader import get_claude_config_path

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / ".claude.json").write_text("{}", encoding="utf-8")

    assert get_claude_config_path() == tmp_path / ".claude.json"


def test_http_headers_helper_output_becomes_headers(tmp_path, monkeypatch):
    """headersHelper печатает JSON заголовков и перекрывает статический headers (SHA-1082)."""
    config = _write_config(tmp_path, {
        "bus": {
            "type": "http",
            "url": "http://127.0.0.1:7391/mcp",
            "headers": {"Authorization": "Bearer stale", "X-Static": "1"},
            "headersHelper": "printf '{\"Authorization\":\"Bearer fresh\"}'",
        },
    })
    monkeypatch.setattr("code_runner.config_reader.get_claude_config_path", lambda: config)

    assert load_server_configs()["bus"].env == {"Authorization": "Bearer fresh", "X-Static": "1"}


def test_http_headers_helper_failure_keeps_static_headers(tmp_path, monkeypatch):
    config = _write_config(tmp_path, {
        "bus": {
            "type": "http",
            "url": "http://127.0.0.1:7391/mcp",
            "headers": {"X-Static": "1"},
            "headersHelper": "exit 3",
        },
    })
    monkeypatch.setattr("code_runner.config_reader.get_claude_config_path", lambda: config)

    assert load_server_configs()["bus"].env == {"X-Static": "1"}
