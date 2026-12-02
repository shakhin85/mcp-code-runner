import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

PROTOCOL = "2026-07-28"
META = {
    "io.modelcontextprotocol/protocolVersion": PROTOCOL,
    "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "0"},
    "io.modelcontextprotocol/clientCapabilities": {},
}


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def wait_listening(port):
    for _ in range(150):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return
        except OSError:
            time.sleep(0.1)
    raise TimeoutError(f"nothing listens on {port}")


def start_code_runner(home, **env):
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


def envelope(method, params, request_id):
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": method,
        "params": {**params, "_meta": META},
    }


def post(port, method, params, response_timeout=30, **client_headers):
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": PROTOCOL,
        "Mcp-Method": method,
        **{name.replace("_", "-"): value for name, value in client_headers.items()},
    }
    if name := params.get("name") or params.get("uri"):
        headers["Mcp-Name"] = name
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/mcp",
        json.dumps(envelope(method, params, 1)).encode(),
        headers,
    )
    try:
        with urllib.request.urlopen(request, timeout=response_timeout) as response:
            body = response.read().decode()
    except urllib.error.HTTPError as error:
        body = error.read().decode()
    data = [line[6:] for line in body.splitlines() if line.startswith("data: {")]
    return json.loads(data[-1] if data else body)
