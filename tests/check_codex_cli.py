"""Offline smoke test with an installed Codex CLI and a synthetic localhost Responses server."""

import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch


def smoke(executable):
    ids = []
    prompts = []
    efforts = []
    marker = "LOCAL_OK_平均数"

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_error(404)

        def do_POST(self):
            if not self.path.endswith("/responses"):
                self.send_error(404)
                return
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            ids.append(request.get("model"))
            metadata = (request.get("client_metadata") or {}).get("x-codex-turn-metadata", "{}")
            efforts.append((
                json.loads(metadata).get("reasoning_effort"),
                (request.get("reasoning") or {}).get("effort"),
            ))
            prompts.append(json.dumps(request.get("input"), ensure_ascii=False))
            text = {"type": "output_text", "text": marker, "annotations": []}
            item = {
                "type": "message",
                "id": "msg_1",
                "role": "assistant",
                "content": [text],
                "status": "completed",
            }
            events = [
                {"type": "response.created", "response": {"id": "resp_1"}},
                {
                    "type": "response.output_item.added",
                    "output_index": 0,
                    "item": dict(item, content=[], status="in_progress"),
                },
                {
                    "type": "response.output_text.delta",
                    "output_index": 0,
                    "content_index": 0,
                    "item_id": "msg_1",
                    "delta": marker,
                },
                {"type": "response.output_item.done", "output_index": 0, "item": item},
                {
                    "type": "response.completed",
                    "response": {"id": "resp_1", "status": "completed", "output": [item]},
                },
            ]
            data = "".join(
                f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        code_home = Path(tmp) / ".codex"
        code_home.mkdir()
        (code_home / "config.toml").write_text(
            'model_provider = "fixture"\nmodel = "fixture-default"\nmodel_reasoning_effort = "medium"\n'
            '[analytics]\nenabled = false\n'
            '[model_providers.fixture]\nname = "Local fixture"\nwire_api = "responses"\n'
            f'base_url = "http://127.0.0.1:{server.server_port}/v1"\nrequest_max_retries = 0\nstream_max_retries = 0\n'
        )
        shim = Path(tmp) / ".local/bin/codex"
        shim.parent.mkdir(parents=True)
        shim.symlink_to(executable)
        env = dict(
            PATH="/usr/bin:/bin:/usr/sbin:/sbin",
            HOME=tmp,
            CODEX_HOME=str(code_home),
            LANG="en_US.UTF-8",
            TMPDIR=tmp,
            HTTP_PROXY="http://127.0.0.1:1",
            HTTPS_PROXY="http://127.0.0.1:1",
            NO_PROXY="127.0.0.1,localhost",
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with patch.dict(os.environ, env, clear=True):
                from app import config
                from app.codex_models import discover_codex_models
                from app.cli_paths import resolve_cli

                if resolve_cli("codex") != str(shim):
                    raise AssertionError("Unexpected executable")
                with patch.object(config, "APP_DIR", Path(tmp)):
                    from app import llm

                with patch.object(llm.CALL_LOG, "record"):
                    catalog = discover_codex_models()
                    if not catalog["models"]:
                        raise AssertionError("No models found in the local CLI")
                    choice = max(catalog["models"], key=lambda m: len(m["efforts"]))
                    selected = choice["id"]
                    if "xhigh" not in choice["efforts"]:
                        raise AssertionError("Missing xhigh in the local CLI catalog")
                    api = {"provider": "codex_cli", "model": selected}
                    client = llm.create_text_client(dict(api, thinking_effort="xhigh"))
                    client.timeout = 12
                    message = client.test_connection()
                    if not all(value in message for value in (marker, selected, "xhigh")):
                        raise AssertionError("Missing response, selected model or effort from CLI")
                    for kind in ("interview", "summary", "qa"):
                        result = "".join(
                            client.stream_chat(
                                [{"role": "user", "content": "test-" + kind}],
                                log_kind=kind,
                            )
                        )
                        if result.strip() != marker:
                            raise AssertionError("Unexpected CLI response")
                    # CLI 0.180.0 keeps special modes in turn metadata and translates
                    # them into a different Responses effort plus mode instructions.
                    mapped = {"ultra": "xhigh", "persistent": "disabled"}
                    expected = [("xhigh", "xhigh")] * 4
                    tags = ["只回复 OK", "test-interview", "test-summary", "test-qa"]
                    for level in choice["efforts"]:
                        if level == "xhigh":
                            continue
                        other = llm.create_text_client(dict(api, thinking_effort=level))
                        other.timeout = 12
                        if marker not in other.test_connection():
                            raise AssertionError("Missing response for " + level)
                        expected.append((level, mapped.get(level, level)))
                        tags.append("只回复 OK")
                    default = llm.create_text_client({"provider": "codex_cli"})
                    default.timeout = 12
                    default.test_connection()
                    expected.append(("medium", "medium"))
                    tags.append("只回复 OK")
                    if ids != [selected] * (len(expected) - 1) + ["fixture-default"]:
                        raise AssertionError("Unexpected request model IDs")
                    if efforts != expected:
                        raise AssertionError(f"Unexpected Codex/Responses efforts: {efforts} != {expected}")
                    if not all(tag in body for tag, body in zip(tags, prompts, strict=True)):
                        raise AssertionError("Test prompts did not reach local provider")
                    print(
                        "CODEX_LOCAL_OK catalog, selected and default models, test, interview, summary, qa",
                        "CLI/Responses efforts", efforts,
                    )
        finally:
            server.shutdown()


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    smoke(str(Path(sys.argv[1]).absolute()))
