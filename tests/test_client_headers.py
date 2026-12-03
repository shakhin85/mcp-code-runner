import json
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote

import pytest

HELPER = Path(__file__).parent.parent / "scripts" / "client_headers.py"


CLIENT = """
import os, subprocess, sys
print(os.getpid(), flush=True)
subprocess.run(sys.argv[1], shell=True, cwd=sys.argv[2], check=True)
"""


@pytest.mark.parametrize("wrapper", ["{}", "sh -c '{}; true'"])
def test_names_the_client_and_its_project_from_a_foreign_directory(tmp_path, wrapper):
    project = tmp_path / "проект 1"
    project.mkdir()
    claude_home = tmp_path / "claude_home"
    claude_home.mkdir()
    command = wrapper.format(f"{sys.executable} {HELPER}") + "; true"
    output = subprocess.run(
        [sys.executable, "-c", CLIENT, command, str(claude_home)],
        cwd=project, capture_output=True, text=True, check=True, timeout=30,
    ).stdout
    client_pid, printed = output.split("\n", 1)
    headers = json.loads(printed)
    assert headers["X-Client-Process"].split("-")[0] == client_pid
    assert unquote(headers["X-Project-Dir"]) == str(project)
    assert printed.isascii()
