---
name: memory
description: "Long-term agent memory (mcpms) through code-runner: skills.memory_compact, memory_get, memory_create, memory_update inside execute_code. Use when: why a decision was made, what is known about a project, «вспомни», «запомни», «сохрани в память», «что мы решили», save a root cause, an architecture decision or a preference, mark a record obsolete. NOT for: where the current task stopped → taskrec; what the code does now → codegraph; a task for a person → Linear."
---

# memory

The memory holds reasons: root causes, decisions, patterns, preferences. All functions run inside `execute_code` of code-runner, and all of them need `await`, except `memory_compact.compress`. All parameters: `skill://memory/signatures.md`, read it with ReadMcpResourceTool.

## Search

```python
found = await skills.memory_compact.query("agent-bus wake draft", top_k=5)
for m in found["primary"]:
    print(m["id"], m["importance"], m["title"], m["preview"])
```

- `project_ids` takes numbers, not names: `await skills.memory_create.list_projects()` returns pairs (id, name). You do not know the id → omit it and search everywhere.
- The full text of a record: `await skills.memory_get.by_id(id)`, several: `by_ids([id1, id2])`.
- Obsolete records are hidden. Hypotheses and rejected ideas are hidden too, until you pass `include_hypotheses=True`.
- Three or more queries in one block → set `timeout=180` in `execute_code`.
- A record is what was true when it was written. Check a path, a flag or a name against the current code before you rely on it.

## Save

Search first. A record on the same fact exists → update it, do not create a second one.

```python
r = await skills.memory_create.memory(
    title="...", content="...", context="...",
    keywords=["..."], tags=["<project>", "scope:fact"], importance=8,
)
print(r)
```

- All six fields are required. `title` up to 100 characters, `content` up to 2000.
- Save with importance 7-9: a root cause, an architecture decision, a pattern, a preference, the meaning of a field. Do not save temporary state, tasks or secrets.
- Importance 7 and above needs one `scope:fact`, `scope:hypothesis` or `scope:rejected` tag.
- Importance 7 and above carries exactly one origin tag. Without it the wrapper adds `origin:agent_proposed`. Pass `origin:user_authorized` only if the user confirmed this fact in this session.
- The answer `skipped_duplicate` means the record exists: update that one. `review_candidates` lists similar records: compare them with yours.
- A session summary is one call: `await skills.memory_create.session("topic", ["bullet", "bullet"])`, 3-5 bullets, up to 800 characters. It finds the project itself.

## Update

```python
await skills.memory_update.memory(record_id, content="new text")
await skills.memory_update.obsolete(record_id, reason="...", superseded_by=new_id)
await skills.memory_update.link(record_id, [other_id])
```

- Only the passed fields change.
- A new `content` or `title` creates a new record in place of the old one, and `content_hash` changes. Use the id from the answer for the next call.
- A fact is no longer true → `obsolete` with a reason. `superseded_by` names the record that replaces it.
