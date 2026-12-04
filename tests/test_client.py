import json
import socket
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests
from urllib3.exceptions import InvalidHeader

from cin7core import Cin7Core, errors
from cin7core.client import DEFAULT_RETRY


class FakeCin7Handler(BaseHTTPRequestHandler):
    """
    Responds with the next status from server.plan[resource], repeating the last
    one once exhausted. "hang" sleeps past the client's read timeout.
    """

    def log_message(self, *args):
        pass

    def _respond(self):
        resource = self.path.split("?")[0].rsplit("/", 1)[-1]
        with self.server.lock:
            self.server.hits[resource] = self.server.hits.get(resource, 0) + 1
            attempt = self.server.hits[resource]
            self.server.requests.append(
                (self.command, resource, dict(self.headers))
            )
        statuses = self.server.plan.get(resource, [200])
        status = statuses[min(attempt, len(statuses)) - 1]

        if status == "hang":
            time.sleep(self.server.hang_seconds)
            status = 200

        body = json.dumps({"ok": True}).encode()
        self.send_response(status)
        if status == 429:
            self.send_header("Retry-After", self.server.retry_after)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_DELETE = _respond


class ClientTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeCin7Handler)
        cls.server.daemon_threads = True
        cls.server.lock = threading.Lock()
        cls.server.hang_seconds = 1.5
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.server.plan = {}
        self.server.hits = {}
        self.server.requests = []
        self.server.retry_after = "0"
        self.client = self.make_client(self.server.server_port)

    @staticmethod
    def make_client(port):
        return Cin7Core(
            api_url=f"http://127.0.0.1:{port}",
            account_id="account",
            app_key="key",
            retry=DEFAULT_RETRY.new(backoff_factor=0),  # Keep tests fast
            timeout=(1, 0.5),
        )

    def hits(self, resource):
        return self.server.hits.get(resource, 0)


class AuthTests(ClientTestCase):
    def test_missing_account_id(self):
        with self.assertRaises(errors.AuthenticationError):
            Cin7Core(api_url="http://127.0.0.1", account_id=None, app_key="key")

    def test_missing_app_key(self):
        with self.assertRaises(errors.AuthenticationError):
            Cin7Core(api_url="http://127.0.0.1", account_id="account", app_key=None)

    def test_auth_headers_sent(self):
        self.client.sale.get("abc")
        _, _, headers = self.server.requests[0]
        self.assertEqual(headers["api-auth-accountid"], "account")
        self.assertEqual(headers["api-auth-applicationkey"], "key")

    def test_401_raises_authentication_error(self):
        self.server.plan["sale"] = [401]
        with self.assertRaises(errors.AuthenticationError):
            self.client.sale.get("abc")
        self.assertEqual(self.hits("sale"), 1)


class RetryTests(ClientTestCase):
    def test_get_retries_server_errors(self):
        self.server.plan["sale"] = [503, 502, 200]
        self.assertEqual(self.client.sale.get("abc"), {"ok": True})
        self.assertEqual(self.hits("sale"), 3)

    def test_get_retries_rate_limit(self):
        self.server.plan["order"] = [429, 200]
        self.assertEqual(self.client.sale.order.get("abc"), {"ok": True})
        self.assertEqual(self.hits("order"), 2)

    def test_get_retries_rate_limit_with_cin7_retry_after(self):
        # Cin7 Core sends "Retry-After: <n> Seconds" rather than a bare number
        self.server.retry_after = "0 Seconds"
        self.server.plan["order"] = [429, 200]
        self.assertEqual(self.client.sale.order.get("abc"), {"ok": True})
        self.assertEqual(self.hits("order"), 2)

    def test_parse_retry_after_formats(self):
        self.assertEqual(DEFAULT_RETRY.parse_retry_after("49 Seconds"), 49)
        self.assertEqual(DEFAULT_RETRY.parse_retry_after("1 second"), 1)
        self.assertEqual(DEFAULT_RETRY.parse_retry_after(" 7 "), 7)
        with self.assertRaises(InvalidHeader):
            DEFAULT_RETRY.parse_retry_after("soon")

    def test_get_gives_up_with_endpoint_error(self):
        self.server.plan["saleList"] = [500]
        with self.assertRaises(errors.ListObjectsError) as cm:
            self.client.sale.filter(page=1)
        self.assertEqual(cm.exception.response.status_code, 500)
        self.assertEqual(self.hits("saleList"), DEFAULT_RETRY.status + 1)

    def test_delete_retries_server_errors(self):
        self.server.plan["webhooks"] = [503, 200]
        self.assertTrue(self.client.webhook.delete("abc"))
        self.assertEqual(self.hits("webhooks"), 2)

    def test_post_not_retried_on_server_error(self):
        self.server.plan["webhooks"] = [503, 200]
        with self.assertRaises(errors.CreateObjectError) as cm:
            self.client.webhook.create({})
        self.assertEqual(cm.exception.response.status_code, 503)
        self.assertEqual(self.hits("webhooks"), 1)

    def test_put_not_retried_on_rate_limit(self):
        self.server.plan["sale"] = [429, 200]
        with self.assertRaises(errors.UpdateObjectError):
            self.client.sale.update({})
        self.assertEqual(self.hits("sale"), 1)

    def test_client_errors_not_retried(self):
        self.server.plan["sale"] = [400]
        with self.assertRaises(errors.GetObjectError):
            self.client.sale.get("abc")
        self.assertEqual(self.hits("sale"), 1)


class ConnectionTests(ClientTestCase):
    def test_read_timeout_retried_then_raises(self):
        self.server.plan["attachment"] = ["hang"]
        with self.assertRaises(requests.ConnectionError):
            self.client._request("GET", "sale/attachment")
        self.assertEqual(self.hits("attachment"), DEFAULT_RETRY.read + 1)

    def test_connection_refused_raises(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            unused_port = s.getsockname()[1]

        client = self.make_client(unused_port)
        for call in (lambda: client.sale.get("abc"), lambda: client.webhook.create({})):
            with self.assertRaises(requests.ConnectionError) as cm:
                call()
            self.assertIn("Max retries exceeded", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
