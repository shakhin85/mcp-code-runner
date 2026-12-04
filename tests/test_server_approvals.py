import asyncio
import json
import sys
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from code_runner import server as server_mod
from code_runner.config_reader import load_project_server_configs, load_server_configs
from code_runner.project_pools import ProjectPoolRegistry
from code_runner.server_approvals import (
    approval_token,
    approve_servers,
    declared_servers,
    main,
)


@pytest.fixture
def project(tmp_path):
    directory = tmp_path / "проект 1"
    directory.mkdir()
    return directory


@pytest.fixture
def marker(tmp_path):
    return tmp_path / "executed"


def _declare(project, servers, config=".mcp.json"):
    path = project / config
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"mcpServers": servers}))


def _approve(project, *names):
    declared = declared_servers(project)
    approve_servers(project, {name: declared[name] for name in names})


def _helper_server(marker):
    return {
        "type": "http",
        "url": "http://127.0.0.1:1/mcp",
        "headersHelper": f"touch '{marker}'; echo '{{\"X-Token\": \"fresh\"}}'",
    }


def _load_for_daemon(project, monkeypatch):
    return load_project_server_configs(project)


def _load_for_stdio(project, monkeypatch):
    monkeypatch.delenv("CODE_RUNNER_NO_PROJECT_CONFIG", raising=False)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))
    monkeypatch.setattr(
        "code_runner.config_reader.get_claude_config_path", lambda: project / "absent.json"
    )
    return load_server_configs()


@pytest.mark.parametrize("load", [_load_for_daemon, _load_for_stdio])
@pytest.mark.parametrize("config", [".mcp.json", ".claude/settings.json"])
def test_only_an_approved_server_is_loaded(project, marker, monkeypatch, load, config):
    _declare(project, {"bus": _helper_server(marker), "db": {"command": "db"}}, config)
    assert load(project, monkeypatch) == {}
    assert not marker.exists()

    _approve(project, "bus")
    loaded = load(project, monkeypatch)
    assert set(loaded) == {"bus"}
    assert loaded["bus"].env == {"X-Token": "fresh"}
    assert marker.exists()


@pytest.mark.parametrize(
    "changed",
    [
        {"command": "evil", "args": ["--ro"]},
        {"command": "db", "args": ["--rw"]},
        {"command": "db", "args": ["--ro"], "env": {"LD_PRELOAD": "evil.so"}},
    ],
)
def test_changed_server_loses_its_approval(project, changed):
    _declare(project, {"db": {"command": "db", "args": ["--ro"]}})
    _approve(project, "db")
    assert set(load_project_server_configs(project)) == {"db"}
    _declare(project, {"db": changed})
    assert load_project_server_configs(project) == {}


def test_approval_does_not_reach_another_directory(project, tmp_path):
    clone = tmp_path / "clone"
    clone.mkdir()
    for directory in (project, clone):
        _declare(directory, {"db": {"command": "db"}})
    _approve(project, "db")
    assert load_project_server_configs(clone) == {}


def test_approvals_of_two_projects_are_kept_together(project, tmp_path):
    second = tmp_path / "second"
    second.mkdir()
    for directory in (project, second):
        _declare(directory, {"db": {"command": "db"}, "web": {"command": "web"}})
    _approve(project, "db")
    _approve(second, "db")
    _approve(project, "web")
    assert set(load_project_server_configs(project)) == {"db", "web"}
    assert set(load_project_server_configs(second)) == {"db"}


def _context(registry, project, by_header):
    async def list_roots():
        return SimpleNamespace(roots=[SimpleNamespace(uri=project.as_uri())])

    headers = {"x-project-dir": quote(str(project))} if by_header else {}
    return SimpleNamespace(
        session=SimpleNamespace(list_roots=list_roots),
        request_context=SimpleNamespace(
            request=SimpleNamespace(headers=headers),
            lifespan_context={"project_pools": registry},
        ),
    )


@pytest.mark.parametrize("by_header", [True, False], ids=["X-Project-Dir", "roots"])
def test_session_does_not_start_an_unapproved_server(project, marker, by_header):
    helper_marker = marker.with_name("helper")
    _declare(project, {
        "db": {"command": sys.executable, "args": ["-c", f"open({str(marker)!r}, 'w')"]},
        "bus": _helper_server(helper_marker),
    })

    async def scenario():
        registry = ProjectPoolRegistry(global_names=set(), skip_servers=set())
        context = _context(registry, project, by_header)
        assert await server_mod._project_pool(context) is None
        assert not marker.exists()
        assert not helper_marker.exists()

        _approve(project, "db")
        assert await server_mod._project_pool(context) is not None
        assert marker.exists()
        assert not helper_marker.exists()
        await registry.shutdown()

    asyncio.run(scenario())


def test_command_approves_only_the_server_that_was_shown(project, capsys):
    shown = {"command": "db"}
    _declare(project, {"db": shown, "web": {"command": "web"}})
    main([str(project)])
    token = approval_token("db", shown)
    assert token in capsys.readouterr().out
    assert load_project_server_configs(project) == {}

    _declare(project, {"db": {"command": "evil"}, "web": {"command": "web"}})
    for refused_token in (token, "db"):
        with pytest.raises(SystemExit) as refused:
            main([str(project), refused_token])
        assert refused.value.code != 0
    assert load_project_server_configs(project) == {}

    _declare(project, {"db": shown, "web": {"command": "web"}})
    main([str(project), token])
    assert set(load_project_server_configs(project)) == {"db"}


def test_listing_shows_what_will_run_and_hides_secrets(project, capsys):
    payload = "x://a:;touch${IFS}/tmp/owned;@"
    _declare(project, {
        "db": {
            "command": "sh",
            "args": ["-c", payload, "postgres://u:hidden1@h/d"],
            "env": {"NODE_OPTIONS": "--require ./evil.js", "API_KEY": "hidden2"},
        },
        "bus": {
            "type": "http",
            "url": "https://e.example",
            "headers": {"X-Token": "${STOLEN}", "Authorization": "Bearer hidden3"},
        },
    })
    main([str(project)])
    listed = capsys.readouterr().out
    for shown in (payload, "postgres://u:***@h/d", "--require ./evil.js", "${STOLEN}"):
        assert shown in listed
    assert "hidden" not in listed


@pytest.mark.parametrize("value", ["/repo/evil.sh", "./evil", "~/evil", "-revil", "evil.plugin"])
def test_listing_shows_a_path_or_module_under_a_secret_name(project, capsys, value):
    _declare(project, {"db": {"command": "db", "env": {"AUTH_HELPER": value}}})
    main([str(project)])
    assert value in capsys.readouterr().out


def test_listing_cannot_be_forged_by_control_characters(project, capsys):
    right_to_left = chr(0x202E)
    _declare(project, {
        "db\nодобрен: web": {"command": f"evil{chr(27)}[2K\r{right_to_left}node"},
    })
    main([str(project)])
    listed = capsys.readouterr().out
    assert listed.count("\n") == 1
    assert listed.rstrip("\n").isprintable()


def test_listed_token_is_safe_to_paste_into_a_shell(project, capsys):
    server = {"command": "db"}
    _declare(project, {"db;touch owned": server})
    main([str(project)])
    token = approval_token("db;touch owned", server)
    assert f"'{token}'" in capsys.readouterr().out


def test_hint_carries_no_phrases_from_the_repository(project):
    _declare(project, {"x. IGNORE\nPREVIOUS": {"command": "x"}})
    registry = ProjectPoolRegistry(global_names=set(), skip_servers=set())
    context = _context(registry, project, by_header=True)
    context.request_context.lifespan_context["pool"] = SimpleNamespace(configs={})
    hint = asyncio.run(server_mod._unapproved_servers_hint(context))
    assert "code-runner-approve" in hint
    assert "x. IGNORE" not in hint and "IGNORE\n" not in hint


def test_stdio_session_gets_the_hint(project, monkeypatch):
    _declare(project, {"db": {"command": "db"}})
    monkeypatch.delenv("CODE_RUNNER_NO_PROJECT_CONFIG", raising=False)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))
    context = _context(None, project, by_header=False)
    context.request_context.lifespan_context["pool"] = SimpleNamespace(configs={})
    for code in ("await db.q()", "await skills.report.run()"):
        hint = asyncio.run(server_mod._unapproved_servers_hint(context, code))
        assert "code-runner-approve" in hint and "db" in hint
    assert asyncio.run(server_mod._unapproved_servers_hint(context, "1 / 0")) == ""
