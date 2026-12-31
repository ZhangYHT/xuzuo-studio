"""HTTP failures reach the existing file logger with fixed metadata only."""

from contextlib import nullcontext
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import logging
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from launcher import configure_logging
from server import Handler
from workbench.errors import DomainError


class PersistentHandler(Handler):
    protocol_version = "HTTP/1.1"


class HttpFailureLoggingTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "output/tests"
        root.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="http-failure-logging-", dir=root)
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.log_path = self.directory / "logs/launcher.log"
        existing = logging.getLogger("xuzuo.launcher")
        self.previous_level, self.previous_propagation = existing.level, existing.propagate
        self.logger, self.handler = configure_logging(self.directory)
        self.logger.propagate = False
        self.addCleanup(self.close_log)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), PersistentHandler)
        self.server.daemon_threads = True
        self.server.instance_id = "a" * 32
        self.server.workspace_token = "generated-workspace-access-value"
        self.server.store = Mock()
        self.server.media = Mock()
        self.server.media.transaction.return_value = nullcontext()
        self.server.state = Mock(return_value={"ok": True})
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)

    def close_log(self):
        self.logger.removeHandler(self.handler)
        self.handler.close()
        self.logger.setLevel(self.previous_level)
        self.logger.propagate = self.previous_propagation

    def request(self, method="GET", path="/api/state", body=None, headers=None):
        values = {"Content-Type": "application/json", "X-Workspace-Token": self.server.workspace_token,
                  "Connection": "close", **(headers or {})}
        data = json.dumps(body).encode("utf-8") if isinstance(body, dict) else body
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            connection.request(method, path, data, values)
            response = connection.getresponse()
            raw = response.read()
            return response.status, json.loads(raw) if response.getheader("Content-Type", "").startswith("application/json") else raw
        finally:
            connection.close()

    def log_lines(self):
        self.handler.flush()
        return self.log_path.read_text(encoding="utf-8").splitlines()

    def assert_one_failure(self, method, status, category, exception, operation="request"):
        lines = self.log_lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn(f"HTTP request failed status={status} method={method} operation={operation} category={category} exception={exception}", lines[0])
        return lines[0]

    def test_domain_failure_is_persisted_without_messages_fields_headers_or_payload(self):
        private = "generated_private_request_value"
        failure = DomainError(private, code=private, status=422, field=private, details={private: private})
        with patch.object(Handler, "handle_management", side_effect=failure):
            status, body = self.request("POST", f"/api/v2/imports/{private}/commit?token={private}",
                {"title": private}, {"Authorization": "Bearer " + private, "Cookie": private})
        self.assertEqual(status, 422)
        self.assertEqual(body, {"error": private, "code": private, "field": private, "details": {private: private}})
        line = self.assert_one_failure("POST", 422, "domain", "DomainError")
        self.assertNotIn(private, line)
        self.assertNotIn(self.server.workspace_token, line)

    def test_invalid_json_logs_a_fixed_validation_class(self):
        status, _ = self.request("POST", "/api/accounts", b'{"generated_private_request_value":')
        self.assertEqual(status, 400)
        self.server.store.add_account.assert_not_called()
        line = self.assert_one_failure("POST", 400, "invalid_request", "JSONDecodeError")
        self.assertNotIn("generated_private_request_value", line)

    def test_unexpected_post_failure_records_the_class_without_the_exception_message(self):
        private = "generated_private_exception_message"
        with patch.object(Handler, "handle_management", side_effect=RuntimeError(private)):
            status, body = self.request("POST", "/api/v2/works", {"body": private})
        self.assertEqual(status, 500)
        self.assertEqual(body, {"error": "操作暂时失败，已保存的数据可刷新后查看"})
        line = self.assert_one_failure("POST", 500, "unexpected_exception", "RuntimeError")
        self.assertNotIn(private, line)
        self.assertNotIn("Traceback", line)

    def test_get_domain_failure_preserves_the_http_contract(self):
        self.server.state.side_effect = DomainError("生成的冲突说明", "revision_conflict", 409, "revision")
        status, body = self.request()
        self.assertEqual((status, body["code"], body["field"]), (409, "revision_conflict", "revision"))
        self.assert_one_failure("GET", 409, "domain", "DomainError")

    def test_unexpected_get_failure_records_a_known_exception_class(self):
        self.server.state.side_effect = OSError("generated_private_file_path")
        status, body = self.request()
        self.assertEqual(status, 500)
        self.assertEqual(body, {"error": "读取暂时失败，请重试；已保存的数据未被清空"})
        line = self.assert_one_failure("GET", 500, "unexpected_exception", "OSError")
        self.assertNotIn("generated_private_file_path", line)

    def test_unknown_exception_class_names_are_replaced_with_a_fixed_fallback(self):
        private = "generated_private_dynamic_exception_name"
        failure_class = type(private, (Exception,), {})
        self.server.state.side_effect = failure_class(private)
        status, _ = self.request()
        self.assertEqual(status, 500)
        line = self.assert_one_failure("GET", 500, "unexpected_exception", "Exception")
        self.assertNotIn(private, line)

    def test_authentication_rejection_does_not_log_authentication_values(self):
        private = "generated_private_authentication_value"
        status, _ = self.request("POST", "/api/v2/works", {}, {"X-Workspace-Token": private})
        self.assertEqual(status, 403)
        line = self.assert_one_failure("POST", 403, "http_error", "none")
        self.assertNotIn(private, line)

    def test_direct_error_response_omits_the_user_controlled_path(self):
        private = "generated_private_path_value"
        status, body = self.request(path="/api/" + private)
        self.assertEqual((status, body), (404, {"error": "接口不存在"}))
        line = self.assert_one_failure("GET", 404, "http_error", "none")
        self.assertNotIn(private, line)

    def test_import_preview_classifies_validation_before_reading_uploads(self):
        status, _ = self.request("POST", "/api/v2/imports", {})
        self.assertEqual(status, 400)
        self.assert_one_failure("POST", 400, "invalid_request", "ValueError", "import_preview")
        self.server.store.create_import_preview.assert_not_called()

    def test_import_commit_records_its_static_operation_without_the_preview_id(self):
        private_id = "a" * 32
        self.server.store.commit_import.side_effect = DomainError(
            "generated_private_commit_reason", "generated_private_error_code", 422, "generated_private_field")
        status, body = self.request("POST", f"/api/v2/imports/{private_id}/commit?token=generated_private_query", {"groups": []})
        self.assertEqual((status, body["code"]), (422, "generated_private_error_code"))
        line = self.assert_one_failure("POST", 422, "domain", "DomainError", "import_commit")
        self.assertNotIn(private_id, line)
        self.assertNotIn("generated_private", line)

    def test_legacy_import_discard_records_its_static_operation_and_failure_class(self):
        self.server.media.discard_import.side_effect = OSError("generated_private_import_location")
        status, _ = self.request("POST", "/api/imports/" + "b" * 32 + "/discard", {})
        self.assertEqual(status, 500)
        line = self.assert_one_failure("POST", 500, "unexpected_exception", "OSError", "import_discard")
        self.assertNotIn("generated_private_import_location", line)

    def test_base_handler_error_uses_a_fixed_method_for_unrecognized_input(self):
        private = "GENERATED_PRIVATE_METHOD"
        status, _ = self.request(method=private, path="/api/generated-private-path")
        self.assertEqual(status, 501)
        line = self.assert_one_failure("OTHER", 501, "http_error", "none")
        self.assertNotIn(private, line)
        self.assertNotIn("generated-private-path", line)

    def test_persistent_connection_does_not_reuse_previous_failure_metadata(self):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        self.server.store.commit_import.side_effect = RuntimeError("generated_private_exception")
        try:
            connection.request("POST", "/api/v2/imports/" + "c" * 32 + "/commit", b"{}", {
                "Content-Type": "application/json", "X-Workspace-Token": self.server.workspace_token})
            first = connection.getresponse()
            self.assertEqual(first.status, 500)
            first.read()
            connection.request("GET", "/api/generated-private-path", headers={
                "X-Workspace-Token": self.server.workspace_token})
            second = connection.getresponse()
            self.assertEqual(second.status, 404)
            second.read()
        finally:
            connection.close()
        lines = self.log_lines()
        self.assertEqual(len(lines), 2, lines)
        self.assertIn("status=500 method=POST operation=import_commit category=unexpected_exception exception=RuntimeError", lines[0])
        self.assertIn("status=404 method=GET operation=request category=http_error exception=none", lines[1])

    def test_successful_requests_produce_no_failure_record(self):
        status, body = self.request(path="/api/health")
        self.assertEqual((status, body["service"], body["instance_id"]), (200, "XuzuoStudio", self.server.instance_id))
        self.assertEqual(self.log_lines(), [])

    def test_supervised_read_is_scoped_to_its_workspace(self):
        status, _ = self.request(headers={"X-Workspace-Instance": self.server.instance_id})
        self.assertEqual(status, 200)
        self.server.state.reset_mock()
        status, body = self.request(headers={"X-Workspace-Instance": "different-instance"})
        self.assertEqual((status, body["code"]), (409, "workspace_instance_changed"))
        self.server.state.assert_not_called()


if __name__ == "__main__":
    unittest.main()
