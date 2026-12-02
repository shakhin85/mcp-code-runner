import json
import os
import subprocess
from urllib.parse import quote

client_pid = os.getppid()
started = subprocess.run(
    ["ps", "-o", "lstart=", "-p", str(client_pid)],
    capture_output=True,
    text=True,
    check=True,
    env={**os.environ, "LC_ALL": "C"},
).stdout
print(
    json.dumps(
        {
            "X-Project-Dir": quote(os.getcwd()),
            "X-Client-Process": f"{client_pid}-{quote(''.join(started.split()))}",
        }
    )
)
