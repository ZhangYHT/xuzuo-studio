"""Exercise request framing over loopback using the real handler and mock stores."""

from contextlib import nullcontext
from http.client import HTTPConnection, HTTPResponse
from http.server import ThreadingHTTPServer
import json
import socket
import threading
import unittest
from unittest.mock import Mock, call

from server import Handler, MAX_UPLOAD
from workbench.errors import DomainError


class ObservedHandler(Handler):
    def local_request(self):
        super().local_request()
        self.server.headers_seen.set()

    def reply(self, *args, **options):
        self.server.reply_started.set()
        return super().reply(*args, **options)

    def log_message(self, *_args):
        pass


class PersistentObservedHandler(ObservedHandler):
    protocol_version = "HTTP/1.1"


class HttpRequestBodyTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), ObservedHandler)
        self.server.daemon_threads = True
        self.server.workspace_token = "generated-request-body-token"
        self.server.headers_seen = threading.Event()
        self.server.reply_started = threading.Event()
        self.server.store = Mock()
        self.server.store.schedule.side_effect = DomainError(
            "请使用抖音编辑器预约公开日期", "local_schedule_removed", 410)
        self.server.store.add_account.return_value = "a" * 32
        self.server.media = Mock()
        self.server.media.transaction.return_value = nullcontext()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)

    def headers(self, path, length, *, token=None, content_type="application/json", extra=()):
        values = [f"POST {path} HTTP/1.1", f"Host: 127.0.0.1:{self.server.server_port}",
                  f"Content-Type: {content_type}",
                  "X-Workspace-Token: " + (self.server.workspace_token if token is None else token),
                  "Connection: close", *extra, "", ""]
        if length is not None:
            values.insert(2, f"Content-Length: {length}")
        return "\r\n".join(values).encode("ascii")

    def request(self, path, body=None, *, content_type="application/json"):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            connection.request("POST", path, body, {"Content-Type": content_type,
                               "X-Workspace-Token": self.server.workspace_token})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def delayed_body(self, path):
        body = b"{}"
        with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=3) as client:
            client.sendall(self.headers(path, len(body)))
            self.assertTrue(self.server.headers_seen.wait(2))
            client.sendall(body[:1])
            early_response = self.server.reply_started.wait(0.2)
            early_mutation = self.server.store.clear_examples.called
            failure = None
            response = None
            try:
                client.sendall(body[1:])
                response = HTTPResponse(client)
                response.begin()
                result = json.loads(response.read())
            except OSError as exc:
                failure = type(exc).__name__
                result = None
            self.assertFalse(early_response, f"The handler replied before receiving its body, transport {failure}")
            self.assertFalse(early_mutation, "The handler mutated before receiving its body")
            self.assertIsNone(failure)
            return response.status, result

    def test_retired_schedule_reads_the_delayed_body_before_responding(self):
        status, result = self.delayed_body("/api/tasks/schedule")
        self.assertEqual(status, 410)
        self.assertEqual(result["code"], "local_schedule_removed")
        self.server.store.schedule.assert_called_once_with()

    def test_ignored_payload_route_cannot_mutate_before_the_delayed_body_arrives(self):
        status, result = self.delayed_body("/api/examples/clear")
        self.assertEqual(status, 200)
        self.assertTrue(result["ok"])
        self.server.store.clear_examples.assert_called_once_with()

    def test_truncated_body_with_valid_json_prefix_never_mutates(self):
        body = b'{"name":"generated account"}'
        with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=3) as client:
            client.sendall(self.headers("/api/accounts", len(body) + 8) + body)
            client.shutdown(socket.SHUT_WR)
            response = HTTPResponse(client)
            response.begin()
            result = json.loads(response.read())
        self.assertEqual(response.status, 400, result)
        self.server.store.add_account.assert_not_called()

    def test_truncated_body_cannot_mutate_an_ignored_payload_route(self):
        with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=3) as client:
            client.sendall(self.headers("/api/examples/clear", 2) + b"{")
            client.shutdown(socket.SHUT_WR)
            response = HTTPResponse(client)
            response.begin()
            result = json.loads(response.read())
        self.assertEqual(response.status, 400, result)
        self.server.store.clear_examples.assert_not_called()

    def test_empty_retired_schedule_preserves_410_with_or_without_a_length_header(self):
        for length in (0, None):
            with self.subTest(length=length):
                with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=3) as client:
                    client.sendall(self.headers("/api/tasks/schedule", length))
                    response = HTTPResponse(client)
                    response.begin()
                    result = json.loads(response.read())
                self.assertEqual(response.status, 410, result)
                self.assertEqual(result["code"], "local_schedule_removed")

    def test_unauthenticated_large_body_is_rejected_without_waiting_for_its_bytes(self):
        with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=3) as client:
            client.sendall(self.headers("/api/examples/clear", MAX_UPLOAD, token="invalid-generated-token"))
            response = HTTPResponse(client)
            response.begin()
            result = json.loads(response.read())
        self.assertEqual(response.status, 403, result)
        self.server.store.clear_examples.assert_not_called()

    def test_wrong_host_is_rejected_without_waiting_for_its_body(self):
        request = self.headers("/api/examples/clear", MAX_UPLOAD).replace(
            f"Host: 127.0.0.1:{self.server.server_port}".encode(), b"Host: invalid.fixture")
        with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=3) as client:
            client.sendall(request)
            response = HTTPResponse(client)
            response.begin()
            result = json.loads(response.read())
        self.assertEqual(response.status, 400, result)
        self.server.store.clear_examples.assert_not_called()

    def test_invalid_or_oversized_length_is_rejected_before_mutation(self):
        for length in (-1, "invalid", MAX_UPLOAD + 1024 * 1024 + 1):
            with self.subTest(length=length):
                with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=3) as client:
                    client.sendall(self.headers("/api/examples/clear", length))
                    response = HTTPResponse(client)
                    response.begin()
                    result = json.loads(response.read())
                self.assertEqual(response.status, 400, result)
        self.server.store.clear_examples.assert_not_called()

    def test_unsupported_or_ambiguous_framing_never_reaches_a_mutation(self):
        for length, extra in ((2, ("Content-Length: 2",)), (None, ("Transfer-Encoding: chunked",))):
            with self.subTest(extra=extra):
                with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=3) as client:
                    client.sendall(self.headers("/api/examples/clear", length, extra=extra))
                    response = HTTPResponse(client)
                    response.begin()
                    result = json.loads(response.read())
                self.assertEqual(response.status, 400, result)
        self.server.store.clear_examples.assert_not_called()

    def test_json_parser_reuses_the_received_bytes(self):
        status, result = self.request("/api/accounts", b'{"name":"generated account"}')
        self.assertEqual(status, 200, result)
        self.server.store.add_account.assert_called_once_with({"name": "generated account"})

    def test_json_still_rejects_empty_non_object_and_malformed_content(self):
        for body, content_type in ((b"", "application/json"), (b"[]", "application/json"),
                                   (b"{", "application/json"), (b"{}", "text/plain")):
            with self.subTest(body=body, content_type=content_type):
                status, result = self.request("/api/accounts", body, content_type=content_type)
                self.assertEqual(status, 400, result)
        self.server.store.add_account.assert_not_called()

    def test_multipart_parser_reuses_the_received_bytes(self):
        self.server.media.import_files.return_value = [{"title": "generated work"}]
        body = (b'--generated-boundary\r\nContent-Disposition: form-data; name="files"; '
                b'filename="generated.png"\r\nContent-Type: image/png\r\n\r\n'
                b'generated image bytes\r\n--generated-boundary--\r\n')
        status, result = self.request("/api/import", body,
                                      content_type="multipart/form-data; boundary=generated-boundary")
        self.assertEqual(status, 200, result)
        self.assertEqual(result["count"], 1)
        self.server.media.import_files.assert_called_once_with([("generated.png", b"generated image bytes")])
        self.server.store.add_drafts.assert_called_once_with([{"title": "generated work"}])

    def test_multipart_still_requires_its_content_type_and_boundary(self):
        status, result = self.request("/api/import", b"{}", content_type="application/json")
        self.assertEqual(status, 400, result)
        self.server.media.import_files.assert_not_called()
        self.server.store.add_drafts.assert_not_called()

    def test_each_post_or_patch_resets_the_body_cache_on_a_persistent_connection(self):
        self.server.RequestHandlerClass = PersistentObservedHandler
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            for method, path, body in (("POST", "/api/examples/clear", b""),
                                       ("POST", "/api/accounts", b'{"name":"first"}'),
                                       ("PATCH", "/api/accounts", b'{"name":"second"}')):
                connection.request(method, path, body, {"Content-Type": "application/json",
                                   "X-Workspace-Token": self.server.workspace_token})
                response = connection.getresponse()
                result = json.loads(response.read())
                self.assertEqual(response.status, 200, result)
        finally:
            connection.close()
        self.server.store.clear_examples.assert_called_once_with()
        self.assertEqual(self.server.store.add_account.call_args_list, [call({"name": "first"}), call({"name": "second"})])


if __name__ == "__main__":
    unittest.main()
