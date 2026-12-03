---
name: code-runner
description: "Our code-runner MCP server (execute_code, search_tools, save_skill, get_metrics): run Python that calls other MCP servers and returns only the summary. Use when: 3 or more calls of one type, more than 5 KB of raw data to aggregate, a loop with dependent steps, a chain of SQL queries, «прогони через code-runner», an execute_code error (BlockedImport, NameError, TypeError, coroutine has no attribute). NOT for: one or two calls without post-processing → the direct MCP tool; agent memory → skill memory; bp-1c and zup-1c → only the direct MCP tool."
---

# code-runner

`execute_code` runs Python in a sandbox. Every connected MCP server is an object there: `rows = await postgres_ofd.execute_sql(sql="...")`. Hyphens in a server name become underscores.

The call pays off only if the raw data stays in the sandbox and `print` returns a summary. The output ends with a receipt: `[cr] 3 tool calls · 120KB raw → 1.2KB in context`. The line `no aggregation happened here` means: call that tool directly next time.

## Order

1. You do not know the server or the tool → `list_available_tools`, then `search_tools` for the signature.
2. One `execute_code` block: fetch, aggregate, `print` only the needed fields.
3. You need the fetched data in the next call → pass the same `session_id` to both. Sessions expire after about 10 minutes without calls.

## Rules that are broken most often

1. **`await` every call that reaches an MCP server or the memory.** This includes `skills.memory_*`, `skills.pbi.*` except `pbi.reset`, `skills.bp_cash_balance.*`, `skills.llm_batch.run` and `.models`. The symptom of a miss: `'coroutine' object has no attribute 'get'`.
   Without `await`: `md_table`, `csv_export`, `sum_column`, `snapshot_diff`, `schema_dump`, `jev`, `llm_batch.summary`.
2. **Do not write `import`.** These modules are ready by name: `re json asyncio datetime decimal math collections time itertools functools statistics random string textwrap dataclasses uuid hashlib base64 heapq bisect`. Another module is needed → do that step in the shell.
3. **Do not guess a `skills.*` signature.** Read `skill://code-runner/signatures.md` with ReadMcpResourceTool before the first `skills.*` call: the server builds it from the code, `await` included. A `TypeError` carries a HINT with the real parameters.

Also closed: `getattr hasattr setattr vars globals locals dir help eval exec` and dunder attributes except `__name__`. See the type of a value with `str(type(x))`.

## Files

- Read: an absolute path under `~/projects` (env `CODE_RUNNER_READ_ROOTS`). Secrets such as `.env*`, `*.pem`, `.mcp.json` are denied.
- Write: only a relative path, and only with `session_id`. The file lands in the session workspace; copy it out with the shell.

## Limits

| Parameter | Default | When to change |
|---|---|---|
| `timeout` | 60 s | several slow calls in one block: 180 |
| `per_call_timeout` | 30 s | one MCP call is slow; `timeout` stays the upper bound |
| `auto_limit` | 500 rows | a bare SELECT gets this LIMIT; write your own LIMIT or aggregate |
| `max_output_bytes` | 20000 | prefer a narrower `print` |
| `raw_cap` | 256 KB | one answer above it arrives as a truncated string, not as rows |

With `session_id`, output above the limit is kept: `restore(id, start, end)` or `restore(id, grep="re")` reads it without a new run of the tools.

## Writes

A tool with a name like add, create, update, delete is denied and raises `PermissionError` with the exact entry to pass in `allow_side_effects`. Pass it only when the user asked for this write, with a cap: `"bitrix24.crm_deal_add:1"`. `allow_tainted` is for text that came from the web or mail: read that text before you allow it.

## Pitfall: servers with an exclusive lock

code-runner starts its own copy of each server. A 1C server with a code index (`--dump` or `--cache-dir` in its `.mcp.json` args) allows one copy, so code-runner does not start it: `NameError` on `zup_1c` or `bp_1c`. Call such a server only directly, one query at a time. `bp-1c` without these args works in `execute_code`.
