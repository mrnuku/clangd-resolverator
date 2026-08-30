import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from clangd_rslvr.service import AnalysisServer, SCHEMA


class FakeClient:
    root = Path.cwd()
    database = None
    process = type("Process", (), {"pid": 2})()
    clangd = Path(__file__)
    position_encoding = "utf-8"
    started_at = 0.0
    opened = {}
    diagnostics = {}
    file_status = {}
    progress = {}
    capabilities = {"hoverProvider": True}
    server_info = {"name": "fake"}
    def drain(self, seconds=0):
        return None


class FakeEngine:
    def query(self, body):
        return {"echo": body}


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        launch = {"token": "secret", "instance": "test"}
        self.server = AnalysisServer(("127.0.0.1", 0), launch,
                                     Path(self.temporary.name), FakeEngine(), FakeClient(),
                                     version="fake-clangd")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temporary.cleanup()

    def _request(self, token):
        data = json.dumps({"operation": "hover"}).encode()
        request = urllib.request.Request(self.url + "/v1/query", data=data,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        return urllib.request.urlopen(request)

    def test_authenticated_query_returns_versioned_envelope(self):
        with self._request("secret") as response:
            value = json.loads(response.read())
        self.assertTrue(value["ok"])
        self.assertEqual(value["schema"], SCHEMA)
        self.assertEqual(value["result"]["echo"]["operation"], "hover")

    def test_invalid_token_is_rejected(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self._request("wrong")
        self.assertEqual(caught.exception.code, 401)


if __name__ == "__main__":
    unittest.main()
