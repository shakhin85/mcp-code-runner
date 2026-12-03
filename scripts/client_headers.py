import json
import os
import subprocess
from urllib.parse import quote

SHELLS = {"sh", "bash", "dash", "zsh"}


def process_field(pid: int, field: str) -> str:
    return subprocess.run(
        ["ps", "-o", f"{field}=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "LC_ALL": "C"},
    ).stdout.strip()


def client_pid() -> int:
    pid = os.getppid()
    while os.path.basename(process_field(pid, "comm")) in SHELLS:
        pid = int(process_field(pid, "ppid"))
    return pid


if __name__ == "__main__":
    client = client_pid()
    started = "".join(process_field(client, "lstart").split())
    print(
        json.dumps(
            {
                "X-Project-Dir": quote(os.readlink(f"/proc/{client}/cwd")),
                "X-Client-Process": f"{client}-{quote(started)}",
            }
        )
    )
