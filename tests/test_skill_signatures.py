from code_runner.skill_signatures import render_signatures


def _skill(root, name, source):
    folder = root / name
    folder.mkdir()
    (folder / "script.py").write_text(source, encoding="utf-8")
    (folder / "SKILL.md").write_text(f"---\nname: {name}\n---\n", encoding="utf-8")


def test_renders_calls_as_the_sandbox_accepts_them(tmp_path):
    _skill(
        tmp_path,
        "memory_get",
        "async def by_id(memory_id, *_removed_pos, limit=5, **_removed_kw):\n"
        '    """Read one record.\n\n    More."""\n'
        "def _hidden():\n    pass\n",
    )
    _skill(tmp_path, "md_table", "def table(rows, title=None, **kwargs):\n    return rows\n")

    text = render_signatures(tmp_path)

    assert "await skills.memory_get.by_id(memory_id, *, limit=5)  # Read one record.\n" in text
    assert "\nskills.md_table.table(rows, title=None, **kwargs)\n" in text
    assert "_hidden" not in text
    assert "_removed" not in text


def test_prefix_selects_skills(tmp_path):
    _skill(tmp_path, "memory_get", "def by_id(x):\n    pass\n")
    _skill(tmp_path, "md_table", "def table(x):\n    pass\n")

    text = render_signatures(tmp_path, "memory_")

    assert "memory_get" in text
    assert "md_table" not in text


def test_unreadable_skill_does_not_hide_the_others(tmp_path):
    _skill(tmp_path, "binary_script", "")
    (tmp_path / "binary_script" / "script.py").write_bytes(b"\xff")
    _skill(tmp_path, "binary_description", "def f():\n    pass\n")
    (tmp_path / "binary_description" / "SKILL.md").write_bytes(b"\xff")
    _skill(tmp_path, "md_table", "def table(x):\n    pass\n")

    text = render_signatures(tmp_path)

    assert "skills.md_table.table(x)" in text
    assert "binary_" not in text


def test_broken_skill_does_not_hide_the_others(tmp_path):
    _skill(tmp_path, "broken", "def (:\n")
    _skill(tmp_path, "md_table", "def table(x):\n    pass\n")

    text = render_signatures(tmp_path)

    assert "# skills.broken: script.py does not parse" in text
    assert "skills.md_table.table(x)" in text
