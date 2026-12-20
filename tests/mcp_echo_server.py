"""A tiny local MCP server for the tests: python tests/mcp_echo_server.py (speaks MCP over stdio)."""
from mcp.server import MCPServer

server = MCPServer("echo")


@server.tool()
def shout(text: str) -> str:
    """Return the text in capitals."""
    return text.upper()


@server.tool()
def big(lines: int) -> str:
    """Return a long text with the given number of lines."""
    return "\n".join(f"line {i} " + "x" * 60 for i in range(lines))


if __name__ == "__main__":
    server.run("stdio")
