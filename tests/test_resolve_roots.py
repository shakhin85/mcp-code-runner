"""Regression: a client that never answers roots/list must not hang the call.

`_resolve_project_dir` runs on the FIRST execute_code of every MCP session and
issues a server->client `roots/list`. Without a timeout a raw client that does
not implement the callback left the call pending forever (not slow — infinite):
restarting the backend and skipping servers changed nothing, because execution
never reached the pools.
"""

import asyncio
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from code_runner import server as server_mod


class _Session:
    """Client session whose roots/list never answers."""

    async def list_roots(self):
        await asyncio.Event().wait()


class _Ctx:
    def __init__(self, session, **headers):
        self.session = session
        named = {name.replace("_", "-"): value for name, value in headers.items()}
        self.request_context = SimpleNamespace(request=SimpleNamespace(headers=named))


def test_silent_client_falls_back_to_global_pool(monkeypatch, caplog):
    monkeypatch.setattr(server_mod, "ROOTS_TIMEOUT", 0.05)
    ctx = _Ctx(_Session(), mcp_session_id="silent")

    async def scenario():
        return await asyncio.wait_for(server_mod._resolve_project_dir(ctx), timeout=5)

    assert asyncio.run(scenario()) is None
    assert any("timed out" in r.message for r in caplog.records)
    caplog.clear()
    assert asyncio.run(scenario()) is None
    assert not caplog.records


def test_roots_result_still_resolves_project_dir(monkeypatch, tmp_path):
    class _Root:
        uri = tmp_path.as_uri()

    class _Result:
        roots = [_Root()]

    class _Ok:
        async def list_roots(self):
            return _Result()

    ctx = _Ctx(_Ok())
    assert asyncio.run(server_mod._resolve_project_dir(ctx)) == tmp_path


def test_announced_project_dir_wins_over_roots(tmp_path):
    project = tmp_path / "проект 1"
    project.mkdir()
    ctx = _Ctx(_Session(), x_project_dir=quote(str(project)))
    assert asyncio.run(server_mod._resolve_project_dir(ctx)) == project


def test_debug_roots_reports_timeout_instead_of_hanging(monkeypatch):
    monkeypatch.setattr(server_mod, "ROOTS_TIMEOUT", 0.05)
    ctx = _Ctx(_Session())
    fn = getattr(server_mod.debug_roots, "fn", server_mod.debug_roots)

    async def scenario():
        return await asyncio.wait_for(fn(ctx), timeout=5)

    assert "TimeoutError" in asyncio.run(scenario())


if __name__ == "__main__":
    pytest.main([__file__])
