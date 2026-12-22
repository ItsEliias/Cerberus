"""A stand-in for the Claude API, for tests that run the real Claude Code.

It answers POST /v1/messages from a script instead of a model. A script is a
list of steps: ``("tool", name, input)`` or ``("text", words)``. The step is
picked by how many tool results followed the user's last message, so one server
can serve a whole conversation. ``input`` may be a function of the last tool
result's text.

``requests`` keeps every request body, so a test can check what was sent.
"""

import json
import os
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List


def _blocks(message: Dict[str, Any]) -> List[Dict[str, Any]]:
    content = message.get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [b for b in content or [] if isinstance(b, dict)]


def result_text(block: Dict[str, Any]) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    return "\n".join(p.get("text", "") for p in content or [] if p.get("type") == "text")


def tool_results(request: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Tool results since the user's last own words, oldest first."""
    found: List[Dict[str, Any]] = []
    for message in request.get("messages") or []:
        if message.get("role") != "user":
            continue
        blocks = _blocks(message)
        results = [b for b in blocks if b.get("type") == "tool_result"]
        found = found + results if results else []
    return found


class FakeModel:
    def __init__(self, scripts: Dict[str, List[tuple]]):
        """``scripts`` maps a phrase in the user's message to its steps."""
        self.scripts = scripts
        self.requests: List[Dict[str, Any]] = []
        self.headers: List[Dict[str, str]] = []
        model = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_error(404)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
                if not self.path.startswith("/v1/messages") or "count_tokens" in self.path:
                    self.send_error(404)
                    return
                model.requests.append(body)
                model.headers.append({k.lower(): v for k, v in self.headers.items()})
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.end_headers()
                for event in model._events(body):
                    self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"

    def __enter__(self):
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()

    def _step(self, body: Dict[str, Any]) -> tuple:
        said = ""
        for message in body.get("messages") or []:
            if message.get("role") == "user":
                words = [b.get("text", "") for b in _blocks(message) if b.get("type") == "text"]
                said = "\n".join(words) or said
        # The newest message names the script; a first prompt can hold older ones.
        matches = [key for key in self.scripts if key in said]
        steps = self.scripts[max(matches, key=said.rfind)] if matches else [("text", "No script.")]
        results = tool_results(body)
        step = steps[min(len(results), len(steps) - 1)]
        if step[0] == "tool" and callable(step[2]):
            return ("tool", step[1], step[2](result_text(results[-1]) if results else ""))
        return step

    def _events(self, body: Dict[str, Any]):
        n = len(self.requests)
        kind, *rest = self._step(body)
        yield {"type": "message_start", "message": {
            "id": f"msg_{n}", "type": "message", "role": "assistant", "model": body.get("model"),
            "content": [], "stop_reason": None, "usage": {"input_tokens": 10, "output_tokens": 1},
        }}
        if kind == "tool":
            block = {"type": "tool_use", "id": f"toolu_{n}", "name": rest[0], "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(rest[1])}
            stop = "tool_use"
        else:
            block = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": rest[0]}
            stop = "end_turn"
        yield {"type": "content_block_start", "index": 0, "content_block": block}
        yield {"type": "content_block_delta", "index": 0, "delta": delta}
        yield {"type": "content_block_stop", "index": 0}
        yield {"type": "message_delta", "delta": {"stop_reason": stop}, "usage": {"output_tokens": 5}}
        yield {"type": "message_stop"}


def write_claude_wrapper(path, real_binary: str, base_url: str) -> str:
    """A `claude` that is the real one, pointed at the fake model with a dummy
    long-lived token. Cerberus strips both from its own environment, so they
    have to be added on the far side of that."""
    path.write_text(
        "#!/bin/sh\n"
        f"export ANTHROPIC_BASE_URL={base_url} CLAUDE_CODE_OAUTH_TOKEN=dummy-login-token\n"
        f'exec {real_binary} "$@"\n'
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return os.fspath(path)
