import hashlib
import json
from functools import cached_property
from importlib.resources import files
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.resources import TextResource
from mcp.shared.message import SessionMessage
from mcp.types import (
    INVALID_PARAMS,
    ErrorData,
    JSONRPCError,
    JSONRPCMessage,
    JSONRPCRequest,
    JSONRPCResponse,
    ServerCapabilities,
)

SKILLS_EXTENSION = "io.modelcontextprotocol/skills"


class UsageSkill:
    def __init__(self, name: str):
        self.uri = f"skill://{name}/SKILL.md"
        source = files("code_runner").joinpath("mcp_skills", name, "SKILL.md")
        self.markdown = source.read_text(encoding="utf-8")

    @cached_property
    def descriptor(self) -> dict[str, Any]:
        header = self.markdown.split("---\n", 2)[1]
        fields = dict(line.split(": ", 1) for line in header.splitlines())
        body = self.markdown.encode()
        return {
            "uri": self.uri,
            "frontmatter": {
                "name": fields["name"],
                "description": json.loads(fields["description"]),
            },
            "resources": [
                {
                    "uri": self.uri,
                    "digest": f"sha256:{hashlib.sha256(body).hexdigest()}",
                    "size": len(body),
                }
            ],
        }


class _SkillRequestReader:
    def __init__(self, incoming, outgoing, skills: dict[str, UsageSkill]):
        self._incoming = incoming
        self._outgoing = outgoing
        self._skills = skills

    async def __aenter__(self):
        await self._incoming.__aenter__()
        return self

    async def __aexit__(self, *exc_info):
        return await self._incoming.__aexit__(*exc_info)

    def __aiter__(self):
        return self

    async def __anext__(self):
        while True:
            message = await self._incoming.__anext__()
            reply = self._reply(getattr(getattr(message, "message", None), "root", None))
            if reply is None:
                return message
            await self._outgoing.send(SessionMessage(message=JSONRPCMessage(reply)))

    def __getattr__(self, name):
        return getattr(self._incoming, name)

    def _reply(self, request) -> JSONRPCResponse | JSONRPCError | None:
        if not isinstance(request, JSONRPCRequest):
            return None
        if request.method == "skills/list":
            result = {"skills": [skill.descriptor for skill in self._skills.values()]}
        elif request.method == "skills/get":
            uri = (request.params or {}).get("uri")
            if uri not in self._skills:
                error = ErrorData(code=INVALID_PARAMS, message=f"unknown skill: {uri}")
                return JSONRPCError(jsonrpc="2.0", id=request.id, error=error)
            result = {"skill": self._skills[uri].descriptor}
        else:
            return None
        return JSONRPCResponse(jsonrpc="2.0", id=request.id, result=result)


def serve_usage_skills(mcp: FastMCP, names: tuple[str, ...]) -> None:
    skills = {skill.uri: skill for skill in map(UsageSkill, names)}
    for skill in skills.values():
        mcp.add_resource(
            TextResource(
                uri=skill.uri,
                name=skill.descriptor["frontmatter"]["name"],
                mime_type="text/markdown",
                text=skill.markdown,
            )
        )
    server = mcp._mcp_server
    run, get_capabilities = server.run, server.get_capabilities

    def capabilities_with_skills(*args, **kwargs) -> ServerCapabilities:
        declared = get_capabilities(*args, **kwargs).model_dump(exclude_none=True)
        return ServerCapabilities(**declared, extensions={SKILLS_EXTENSION: {}})

    async def run_with_skills(read_stream, write_stream, *args, **kwargs):
        reader = _SkillRequestReader(read_stream, write_stream, skills)
        return await run(reader, write_stream, *args, **kwargs)

    server.get_capabilities = capabilities_with_skills  # type: ignore[method-assign]
    server.run = run_with_skills  # type: ignore[method-assign]
