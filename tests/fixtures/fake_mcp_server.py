"""A tiny MCP server over STDIO for the tests: two tools, one read-only. Standard library only."""
import json
import sys


def reply(mid, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": mid}
    msg["error" if error else "result"] = error or result
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


TOOLS = [
    {"name": "add", "description": "Add two numbers.", "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}}, "required": ["a", "b"]}},
    {"name": "write_note", "description": "Write a note somewhere.",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
]

for line in sys.stdin:
    try:
        req = json.loads(line)
    except ValueError:
        continue
    mid, method, p = req.get("id"), req.get("method"), req.get("params") or {}
    if mid is None:
        continue                                            # a notification
    if method == "initialize":
        reply(mid, {"protocolVersion": p.get("protocolVersion"), "capabilities": {"tools": {}},
                    "serverInfo": {"name": "fake-mcp", "version": "0.1"}})
    elif method == "tools/list":
        if not p.get("cursor"):
            reply(mid, {"tools": TOOLS[:1], "nextCursor": "page2"})
        else:
            reply(mid, {"tools": TOOLS[1:]})
    elif method == "tools/call":
        a = p.get("arguments") or {}
        if p.get("name") == "add":
            reply(mid, {"content": [{"type": "text", "text": str(int(a["a"]) + int(a["b"]))}]})
        elif p.get("name") == "write_note":
            reply(mid, {"content": [{"type": "text", "text": "noted: " + a.get("text", "")}]})
        else:
            reply(mid, error={"code": -32602, "message": "unknown tool"})
    else:
        reply(mid, error={"code": -32601, "message": "method not found"})
