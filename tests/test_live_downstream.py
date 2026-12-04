import asyncio
import json
import subprocess
import sys
import time

import pytest

from code_runner.client_pool import MCPClientPool
from code_runner.config_reader import ServerConfig
from code_runner.executor import CodeExecutor
from code_runner.server_approvals import approve_servers, declared_servers

from .live_server import free_port, post, start_code_runner, wait_listening

DOWNSTREAM = """
import sys
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

mcp = MCPServer("down")

@mcp.tool()
def fail() -> str:
    raise ToolError("row 7 is locked")

@mcp.tool()
def total(numbers: list[int]) -> dict[str, int]:
    return {"total": sum(numbers)}

@mcp.tool()
def wide() -> str:
    return "x" * 3_000_000

@mcp.tool()
def secret(ctx: Context) -> str:
    return ctx.request_context.request.headers["x-secret"]

if len(sys.argv) > 1:
    mcp.run("streamable-http", port=int(sys.argv[1]))
else:
    mcp.run()
"""


@pytest.fixture
def downstream_script(tmp_path):
    script = tmp_path / "downstream.py"
    script.write_text(DOWNSTREAM)
    return script


def _serve(script, port):
    server = subprocess.Popen(
        [sys.executable, str(script), str(port)], stderr=subprocess.DEVNULL
    )
    wait_listening(port)
    return server


def _stop(server):
    server.kill()
    server.wait()


def test_http_downstream_error_headers_and_restart(downstream_script):
    port = free_port()
    config = ServerConfig(
        name="down",
        transport="http",
        url=f"http://127.0.0.1:{port}/mcp",
        env={"X-Secret": "s3"},
    )

    async def scenario():
        server = _serve(downstream_script, port)
        pool = MCPClientPool()
        try:
            await pool.startup(configs={"down": config})
            assert pool.failed == {}
            executor = CodeExecutor(pool, isolation="inprocess")
            failed = await executor.execute("await down.fail()")
            assert failed["success"] is False
            assert "row 7 is locked" in failed["error"]
            typed = await executor.execute("(await down.total(numbers=[1, 2]))['total']")
            assert typed["output"].splitlines()[0] == "3", typed
            wide = await executor.execute("len((await down.wide())['result'])", raw_cap=0)
            assert wide["output"].splitlines()[0] == "3000000", wide
            assert "s3" in (await executor.execute("await down.secret()"))["output"]

            _stop(server)
            server = _serve(downstream_script, port)
            again = await executor.execute("(await down.total(numbers=[4]))['total']")
            assert again["success"], again["error"]
            assert again["output"].splitlines()[0] == "4"
        finally:
            await pool.shutdown()
            _stop(server)

    asyncio.run(scenario())


@pytest.fixture
def code_runner_port(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    port = free_port()
    server = start_code_runner(
        home,
        CODE_RUNNER_TRANSPORT="streamable-http",
        CODE_RUNNER_NO_PROJECT_CONFIG="1",
        FASTMCP_HOST="127.0.0.1",
        FASTMCP_PORT=str(port),
    )
    wait_listening(port)
    yield port
    server.kill()
    server.communicate()


def _execute(port, code, **headers):
    call = {"name": "execute_code", "arguments": {"code": code}}
    reply = post(port, "tools/call", call, **headers)
    return reply["result"]["content"][0]["text"]


def test_project_header_connects_project_servers(code_runner_port, downstream_script, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    servers = {"down": {"command": sys.executable, "args": [str(downstream_script)]}}
    (project / ".mcp.json").write_text(json.dumps({"mcpServers": servers}))
    code = "(await down.total(numbers=[2, 3]))['total']"
    refused = _execute(code_runner_port, code, X_Project_Dir=str(project))
    assert "NameError" in refused
    assert f"code-runner-approve {project}" in refused
    overview = post(
        code_runner_port, "tools/call", {"name": "list_available_tools", "arguments": {}},
        X_Project_Dir=str(project),
    )["result"]["content"][0]["text"]
    assert f"code-runner-approve {project}" in overview
    approve_servers(project, declared_servers(project))
    assert _execute(code_runner_port, code, X_Project_Dir=str(project)).startswith("5")
    assert "NameError" in _execute(code_runner_port, code)


def test_auto_workspace_follows_the_client_process(code_runner_port):
    write = "with open('a.txt', 'w') as f:\n    f.write('mine')"
    read = "open('a.txt').read()"
    _execute(code_runner_port, write, X_Client_Process="1")
    assert "mine" in _execute(code_runner_port, read, X_Client_Process="1")
    assert "FileNotFoundError" in _execute(code_runner_port, read, X_Client_Process="2")


def test_own_tool_error_reaches_the_client(code_runner_port):
    call = {"name": "execute_code", "arguments": {"code": "1", "session_id": "auto-x"}}
    result = post(code_runner_port, "tools/call", call)["result"]
    assert result["isError"] is True
    assert "зарезервирован" in result["content"][0]["text"]


def test_closed_response_stops_the_run(code_runner_port):
    late_write = (
        "import asyncio\nawait asyncio.sleep(2)\n"
        "with open('late.txt', 'w') as f:\n    f.write('late')"
    )
    call = {"name": "execute_code", "arguments": {"code": late_write}}
    with pytest.raises(TimeoutError):
        post(code_runner_port, "tools/call", call, response_timeout=0.7, X_Client_Process="1")
    time.sleep(2.5)
    read = _execute(code_runner_port, "open('late.txt').read()", X_Client_Process="1")
    assert "FileNotFoundError" in read


def test_foreign_host_is_refused_on_any_bind_address(tmp_path):
    port = free_port()
    server = start_code_runner(
        tmp_path,
        CODE_RUNNER_TRANSPORT="streamable-http",
        FASTMCP_HOST="0.0.0.0",
        FASTMCP_PORT=str(port),
    )
    try:
        wait_listening(port)
        with pytest.raises(json.JSONDecodeError):
            post(port, "tools/list", {}, Host="attacker.example")
        assert post(port, "tools/list", {})["result"]["tools"]
    finally:
        server.kill()
        server.communicate()
