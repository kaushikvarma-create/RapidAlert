"""A fake model server for the selftest: answers like vLLM on 127.0.0.1, records every request.

GET /health -> 200; GET /v1/models -> the configured model; POST /v1/chat/completions -> one canned
reply (a model reply text in choices[0].message.content). Stdlib only; it binds only the loopback
address and a port the operating system picks unless one is given. Nothing happens at import.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional

MODEL = "selftest-model"
# What the model "sees": a reply the parser takes as an elevated but not dangerous finding (an alert,
# no follow-up chain). Neutral text, no site detail.
CANNED_REPLY: Dict[str, Any] = {
    "observation": "Synthetic test scene: the picture changed from plain grey to a pattern of shapes.",
    "activity": "Synthetic test pattern",
    "workers": "0",
    "machinery": "None",
    "safety": "WARNING",
    "severity": "MEDIUM",
    "priority_flags": [],
    "routine_flags": [],
    "procedure_checklist": [],
}
LOOPBACK = "127.0.0.1"


class FakeModelServer:
    def __init__(self, model: str = MODEL, reply: Optional[Dict[str, Any]] = None, port: int = 0):
        self.model = model
        self.reply_text = json.dumps(reply if reply is not None else CANNED_REPLY)
        self.requests: List[Dict[str, Any]] = []
        self._lock = threading.Lock()
        self._port = port
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def port(self) -> int:
        if self._server is None:
            raise RuntimeError("the fake model server is not started")
        return self._server.server_address[1]

    @property
    def url(self) -> str:
        return f"http://{LOOPBACK}:{self.port}"

    def start(self) -> "FakeModelServer":
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:       # quiet
                pass

            def _answer(self, status: int, body: Any) -> None:
                data = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                fake.record("GET", self.path, None)
                if self.path == "/health":
                    self._answer(200, {})
                elif self.path == "/v1/models":
                    self._answer(200, {"object": "list", "data": [{"id": fake.model, "object": "model"}]})
                else:
                    self._answer(404, {"error": "not found"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                fake.record("POST", self.path, raw)
                if self.path != "/v1/chat/completions":
                    self._answer(404, {"error": "not found"})
                    return
                self._answer(200, {
                    "id": f"selftest-{len(fake.requests)}",
                    "object": "chat.completion",
                    "model": fake.model,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": fake.reply_text},
                                 "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
                })

        self._server = ThreadingHTTPServer((LOOPBACK, self._port), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, name="selftest-fake-model",
                                        daemon=True)
        self._thread.start()
        return self

    def record(self, method: str, path: str, raw: Optional[bytes]) -> None:
        with self._lock:
            self.requests.append({"method": method, "path": path, "body": raw})

    def chat_requests(self) -> List[Dict[str, Any]]:
        """The bodies of the chat requests, parsed, in the order they came."""
        with self._lock:
            return [json.loads(r["body"]) for r in self.requests
                    if r["method"] == "POST" and r["path"] == "/v1/chat/completions" and r["body"]]

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()

