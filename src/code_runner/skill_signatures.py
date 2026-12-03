import ast
from pathlib import Path

from code_runner.skills import SkillLoader

HEADER = """# Signatures of `skills.*`

The server builds this file from the code of the skills on every read.
Write `await` where it stands. Omit a parameter with an uppercase default:
that constant exists only inside the skill.
"""


def _call(skill_name: str, function: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    parameters = function.args
    if parameters.vararg and parameters.vararg.arg.startswith("_"):
        parameters.vararg = None
    if parameters.kwarg and parameters.kwarg.arg.startswith("_"):
        parameters.kwarg = None
    prefix = "await " if isinstance(function, ast.AsyncFunctionDef) else ""
    call = f"{prefix}skills.{skill_name}.{function.name}({ast.unparse(parameters)})"
    purpose = (ast.get_docstring(function) or "").split("\n", 1)[0]
    return f"{call}  # {purpose}" if purpose else call


def _skill_calls(skill_name: str, source: str) -> list[str]:
    try:
        module = ast.parse(source)
    except SyntaxError:
        return [f"# skills.{skill_name}: script.py does not parse"]
    return [
        _call(skill_name, node)
        for node in module.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and not node.name.startswith("_")
    ]


def render_signatures(skills_dir: Path, name_prefix: str = "") -> str:
    blocks = [
        "\n".join(_skill_calls(name, spec.source))
        for name, spec in SkillLoader(skills_dir).discover().items()
        if name.startswith(name_prefix)
    ]
    return HEADER + "\n```python\n" + "\n\n".join(blocks) + "\n```\n"
