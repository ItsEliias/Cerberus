"""A small MCP server with an interactive panel, run over stdio by the tests."""

import asyncio
import json

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.types import CallToolResult, Resource, TextContent, Tool, ToolAnnotations

BOARD = "ui://demo/board"
NONE = {"type": "object", "properties": {}}
server = Server("demo")


@server.list_tools()
async def list_tools():
    return [
        Tool(name="show_board", description="Show the board", inputSchema=NONE,
             _meta={"ui": {"resourceUri": BOARD}}),
        Tool(name="show_broken", description="Its panel is missing", inputSchema=NONE,
             _meta={"ui/resourceUri": "ui://demo/missing"}),
        Tool(name="get_card", description="One card", inputSchema=NONE,
             _meta={"ui": {"visibility": ["app"]}}),
        Tool(name="move_card", description="Move a card", inputSchema=NONE,
             annotations=ToolAnnotations(readOnlyHint=False),
             _meta={"ui": {"visibility": ["app"]}}),
        Tool(name="list_plain", description="No panel", inputSchema=NONE),
        Tool(name="get_secret", description="Not for panels", inputSchema=NONE,
             _meta={"ui": {"visibility": ["model"]}}),
    ]


@server.call_tool()
async def call_tool(name, arguments):
    capabilities = server.request_context.session.client_params.capabilities
    return CallToolResult(
        content=[TextContent(type="text", text=f"{name} {json.dumps(arguments)}")],
        structuredContent={"client": capabilities.model_dump(exclude_none=True)},
        _meta={"note": "for the panel"},
    )


@server.list_resources()
async def list_resources():
    return [Resource(name="board", uri=BOARD, _meta={"ui": {
        "csp": {"resourceDomains": ["https://cdn.example.com", "http://192.168.1.1"]},
        "prefersBorder": False,
    }})]


@server.read_resource()
async def read_resource(uri):
    if str(uri) != BOARD:
        raise ValueError("no such page")
    return [ReadResourceContents(
        content="<!doctype html><script>/* board */</script>", mime_type="text/html;profile=mcp-app")]


async def main():
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
