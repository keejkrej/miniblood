"""Offline end-to-end provider tests. Run after blood build, optionally with --bin PATH."""

import argparse
import email.utils
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


BIN = Path(__file__).resolve().parents[1] / "mcode"
KEY = "provider-test-synthetic-key"
MARKER = "FILE_CONTENT_638"
FINAL = "It works 🌍"
CHAT = "openai-completions"
RESPONSES = "openai-responses"
MESSAGES = "anthropic-messages"
GEMINI = "google-generative-ai"
ROUTES = {
    CHAT: "/v1/chat/completions",
    RESPONSES: "/v1/responses",
    MESSAGES: "/v1/messages",
    GEMINI: "/v1/models/test-model:streamGenerateContent?alt=sse",
}


def chat(text):
    return {"choices": [{"message": {"content": text}, "finish_reason": "stop"}]}


def script(api):
    """First return a tool call as JSON, then stream a final answer."""
    args = {"path": "target.txt"}
    call = {"name": "read", "arguments": json.dumps(args)}
    if api == CHAT:
        tool = {"type": "function", "id": "local", "function": call}
        first = {"choices": [{"message": {"tool_calls": [tool]}, "finish_reason": "tool_calls"}]}
        final = [
            {"choices": [{"delta": {"content": "It "}}]},
            {"choices": [{"delta": {"content": "works 🌍"}, "finish_reason": "stop"}]},
            {"choices": [], "usage": {"prompt_tokens": 11, "completion_tokens": 4,
                                       "prompt_tokens_details": {"cached_tokens": 3}}},
            "[DONE]",
        ]
    elif api == RESPONSES:
        first = {"status": "completed", "output": [{"type": "function_call", "call_id": "local", **call}]}
        final = [
            {"type": "response.output_text.delta", "delta": FINAL},
            {"type": "response.completed", "response": {
                "output": [{"type": "message", "content": [{"type": "output_text", "text": FINAL}]}],
                "usage": {"input_tokens": 11, "output_tokens": 4,
                          "input_tokens_details": {"cached_tokens": 3}},
            }},
        ]
    elif api == MESSAGES:
        first = {"type": "message", "stop_reason": "tool_use", "content": [
            {"type": "tool_use", "id": "local", "name": "read", "input": args}
        ]}
        final = [
            {"type": "message_start", "message": {"usage": {"input_tokens": 8, "cache_read_input_tokens": 3}}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": FINAL}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 4}},
            {"type": "message_stop"},
        ]
    else:
        first = {"candidates": [{"content": {"parts": [
            {"functionCall": {"name": "read", "args": args}, "thoughtSignature": "tool-signature"}
        ]}, "finishReason": "STOP"}]}
        final = [{"candidates": [{"content": {"parts": [{"text": FINAL}]}, "finishReason": "STOP"}],
                  "usageMetadata": {"promptTokenCount": 11, "cachedContentTokenCount": 3,
                                    "candidatesTokenCount": 4}}]
    return [(200, first), (200, final)]


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        size = int(self.headers["Content-Length"])
        self.respond(json.loads(self.rfile.read(size)))

    def do_GET(self):
        self.respond(None)

    def respond(self, request):
        headers = {k.lower(): v for k, v in self.headers.items()}
        self.server.requests.append((self.path, headers, request))
        if not self.server.script:
            self.send_error(400, "Unexpected extra model request")
            return
        status, data, *optional_headers = self.server.script.pop(0)
        sse = isinstance(data, list)
        self.send_response(status)
        self.send_header("Content-Type", "text/event-stream" if sse else "application/json")
        if status == 429:
            self.send_header("Retry-After", "0.05")
        if optional_headers:
            for name, value in optional_headers[0].items():
                self.send_header(name, value)
        self.end_headers()
        if not sse:
            self.wfile.write(json.dumps(data).encode())
            return
        for index, chunk in enumerate(data):
            text = chunk if isinstance(chunk, str) else json.dumps(chunk, ensure_ascii=False)
            self.wfile.write(f"data: {text}\r\n\r\n".encode())
            self.wfile.flush()
            if index == 0 and self.server.gate:
                self.server.observed_live = self.server.gate.wait(5)


class Providers(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="mcode-provider-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.work = self.root / "work"
        self.home.mkdir(mode=0o700)
        self.work.mkdir(mode=0o700)
        (self.work / "target.txt").write_text(MARKER)
        server = self.server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        server.requests = []
        server.script = []
        server.gate = None
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

    def invoke(self, api, replies, *, keys=(KEY,), live=False, provider_command=None,
               compat=None, discovery_fails=False):
        self.server.requests.clear()
        self.server.script = replies.copy()
        self.server.gate = threading.Event() if live else None
        self.server.observed_live = False
        config = self.root / "config.json"
        config.write_text(json.dumps({
            "defaultModel": "custom_provider:fixture/test-model",
            "custom_provider": {"fixture": {
                "api": api,
                "options": {
                    "baseURL": f"http://127.0.0.1:{self.server.server_port}/v1",
                    "apiKeys": list(keys),
                    "headers": {"X-Local": 'test "quoted" \\ value'},
                },
                "models": {"test-model": {"compat": compat or {}, "limit": {"context": 65536, "output": 2048}}},
            }},
        }))
        config.chmod(0o600)
        # No ambient provider credentials, curl config, or external network.
        env = {
            "HOME": str(self.home), "PATH": os.defpath, "LANG": "C.UTF-8",
            "ALL_PROXY": "http://127.0.0.1:9", "NO_PROXY": "127.0.0.1", "NO_COLOR": "1",
        }
        fmt = "stream-json" if live else "json"
        command = [str(BIN), "exec", "--config", str(config), "--permission", "smart",
                   "--no-ptc", "--timeout", "10s", "--output-format", fmt, "Look at target.txt."]
        if provider_command:
            command = [str(BIN), "--config", str(config), "provider", provider_command, "fixture", "--json"]
        with subprocess.Popen(command, cwd=self.work, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as child:
            events = []
            self.live_text = ""
            if live:
                for line in child.stdout:
                    event = json.loads(line)
                    events.append(event)
                    if event.get("item", {}).get("contentDelta"):
                        self.live_text += event["item"]["contentDelta"]
                        self.server.gate.set()
            output, error = child.communicate(timeout=15)
        self.assertNotIn(KEY, output + error + json.dumps(events))
        self.assertFalse(self.server.script, f"Unconsumed fixture replies. CLI said {output} {error}")
        if discovery_fails:
            self.assertEqual(provider_command, "discover")
            self.assertNotEqual(child.returncode, 0, output)
            return child.returncode, error
        if provider_command:
            self.assertEqual(child.returncode, 0, error)
        if live:
            self.assertTrue(self.server.observed_live, "No delta arrived before the server sent its final chunk")
            return child.returncode, events[-1]["result"]
        return child.returncode, json.loads(output)

    def test_round_trip_protocols(self):
        for api, path in ROUTES.items():
            with self.subTest(api=api):
                code, result = self.invoke(api, script(api))
                self.assertEqual(code, 0, result)
                self.assertEqual(result["output"], FINAL)
                self.assertEqual(result["usage"]["inputTokens"], 8)
                self.assertEqual(result["usage"]["cacheReadTokens"], 3)
                self.assertEqual(result["usage"]["totalTokens"], 15)
                self.assertEqual(len(self.server.requests), 2)
                for route, headers, body in self.server.requests:
                    self.assertEqual(route, path)
                    self.assertEqual(headers["x-local"], 'test "quoted" \\ value')
                    self.assertIn("read", json.dumps(body["tools"]))
                    if api == CHAT:
                        self.assertIs(body["stream"], True)
                        self.assertIs(body["store"], False)
                        self.assertEqual(body["stream_options"], {"include_usage": True})
                    if api == GEMINI:
                        self.assertEqual(headers["x-goog-api-key"], KEY)
                        self.assertNotIn("authorization", headers)
                    elif api == MESSAGES:
                        self.assertEqual(headers["x-api-key"], KEY)
                        self.assertEqual(headers["anthropic-version"], "2023-06-01")
                    else:
                        self.assertEqual(headers["authorization"], f"Bearer {KEY}")
                latest = self.server.requests[1][2]
                if api == CHAT:
                    tool = next(m for m in latest["messages"] if m["role"] == "tool")
                    self.assertEqual(tool["tool_call_id"], "local")
                elif api == RESPONSES:
                    tool = next(m for m in latest["input"] if m.get("type") == "function_call_output")
                    self.assertEqual(tool["call_id"], "local")
                elif api == MESSAGES:
                    tool = next(p for m in latest["messages"] for p in m["content"] if p["type"] == "tool_result")
                    self.assertEqual(tool["tool_use_id"], "local")
                else:
                    parts = [p for m in latest["contents"] for p in m["parts"]]
                    self.assertTrue(any(p.get("thoughtSignature") == "tool-signature" for p in parts))
                    tool = next(p["functionResponse"] for p in parts if "functionResponse" in p)
                    self.assertEqual(tool["name"], "read")
                self.assertIn(MARKER, json.dumps(tool))

    def test_live_delivery_before_eof(self):
        code, result = self.invoke(CHAT, [script(CHAT)[1]], live=True)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["output"], FINAL)

    def test_responses_snapshot_can_only_extend_streamed_text(self):
        delta = {"type": "response.output_text.delta", "delta": "draft"}
        call = {"type": "function_call", "call_id": "a", "name": "write",
                "arguments": json.dumps({"path": "out", "content": "bad"})}
        for text in ["dra", "other", "different answer", "draft 🌍"]:
            for form in ["output", "output_text"]:
                with self.subTest(text=text, form=form):
                    success = text.startswith("draft")
                    parts = [{"type": "message", "content": [{"type": "output_text", "text": text}]}]
                    if not success:
                        parts.append(call)
                    snapshot = {"status": "completed", form: parts if form == "output" else text}
                    final = {"type": "response.completed", "response": snapshot}
                    code, result = self.invoke(RESPONSES, [(200, [delta, final])], live=True)
                    if success:
                        self.assertEqual(code, 0, result)
                        self.assertEqual(result["output"], text)
                        self.assertEqual(self.live_text, text)
                    else:
                        self.assertNotEqual(code, 0, result)
                        self.assertIn("conflicts", json.dumps(result["error"]))
                        self.assertEqual(self.live_text, "draft")
                    self.assertFalse((self.work / "out").exists())
                    self.assertEqual(len(self.server.requests), 1)

    def test_key_rotation_and_transient_retry(self):
        replies = [(401, {"error": {"message": "rejected"}}), (429, {}), (200, chat("ok"))]
        code, result = self.invoke(CHAT, replies, keys=("first", KEY))
        self.assertEqual(code, 0, result)
        self.assertEqual(result["output"], "ok")
        auth = [headers["authorization"] for _, headers, _ in self.server.requests]
        self.assertEqual(auth, ["Bearer first", f"Bearer {KEY}", f"Bearer {KEY}"])

    def test_retry_veto_prevents_rotation_or_replay(self):
        for status in (429, 503):
            with self.subTest(status=status):
                code, result = self.invoke(CHAT, [(status, {}, {"X-Should-Retry": "false"})],
                                           keys=("first", KEY))
                self.assertNotEqual(code, 0)
                self.assertFalse(result["error"]["retryable"], result)
                self.assertEqual(len(self.server.requests), 1)

    def test_http_diagnostics_do_not_echo_keys_or_provider_body(self):
        code, result = self.invoke(CHAT, [(401, {"error": {"message": f"echo {KEY} private-body"}})])
        self.assertNotEqual(code, 0)
        self.assertNotIn("private-body", json.dumps(result))
        self.assertIn("401", json.dumps(result["error"]))
        self.assertEqual(len(self.server.requests), 1)
        for saved in self.home.rglob("*"):
            if saved.is_file():
                self.assertNotIn(KEY.encode(), saved.read_bytes(), str(saved))

    def test_truncated_stream_never_runs_an_unfinished_tool(self):
        call = {"id": "a", "function": {"name": "write", "arguments": '{"path":"out","content":"bad"}'}}
        partial = [{"choices": [{"delta": {"content": "partial", "tool_calls": [call]}}]}]
        cancelled = {"status": "cancelled", "output": [
            {"type": "function_call", "call_id": "a", **call["function"]}
        ]}
        payload = {"name": "write", "args": json.loads(call["function"]["arguments"])}
        malformed = {"candidates": [{"content": {"parts": [{"functionCall": payload}]},
                                     "finishReason": "MALFORMED_RESPONSE"}]}
        for api, response in [(CHAT, partial), (CHAT, [*partial, "[DONE]"]),
                              (RESPONSES, cancelled), (GEMINI, malformed)]:
            with self.subTest(api=api, response=response):
                code, result = self.invoke(api, [(200, response)])
                self.assertNotEqual(code, 0, result)
                self.assertFalse((self.work / "out").exists())
                self.assertEqual(len(self.server.requests), 1)

    def test_cleared_or_late_tool_calls_never_write(self):
        call = {"name": "write", "arguments": json.dumps({"path": "out", "content": "bad"})}
        item = {"type": "function_call", "call_id": "a", **call}
        provisional = {"type": "response.output_item.added", "output_index": 0, "item": item}
        empty = {"type": "response.completed", "response": {"status": "completed", "output": []}}
        final = {"type": "response.completed", "response": {"status": "completed", "output_text": "finished"}}
        replaced = {"type": "response.completed", "response": {"status": "completed", "output": [item]}}
        late = {"choices": [{"delta": {"tool_calls": [{"id": "a", "function": call}]}}]}
        for api, events in [(RESPONSES, [provisional, empty]), (RESPONSES, [provisional, final]),
                            (RESPONSES, [final, provisional]),
                            (RESPONSES, [final, replaced]), (RESPONSES, [replaced, {"status": "cancelled"}]),
                            (CHAT, [chat("done"), late, "[DONE]"])]:
            with self.subTest(api=api, events=events):
                code, result = self.invoke(api, [(200, events)])
                self.assertNotEqual(code, 0, result)
                self.assertFalse((self.work / "out").exists())
                self.assertEqual(len(self.server.requests), 1)

    def test_responses_done_item_can_commit_without_a_repeated_output_array(self):
        item = {"type": "function_call", "call_id": "a", "name": "write",
                "arguments": json.dumps({"path": "committed", "content": "ok"})}
        events = [
            {"type": "response.output_item.added", "output_index": 0, "item": {**item, "arguments": ""}},
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {"type": "response.completed", "response": {"status": "completed"}},
        ]
        code, result = self.invoke(RESPONSES, [(200, events), script(RESPONSES)[1]])
        self.assertEqual(code, 0, result)
        self.assertEqual((self.work / "committed").read_text(), "ok")
        self.assertEqual(len(self.server.requests), 2)

    def test_sparse_usage_and_disabled_streaming_usage(self):
        for sample, expected in [({"total_tokens": 15}, {"totalTokens": 15}),
                                 ({"prompt_tokens": 0, "completion_tokens": -2}, {"inputTokens": 0, "totalTokens": 0}),
                                 ({"prompt_tokens": "9", "completion_tokens": 2.5}, None)]:
            with self.subTest(sample=sample):
                code, result = self.invoke(CHAT, [(200, {**chat("ok"), "usage": sample})])
                self.assertEqual(code, 0, result)
                self.assertTrue(result["usageIncomplete"])
                self.assertEqual(result.get("usage"), expected)
        events = [{**chat("ok"), "usage": {"prompt_tokens": 12}},
                  {"choices": [], "usage": {"completion_tokens": 3}}, "[DONE]"]
        _, result = self.invoke(CHAT, [(200, events)])
        self.assertFalse(result["usageIncomplete"])
        self.assertEqual(result["usage"], {"inputTokens": 12, "outputTokens": 3, "totalTokens": 15})
        compat = {"supportsUsageInStreaming": False}
        _, result = self.invoke(CHAT, [(200, [chat("ok"), "[DONE]"])], compat=compat)
        self.assertNotIn("stream_options", self.server.requests[0][2])
        self.assertFalse(result["usageIncomplete"])
        self.assertEqual(result["usageSource"], "completed_responses")
        self.assertEqual(result["usage"], {"inputTokens": 0, "outputTokens": 0, "totalTokens": 0})

    def test_retry_after_date_beyond_turn_budget_is_not_replayed(self):
        date = email.utils.formatdate(time.time() + 120, usegmt=True)
        code, result = self.invoke(CHAT, [(503, {}, {"Retry-After": date})])
        self.assertNotEqual(code, 0, result)
        self.assertEqual(len(self.server.requests), 1)
        self.assertIn("503", json.dumps(result["error"]))

    def test_provider_probe_uses_nonstreaming_ping(self):
        _, result = self.invoke(CHAT, [(200, chat("pong"))], provider_command="test")
        self.assertTrue(result["success"])
        self.assertEqual(len(self.server.requests), 1)
        body = self.server.requests[0][2]
        self.assertEqual(body["messages"], [{"role": "user", "content": "ping"}])
        self.assertIs(body["stream"], False)
        self.assertNotIn("store", body)
        self.assertNotIn("stream_options", body)

    def test_discovery_omits_non_chat_and_incompatible_entries(self):
        gemini = {"models": [
            {"name": "models/vectors", "supportedGenerationMethods": ["embedContent"]},
            {"name": "models/text", "supportedGenerationMethods": ["countTokens", "generateContent"]},
        ]}
        gateway = {"data": [
            {"id": "embedding", "type": "embedding"},
            {"id": "media", "modalities": {"output": ["image/png"]}},
            {"id": "disabled", "api": {"messages": {"supported": False}}},
            {"id": "chat-only", "api": {"chat-completions": True}},
            {"id": "text", "api": {"Messages": {}}, "output_modalities": ["text/plain", "image/png"]},
        ]}
        for api, body in [(GEMINI, gemini), (MESSAGES, gateway)]:
            with self.subTest(api=api):
                _, result = self.invoke(api, [(200, body)], provider_command="discover")
                self.assertEqual([model["id"] for model in result["models"]], ["text"])

    def test_only_usable_models_can_mask_failed_messages_pages(self):
        filtered = {"data": [{"id": "one", "type": "image"}], "has_more": True, "last_id": "one"}
        for status, body, expected in [(404, {}, "404"), (500, {}, "500"), (200, {"data": "bad"}, "model list")]:
            with self.subTest(status=status):
                _, error = self.invoke(MESSAGES, [(200, filtered), (status, body)],
                                       provider_command="discover", discovery_fails=True)
                self.assertIn(expected, error)
                self.assertEqual([r[0] for r in self.server.requests],
                                 ["/v1/models", "/v1/models?after_id=one"])
        for first, second, expected in [
            (filtered, (200, {"data": [{"id": "one", "type": "chat"}]}), ["one"]),
            ({**filtered, "data": [{"id": "usable"}]}, (500, {}), ["usable"]),
        ]:
            _, result = self.invoke(MESSAGES, [(200, first), second], provider_command="discover")
            self.assertEqual([model["id"] for model in result["models"]], expected)
            self.assertEqual(len(self.server.requests), 2)

    def test_paginated_discovery_stops_at_repeated_cursor(self):
        cursor = "x /a+b&another=value"
        for api in (MESSAGES, GEMINI):
            with self.subTest(api=api):
                replies = []
                for ids in (["one", "two"], ["two", "three"]):
                    if api == MESSAGES:
                        doc = {"data": [{"id": name} for name in ids], "has_more": True, "last_id": cursor}
                    else:
                        doc = {"models": [{"name": "models/" + name} for name in ids], "nextPageToken": cursor}
                    replies.append((200, doc))
                _, result = self.invoke(api, replies, provider_command="discover")
                self.assertEqual([m["id"] for m in result["models"]], ["one", "two", "three"])
                self.assertEqual(len(self.server.requests), 2)
                paths = [urlsplit(r[0]) for r in self.server.requests]
                self.assertEqual([p.path for p in paths], ["/v1/models"] * 2)
                query = {"pageSize": ["1000"]} if api == GEMINI else {}
                self.assertEqual(parse_qs(paths[0].query), query)
                query["pageToken" if api == GEMINI else "after_id"] = [cursor]
                self.assertEqual(parse_qs(paths[1].query), query)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, add_help=False)
    parser.add_argument("--bin", type=Path, default=BIN)
    args, rest = parser.parse_known_args()
    BIN = args.bin.resolve()
    unittest.main(argv=[sys.argv[0], *rest])
