"""Run the actual CLI against a loopback server and a disposable config."""
import json
import os
import select
import shutil
import socket
from socketserver import TCPServer
import ssl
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
DEFAULT_LEVELS = ["off", "low", "medium", "xhigh"]
DEFAULT_TEXT = ", ".join(DEFAULT_LEVELS)
DEFAULT_HINT = "  [提示] 标注“默认”的模型未提供思考档位，由脚本自动赋予。"


class LoopbackServer(ThreadingHTTPServer):
    def server_bind(self):
        # HTTPServer normally does reverse DNS here, even for numeric loopback.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append(self.path)
        route = self.server.routes.get(self.path, (404, {}))
        status, doc = route.pop(0) if isinstance(route, list) else route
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
        self.server = LoopbackServer(("127.0.0.1", 0), Handler)
        self.server.requests = []
        self.card = {"object": "model", "id": "sample"}
        self.public = {"object": "list", "data": [self.card]}
        self.server.routes = {LIST: (200, self.public)}
        thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        tmp = tempfile.TemporaryDirectory(dir=str(SCRIPT.parent))
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.directory = self.home / "opencode"
        self.config = self.directory / "opencode.json"

    def refresh(self, success=True, *, dry_run=False, extra_env=None, host="127.0.0.1", port=None):
        args = [str(SCRIPT)]
        if dry_run:
            args.append("--dry-run")
        result = subprocess.run(
            args, cwd="/", text=True, capture_output=True, timeout=8,
            env={**os.environ, "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home),
                 **(extra_env or {})},
            input=f"{host}\n{port or self.server.server_port}\n",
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
        self.assertIn(f"  [新增] sample: {DEFAULT_TEXT}（默认）", output.splitlines())
        self.assertIn("只读预演", output)
        self.assertIn("将新建文件", output)
        self.assertIn("新增服务地址", output)
        self.assertIn("未写入配置", output)
        self.assertNotIn("已新建配置", output)
        if sys.platform != "darwin":
            self.assertNotIn("Desktop", output)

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
        applied = self.refresh()
        for report in (output, applied):
            self.assertIn("新增 1 · 更新 1 · 移除 1 · 不变 1 · 服务地址不变", report)
            self.assertIn("[新增] fresh: medium", report)
            self.assertIn("[更新] changed: low", report)
            self.assertIn("[不变] sample: high", report)
            self.assertIn("[移除] obsolete", report)
            self.assertNotIn("never-display-this", report)
        self.assertIn("已更新配置", applied)
        self.assertFalse(self.config.exists())
        saved = json.loads(jsonc.read_text().split("\n", 1)[1])["providers"]["local"]
        self.assertEqual(set(saved["models"]), {"sample", "changed", "fresh"})
        self.assertEqual(saved["models"]["changed"]["variants"][0]["id"], "low")
        self.assertEqual(saved["headers"], local["headers"])
        self.assertEqual(saved["models"]["sample"], local["models"]["sample"])
        before = self.snapshot()
        preview = self.refresh(dry_run=True)
        self.assertIn("无需刷新", preview)
        self.assertNotIn("正式刷新：", preview)
        repeated = self.refresh()
        self.assertIn("未重写文件", repeated)
        self.assertNotIn("已更新配置", repeated)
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

    def test_empty_levels_and_missing_status_use_plain_default_variants(self):
        self.card["reasoning_levels"] = []
        self.refresh()
        self.assertEqual(self.server.requests, [LIST])
        inline = self.variants()
        self.assertEqual(inline, [
            {"id": "off", "body": {"enable_thinking": False}},
            {"id": "low", "body": {"enable_thinking": True, "reasoning_effort": "low"}},
            {"id": "medium", "body": {"enable_thinking": True, "reasoning_effort": "medium"}},
            {"id": "xhigh", "body": {"enable_thinking": True, "reasoning_effort": "xhigh"}},
        ])
        del self.card["reasoning_levels"]
        for status in (404, 405):
            with self.subTest(status=status):
                self.server.routes[STATUS] = (status, {})
                lines = self.refresh().splitlines()
                self.assertIn(f"  [不变] sample: {DEFAULT_TEXT}（默认）", lines)
                self.assertEqual(lines.count(DEFAULT_HINT), 1)
                self.assertEqual(self.variants(), inline)

    def test_level_source_changes_only_affect_the_report(self):
        self.card["reasoning_levels"] = []
        self.refresh()
        before = self.snapshot()
        for levels, suffix in ((DEFAULT_LEVELS, ""), ([], "（默认）")):
            self.card["reasoning_levels"] = levels
            for preview in (True, False):
                with self.subTest(levels=levels, preview=preview):
                    output = self.refresh(dry_run=preview)
                    lines = output.splitlines()
                    self.assertIn(f"  [不变] sample: {DEFAULT_TEXT}{suffix}", lines)
                    self.assertEqual(lines.count(DEFAULT_HINT), 0 if levels else 1)
                    self.assertIn("无需刷新" if preview else "未重写文件", output)
                    self.assertEqual(before, self.snapshot())

    def test_v120_starred_defaults_migrate_once(self):
        self.card["reasoning_levels"] = DEFAULT_LEVELS
        self.refresh()
        original = self.config.read_bytes()
        self.card["reasoning_levels"] = []
        legacy = json.loads(original)
        for variant in legacy["providers"]["local"]["models"]["sample"]["variants"]:
            variant["id"] = "*" + variant["id"]
        self.config.write_text(json.dumps(legacy))

        before = self.snapshot()
        preview = self.refresh(dry_run=True)
        self.assertEqual(before, self.snapshot())
        for report in (preview, self.refresh()):
            self.assertIn(f"  [更新] sample: {DEFAULT_TEXT}（默认）", report.splitlines())
        self.assertEqual(json.loads(self.config.read_bytes()), json.loads(original))
        migrated = self.snapshot()
        self.assertIn("未重写文件", self.refresh())
        self.assertEqual(migrated, self.snapshot())

    def test_inline_levels_do_not_need_status_or_a_key(self):
        self.card["reasoning_levels"] = ["low", "high"]
        self.server.routes[STATUS] = (401, {})
        output = self.refresh()
        self.assertIn("sample: low, high", output)
        self.assertNotIn("默认", output)
        self.assertEqual(self.server.requests, [LIST])
        self.assertEqual(self.variants()[1], {
            "id": "high", "body": {"enable_thinking": True, "reasoning_effort": "high"}})

    def test_mixed_catalog_has_one_renderer_and_no_cross_model_changes(self):
        levels = ["off", "on", "high", "custom"]
        self.card.update(reasoning_levels=levels, max_tokens=2048)
        self.refresh()
        original = self.config.read_bytes()
        expected = json.loads(original)["providers"]["local"]["models"]["sample"]
        self.assertEqual(expected["variants"], [
            {"id": "off", "body": {"enable_thinking": False}},
            {"id": "on", "body": {"enable_thinking": True}},
            {"id": "high", "body": {"enable_thinking": True, "reasoning_effort": "high"}},
            {"id": "custom", "body": {"enable_thinking": True, "reasoning_effort": "custom"}},
        ])
        self.public["data"].extend([
            {"id": "second", "object": "model"}, {"id": "third", "object": "model"},
            {"id": "default", "object": "model", "reasoning_levels": []},
            {"id": "explicit", "object": "model", "reasoning_levels": DEFAULT_LEVELS},
        ])
        self.server.routes[STATUS] = (200, {"models": [
            {"id": "sample", "reasoning_levels": levels[::-1], "max_tokens": 999},
            {"id": "second", "reasoning_levels": levels, "max_tokens": 2048},
            {"id": "third", "reasoning_levels": []},
        ]})
        self.server.requests.clear()
        preview = self.refresh(dry_run=True)
        self.assertEqual(self.config.read_bytes(), original)
        for report in (preview, self.refresh()):
            lines = report.splitlines()
            self.assertIn("[不变] sample", report)
            self.assertIn(f"  [新增] explicit: {DEFAULT_TEXT}", lines)
            for model in ("third", "default"):
                self.assertIn(f"  [新增] {model}: {DEFAULT_TEXT}（默认）", lines)
            self.assertEqual(report.count("（默认）"), 2)
            self.assertEqual(lines.count(DEFAULT_HINT), 1)
        self.assertEqual(self.server.requests, [LIST, STATUS, LIST, STATUS])
        models = json.loads(self.config.read_bytes())["providers"]["local"]["models"]
        self.assertEqual(models["sample"], expected)
        self.assertEqual(models["second"], {**expected, "name": "second"})
        self.assertEqual(models["third"]["variants"], models["default"]["variants"])
        self.assertEqual(models["explicit"]["variants"], models["default"]["variants"])

    def test_retry_only_transient_failures_and_keep_original_on_exhaustion(self):
        self.card["reasoning_levels"] = ["low"]
        self.server.routes[LIST] = [(502, {}), (503, {}), (200, self.public)]
        self.refresh()
        self.assertEqual(self.server.requests, [LIST] * 3)
        before = self.snapshot()
        for status, attempts in ((504, 3), (400, 1), (403, 1), (500, 1)):
            self.server.requests.clear()
            self.server.routes[LIST] = (status, {})
            self.refresh(False)
            self.assertEqual(self.server.requests, [LIST] * attempts)
            self.assertEqual(self.snapshot(), before)

    @unittest.skipUnless(socket.has_ipv6, "IPv6 unavailable")
    def test_ipv6_loopback(self):
        class IPv6Server(LoopbackServer):
            address_family = socket.AF_INET6

        try:
            server = IPv6Server(("::1", 0), Handler)
        except OSError as exc:
            self.skipTest(str(exc))
        with server:
            server.requests = []
            server.routes = self.server.routes
            thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
            thread.start()
            try:
                for host in ("::1", "[::1]"):
                    self.refresh(host=host, port=server.server_port)
                saved = json.loads(self.config.read_bytes())["providers"]["local"]["settings"]
                self.assertEqual(saved["baseURL"], f"http://[::1]:{server.server_port}/v1")
            finally:
                server.shutdown()
                thread.join()

    @unittest.skipUnless(shutil.which("openssl"), "test certificate requires openssl")
    def test_https_preview_validates_certificate_without_creating_tls_key_log(self):
        cert, key, conf = (self.home / name for name in ("cert.pem", "key.pem", "openssl.cnf"))
        conf.write_text("[req]\ndistinguished_name=dn\nx509_extensions=ext\n"
                        "[dn]\n[ext]\nsubjectAltName=IP:127.0.0.1\n")
        subprocess.run(
            ["openssl", "req", "-newkey", "rsa:2048", "-nodes", "-x509", "-days", "1",
             "-subj", "/CN=localhost", "-config", str(conf), "-keyout", str(key), "-out", str(cert)],
            check=True, capture_output=True, timeout=10,
            env={**os.environ, "HOME": str(self.home), "RANDFILE": str(self.home / ".rnd")},
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(cert), str(key))
        with LoopbackServer(("127.0.0.1", 0), Handler) as server:
            server.socket = context.wrap_socket(server.socket, server_side=True)
            server.requests = []
            server.routes = self.server.routes
            thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
            thread.start()
            try:
                before = self.snapshot()
                args = dict(dry_run=True, host="https://127.0.0.1", port=server.server_port)
                self.refresh(False, **args)
                self.assertEqual(server.requests, [])
                self.refresh(extra_env={"SSL_CERT_FILE": str(cert),
                                        "SSLKEYLOGFILE": str(self.home / "tls.log")}, **args)
                self.assertEqual(server.requests, [LIST, STATUS])
                self.assertEqual(before, self.snapshot())
            finally:
                server.shutdown()
                thread.join()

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
        self.assertEqual([v["id"] for v in self.variants()], DEFAULT_LEVELS)

    def test_status_failure_is_not_absence(self):
        self.refresh()
        original = self.config.read_bytes()
        timestamp = self.config.stat().st_mtime_ns
        for response in [
            (401, {}), (403, {}), (500, {}), (200, b"{"), (200, {"models": []}),
            (200, {"models": [{"id": "sample"}]}),
            (200, {"models": [{"id": "sample", "reasoning_levels": []}], "model_count": 2}),
            (200, {"models": [{"id": "sample", "reasoning_levels": None}]}),
            (200, {"models": [{"id": "sample", "reasoning_levels": ["low", "low"]}]}),
        ]:
            with self.subTest(response=response):
                self.server.routes[STATUS] = response
                self.assertIn("未修改配置", self.refresh(False))
                self.assertEqual(self.config.read_bytes(), original)
                self.assertEqual(self.config.stat().st_mtime_ns, timestamp)

    def test_incomplete_model_count_cannot_authorize_removals(self):
        self.card["reasoning_levels"] = []
        self.public["data"].append({"object": "model", "id": "existing", "reasoning_levels": ["on"]})
        self.public["model_count"] = 2
        self.refresh()
        before = self.snapshot()
        self.public["data"].pop()
        for count in (2, True):
            self.public["model_count"] = count
            for preview in (True, False):
                with self.subTest(count=count, preview=preview):
                    self.assertIn("/v1/models 的 model_count", self.refresh(False, dry_run=preview))
                    self.assertEqual(before, self.snapshot())

    def test_partial_status_cannot_authorize_removals(self):
        self.card["reasoning_levels"] = ["low"]
        self.public["data"].append({"object": "model", "id": "existing", "reasoning_levels": ["on"]})
        self.refresh()
        before = self.snapshot()
        # All missing levels are present on page one, but later pages could
        # contradict the proposed removal of the previously visible model.
        self.public["data"][1] = {"object": "model", "id": "new"}
        page = {"models": [{"id": "new", "reasoning_levels": ["high"]}]}
        for marker in ({"has_more": True}, {"next": "page2"}):
            self.server.routes[STATUS] = (200, {**page, **marker})
            for preview in (True, False):
                with self.subTest(marker=marker, preview=preview):
                    error = self.refresh(False, dry_run=preview)
                    self.assertIn("/v1/models/status 返回了分页结果", error)
                    self.assertEqual(before, self.snapshot())
        self.server.routes[STATUS] = (200, {**page, "has_more": False, "next": None})
        self.assertIn("[移除] existing", self.refresh(dry_run=True))
        self.assertEqual(before, self.snapshot())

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
