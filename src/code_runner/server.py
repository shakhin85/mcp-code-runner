"""
code-runner MCP server.

Exposes three tools to Claude:
  - list_available_tools  -> brief overview of connected servers
  - search_tools          -> keyword search returning full stubs
  - execute_code          -> run Python code with MCP tool access
"""

import ast
import asyncio
import functools
import hashlib
import json
import logging
import math
import os
import re
import shlex
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlparse

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from mcp.types import Tool

from .client_identity import announced_project_dir, client_key, handshake_session
from .client_pool import MCPClientPool
from .config_reader import _detect_project_dir, load_server_configs, server_name_to_py
from .executor import CodeExecutor
from .metrics import (
    SERVERS_WINDOW_DAYS,
    SKILL_TRIM_WINDOW_DAYS,
    recorder_from_env,
    summarize_errors,
    summarize_servers,
    summarize_skills,
)
from .prelude import ALIASES as PRELUDE_ALIASES
from .project_pools import STARTUP_TIMEOUT, ProjectPoolRegistry, _PoolHost
from .schema_gen import generate_server_overview, generate_stubs_for_server
from .server_approvals import split_by_approval
from .skills import (
    SkillLoader,
    SkillsNamespace,
    SkillSpec,
    stage_skills,
    write_skill_files,
)
from .usage_skills import UsageSkills
from .workspace import WorkspaceError

logging.basicConfig(level=logging.INFO, stream=sys.stderr)
logger = logging.getLogger(__name__)

# Servers to skip: self-reference + heavy stdio servers that don't bridge cleanly
# (e.g. 1С servers — their subprocess dies with ClosedResourceError under the pool).
# Extend via CODE_RUNNER_SKIP_SERVERS env (comma-separated server names).
SKIP_SERVERS: set[str] = {"code-runner", "serena"} | {
    s.strip()
    for s in os.environ.get("CODE_RUNNER_SKIP_SERVERS", "").split(",")
    if s.strip()
}

# roots/list is a server->client callback: a client that never answers it
# (or claims the capability and stays silent) would hang the call forever.
ROOTS_TIMEOUT = 5.0

SKILLS_DIR = Path.home() / ".claude" / "code-runner-skills"
REPO_DIR = Path(__file__).resolve().parents[2]


def _build_state(pool: MCPClientPool, project_pools) -> dict[str, Any]:
    recorder = recorder_from_env()
    if recorder is not None:
        logger.info(f"Metrics enabled: {recorder.path}")

    # Long-lived executor so persistent session namespaces survive across
    # execute_code calls within the same server process.
    loader = SkillLoader(SKILLS_DIR)
    skills_ns = SkillsNamespace(loader.discover())
    executor = CodeExecutor(pool, recorder=recorder, skills=skills_ns)
    return {
        "pool": pool,
        "executor": executor,
        "skills_loader": loader,
        "project_pools": project_pools,
    }


# Daemon mode: mcp 1.x entered `lifespan` once per MCP session, not once per
# process. Building the pools there spawned a full copy of every global server
# per session (TasksMax exhaustion, zero evictions — each session had its own
# registry). State is built once, the global pool hosted in a session-independent
# task (anyio cancel scopes die with the first session's task otherwise), and
# never torn down per-session: process exit kills the cgroup.
_daemon_state: dict[str, Any] | None = None
_daemon_lock = asyncio.Lock()


async def _daemon_state_singleton() -> dict[str, Any]:
    global _daemon_state
    async with _daemon_lock:
        if _daemon_state is None:
            # Не ждём подключения всех серверов (SHA-994): execute_code ждёт
            # только серверы, которые называет код (_servers_needed).
            host = _PoolHost("global", load_server_configs(SKIP_SERVERS))
            registry = ProjectPoolRegistry(
                global_names=set(host.pool.configs), skip_servers=SKIP_SERVERS
            )
            state = _build_state(host.pool, registry)
            state["_pool_host"] = host
            _daemon_state = state
    return _daemon_state


@asynccontextmanager
async def lifespan(server: MCPServer):
    if os.environ.get("CODE_RUNNER_TRANSPORT") == "streamable-http":
        yield await _daemon_state_singleton()
        return

    # stdio: one lifespan per process owns the pool and tears it down.
    # Проектные серверы уже смержены в global pool (project_pools не нужен).
    pool = MCPClientPool()
    await pool.startup(skip_servers=SKIP_SERVERS)
    logger.info(f"Connected: {pool.connected_servers()}")
    if pool.failed:
        logger.warning(f"Failed: {pool.failed}")
    try:
        yield _build_state(pool, None)
    finally:
        await pool.shutdown()


mcp = MCPServer("code-runner", lifespan=lifespan, extensions=[UsageSkills(SKILLS_DIR)])


def _tool_with_readable_errors(tool):
    @functools.wraps(tool)
    async def call(*args, **kwargs):
        try:
            return await tool(*args, **kwargs)
        except (MCPError, ToolError):
            raise
        except Exception as error:
            raise ToolError(f"{type(error).__name__}: {error}") from error

    mcp.tool()(call)
    return tool


AUTO_SESSION_PREFIX = "auto-"

_roots_by_handshake: dict[str, Path | None] = {}


def _effective_session_id(ctx: Context, session_id: str | None) -> str | None:
    """Passed id, else `auto-<hash>` per client (caller_of -> "auto"), None for an unknown one."""
    if session_id:
        if session_id.startswith(AUTO_SESSION_PREFIX):
            raise WorkspaceError(f"префикс {AUTO_SESSION_PREFIX} зарезервирован за сервером")
        return session_id
    identity = client_key(ctx)
    if identity is None:
        return None
    return f"{AUTO_SESSION_PREFIX}{hashlib.sha256(identity.encode()).hexdigest()[:32]}"


async def _resolve_project_dir(ctx: Context) -> "Path | None":
    if announced := announced_project_dir(ctx):
        return announced
    handshake = handshake_session(ctx)
    if handshake in _roots_by_handshake:
        return _roots_by_handshake[handshake]
    project_dir: Path | None = None
    try:
        result = await asyncio.wait_for(ctx.session.list_roots(), timeout=ROOTS_TIMEOUT)
        for root in result.roots:
            parsed = urlparse(str(root.uri))
            if parsed.scheme == "file" and parsed.path:
                candidate = Path(unquote(parsed.path))
                if candidate.is_dir():
                    project_dir = candidate
                    break
    except TimeoutError:
        logger.warning(
            f"list_roots timed out after {ROOTS_TIMEOUT}s — client does not answer "
            "roots/list; falling back to the global pool"
        )
    except Exception as e:
        logger.debug(f"list_roots unavailable: {e}")
    if handshake is not None:
        _roots_by_handshake[handshake] = project_dir
    return project_dir


# Имена, за которыми вызовы серверов не видны в коде: skill-side прокси и алиасы prelude.
_INDIRECT_NAMES = frozenset({"skills"}) | frozenset(alias for alias, _, _ in PRELUDE_ALIASES)


def _servers_needed(code: str, server_names: frozenset[str]) -> set[str] | None:
    """Servers this code names by py-name; None (= all) for unparsable code or a
    skill/prelude call, which reaches servers the code does not name (SHA-994)."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    if used & _INDIRECT_NAMES:
        return None
    return {name for name in server_names if server_name_to_py(name) in used}


async def _project_pool(ctx: Context, code: str | None = None) -> "MCPClientPool | None":
    """Per-project pool for this client session (daemon mode), else None.

    With `code`, waits only for the project servers the code names (SHA-456,
    SHA-994): a run must not stall behind a slow or dead server it does not use.
    """
    registry: ProjectPoolRegistry | None = ctx.request_context.lifespan_context.get(
        "project_pools"
    )
    if registry is None:
        return None
    project_dir = await _resolve_project_dir(ctx)
    if project_dir is None:
        return None
    try:
        host = await registry.host_for(project_dir)
        if host is None:
            return None
        needed = None if code is None else _servers_needed(code, host.server_names)
        if needed is not None and not needed:
            return None
        await asyncio.wait_for(host.pool.wait_ready(needed), timeout=STARTUP_TIMEOUT)
        return host.pool
    except Exception as e:
        logger.warning(f"Project pool unavailable for {project_dir}: {e}")
        return None


async def _unapproved_servers_hint(ctx: Context, code: str | None = None) -> str:
    state = ctx.request_context.lifespan_context
    if state.get("project_pools") is not None:
        project_dir = await _resolve_project_dir(ctx)
    elif os.environ.get("CODE_RUNNER_NO_PROJECT_CONFIG"):
        project_dir = None
    else:
        project_dir = _detect_project_dir()
    if project_dir is None:
        return ""
    try:
        _, unapproved = split_by_approval(project_dir)
    except Exception as e:
        logger.warning(f"Approvals unavailable for {project_dir}: {e}")
        return ""
    names = frozenset(unapproved) - SKIP_SERVERS - set(state["pool"].configs)
    needed = None if code is None else _servers_needed(code, names)
    if needed is not None:
        names = needed
    if not names:
        return ""
    shown = ", ".join(sorted(re.sub(r"[^\w-]", "?", name)[:40] for name in names))
    return (
        f"\n\nHINT: пользователь не одобрил серверы проекта: {shown}. "
        "code-runner их не запускает. Список и одобрение — за пользователем: "
        f"uv --directory {shlex.quote(str(REPO_DIR))} run code-runner-approve "
        f"{shlex.quote(str(project_dir))}"
    )


def _overview_logic(
    tools_by_server: dict[str, list[Tool]],
    py_name_map: dict[str, str],
) -> str:
    """Generate brief server overview. Extracted for testing."""
    return generate_server_overview(tools_by_server, py_name_map)


SEARCH_DETAILS = ("name", "desc", "full")
SEARCH_LEVELS = ("tools", "servers")
SEARCH_LIMIT = 10
_BM25_K1, _BM25_B = 1.2, 0.75
_NAME_WEIGHT = 2.0


def _tokens(text: str) -> list[str]:
    """Lowercase word tokens; camelCase and snake_case names split into words."""
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    return re.findall(r"[^\W_]+", text.lower())


def _tool_text(tool: Tool) -> list[str]:
    """Tokens of the description and parameters — the prose field of a tool."""
    props = (tool.input_schema or {}).get("properties") or {}
    params = " ".join(
        f"{key} {spec.get('description', '')}"
        for key, spec in props.items()
        if isinstance(spec, dict)
    )
    return _tokens(f"{tool.description or ''} {params}")


def _term_hits(term: str, doc: list[str]) -> int:
    """Occurrences of term in doc; a term of 3+ chars also matches as a prefix."""
    return sum(1 for tok in doc if tok == term or (len(term) >= 3 and tok.startswith(term)))


def _bm25_scores(terms: list[str], docs: list[list[str]]) -> list[float]:
    """Okapi BM25 of each doc against terms. rank-bm25 would pull numpy for this formula."""
    if not docs:
        return []
    avgdl = sum(map(len, docs)) / len(docs) or 1.0
    scores = [0.0] * len(docs)
    for term in set(terms):
        hits = [_term_hits(term, doc) for doc in docs]
        df = sum(1 for tf in hits if tf)
        if not df:
            continue
        idf = math.log(1 + (len(docs) - df + 0.5) / (df + 0.5))
        for i, tf in enumerate(hits):
            if tf:
                norm = 1 - _BM25_B + _BM25_B * len(docs[i]) / avgdl
                scores[i] += idf * tf * (_BM25_K1 + 1) / (tf + _BM25_K1 * norm)
    return scores


def _render_matches(py_name: str, tools: list[Tool], detail: str) -> str:
    """One server section at the requested detail level."""
    if detail == "full":
        return generate_stubs_for_server(py_name, tools)
    lines = [f"# === {py_name} ({len(tools)} tools) ==="]
    for tool in tools:
        ref = f"{py_name}.{tool.name.replace('-', '_')}"
        if detail == "desc":
            desc = (tool.description or "").strip().split("\n")[0]
            if len(desc) > 120:
                desc = desc[:117] + "..."
            ref = f"{ref} — {desc}" if desc else ref
        lines.append(ref)
    return "\n".join(lines)


def _rank_servers(
    terms: list[str],
    ranked: list[tuple[float, tuple[str, Tool]]],
    tools_by_server: dict[str, list[Tool]],
) -> str:
    """Server-level answer: one line per server, best tool score plus a server-name hit."""
    hits: dict[str, list[Tool]] = {}
    best: dict[str, float] = {}
    for score, (server_name, tool) in ranked:
        hits.setdefault(server_name, []).append(tool)
        best.setdefault(server_name, score)
    names = list(tools_by_server)
    name_scores = _bm25_scores(terms, [_tokens(server_name_to_py(n)) for n in names])
    scored = sorted(
        (
            (best.get(name, 0.0) + _NAME_WEIGHT * name_score, name)
            for name, name_score in zip(names, name_scores, strict=True)
            if name in best or name_score
        ),
        reverse=True,
    )
    if not scored:
        return ""
    lines = []
    for _, server_name in scored:
        tool_hits = hits.get(server_name, [])
        line = (
            f"- {server_name_to_py(server_name)} "
            f"({len(tools_by_server[server_name])} tools, {len(tool_hits)} match)"
        )
        top = [t.name.replace("-", "_") for t in tool_hits[:3]]
        lines.append(f"{line}: {', '.join(top)}" if top else line)
    py_best = server_name_to_py(scored[0][1])
    lines.append(f'# next: search_tools(query, server="{py_best}") — tools of one server')
    return "\n".join(lines)


def _search_tools_logic(
    query: str,
    tools_by_server: dict[str, list[Tool]],
    py_name_map: dict[str, str],
    detail: str = "full",
    level: str = "tools",
    server: str | None = None,
) -> str:
    """Search tools by keyword. Extracted for testing."""
    if detail not in SEARCH_DETAILS:
        raise ValueError(f"detail must be one of {', '.join(SEARCH_DETAILS)}, got {detail!r}")
    if level not in SEARCH_LEVELS:
        raise ValueError(f"level must be one of {', '.join(SEARCH_LEVELS)}, got {level!r}")
    if server is not None:
        server_name = py_name_map.get(server, server)
        if server_name not in tools_by_server:
            available = ", ".join(sorted(py_name_map))
            return f"Unknown server '{server}'. Available servers: {available}"
        tools = tools_by_server[server_name]
        if not query.strip():
            # Full stubs of a whole server are a context bomb; stubs come from a query.
            listing = "name" if detail == "name" else "desc"
            return _render_matches(server_name_to_py(server_name), tools, listing)
        tools_by_server = {server_name: tools}
    if not query.strip():
        return _overview_logic(tools_by_server, py_name_map)

    entries = [(server, tool) for server, tools in tools_by_server.items() for tool in tools]
    # Fields scored apart: long parameter prose must not dilute a hit in the name.
    terms = _tokens(query)
    name_scores = _bm25_scores(terms, [_tokens(tool.name) for _, tool in entries])
    text_scores = _bm25_scores(terms, [_tool_text(tool) for _, tool in entries])
    scores = [
        _NAME_WEIGHT * n + t for n, t in zip(name_scores, text_scores, strict=True)
    ]
    ranked = sorted(
        ((s, e) for s, e in zip(scores, entries, strict=True) if s > 0),
        key=lambda pair: pair[0],
        reverse=True,
    )

    if level == "servers":
        servers = _rank_servers(terms, ranked, tools_by_server)
        if servers:
            return servers
    if not ranked:
        server_names = sorted(py_name_map.keys())
        return f"No tools found for '{query}'. Available servers: {', '.join(server_names)}"

    matches: dict[str, list[Tool]] = {}
    for _, (server_name, tool) in ranked[:SEARCH_LIMIT]:
        matches.setdefault(server_name, []).append(tool)

    sections = []
    for server_name, tools in matches.items():
        py_name = server_name_to_py(server_name)
        sections.append(_render_matches(py_name, tools, detail))
    if len(ranked) > SEARCH_LIMIT:
        sections.append(f"# showing {SEARCH_LIMIT} of {len(ranked)} matches — narrow the query")

    return "\n\n".join(sections)


def _format_skills_section(specs: dict[str, SkillSpec]) -> str:
    """Render the '# === Skills ===' section for list_available_tools.

    Returns an empty string when there are no skills so the caller
    can unconditionally append.
    """
    if not specs:
        return ""
    lines = [
        "",
        "# === Skills ===",
        "# (call as skills.<name>.<fn>(...))",
    ]
    for name in sorted(specs):
        desc = (specs[name].description or "").strip()
        line = f"# - skills.{name}"
        if desc:
            line += f": {desc}"
        lines.append(line)
    return "\n".join(lines)


async def _merged_views(
    ctx: Context, pool: MCPClientPool
) -> tuple[dict[str, str], dict[str, list[Tool]]]:
    """Global + project-pool views as COPIES (pool internals must stay clean)."""
    await pool.wait_ready()
    py_name_map = dict(pool.py_name_map())
    tools_by_server = dict(pool.get_all_tools())
    extra = await _project_pool(ctx)
    if extra is not None:
        for server_name, tools in extra.get_all_tools().items():
            tools_by_server.setdefault(server_name, tools)
        for py_name, server_name in extra.py_name_map().items():
            py_name_map.setdefault(py_name, server_name)
    return py_name_map, tools_by_server


@_tool_with_readable_errors
async def list_available_tools(ctx: Context) -> str:
    """
    List all connected MCP servers with tool counts.
    Returns a brief overview. Use search_tools(query) to find specific tools with full signatures.
    """
    pool: MCPClientPool = ctx.request_context.lifespan_context["pool"]
    py_name_map, tools_by_server = await _merged_views(ctx, pool)

    unapproved_hint = await _unapproved_servers_hint(ctx)
    if not py_name_map:
        return "No MCP servers connected." + unapproved_hint

    overview = _overview_logic(tools_by_server, py_name_map)

    if pool.failed:
        lines = ["", "# === Failed to connect ==="]
        for name, err in pool.failed.items():
            lines.append(f"# {name}: {err}")
        overview += "\n".join(lines)

    loader = ctx.request_context.lifespan_context.get("skills_loader")
    if loader is not None:
        overview += _format_skills_section(loader.discover())

    return overview + unapproved_hint


@_tool_with_readable_errors
async def search_tools(
    query: str,
    ctx: Context,
    detail: Literal["name", "desc", "full"] = "full",
    level: Literal["tools", "servers"] = "tools",
    server: str | None = None,
) -> str:
    """
    Search for MCP tools by keyword. Returns Python stubs for matching tools.

    Args:
        query: Space-separated keywords, ranked by BM25 over tool name, description and
               parameters. Any keyword may match; best matches first, top 10.
               Examples: "sql query", "read file", "create issue ticket"
        detail: "name" — only `server.tool` refs; "desc" — refs plus the first
               description line; "full" (default) — full stubs with arguments.
               Broad query → start with "name", then "full" on the narrowed one.
        level: "tools" (default) — matching tools; "servers" — one line per matching
               server (tool count, match count, top tools), no stubs. Unsure which
               server owns the capability → "servers" first, then `server=`.
        server: restrict the search to one server (py or original name). Empty
               query lists the whole server as refs ("desc"; "name" keeps refs only).
    """
    pool: MCPClientPool = ctx.request_context.lifespan_context["pool"]
    py_name_map, tools_by_server = await _merged_views(ctx, pool)
    return _search_tools_logic(
        query, tools_by_server, py_name_map, detail, level, server
    )


@_tool_with_readable_errors
async def execute_code(
    code: str,
    ctx: Context,
    timeout: float = 60.0,
    max_output_bytes: int = 20000,
    session_id: str | None = None,
    auto_limit: int = 500,
    raw_cap: int = 262144,
    per_call_timeout: float = 30.0,
    allow_side_effects: list[str] | None = None,
    allow_tainted: list[str] | None = None,
) -> str:
    """
    Execute Python code with access to all connected MCP tools.

    Each MCP server is available as a Python object named after the server
    (hyphens replaced with underscores). Call tools using:
        result = await server_name.tool_name(param="value")

    Use list_available_tools first to discover servers, then
    search_tools to get full signatures for specific tools.

    Args:
        code: Python code to execute. Top-level await is supported.
        timeout: Maximum execution time in seconds (default 60).
        max_output_bytes: Max size of returned output in bytes (default 20000,
            ≈5K tokens). Output over this limit is truncated with a footer.
            With session_id the full output is kept and the footer names its
            block id: the next call takes `restore(id, start, end)` (lines) or
            `restore(id, grep='re', context=2)` without re-running the tools.
            Pass 0 to disable. Raise when you explicitly need a larger sample;
            prefer SQL LIMIT/TOP or pagination over bumping this.
        session_id: Optional string id. When two calls share the same id,
            user-defined variables (assignments) persist between them, so a
            follow-up call can reuse fetched data without re-running the
            MCP query. Idle sessions expire after ~10 minutes; ≤20 sessions
            are kept at once (LRU eviction). Omitted: the server uses a stable
            `auto-<hash>` id per MCP session, variables then do NOT persist between calls.
        auto_limit: Default row cap applied to bare SELECT queries sent to
            postgres_*/mssql execute_sql tools (default 500). The proxy
            rewrites `SELECT ... FROM t` into `SELECT ... FROM t LIMIT 500`
            (or `SELECT TOP 500 ...` for MSSQL) when the user hasn't set
            their own LIMIT/TOP. INSERT/UPDATE/DELETE/DDL are never rewritten.
            Pass 0 to disable entirely, or a larger value when you really
            need more rows (combine with max_output_bytes).
        raw_cap: Per-single-tool-call byte cap (default 262144 ≈ 256KB).
            auto_limit caps ROWS; this caps BYTES, so a `SELECT * LIMIT 500`
            over wide/jsonb columns can't still pull megabytes. When one tool
            response exceeds raw_cap it is returned as a TRUNCATED STRING (not
            parsed into dicts/lists) with a marker — narrow columns or aggregate
            and re-run. Use print_rows(result) for a compact head/tail preview
            instead of print(result). Pass 0 to disable.
        per_call_timeout: Seconds each single MCP tool call may take (default 30).
            A downstream that never answers raises
            `TimeoutError: <server>.<tool> > 30s` in user code instead of
            holding the whole run. `timeout` stays the upper bound. Pass 0 to
            disable.
        allow_side_effects: Server.tool entries (e.g. "bitrix24.crm_deal_add")
            explicitly allowed to run. A tool whose name looks side-effecting
            (add/create/update/delete/remove) is denied by default — it raises
            `PermissionError` naming the exact entry to pass here — since a
            sandboxed `await server.tool(...)` call bypasses the approval
            hooks that gate direct MCP calls. Use "<server>.*" to allow every
            side-effecting tool on one server. A ":N" suffix ("srv.tool:N",
            "srv.*:N" — one counter for the server) caps that entry at N calls
            per execute_code. With session_id, a refused call repeated under
            the same permissions is refused at once, prefixed "повтор отказа:"
            — change the call or the permissions instead of retrying. Omit for
            read-only code.
        allow_tainted: Same forms as allow_side_effects ("server.tool",
            "server.*"). Text returned by an untrusted server (web, mail,
            social; env CODE_RUNNER_UNTRUSTED_SERVERS) is tracked within the
            run; a side-effecting call whose arguments contain 20+ identical
            chars of it raises `PermissionError` even under
            allow_side_effects, naming the exact entry to pass here. Allow
            only after checking the content is safe to write.
    """
    executor: CodeExecutor = ctx.request_context.lifespan_context["executor"]
    pool: MCPClientPool = ctx.request_context.lifespan_context["pool"]
    await pool.wait_ready(_servers_needed(code, frozenset(pool.configs)))

    result = await executor.execute(
        code,
        timeout=timeout,
        max_output_bytes=max_output_bytes,
        session_id=_effective_session_id(ctx, session_id),
        persist_vars=bool(session_id),
        auto_limit=auto_limit,
        raw_cap=raw_cap,
        extra_pool=await _project_pool(ctx, code),
        per_call_timeout=per_call_timeout,
        allow_side_effects=allow_side_effects,
        allow_tainted=allow_tainted,
    )

    lines = []
    if result["output"]:
        lines.append(result["output"].rstrip())
    if not result["success"]:
        lines.append(f"\n[ERROR] {result['error']}{await _unapproved_servers_hint(ctx, code)}")

    return "\n".join(lines) if lines else "(no output)"


@_tool_with_readable_errors
async def get_metrics(
    ctx: Context,
    since: str | None = None,
    server: str | None = None,
    kind: str | None = None,
    limit: int = 100,
    summary: bool = False,
    skills: bool = False,
    servers: bool = False,
) -> str:
    """
    Return recent code-runner metrics events as a JSON list (most recent last).

    Three event kinds are recorded:
      - "tool_call": one per MCP tool invocation (server, tool, duration_ms,
        bytes, success, limit_applied, error).
      - "execute_code": one per execute_code call — a rollup with total
        duration, output_bytes_raw/sent, truncated flag, tool_calls count,
        auto_limit_hits count, session_id.
        A success right after a failed block of the same session also carries
        fix_line (the new line sharing most names with the failed line; none
        when no line shares a name; string literals masked, <=300 chars) —
        the source of the "HINT: в прошлый раз …" line on a repeated error.
      - "skill_call": one per `skills.<name>.<fn>` call (skill, fn, success,
        duration_ms, session_id). A failed call also carries `error`: the
        exception class name only (never the message); a success has no key.

    Args:
        since: ISO-8601 timestamp (e.g. "2026-04-17T10:00:00Z"); only events
            with ts >= since are returned. String comparison, no parsing.
        server: Filter tool_call events to a specific server name (e.g. "mssql").
        kind: "tool_call" or "execute_code". Omit for both.
        limit: Max events (default 100). Oldest trimmed first.
        summary: Return a failure breakdown of execute_code runs instead of the
            events themselves: runs/failed/fail_rate, counts per error class
            (SyntaxError, BlockedImport, NameError, Timeout, ...) and
            syntax_share. Pass a wide `since` and a large `limit` — the
            aggregate is what comes back, not the events. A rising
            syntax_share means calls are being routed into the sandbox that
            were small enough to be direct tool calls.
        skills: Return the skill trim report instead: one row per
            `skills.<name>.<fn>` — calls, error_pct, last_call, candidate
            ("unused" / "failing" / null) — over the last 30 days (or `since`),
            plus the thresholds used. Ignores server/kind/limit. Candidates are
            for review; deleting a skill is a human decision.
        servers: Return one row per server over the last 7 days (or `since`):
            calls, median_bytes, p90_bytes and verdict "sandbox" (median >= 5000B),
            "direct" or "direct-sql" (SQL server below the threshold). Ignores
            server/kind/limit.

    Returns JSON string. Empty list if no events match or metrics are disabled.
    """
    executor: CodeExecutor = ctx.request_context.lifespan_context["executor"]
    if executor.recorder is None:
        return json.dumps(
            {"error": "metrics disabled — set CODE_RUNNER_METRICS=1 and restart"}
        )
    if skills:
        window_start = datetime.now(UTC) - timedelta(days=SKILL_TRIM_WINDOW_DAYS)
        events = executor.recorder.read(
            since=since or window_start.strftime("%Y-%m-%dT%H:%M:%S"),
            kind=("skill_call", "execute_code"),
            limit=0,
        )
        installed = executor.skills.catalog() if executor.skills is not None else {}
        return json.dumps(
            summarize_skills(events, installed), ensure_ascii=False, default=str, indent=2
        )
    if servers:
        window_start = datetime.now(UTC) - timedelta(days=SERVERS_WINDOW_DAYS)
        events = executor.recorder.read(
            since=since or window_start.strftime("%Y-%m-%dT%H:%M:%S"),
            kind="tool_call",
            limit=0,
        )
        return json.dumps(summarize_servers(events), ensure_ascii=False, indent=2)
    events = executor.recorder.read(
        since=since, server=server, kind=kind, limit=limit
    )
    if summary:
        return json.dumps(
            summarize_errors(events), ensure_ascii=False, default=str, indent=2
        )
    return json.dumps(events, ensure_ascii=False, default=str, indent=2)


@_tool_with_readable_errors
async def save_skill(
    name: str, code: str, description: str, ctx: Context, example: str | None = None,
) -> str:
    """
    Save a skill to ~/.claude/code-runner-skills/<name>/.

    A skill is a Python file plus a description. Once saved, its public
    functions are immediately available inside execute_code as
    skills.<name>.<function_name>(...). Skills are local and trusted —
    they run with full Python builtins, can import packages from this
    server's venv, and are persistent across restarts.

    Overwriting an existing skill of the same name is allowed.

    Args:
        name: lowercase alphanumeric + underscore, max 40 chars,
            must start with a letter (matches ^[a-z][a-z0-9_]{0,39}$).
        code: full Python source for script.py.
        description: one-sentence summary used in list_available_tools.
        example: execute_code snippet that calls the new skill, e.g.
            "print(skills.<name>.f(1))". It runs against the new version
            before anything is written; if it fails the skill is NOT saved
            and the error comes back. On success it is kept in SKILL.md.
    """
    executor: CodeExecutor = ctx.request_context.lifespan_context["executor"]
    trial_output = ""
    if example:
        pool: MCPClientPool = ctx.request_context.lifespan_context["pool"]
        await pool.wait_ready(_servers_needed(example, frozenset(pool.configs)))
        with stage_skills(SKILLS_DIR, name, code, description) as root:
            result = await executor.execute(
                example,
                skills=SkillsNamespace(SkillLoader(Path(root)).discover()),
                extra_pool=await _project_pool(ctx, example),
            )
        if not result["success"]:
            raise ValueError(
                f"skill {name!r} not saved: example failed: {result['error']}"
            )
        trial_output = (result["output"] or "").rstrip()

    target = write_skill_files(SKILLS_DIR, name, code, description, example)

    loader: SkillLoader = ctx.request_context.lifespan_context["skills_loader"]
    executor.skills = SkillsNamespace(loader.discover())

    saved = f"Saved skill {name!r} to {target}"
    if example:
        saved += "\nexample ok" + (f":\n{trial_output}" if trial_output else "")
    return saved


@_tool_with_readable_errors
async def debug_roots(ctx: Context) -> str:
    """TEMP: report MCP roots the client exposes (per-session project dir probe)."""
    try:
        result = await asyncio.wait_for(ctx.session.list_roots(), timeout=ROOTS_TIMEOUT)
        return json.dumps([str(r.uri) for r in result.roots])
    except Exception as e:
        return f"list_roots failed: {type(e).__name__}: {e}"


# Значения transport, которые принимает MCPServer.run.
LOOPBACK_NAMES = ("127.0.0.1", "localhost", "[::1]")
_TRANSPORTS = ("stdio", "sse", "streamable-http")


def main():
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stdin.reconfigure(encoding="utf-8")

    transport = os.environ.get("CODE_RUNNER_TRANSPORT", "stdio")
    if transport not in _TRANSPORTS:
        raise SystemExit(
            f"неизвестный CODE_RUNNER_TRANSPORT={transport!r}, "
            f"допустимо: {', '.join(_TRANSPORTS)}"
        )
    if transport == "stdio":
        mcp.run()
        return
    address: dict[str, Any] = {
        "transport_security": TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[f"{name}:*" for name in LOOPBACK_NAMES],
            allowed_origins=[f"http://{name}:*" for name in LOOPBACK_NAMES],
        )
    }
    if host := os.environ.get("FASTMCP_HOST"):
        address["host"] = host
    if port := os.environ.get("FASTMCP_PORT"):
        address["port"] = int(port)
    mcp.run(transport=transport, **address)


if __name__ == "__main__":
    main()
