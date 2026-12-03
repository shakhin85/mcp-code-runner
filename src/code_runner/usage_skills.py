import hashlib
import json
from collections.abc import Sequence
from functools import cached_property
from importlib.resources import files
from pathlib import Path
from typing import Any

from mcp.server.extension import Extension, MethodBinding, ResourceBinding
from mcp.server.mcpserver.resources import FunctionResource, TextResource
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_PARAMS, RequestParams

from .skill_signatures import render_signatures

SIGNATURE_PREFIXES = {"code-runner": "", "memory": "memory_"}


def _file_entry(uri: str, text: str) -> dict[str, Any]:
    body = text.encode()
    return {
        "uri": uri,
        "digest": f"sha256:{hashlib.sha256(body).hexdigest()}",
        "size": len(body),
    }


class GetSkillParams(RequestParams):
    uri: str


class UsageSkill:
    def __init__(self, name: str, skills_dir: Path):
        self.uri = f"skill://{name}/SKILL.md"
        self.signatures_uri = f"skill://{name}/signatures.md"
        self._skills_dir = skills_dir
        self._signature_prefix = SIGNATURE_PREFIXES[name]
        source = files("code_runner").joinpath("mcp_skills", name, "SKILL.md")
        self.markdown = source.read_text(encoding="utf-8")

    def signatures(self) -> str:
        return render_signatures(self._skills_dir, self._signature_prefix)

    @cached_property
    def frontmatter(self) -> dict[str, str]:
        header = self.markdown.split("---\n", 2)[1]
        fields = dict(line.split(": ", 1) for line in header.splitlines())
        return {"name": fields["name"], "description": json.loads(fields["description"])}

    def descriptor(self) -> dict[str, Any]:
        return {
            "uri": self.uri,
            "frontmatter": self.frontmatter,
            "resources": [
                _file_entry(self.uri, self.markdown),
                _file_entry(self.signatures_uri, self.signatures()),
            ],
        }

    def resources(self) -> list[ResourceBinding]:
        name = self.frontmatter["name"]
        return [
            ResourceBinding(
                TextResource(
                    uri=self.uri, name=name, mime_type="text/markdown", text=self.markdown
                )
            ),
            ResourceBinding(
                FunctionResource.from_function(
                    self.signatures,
                    uri=self.signatures_uri,
                    name=f"{name}-signatures",
                    mime_type="text/markdown",
                )
            ),
        ]


class UsageSkills(Extension):
    identifier = "io.modelcontextprotocol/skills"

    def __init__(self, skills_dir: Path):
        skills = [UsageSkill(name, skills_dir) for name in SIGNATURE_PREFIXES]
        self._skills = {skill.uri: skill for skill in skills}

    def resources(self) -> Sequence[ResourceBinding]:
        return [binding for skill in self._skills.values() for binding in skill.resources()]

    def methods(self) -> Sequence[MethodBinding]:
        return [
            MethodBinding("skills/list", RequestParams, self._list),
            MethodBinding("skills/get", GetSkillParams, self._get),
        ]

    async def _list(self, ctx: Any, params: RequestParams) -> dict[str, Any]:
        return {"skills": [skill.descriptor() for skill in self._skills.values()]}

    async def _get(self, ctx: Any, params: GetSkillParams) -> dict[str, Any]:
        if params.uri not in self._skills:
            raise MCPError(INVALID_PARAMS, f"unknown skill: {params.uri}")
        return {"skill": self._skills[params.uri].descriptor()}
