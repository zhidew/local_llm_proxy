from __future__ import annotations

import http.client
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from server import ProxyConfig, create_server


class FakeUpstreamServer(ThreadingHTTPServer):
    def __init__(self, server_address: tuple[str, int]):
        super().__init__(server_address, FakeUpstreamHandler)
        self.last_chat_request = None


class FakeUpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        if self.path == "/v1/models":
            self._send_json(200, {"object": "list", "data": [{"id": "fake-model", "object": "model"}]})
            return
        self._send_json(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:
        if self.path != "/v1/chat/completions":
            self._send_json(404, {"error": {"message": "not found"}})
            return

        content_length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(content_length).decode("utf-8"))
        self.server.last_chat_request = payload

        if payload.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            events = [
                {
                    "id": "chatcmpl_stream",
                    "model": payload["model"],
                    "choices": [{"delta": {"role": "assistant", "content": "hel"}, "index": 0}],
                },
                {
                    "id": "chatcmpl_stream",
                    "model": payload["model"],
                    "choices": [{"delta": {"content": "lo"}, "index": 0, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
                },
            ]
            for event in events:
                self.wfile.write(f"data: {json.dumps(event)}\n\n".encode("utf-8"))
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return

        response = {
            "id": "chatcmpl_nonstream",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": payload["model"],
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "pong"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
        }
        self._send_json(200, response)

    def log_message(self, format: str, *args) -> None:
        return

    def _send_json(self, status_code: int, payload: dict) -> None:
        encoded = json.dumps(payload).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


class ProxyServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.upstream_server = FakeUpstreamServer(("127.0.0.1", 0))
        cls.upstream_port = cls.upstream_server.server_address[1]
        cls.upstream_thread = threading.Thread(target=cls.upstream_server.serve_forever, daemon=True)
        cls.upstream_thread.start()

        cls.proxy_server = create_server(
            ProxyConfig(
                host="127.0.0.1",
                port=0,
                upstream_base_url=f"http://127.0.0.1:{cls.upstream_port}/v1",
                default_model="fake-model",
            )
        )
        cls.proxy_port = cls.proxy_server.server_address[1]
        cls.proxy_thread = threading.Thread(target=cls.proxy_server.serve_forever, daemon=True)
        cls.proxy_thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.proxy_server.shutdown()
        cls.proxy_server.server_close()
        cls.upstream_server.shutdown()
        cls.upstream_server.server_close()

    def test_non_streaming_response(self) -> None:
        response = self._post_json("/v1/responses", {"input": "ping", "model": "fake-model"})
        self.assertEqual(response["status"], "completed")
        self.assertEqual(response["output_text"], "pong")
        self.assertEqual(response["usage"]["input_tokens"], 3)
        self.assertEqual(
            self.upstream_server.last_chat_request["messages"],
            [{"role": "user", "content": "ping"}],
        )

    def test_previous_response_id_reuses_history(self) -> None:
        first = self._post_json("/v1/responses", {"input": "first", "model": "fake-model"})
        second = self._post_json(
            "/v1/responses",
            {
                "input": "second",
                "model": "fake-model",
                "previous_response_id": first["id"],
            },
        )
        self.assertEqual(second["previous_response_id"], first["id"])
        self.assertEqual(len(self.upstream_server.last_chat_request["messages"]), 3)
        self.assertEqual(self.upstream_server.last_chat_request["messages"][0]["content"], "first")
        self.assertEqual(self.upstream_server.last_chat_request["messages"][1]["content"], "pong")
        self.assertEqual(self.upstream_server.last_chat_request["messages"][2]["content"], "second")

    def test_streaming_response(self) -> None:
        connection = http.client.HTTPConnection("127.0.0.1", self.proxy_port, timeout=10)
        payload = json.dumps({"input": "hi", "model": "fake-model", "stream": True})
        connection.request(
            "POST",
            "/v1/responses",
            body=payload,
            headers={"Content-Type": "application/json"},
        )
        response = connection.getresponse()
        text = response.read().decode("utf-8")
        connection.close()

        self.assertEqual(response.status, 200)
        self.assertIn("event: response.created", text)
        self.assertIn('"type": "response.output_text.delta"', text)
        self.assertIn('"delta": "hel"', text)
        self.assertIn('"delta": "lo"', text)
        self.assertIn("event: response.completed", text)

    def _post_json(self, path: str, payload: dict) -> dict:
        connection = http.client.HTTPConnection("127.0.0.1", self.proxy_port, timeout=10)
        body = json.dumps(payload)
        connection.request("POST", path, body=body, headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        data = json.loads(response.read().decode("utf-8"))
        connection.close()
        self.assertEqual(response.status, 200, data)
        return data


if __name__ == "__main__":
    unittest.main()
