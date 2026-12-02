import logging
import uuid
from pathlib import Path
from urllib.parse import unquote

from mcp.server.mcpserver import Context

logger = logging.getLogger(__name__)

PROJECT_DIR_HEADER = "x-project-dir"
CLIENT_PROCESS_HEADER = "x-client-process"
HANDSHAKE_SESSION_HEADER = "mcp-session-id"

_STDIO_CLIENT = f"stdio:{uuid.uuid4().hex}"


def client_key(ctx: Context) -> str | None:
    request = ctx.request_context.request
    if request is None:
        return _STDIO_CLIENT
    for header in (CLIENT_PROCESS_HEADER, HANDSHAKE_SESSION_HEADER):
        if value := request.headers.get(header):
            return f"{header}:{value}"
    return None


def handshake_session(ctx: Context) -> str | None:
    request = ctx.request_context.request
    return request.headers.get(HANDSHAKE_SESSION_HEADER) if request is not None else None


def announced_project_dir(ctx: Context) -> Path | None:
    request = ctx.request_context.request
    announced = request.headers.get(PROJECT_DIR_HEADER) if request is not None else None
    if not announced:
        return None
    project_dir = Path(unquote(announced))
    if project_dir.is_absolute() and project_dir.is_dir():
        return project_dir
    logger.warning(f"{PROJECT_DIR_HEADER} names no directory: {announced}")
    return None
