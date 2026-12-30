"""Exercise real local stdio handshakes without reading any app settings."""

import json
import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app.mcp_context import collect_context, review_query, validate_binding

SCHEMA = {
    "name": "lookup",
    "annotations": {"readOnlyHint": True},
    "inputSchema": {
        "type": "object",
        "properties": {"q": {"type": "string"}, "n": {"type": "integer", "minimum": 1}},
        "required": ["q", "n"],
        "additionalProperties": False,
    },
}
BIND = {"tool": "lookup", "query_key": "q", "arguments": {"n": 2}, "scopes": ["review", "interview"]}
SERVICE = r"""
import json, os, sys, time
def get():
    return json.loads(sys.stdin.readline())
def send(request, value):
    print(json.dumps({"jsonrpc": "2.0","id": request["id"], "result": value}), flush=True)
mode, schema = sys.argv[1], json.loads(sys.argv[2])
assert not os.environ.get('MCP_FIXTURE_PRIVATE')
init = get()
send(init, {"protocolVersion": init["params"]["protocolVersion"],"capabilities":{"tools":{}}})
assert get()["method"] == "notifications/initialized"
q=get()
assert q["method"]=="tools/list"
if mode=="delay":
    time.sleep(6)
if mode=="deny":
    schema["annotations"]["readOnlyHint"]=False
send(q, {"tools": [], "nextCursor": "page2"})
q=get()
assert q["params"]["cursor"]=="page2"
send(q, {"tools": [schema]})
q=get()
assert q["method"]=="tools/call" and q["params"]["name"]=="lookup"
a=q["params"]["arguments"]
assert a["n"]==2
if mode=="error":
    send(q, {"isError":True,"content":[{"type":"text","text":"DO NOT FORWARD"}]})
elif mode=="structured":
    send(q, {"structuredContent":{"fact":"model-evidence","apiKey":"DO NOT FORWARD"}})
else:
    send(q, {"content":[{"type":"image","data":"DO NOT FORWARD"},{"type":"text","text":"model-evidence:"+a["q"]}]})
"""


def server(mode="ok", **kw):
    return {
        "name": "fixture",
        "command": sys.executable,
        "args": ["-I", "-B", "-c", SERVICE, mode, json.dumps(SCHEMA)],
        "bindings": [BIND],
        **kw,
    }


class ContextTests(unittest.TestCase):
    def test_local_reference_service_manual_and_automatic_paths(self):
        from app.mcp_client import parse_server_spec

        root = Path(__file__).resolve().parents[1]
        cfg = {
            "name": "FAQ",
            "command": sys.executable,
            "args": ["-I", "-B", str(root / "examples/faq_mcp.py"), str(root / "examples/faq.md")],
            "bindings": [
                {
                    "tool": "search_notes",
                    "query_key": "query",
                    "arguments": {},
                    "scopes": ["review", "interview"],
                }
            ],
        }
        tool = parse_server_spec(cfg)
        self.assertTrue(tool.list_tools()[0]["annotations"]["readOnlyHint"])
        self.assertIn("先进先出", tool.call_tool("search_notes", {"query": "什么是队列？"}))
        for scope in ("review", "interview"):
            result = collect_context([cfg], scope, "队列有什么特点？")
            self.assertIn("先进先出", result.block, result.note)
            self.assertNotIn("事务隔离", result.block)
        missing = collect_context([cfg], "review", "unrelated_xyz")
        self.assertFalse(missing.block)
        self.assertIn("无匹配", missing.note)

    def test_windows_quoted_executable_and_unquoted_backslashes(self):
        from app.mcp_client import split_command

        command = r'"C:\Program Files\Notes\python.exe" C:\notes\server.py "D:\My Notes\data.md"'
        self.assertEqual(
            split_command(command, windows=True),
            [r"C:\Program Files\Notes\python.exe", r"C:\notes\server.py", r"D:\My Notes\data.md"],
        )
        import subprocess

        args = ["notes.exe", 'a "quoted" name', "D:\\my files\\", "", "don't"]
        self.assertEqual(split_command(subprocess.list2cmdline(args), windows=True), args)
        self.assertEqual(
            split_command(r"python3 /tmp/my\ notes/script.py", windows=False),
            ["python3", "/tmp/my notes/script.py"],
        )

    def test_permissions_arguments_and_schema(self):
        validate_binding(BIND, SCHEMA)
        for change in (
            {"arguments": {"n": 0}},
            {"arguments": {}},
            {"arguments": {"n": 2, "q": "override"}},
            {"query_key": "n"},
            {"scopes": ["other"]},
            {"tool": "other"},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_binding({**BIND, **change}, SCHEMA)
        for annotations in ({"readOnlyHint": False}, {"destructiveHint": True, "readOnlyHint": True}):
            with self.assertRaises(ValueError):
                validate_binding(
                    {**BIND, "trust_unannotated": True}, {**SCHEMA, "annotations": annotations}
                )
        plain = {**SCHEMA, "annotations": {}}
        with self.assertRaises(ValueError):
            validate_binding(BIND, plain)
        validate_binding({**BIND, "trust_unannotated": True}, plain)
        with self.assertRaises(ValueError):
            validate_binding(BIND, {**SCHEMA, "inputSchema": {"$ref": "https://example.invalid/schema"}})
        with self.assertRaises(ValueError):
            validate_binding(
                {**BIND, "arguments": {"n": 2, "filters": [{"api_key": "x"}]}},
                {
                    **SCHEMA,
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "q": {"type": "string"},
                            "filters": {"type": "array"},
                            "n": {"type": "integer"},
                        },
                    },
                },
            )

    def test_legacy_unapproved_disabled_or_wrong_scope_never_start(self):
        with patch("app.mcp_client.subprocess.Popen") as launch:
            for cfg in (
                {"command": "unknown"},
                server(enabled=False),
                server(bindings=[{**BIND, "scopes": ["review"]}]),
            ):
                self.assertFalse(collect_context([cfg], "interview", "question").note)
            self.assertFalse(collect_context([server()], "interview", "q", cancelled=lambda: True).block)
            launch.assert_not_called()

    def test_real_approved_tool_same_session_redaction_and_budget(self):
        with patch.dict(os.environ, {"MCP_FIXTURE_PRIVATE": "must not leak"}):
            ctx = collect_context(
                [server(), server("structured"), server("error"), server("ok")],
                "interview",
                "private_prefix" + "问" * 600,
            )
        self.assertEqual(ctx.block.count("model-evidence"), 2, ctx.note)
        self.assertNotIn("DO NOT FORWARD", ctx.block + ctx.note)
        self.assertNotIn("private_prefix", ctx.block)
        self.assertIn("失败", ctx.note)
        self.assertNotIn("问", ctx.note)

    def test_revoked_at_runtime_and_interruption(self):
        self.assertFalse(collect_context([server("deny")], "review", "x").block)
        event = threading.Event()
        start = time.monotonic()
        timer = threading.Timer(0.15, event.set)
        timer.start()
        try:
            ctx = collect_context([server("delay"), server()], "review", "x", cancelled=event.is_set)
        finally:
            timer.cancel()
        self.assertLess(time.monotonic() - start, 1.5)
        self.assertFalse(ctx.block)

    def test_review_query_excludes_self_ai_and_unattributed_bookmark_fragments(self):
        detail = {
            "interactions": [{"kind": "interview", "question": "first", "answer": "private"}],
            "bookmarks": [
                {
                    "label": "重点",
                    "excerpt": "private-fragment\n[00:03:10][我] private\n[00:03:11][对方] second",
                }
            ],
            "transcripts": [{"speaker": "you", "text": "private"}, {"speaker": "them", "text": "fallback"}],
        }
        query = review_query(detail)
        self.assertIn("first", query)
        self.assertIn("second", query)
        self.assertNotIn("private", query)
        self.assertNotIn("fallback", query)
        self.assertEqual(review_query({"transcripts": detail["transcripts"]}), "fallback")
        self.assertLessEqual(
            len(review_query({"transcripts": [{"speaker": "them", "text": "a" * 1800}]})), 1200
        )
