import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from importlib.resources import files

import pytest

NAMES = ["code-runner", "memory"]
INITIALIZE = {
    "protocolVersion": "2025-11-25",
    "capabilities": {},
    "clientInfo": {"name": "test", "version": "0"},
}


def _uri(name):
    return f"skill://{name}/SKILL.md"


def _markdown(name):
    source = files("code_runner").joinpath("mcp_skills", name, "SKILL.md")
    return source.read_text(encoding="utf-8")


def _start(home, **env):
    return subprocess.Popen(
        [sys.executable, "-c", "from code_runner.server import main; main()"],
        cwd=home,
        env={**os.environ, "HOME": str(home), "CODE_RUNNER_METRICS": "0", **env},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
    )


@pytest.fixture
def stdio_request(tmp_path):
    server = _start(tmp_path, CODE_RUNNER_TRANSPORT="stdio")

    def send(method, params, request_id=1):
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        if request_id is not None:
            message["id"] = request_id
        server.stdin.write(json.dumps(message) + "\n")
        server.stdin.flush()
        return None if request_id is None else json.loads(server.stdout.readline())

    yield send
    server.kill()
    server.communicate()


@pytest.fixture
def http_request(tmp_path):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = _start(
        tmp_path,
        CODE_RUNNER_TRANSPORT="streamable-http",
        FASTMCP_HOST="127.0.0.1",
        FASTMCP_PORT=str(port),
    )
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }

    def send(method, params, request_id=1):
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        if request_id is not None:
            message["id"] = request_id
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/mcp", json.dumps(message).encode(), headers
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            if session := response.headers.get("Mcp-Session-Id"):
                headers["Mcp-Session-Id"] = session
            body = response.read().decode()
        data = [line[6:] for line in body.splitlines() if line.startswith("data: {")]
        return json.loads(data[0]) if data else None

    for _ in range(150):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            break
        except OSError:
            time.sleep(0.1)
    yield send
    server.kill()
    server.communicate()


@pytest.mark.parametrize("transport", ["stdio_request", "http_request"])
def test_serves_usage_skills(transport, request):
    send = request.getfixturevalue(transport)
    capabilities = send("initialize", INITIALIZE)["result"]["capabilities"]
    assert capabilities["extensions"] == {"io.modelcontextprotocol/skills": {}}
    assert "resources" in capabilities
    assert "tools" in capabilities
    send("notifications/initialized", {}, None)

    skills = send("skills/list", {}, 2)["result"]["skills"]
    assert [skill["frontmatter"]["name"] for skill in skills] == NAMES
    for name, skill in zip(NAMES, skills, strict=True):
        body = _markdown(name).encode()
        digest = f"sha256:{hashlib.sha256(body).hexdigest()}"
        assert skill["uri"] == _uri(name)
        assert skill["resources"] == [{"uri": _uri(name), "digest": digest, "size": len(body)}]
        assert send("skills/get", {"uri": _uri(name)}, 3)["result"]["skill"] == skill
        read = send("resources/read", {"uri": _uri(name)}, 4)["result"]["contents"][0]
        assert read["uri"] == _uri(name)
        assert read["text"] == _markdown(name)

    assert "error" in send("skills/get", {"uri": "skill://other/SKILL.md"}, 5)
    tools = send("tools/list", {}, 6)["result"]["tools"]
    assert "execute_code" in [tool["name"] for tool in tools]


@pytest.mark.parametrize("name", NAMES)
def test_header_has_only_name_and_description(name):
    header = _markdown(name).split("---\n", 2)[1]
    assert [line.split(": ", 1)[0] for line in header.splitlines()] == ["name", "description"]
