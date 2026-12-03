import hashlib
import json
from importlib.resources import files

import pytest

from .live_server import envelope, free_port, post, start_code_runner, wait_listening

NAMES = ["code-runner", "memory"]
SIGNATURES = {
    "code-runner": ["skills.md_table.table(rows)", "await skills.memory_get.by_id(memory_id)"],
    "memory": ["await skills.memory_get.by_id(memory_id)"],
}


@pytest.fixture(autouse=True)
def sandbox_skills(tmp_path):
    sources = {
        "md_table": "def table(rows):\n    return rows\n",
        "memory_get": "async def by_id(memory_id):\n    return memory_id\n",
    }
    for name, source in sources.items():
        folder = tmp_path / ".claude" / "code-runner-skills" / name
        folder.mkdir(parents=True)
        (folder / "script.py").write_text(source, encoding="utf-8")
        (folder / "SKILL.md").write_text(f"---\nname: {name}\n---\n", encoding="utf-8")


def _uri(name):
    return f"skill://{name}/SKILL.md"


def _markdown(name):
    source = files("code_runner").joinpath("mcp_skills", name, "SKILL.md")
    return source.read_text(encoding="utf-8")


@pytest.fixture
def stdio_request(tmp_path):
    server = start_code_runner(tmp_path, CODE_RUNNER_TRANSPORT="stdio")

    def send(method, params, request_id=1):
        server.stdin.write(json.dumps(envelope(method, params, request_id)) + "\n")
        server.stdin.flush()
        return json.loads(server.stdout.readline())

    yield send
    server.kill()
    server.communicate()


@pytest.fixture
def http_request(tmp_path):
    port = free_port()
    server = start_code_runner(
        tmp_path,
        CODE_RUNNER_TRANSPORT="streamable-http",
        FASTMCP_HOST="127.0.0.1",
        FASTMCP_PORT=str(port),
    )
    wait_listening(port)
    yield lambda method, params, request_id=1: post(port, method, params)
    server.kill()
    server.communicate()


@pytest.mark.parametrize("transport", ["stdio_request", "http_request"])
def test_serves_usage_skills(transport, request):
    send = request.getfixturevalue(transport)
    capabilities = send("server/discover", {})["result"]["capabilities"]
    assert capabilities["extensions"] == {"io.modelcontextprotocol/skills": {}}
    assert "resources" in capabilities
    assert "tools" in capabilities

    skills = send("skills/list", {}, 2)["result"]["skills"]
    assert [skill["frontmatter"]["name"] for skill in skills] == NAMES
    for name, skill in zip(NAMES, skills, strict=True):
        body = _markdown(name).encode()
        digest = f"sha256:{hashlib.sha256(body).hexdigest()}"
        assert skill["uri"] == _uri(name)
        assert skill["resources"][0] == {"uri": _uri(name), "digest": digest, "size": len(body)}
        assert send("skills/get", {"uri": _uri(name)}, 3)["result"]["skill"] == skill
        read = send("resources/read", {"uri": _uri(name)}, 4)["result"]["contents"][0]
        assert read["uri"] == _uri(name)
        assert read["text"] == _markdown(name)

        signatures = skill["resources"][1]
        assert signatures["uri"] == f"skill://{name}/signatures.md"
        read = send("resources/read", {"uri": signatures["uri"]}, 5)["result"]["contents"][0]
        calls = [line for line in read["text"].splitlines() if "skills." in line and "(" in line]
        assert calls == SIGNATURES[name]
        listed = read["text"].encode()
        assert signatures["size"] == len(listed)
        assert signatures["digest"] == f"sha256:{hashlib.sha256(listed).hexdigest()}"

    assert "error" in send("skills/get", {"uri": "skill://other/SKILL.md"}, 5)
    tools = send("tools/list", {}, 6)["result"]["tools"]
    assert "execute_code" in [tool["name"] for tool in tools]


@pytest.mark.parametrize("name", NAMES)
def test_header_has_only_name_and_description(name):
    header = _markdown(name).split("---\n", 2)[1]
    assert [line.split(": ", 1)[0] for line in header.splitlines()] == ["name", "description"]
