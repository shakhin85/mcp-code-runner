import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote

import pytest

HELPER = Path(__file__).parent.parent / "scripts" / "client_headers.py"


@pytest.mark.parametrize("wrapper", ["{}", "sh -c '{}; true'"])
def test_names_the_client_behind_shells(tmp_path, wrapper):
    project = tmp_path / "проект 1"
    project.mkdir()
    command = wrapper.format(f"{sys.executable} {HELPER}") + "; true"
    output = subprocess.run(
        command, shell=True, cwd=project, capture_output=True, text=True, check=True
    ).stdout
    headers = json.loads(output)
    assert headers["X-Client-Process"].split("-")[0] == str(os.getpid())
    assert unquote(headers["X-Project-Dir"]) == str(project)
    assert output.isascii()
