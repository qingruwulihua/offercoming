"""Offline stdio interoperability checks using an isolated Python fixture."""

import sys
import unittest

from app.mcp_client import MCPError, StdioMCPClient


SERVER = r"""
import sys, json, time
mode = sys.argv[1]
def reply(rid, result):
    print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": result}), flush=True)
init = json.loads(sys.stdin.readline())
assert init["method"] == "initialize"
if mode == "timeout":
    time.sleep(5)
if mode == "broken":
    print(json.dumps({"jsonrpc":"2.0","id":1,"error":{"code":2,"message":"rejected"}}), flush=True)
    sys.exit()
reply(init["id"], {"protocolVersion": init["params"]["protocolVersion"], "capabilities": {"tools": {}}})
assert json.loads(sys.stdin.readline())["method"] == "notifications/initialized"
op = json.loads(sys.stdin.readline())
if mode == "no-response":
    sys.exit()
if mode == "failed":
    reply(op["id"], {"isError": True, "content": [{"type":"text","text":"failure"}]})
elif op["method"] == "tools/list":
    reply(op["id"], {"tools": [{"name":"sample"}]})
else:
    reply(op["id"], {"content": [{"type":"text","text":op["params"]["arguments"]["text"]}]})
# A long-lived server does not exit after each call, even after reading stdin.
time.sleep(2)
"""


class StdioTests(unittest.TestCase):
    def service(self, mode):
        return StdioMCPClient("fixture", sys.executable, ["-I", "-B", "-c", SERVER, mode], timeout=0.6)

    def test_receives_result_without_waiting_for_process_exit(self):
        c = self.service("ok")
        self.assertEqual(c.list_tools(), [{"name": "sample"}])
        self.assertEqual(c.call_tool("sample", {"text": "正常返回"}), "正常返回")

    def test_error_or_incomplete_handshake_is_not_zero_tools(self):
        for mode in ("broken", "no-response"):
            with self.subTest(mode=mode), self.assertRaises(MCPError):
                self.service(mode).list_tools()

    def test_error_result_is_not_success(self):
        with self.assertRaisesRegex(MCPError, "执行失败"):
            self.service("failed").call_tool("sample")

    def test_handshake_timeout(self):
        with self.assertRaisesRegex(MCPError, "超时"):
            self.service("timeout").list_tools()
