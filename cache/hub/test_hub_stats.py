import importlib.util
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen


MODULE_PATH = Path(__file__).with_name("hub-stats.py")
SPEC = importlib.util.spec_from_file_location("hub_stats", MODULE_PATH)
hub_stats = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hub_stats)


class ArtifactActionTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.artifact_dir = Path(self.temp_dir.name)
        self.old_artifact_dir = hub_stats.ARTIFACT_DIR
        self.old_api_token = hub_stats.API_TOKEN
        hub_stats.ARTIFACT_DIR = str(self.artifact_dir)
        hub_stats.API_TOKEN = str(self.artifact_dir / "api-token")
        Path(hub_stats.API_TOKEN).write_text("test-token")
        self.expected_name = "nerdctl-1.0-linux-amd64.tar.gz"
        self.config = {
            "artifacts": {
                "expected": [self.expected_name],
                "sources": {
                    self.expected_name:
                        "https://github.com/containerd/nerdctl/releases/download/v1.0/nerdctl-1.0-linux-amd64.tar.gz"
                },
            }
        }

    def tearDown(self):
        hub_stats.ARTIFACT_DIR = self.old_artifact_dir
        hub_stats.API_TOKEN = self.old_api_token
        self.temp_dir.cleanup()

    def test_deletes_only_stale_artifacts(self):
        stale = self.artifact_dir / "nerdctl-0.9-linux-amd64.tar.gz"
        stale.write_bytes(b"old")

        result = hub_stats.artifact_action("delete", stale.name, self.config)

        self.assertEqual(result["name"], stale.name)
        self.assertFalse(stale.exists())
        with self.assertRaises(ValueError):
            hub_stats.artifact_action("delete", self.expected_name, self.config)

    def test_downloads_only_expected_artifacts_to_cache(self):
        class FakeResponse:
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def read(self, _size):
                if hasattr(self, "read_once"):
                    return b""
                self.read_once = True
                return b"artifact"

        opener = SimpleNamespace(open=lambda *_args, **_kwargs: FakeResponse())
        with patch.object(hub_stats.urllib.request, "build_opener", return_value=opener):
            result = hub_stats.artifact_action("download", self.expected_name, self.config)

        self.assertEqual(result["name"], self.expected_name)
        self.assertEqual((self.artifact_dir / self.expected_name).read_bytes(), b"artifact")
        with self.assertRaises(ValueError):
            hub_stats.artifact_action("download", "nerdctl-0.9-linux-amd64.tar.gz", self.config)

    def test_rejects_paths_and_symlinks(self):
        with self.assertRaises(ValueError):
            hub_stats.artifact_action("delete", "../nerdctl-0.9-linux-amd64.tar.gz", self.config)

        target = self.artifact_dir / "target"
        target.write_text("not an artifact")
        link = self.artifact_dir / "nerdctl-0.9-linux-amd64.tar.gz"
        link.symlink_to(target)
        with self.assertRaises(ValueError):
            hub_stats.artifact_action("delete", link.name, self.config)
        self.assertTrue(target.exists())

    def test_api_checks_origin_and_only_accepts_known_routes(self):
        stale = self.artifact_dir / "nerdctl-0.9-linux-amd64.tar.gz"
        stale.write_bytes(b"old")
        config_path = self.artifact_dir / "config.json"
        config_path.write_text(json.dumps(self.config))
        old_config = hub_stats.CONFIG
        hub_stats.CONFIG = str(config_path)
        server = ThreadingHTTPServer(("127.0.0.1", 0), hub_stats.ArtifactAPIHandler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            host = f"127.0.0.1:{server.server_port}"
            url = f"http://{host}/artifacts/delete"
            body = json.dumps({"name": stale.name}).encode()
            headers = {"Host": host, "Content-Type": "application/json"}
            with self.assertRaises(HTTPError) as cross_origin:
                urlopen(Request(url, data=body, headers={
                    **headers, "Origin": "http://attacker.example", "X-Artifact-Token": "test-token"
                }))
            self.assertEqual(cross_origin.exception.code, 403)
            self.assertTrue(stale.exists())

            with self.assertRaises(HTTPError) as unauthorized:
                urlopen(Request(url, data=body, headers={**headers, "Origin": f"http://{host}"}))
            self.assertEqual(unauthorized.exception.code, 403)
            self.assertTrue(stale.exists())

            with self.assertRaises(HTTPError) as unknown_route:
                urlopen(Request(f"http://{host}/anything/delete", data=body,
                                headers={**headers, "Origin": f"http://{host}", "X-Artifact-Token": "test-token"}))
            self.assertEqual(unknown_route.exception.code, 400)
            self.assertTrue(stale.exists())

            with urlopen(Request(url, data=body, headers={
                **headers, "Origin": f"http://{host}", "X-Artifact-Token": "test-token"
            })) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(json.loads(response.read())["name"], stale.name)
            self.assertFalse(stale.exists())
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
            hub_stats.CONFIG = old_config


if __name__ == "__main__":
    unittest.main()
