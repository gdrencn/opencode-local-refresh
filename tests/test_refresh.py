"""Run the actual CLI against a loopback server and a disposable config."""
import json
import os
import select
import sys
import time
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
        if getattr(self.server, "auth", None) != self.headers.get("Authorization"):
            status, doc = 401, {}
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
        self.home = Path(tmp.name).resolve()
        self.directory = self.home / "opencode"
        self.config = self.directory / "opencode.json"

    def refresh(self, success=True, *, dry_run=False, extra_env=None):
        args = [str(SCRIPT)]
        if dry_run:
            args.append("--dry-run")
        result = subprocess.run(
            args, cwd="/", text=True, capture_output=True, timeout=8,
            env={**os.environ, "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home),
                 **(extra_env or {})},
            input=f"127.0.0.1\n{self.server.server_port}\n",
            start_new_session=True,  # no controlling terminal or real API key
        )
        self.assertEqual(result.returncode == 0, success, result.stderr)
        return result.stdout if success else result.stderr

    def variants(self):
        config = json.loads(self.config.read_bytes())
        return config["providers"]["local"]["models"]["sample"]["variants"]

    def snapshot(self):
        # A temporary file created and removed during a preview also touches
        # the containing directory's timestamp.
        result = {}
        for path in [self.home, *self.home.rglob("*")]:
            stat = path.lstat()
            content = os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else None
            result[path] = (stat.st_ino, stat.st_mode, stat.st_mtime_ns, stat.st_ctime_ns, content)
        return result

    def test_preview_first_use_is_read_only_and_does_not_launch_cli(self):
        stub = self.home / "opencode-bin"
        stub.mkdir()
        cli = stub / "opencode"
        cli.write_text('#!/bin/sh\ntouch "$HOME/cli-started"\n')
        cli.chmod(0o755)
        before = self.snapshot()
        output = self.refresh(dry_run=True, extra_env={"PATH": f"{stub}:{os.environ['PATH']}",
                                                       "TMPDIR": str(self.home)})
        self.assertEqual(before, self.snapshot())
        self.assertEqual(self.server.requests, [LIST, STATUS])
        self.assertIn(str(cli), output)
        self.assertIn(str(self.config), output)
        self.assertIn("sample", output)
        self.assertIn("*xhigh", output)
        self.assertIn("预演", output)
        self.assertNotIn("已同步", output)

    @unittest.skipUnless(sys.platform == "darwin", "requires the macOS application layout")
    def test_macos_desktop_without_cli_and_default_host(self):
        app = self.home / "Applications" / "OpenCode.app"
        (app / "Contents" / "MacOS").mkdir(parents=True)
        # Only expose Python: the desktop app must not depend on the CLI.
        (self.home / "python3").symlink_to(sys.executable)
        before = self.snapshot()
        result = subprocess.run(
            [str(SCRIPT), "--dry-run"], cwd="/", text=True, capture_output=True, timeout=8,
            env={"HOME": str(self.home), "PATH": str(self.home), "LANG": "en_US.UTF-8"},
            input=f"\n{self.server.server_port}\n", start_new_session=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("OpenCode.app", result.stdout)
        self.assertIn(str(self.home / ".config" / "opencode" / "opencode.json"), result.stdout)
        self.assertEqual(self.server.requests, [LIST, STATUS])
        self.assertEqual(before, self.snapshot())

    def test_preview_and_real_refresh_agree(self):
        self.card["reasoning_levels"] = ["high"]
        self.refresh()
        jsonc = self.config.with_suffix(".jsonc")
        doc = json.loads(self.config.read_bytes())
        local = doc["providers"]["local"]
        local["headers"] = {"Authorization": "never-display-this"}
        local["models"].update({"changed": {}, "obsolete": {}})
        self.config.rename(jsonc)
        jsonc.write_text("// retained comment\n" + json.dumps(doc))
        self.public["data"].extend([
            {"object": "model", "id": "changed", "reasoning_levels": ["low"]},
            {"object": "model", "id": "fresh", "reasoning_levels": ["medium"]},
        ])
        before = self.snapshot()
        output = self.refresh(dry_run=True)
        self.assertEqual(before, self.snapshot())
        self.assertNotIn("never-display-this", output)
        self.assertIn(str(jsonc), output)
        for name in ("sample", "changed", "fresh"):
            self.assertIn(name, output)
        self.assertIn("新增 1，更新 1，移除 1，不变 1；baseURL：不变", output)
        self.assertIn("[移除] obsolete", output)
        self.refresh()
        self.assertFalse(self.config.exists())
        saved = json.loads(jsonc.read_text().split("\n", 1)[1])["providers"]["local"]
        self.assertEqual(set(saved["models"]), {"sample", "changed", "fresh"})
        self.assertEqual(saved["models"]["changed"]["variants"][0]["id"], "low")
        self.assertEqual(saved["headers"], local["headers"])
        self.assertEqual(saved["models"]["sample"], local["models"]["sample"])
        before = self.snapshot()
        self.assertIn("预计配置内容不变", self.refresh(dry_run=True))
        self.assertEqual(before, self.snapshot())

    def test_preview_rejects_same_dual_config_conflict_as_refresh(self):
        self.directory.mkdir()
        for path in (self.config, self.config.with_suffix(".jsonc")):
            path.write_text('{"providers":{"local":{}}}')
        before = self.snapshot()
        for preview in (True, False):
            self.assertIn("都定义了 local", self.refresh(False, dry_run=preview))
            self.assertEqual(before, self.snapshot())

    def test_preview_resolves_symlink_without_replacing_it(self):
        self.directory.mkdir()
        real = self.home / "my config.jsonc"
        real.write_text('{"providers":{}, // keep\n}\n')
        self.config.symlink_to(real)
        before = self.snapshot()
        self.assertIn(str(real), self.refresh(dry_run=True))
        self.assertEqual(before, self.snapshot())
        self.refresh()
        self.assertTrue(self.config.is_symlink())
        self.assertIn("// keep", real.read_text())
        self.assertIn('"sample"', real.read_text())

    def test_preview_rejects_malformed_config_and_preserves_it(self):
        self.directory.mkdir()
        self.config.write_text('{"providers":{}, "providers":{}}')
        before = self.snapshot()
        for preview in (True, False):
            self.assertIn("重复", self.refresh(False, dry_run=preview))
            self.assertEqual(before, self.snapshot())

    def test_preview_refuses_read_only_file_before_contacting_server(self):
        self.directory.mkdir()
        self.config.write_text("{}")
        self.config.chmod(0o400)
        before = self.snapshot()
        for preview in (True, False):
            self.assertIn("权限预检失败", self.refresh(False, dry_run=preview))
            self.assertEqual(before, self.snapshot())
        self.assertEqual(self.server.requests, [])

    def test_preview_cannot_pass_on_invalid_server_data(self):
        self.public["data"] = []
        before = self.snapshot()
        for preview in (True, False):
            self.assertIn("为空", self.refresh(False, dry_run=preview))
            self.assertEqual(before, self.snapshot())

    def test_preview_authenticates_on_tty_without_saving_or_echoing_key(self):
        self.server.auth = "Bearer preview-test-key"
        self.card["reasoning_levels"] = ["high"]
        before = self.snapshot()
        # Establish a controlling terminal in a fresh process, not in the
        # threaded test runner. The two endpoint prompts still read stdin.
        wrapper = (
            "import fcntl, os, sys, termios; "
            "fcntl.ioctl(int(sys.argv[1]), termios.TIOCSCTTY, 0); "
            "os.close(int(sys.argv[1])); "
            "os.execv(sys.argv[2], sys.argv[2:])"
        )
        master, slave = os.openpty()
        self.addCleanup(os.close, slave)
        process = subprocess.Popen(
            [sys.executable, "-IB", "-c", wrapper, str(slave), str(SCRIPT), "--dry-run"],
            pass_fds=(slave,), start_new_session=True,
            env={**os.environ, "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home)},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        for stream in (process.stdin, process.stdout, process.stderr):
            self.addCleanup(stream.close)

        def read_until(marker):
            deadline = time.monotonic() + 8
            received = b""
            while marker not in received:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([master], [], [], remaining)[0]:
                    self.fail(f"timed out reading {marker!r} on /dev/tty")
                chunk = os.read(master, 1024)
                self.assertTrue(chunk, "unexpected end of terminal output")
                received += chunk
            return received

        try:
            process.stdin.write(f"127.0.0.1\n{self.server.server_port}\n".encode())
            process.stdin.flush()
            terminal = read_until(b"API Key:")
            os.write(master, b"preview-test-key\n")
            # Darwin can wait for pending terminal output when closing a PTY.
            # Drain the masked input before waiting for the process to exit.
            terminal += read_until(b"\n")
            out, err = process.communicate(timeout=8)
        finally:
            os.close(master)
            if process.poll() is None:
                process.kill()
                process.wait(timeout=2)
        self.assertEqual(process.returncode, 0, err)
        self.assertEqual(self.server.requests, [LIST, LIST])
        self.assertIn(b"*" * len("preview-test-key"), terminal)
        self.assertNotIn(b"preview-test-key", terminal + out + err)
        self.assertEqual(before, self.snapshot())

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
