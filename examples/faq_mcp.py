"""Read-only stdio MCP example. Run with a single, explicitly selected UTF-8 notes file.

Each level-two Markdown heading contains search terms separated by |.
No third-party dependencies, network calls, prompt logs or writes.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path


TOOL = {
    "name": "search_notes",
    "description": "从指定的笔记文件查找标题关键词与问题匹配的段落。",
    "annotations": {"readOnlyHint": True, "destructiveHint": False},
    "inputSchema": {
        "type": "object",
        "properties": {"query": {"type": "string", "minLength": 1, "maxLength": 1200}},
        "required": ["query"],
        "additionalProperties": False,
    },
}


def load_notes(path):
    if not path.is_file() or path.stat().st_size > 2_000_000:
        raise ValueError("请选择 2 MB 内的本地笔记。")
    notes = []
    for section in re.split(r"(?m)^##[ \t]+", path.read_text(encoding="utf-8-sig"))[1:]:
        title, _, body = section.partition("\n")
        keys = [key.strip().casefold() for key in title.split("|") if key.strip()]
        if keys and body.strip():
            notes.append((keys, body.strip()[:800]))
    return notes


def respond(msg, notes):
    method = msg.get("method")
    params = msg.get("params", {})
    if method == "initialize":
        return {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "local-notes", "version": "1.0.0"},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [TOOL]}
    if method == "tools/call" and params.get("name") == TOOL["name"]:
        args = params.get("arguments", {})
        query = args.get("query")
        if set(args) != {"query"} or not isinstance(query, str) or not 0 < len(query) <= 1200:
            raise ValueError()
        matches = []
        for keys, body in notes:
            if any(key in query.casefold() for key in keys):
                matches.append({"type": "text", "text": body})
                if len(matches) == 3:
                    break
        return {"content": matches}
    raise LookupError()


def main():
    if len(sys.argv) != 2:
        raise SystemExit("用法：python3 -I -B faq_mcp.py 笔记文件.md")
    try:
        notes = load_notes(Path(sys.argv[1]))
    except (OSError, ValueError):
        raise SystemExit("无法读取指定的 UTF-8 笔记文件。") from None
    for line in sys.stdin.buffer:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict) or "id" not in msg or "method" not in msg:
            continue
        reply = {"jsonrpc": "2.0", "id": msg["id"]}
        try:
            reply["result"] = respond(msg, notes)
        except (ValueError, AttributeError, TypeError):
            reply["error"] = {"code": -32602, "message": "Invalid params"}
        except LookupError:
            reply["error"] = {"code": -32601, "message": "Unknown method"}
        print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    main()
