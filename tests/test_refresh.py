"""Run the actual CLI against a loopback server and a disposable config."""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "opencode-local-refresh.sh"
LIST = "/v1/models"
STATUS = "/v1/models/status"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append(self.path)
        status, doc = self.server.routes.get(self.path, (404, {}))
        body = doc if isinstance(doc, bytes) else json.dumps(doc).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class RefreshTest(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.requests = []
        self.card = {"object": "model", "id": "sample"}
        self.public = {"object": "list", "data": [self.card]}
        self.server.routes = {LIST: (200, self.public)}
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.directory = self.home / "opencode"
        self.config = self.directory / "opencode.json"

    def refresh(self, success=True):
        result = subprocess.run(
            [str(SCRIPT)], cwd="/", text=True, capture_output=True, timeout=8,
            env={**os.environ, "XDG_CONFIG_HOME": str(self.home)},
            input=f"127.0.0.1\n{self.server.server_port}\n",
            start_new_session=True,  # no controlling terminal or real API key
        )
        self.assertEqual(result.returncode == 0, success, result.stderr)
        return result.stdout if success else result.stderr

    def variants(self):
        config = json.loads(self.config.read_bytes())
        return config["providers"]["local"]["models"]["sample"]["variants"]

    def test_generic_defaults_only_for_missing_endpoint(self):
        for status in (404, 405):
            with self.subTest(status=status):
                self.server.routes[STATUS] = (status, {})
                output = self.refresh()
                variants = self.variants()
                self.assertEqual([v["id"] for v in variants], ["*off", "*low", "*medium", "*xhigh"])
                self.assertEqual(variants[0]["body"], {"reasoning_effort": "none"})
                self.assertIn("sample: *off, *low, *medium, *xhigh（服务端未提供", output)

    def test_inline_levels_do_not_need_status_or_a_key(self):
        self.card["reasoning_levels"] = ["low", "high"]
        self.server.routes[STATUS] = (401, {})
        self.assertIn("sample: low, high", self.refresh())
        self.assertEqual(self.server.requests, [LIST])
        self.assertEqual(self.variants()[1], {"id": "high", "body": {"reasoning_effort": "high"}})

    def test_extension_preserves_controls(self):
        rows = [{"id": "sample", "reasoning_levels": ["off", "low"]}]
        self.server.routes[STATUS] = (200, {"model_count": 1, "models": rows})
        self.refresh()
        self.assertEqual(self.variants(), [
            {"id": "off", "body": {"enable_thinking": False}},
            {"id": "low", "body": {"enable_thinking": True, "reasoning_effort": "low"}},
        ])
        rows[0]["reasoning_levels"] = []
        self.refresh()
        self.assertEqual(self.variants()[0], {"id": "*off", "body": {"enable_thinking": False}})

    def test_status_failure_is_not_absence(self):
        self.refresh()
        original = self.config.read_bytes()
        timestamp = self.config.stat().st_mtime_ns
        for response in [
            (401, {}), (403, {}), (500, {}), (200, b"{"), (200, {"models": []}),
            (200, {"models": [{"id": "sample"}]}),
            (200, {"models": [{"id": "sample", "reasoning_levels": None}]}),
            (200, {"models": [{"id": "sample", "reasoning_levels": ["low", "low"]}]}),
        ]:
            with self.subTest(response=response):
                self.server.routes[STATUS] = response
                self.assertIn("未修改配置", self.refresh(False))
                self.assertEqual(self.config.read_bytes(), original)
                self.assertEqual(self.config.stat().st_mtime_ns, timestamp)

    def test_inconsistent_sources_do_not_create_config(self):
        self.card["reasoning_levels"] = ["low"]
        self.public["data"].append({"object": "model", "id": "other"})
        self.server.routes[STATUS] = (200, {"models": [
            {"id": "sample", "reasoning_levels": ["high"]}, {"id": "other", "reasoning_levels": []},
        ]})
        self.assertIn("不同的思考档位", self.refresh(False))
        self.assertFalse(self.directory.exists())

    def test_reject_incomplete_or_unsafe_catalog(self):
        for doc in [
            {"object": "list", "data": []}, {**self.public, "has_more": True},
            {**self.public, "data": [self.card, self.card]},
            {**self.public, "data": [{"object": "model", "id": "{env:EXAMPLE}"}]},
        ]:
            with self.subTest(doc=doc):
                self.server.routes[LIST] = (200, doc)
                self.refresh(False)
                self.assertFalse(self.directory.exists())

    def test_jsonc_surgical_refresh_and_repeat(self):
        self.directory.mkdir()
        self.config = self.config.with_suffix(".jsonc")
        prefix = b'\xef\xbb\xbf{ // notes\r\n "providers":{"other":{"name":"keep"}, "local":{'
        suffix = b', "headers":{"X-Marker":"keep"},},},}\r\n'
        self.config.write_bytes(prefix + b'"models":{"stale":{}}' + suffix)
        self.config.chmod(0o640)
        self.refresh()
        result = self.config.read_bytes()
        self.assertTrue(result.startswith(prefix))
        self.assertTrue(result.endswith(suffix))
        self.assertNotIn(b'"stale"', result)
        self.assertIn(b'"sample"', result)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o640)
        timestamp = self.config.stat().st_mtime_ns
        self.refresh()
        self.assertEqual(self.config.stat().st_mtime_ns, timestamp)
        self.assertEqual(list(self.directory.iterdir()), [self.config])

    def test_refresh_restores_boolean_type(self):
        self.refresh()
        data = json.loads(self.config.read_bytes())
        model = data["providers"]["local"]["models"]["sample"]
        model["capabilities"]["reasoning"]["supported"] = 1
        self.config.write_text(json.dumps(data))
        self.refresh()
        saved = json.loads(self.config.read_bytes())["providers"]["local"]["models"]["sample"]
        self.assertIs(saved["capabilities"]["reasoning"]["supported"], True)

    def test_dual_config_paths_remain_consistent(self):
        self.refresh()
        alias = self.config.with_suffix(".jsonc")
        original = self.config.read_bytes()
        os.link(self.config, alias)
        self.card["reasoning_levels"] = ["high"]
        self.assertIn("都定义了 local", self.refresh(False))
        self.assertEqual(alias.read_bytes(), original)
        self.assertTrue(self.config.samefile(alias))

        alias.unlink()
        alias.symlink_to(self.config.name)
        self.refresh()
        self.assertTrue(alias.is_symlink())
        self.assertEqual(alias.read_bytes(), self.config.read_bytes())
        self.assertEqual([v["id"] for v in self.variants()], ["high"])


if __name__ == "__main__":
    unittest.main()
