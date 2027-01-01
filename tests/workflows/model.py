"""Loopback Chat Completions provider for the SDK workflows."""

import json
import select
import socket
import sys
import threading
import time
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, HTTPServer


MODEL = "workflow-model"
KEY = "workflow-local-only"


def completion(reply, stream):
    """Use the same script for JSON clients and clients that request SSE."""
    meta = {"id": "chatcmpl-test", "created": 1, "model": MODEL}
    usage = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
    tool = isinstance(reply, dict)
    reason = "tool_calls" if tool else "stop"
    message = {"role": "assistant", "content": None if tool else reply}
    if tool:
        message["tool_calls"] = [reply]

    if not stream:
        choice = {"index": 0, "message": message, "finish_reason": reason}
        body = dict(meta, object="chat.completion", choices=[choice], usage=usage)
        return "application/json", json.dumps(body)

    def chunk(delta, finish=None):
        choice = {"index": 0, "delta": delta, "finish_reason": finish}
        body = dict(meta, object="chat.completion.chunk", choices=[choice])
        if finish:
            body["usage"] = usage
        return f"data: {json.dumps(body)}\n\n"

    if tool:
        body = chunk({"role": "assistant", "tool_calls": [dict(reply, index=0)]})
    else:
        split = len(reply) // 2
        body = chunk({"role": "assistant", "content": reply[:split]})
        body += chunk({"content": reply[split:]})
    return "text/event-stream", body + chunk({}, reason) + "data: [DONE]\n\n"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def log_error(self, *args):
        self.server.fail(AssertionError("Invalid or timed-out workflow HTTP request"))

    def do_CONNECT(self):
        # curl uses this server as its proxy for any non-loopback URL.
        self.server.fail(AssertionError("Blocked a non-loopback connection"))
        self.send_error(403)

    def do_POST(self):
        status = 200
        try:
            size = int(self.headers["Content-Length"])
            if not 0 < size <= 4 * 1024 * 1024:
                raise ValueError(f"Unexpected request size {size}")
            payload = self.rfile.read(size)
            if len(payload) != size:
                raise ValueError("Truncated workflow request body")
            request = json.loads(payload)
            if self.server.error is not None:
                raise ValueError("The workflow already failed")
            if self.headers.get("Authorization") != f"Bearer {KEY}":
                raise AssertionError("Expected the configured synthetic credential")
            if self.path == "/v1/responses/input_tokens":
                # The official runtime may request a token count before a turn.
                mime, body = "application/json", '{"input_tokens":3}'
            else:
                if self.path != "/v1/chat/completions" or request.get("model") != MODEL:
                    raise AssertionError(
                        f"Unexpected request {self.path} for {request.get('model')}"
                    )
                with self.server.script_lock:
                    reply = self.server.script(request)
                    self.server.calls += 1
                mime, body = completion(reply, request.get("stream", False))
        except Exception as error:
            # Surface assertions on the runner's thread, even if the CLI retries.
            self.server.fail(error)
            status, mime = 400, "application/json"
            body = json.dumps({
                "error": {"message": "Invalid workflow request", "type": "invalid_request_error"},
            })
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Model(HTTPServer):
    """Keep the endpoint and script across turns, but drain each SDK invocation."""

    timeout = 0.01
    drain_timeout = 1.0
    max_requests = 64

    def __init__(self, *, managed=False):
        super().__init__(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{self.server_port}"
        self.socket.settimeout(self.timeout)
        self.calls = 0
        self.error = None
        self.script_lock = threading.Lock()
        self.error_lock = threading.Lock()
        self.stop = threading.Event()
        self.listener = None
        self.workers = []
        if not managed:
            self.start()

    def fail(self, error):
        with self.error_lock:
            if self.error is None:
                self.error = error

    def check(self):
        if select.select([self], [], [], 0)[0]:
            self.fail(AssertionError("Provider connection outside SDK invocation"))
        with self.error_lock:
            error, self.error = self.error, None
        if error is not None:
            raise error

    def process_request(self, request, address):
        if len(self.workers) >= self.max_requests:
            self.fail(AssertionError("Excessive requests during SDK invocation"))
            self.shutdown_request(request)
            return
        request.settimeout(5)
        worker = threading.Thread(target=self.respond, args=(request, address), daemon=True)
        self.workers.append((worker, request))
        worker.start()

    def respond(self, request, address):
        try:
            self.finish_request(request, address)
        except Exception:
            self.handle_error(request, address)
        finally:
            self.shutdown_request(request)

    def handle_error(self, request, address):
        # Terminal cancellation tests can override this for deliberate disconnects.
        self.fail(sys.exc_info()[1])

    def listen(self):
        try:
            while not self.stop.is_set():
                self.handle_request()
        except Exception as error:
            self.fail(error)

    def start(self):
        if self.listener is not None:
            raise RuntimeError("Use Model(managed=True) for separate invocations")
        self.workers = []
        self.stop.clear()
        self.listener = threading.Thread(target=self.listen, daemon=True)
        self.listener.start()

    @contextmanager
    def invocation(self):
        self.check()
        self.start()
        try:
            yield
        finally:
            self.drain()
            self.check()

    def drain(self):
        deadline = time.monotonic() + self.drain_timeout
        self.stop.set()
        self.listener.join(max(0, deadline - time.monotonic()))
        if self.listener.is_alive():
            self.fail(TimeoutError("Workflow listener did not stop in time"))
        else:
            self.listener = None

        # Also service connections queued just before the driver exited.
        while time.monotonic() < deadline:
            if select.select([self], [], [], 0)[0]:
                self.handle_request()
                continue
            pending = next((w for w, _ in self.workers if w.is_alive()), None)
            if pending is None:
                return
            pending.join(max(0, deadline - time.monotonic()))

        # One deadline for all sockets, even if a client trickles bytes to
        # avoid the per-read timeout. Shutdown unblocks any read in progress.
        active = [(w, sock) for w, sock in self.workers if w.is_alive()]
        if active:
            self.fail(TimeoutError("Provider request exceeded the drain deadline"))
        for _, sock in active:
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            sock.close()
        for worker, _ in active:
            worker.join(max(0, deadline + 0.25 - time.monotonic()))
            if worker.is_alive():
                raise TimeoutError("Workflow handler did not stop after socket shutdown")

    def close(self):
        if self.fileno() < 0:
            return
        try:
            if self.listener is not None:
                self.drain()
            self.check()
        finally:
            self.server_close()

    def config(self):
        return f"""defaultModel: custom_provider:workflow/{MODEL}
beta:
  ptc: false
custom_provider:
  workflow:
    name: workflow
    kind: custom
    enabled: true
    api: openai-completions
    options:
      apiKey: {KEY}
      baseURL: {self.origin}/v1
      authMode: api-key
    models:
      {MODEL}:
        limit:
          context: 65536
          output: 4096
"""
