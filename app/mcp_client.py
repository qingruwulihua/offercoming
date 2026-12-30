from __future__ import annotations

import json
import os
import queue
import re
import shlex
import signal
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional


def sensitive_key(key: str) -> bool:
    name = re.sub(r"[^a-z0-9]", "", key.casefold())
    return name in {
        "auth",
        "authorization",
        "cookie",
        "credentials",
        "pwd",
        "passwd",
        "bearer",
    } or name.endswith(("apikey", "token", "password", "secret", "privatekey", "accesskey", "credential"))


def _redact(data):
    if isinstance(data, dict):
        return {k: _redact(v) for k, v in data.items() if not sensitive_key(k)}
    if isinstance(data, list):
        return [_redact(item) for item in data]
    return data


def _tool_text(result):
    parts = []
    for item in result.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
            value = item["text"]
            if value.lstrip().startswith(("{", "[")):
                try:
                    value = json.dumps(_redact(json.loads(value)), ensure_ascii=False)
                except ValueError:
                    pass
            parts.append(value)
    if not parts and isinstance(result.get("structuredContent"), dict):
        parts.append(json.dumps(_redact(result["structuredContent"]), ensure_ascii=False))
    return "\n".join(parts)


def _environment(extra):
    allowed = {
        "PATH",
        "HOME",
        "USER",
        "LANG",
        "SHELL",
        "TMP",
        "TMPDIR",
        "TEMP",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "PROGRAMFILES",
        "HOMEDRIVE",
        "HOMEPATH",
        "XDG_DATA_HOME",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
    }
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed or k.startswith("LC_")}
    env.update({str(k): str(v) for k, v in extra.items()})
    return env


class MCPError(RuntimeError):
    pass


class StdioMCPClient:
    """轻量本地 MCP（Stdio JSON-RPC 2.0）客户端，支持列出工具与调用工具。"""

    def __init__(
        self,
        name: str,
        command: str,
        args: Optional[List[str]] = None,
        env: Optional[Dict[str, str]] = None,
        timeout: float = 12.0,
    ) -> None:
        self.name = name
        self.command = command
        self.args = list(args or [])
        self.env = dict(env or {})
        self.timeout = timeout

    def _request(self, method, params, *, prepare=None, cancelled=lambda: False) -> dict:
        """Use one bounded stdio session for discovery, authorization and execution."""
        if cancelled():
            raise MCPError("已取消 MCP 查询")
        deadline = time.monotonic() + self.timeout
        try:
            proc = subprocess.Popen(
                [self.command, *self.args],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=_environment(self.env),
                start_new_session=os.name == "posix",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, ValueError) as exc:
            raise MCPError("启动 MCP 服务失败，请检查本机命令") from exc

        # All blocking pipe operations live on a daemon thread. A wrapper may leave a child
        # holding a pipe even when the process itself has exited.
        finished = threading.Event()
        stop = threading.Event()
        outcome = queue.SimpleQueue()

        def check():
            if stop.is_set() or cancelled():
                raise MCPError("已取消 MCP 查询")
            if time.monotonic() >= deadline:
                raise MCPError("MCP 服务响应超时")

        def send(request):
            check()
            proc.stdin.write((json.dumps(request, ensure_ascii=False, allow_nan=False) + "\n").encode())
            proc.stdin.flush()

        def exchange(operation, arguments, rid=None):
            request = {"jsonrpc": "2.0", "method": operation, "params": arguments}
            if rid is not None:
                request["id"] = rid
            send(request)
            if rid is None:
                return {}
            while True:
                check()
                line = proc.stdout.readline(4_194_305)
                if not line:
                    raise MCPError(f"MCP 服务未返回 {operation} 的完整结果")
                if len(line) > 4_194_304:
                    raise MCPError("MCP 返回内容过大，请缩小请求范围")
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if "method" in msg:
                    if "id" in msg:
                        reply = {"jsonrpc": "2.0", "id": msg["id"]}
                        if msg["method"] == "ping":
                            reply["result"] = {}
                        else:
                            reply["error"] = {"code": -32601, "message": "Method not supported"}
                        send(reply)
                    continue
                if msg.get("id") != rid:
                    continue
                result = msg.get("result")
                if "error" in msg or not isinstance(result, dict):
                    raise MCPError(f"MCP 服务未能完成 {operation}")
                if result.get("isError"):
                    raise MCPError("MCP 工具执行失败，请检查工具参数与服务状态")
                return result

        def session():
            exchange(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "offercoming", "version": "1.2.0"},
                },
                1,
            )
            exchange("notifications/initialized", {})
            rid = 2
            if method == "tools/list" or prepare is not None:
                tools = []
                seen = set()
                cursor = {}
                for _ in range(16):
                    result = exchange("tools/list", cursor, rid)
                    rid += 1
                    page = result.get("tools")
                    if not isinstance(page, list) or len(tools) + len(page) > 1024:
                        raise MCPError("MCP 服务未返回有效工具列表")
                    tools.extend(t for t in page if isinstance(t, dict))
                    token = result.get("nextCursor")
                    if not token:
                        break
                    if not isinstance(token, str) or token in seen or len(token) > 4096:
                        raise MCPError("MCP 服务的分页无效")
                    seen.add(token)
                    cursor = {"cursor": token}
                else:
                    raise MCPError("MCP 工具页数超出限制")
                if method == "tools/list":
                    return {"tools": tools}
                matches = [t for t in tools if t.get("name") == params["name"]]
                if len(matches) != 1:
                    raise MCPError("所选工具不存在或名称重复")
                check()
                params["arguments"] = prepare(matches[0])
            return exchange(method, params, rid)

        def run():
            try:
                outcome.put(session())
            except Exception as exc:
                outcome.put(exc)
            finally:
                finished.set()
                for pipe in (proc.stdin, proc.stdout):
                    try:
                        pipe.close()
                    except OSError:
                        pass

        thread = threading.Thread(target=run, daemon=True, name="MCP-stdio")
        thread.start()
        try:
            while not finished.wait(0.03):
                check()
            check()
            response = outcome.get()
            if isinstance(response, MCPError):
                raise response
            if isinstance(response, Exception):
                raise MCPError("MCP 工具声明或服务连接异常") from response
            return response
        finally:
            stop.set()
            # Let a normal server process EOF before retiring its private stdio group.
            if finished.is_set():
                thread.join(0.02)
            try:
                if os.name == "posix":
                    # Only the private process group we just created, including stdio wrappers.
                    os.killpg(proc.pid, signal.SIGKILL)
                elif proc.poll() is None:
                    proc.kill()
            except OSError:
                if proc.poll() is None:
                    proc.kill()
            try:
                proc.wait(timeout=0.15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=0.15)
            thread.join(0.05)

    def list_tools(self) -> List[Dict[str, Any]]:
        return self._request("tools/list", {})["tools"]

    def call_tool(self, tool_name: str, arguments: Optional[Dict[str, Any]] = None) -> str:
        return _tool_text(self._request("tools/call", {"name": tool_name, "arguments": arguments or {}}))

    def call_bound_tool(self, tool_name, prepare, cancelled) -> str:
        return _tool_text(
            self._request("tools/call", {"name": tool_name}, prepare=prepare, cancelled=cancelled)
        )


def split_command(command: str, *, windows: bool = os.name == "nt") -> list[str]:
    """Split arguments without a shell. Windows paths retain unquoted backslashes."""
    if not windows:
        return shlex.split(command)
    # Reverse the quoting used by subprocess.list2cmdline. A backslash is only
    # special when followed by a double quote. Single quotes are literal.
    args = []
    parts = []
    quoted = started = False
    for token in re.findall(r'\\*"|[ \t]+|\\+|[^"\\ \t]+', command):
        if token.endswith('"'):
            count = len(token) - 1
            parts.append("\\" * (count // 2))
            if count % 2:
                parts.append('"')
            else:
                quoted = not quoted
        elif token.isspace() and not quoted:
            if started:
                args.append("".join(parts))
                parts.clear()
                started = False
            continue
        else:
            parts.append(token)
        started = True
    if quoted:
        raise ValueError("请检查启动命令中的双引号。")
    if started:
        args.append("".join(parts))
    return args


def parse_server_spec(entry: Dict[str, Any]) -> StdioMCPClient:
    name = str(entry.get("name") or "mcp")
    raw_cmd = str(entry.get("command") or "").strip()
    args = entry.get("args")
    if isinstance(args, list):
        cmd_parts = [raw_cmd]
        arg_list = [str(a) for a in args]
    else:
        tokens = split_command(raw_cmd) if raw_cmd else []
        cmd_parts = tokens[:1]
        arg_list = tokens[1:]
    if not cmd_parts or not cmd_parts[0]:
        raise MCPError(f"MCP 服务「{name}」缺少启动命令")
    return StdioMCPClient(
        name=name,
        command=cmd_parts[0],
        args=arg_list,
        env=entry.get("env") if isinstance(entry.get("env"), dict) else None,
    )
