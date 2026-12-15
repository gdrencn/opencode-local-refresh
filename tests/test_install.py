"""Exercise the shell entry points offline, including the curl | sh form."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
NAME = "opencode-local-refresh"
SCRIPT = ROOT / (NAME + ".sh")
INSTALLER = ROOT / "install.sh"
START = "<<'INSTALL'\n"
END = "\nINSTALL\n"
API = "https://api.github.com/repos/gdrencn/opencode-local-refresh/releases/latest"
CDN = "https://release-assets.githubusercontent.com/asset?token=signed"
TAG = "v1.1.0"
LEGACY = b"#!/bin/sh\n# opencode-local-refresh: standalone Linux installer and refresh command\nset -eu\n"


def synced_installer():
    """Generate only the shared heredoc, preserving the curl | sh wrapper."""
    head, tail = INSTALLER.read_text().split(START)
    body = SCRIPT.read_text().split(START)[1].split(END)[0]
    return head + START + body + END + ("\n" + tail).split(END)[1]


# Inject an HTTPS transport only into the disposable test copies. Exercise actual
# URL construction, redirects, response parsing and checksum validation.
MOCK = """
import http.client
import sys
from unittest.mock import Mock

class GitHub:
    def __init__(self, host, timeout):
        self.host = host

    def request(self, method, path, headers):
        assert method == "GET"
        url = "https://" + self.host + path
        print("GET", url, file=sys.stderr)
        self.status, self.payload, self.location = routes[url]

    def getresponse(self):
        return Mock(status=self.status, length=len(self.payload),
                    read=lambda limit: self.payload[:limit],
                    getheader=lambda *_: self.location)

    def close(self):
        pass

http.client.HTTPSConnection = GitHub
"""


def release(tag, data):
    return {
        "tag_name": tag, "draft": False, "prerelease": False,
        "assets": [{
            "name": NAME + ".sh",
            "browser_download_url": f"https://github.com/gdrencn/{NAME}/releases/download/{tag}/{NAME}.sh",
            "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
        }],
    }


class InstallTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=str(ROOT), prefix="installation test ")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.bin = self.home / "missing directory" / "bin"
        self.target = self.bin / NAME
        self.env = {
            **os.environ, "HOME": str(self.home), "TMPDIR": str(self.home),
            "OPENCODE_LOCAL_REFRESH_BIN_DIR": str(self.bin),
            "XDG_CONFIG_HOME": str(self.home / "config"),
            "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
        }
        self.original = SCRIPT.read_bytes()
        self.newer = self.original.replace(b"version=v1.1.0\n", b"version=v1.10.0\n", 1)

    def cli(self, *args, script=SCRIPT, stdin="", tty=False, success=True):
        command = ["/bin/sh", str(script), *args]
        fds = ()
        if tty:
            master, slave = os.openpty()
            self.addCleanup(os.close, slave)
            self.addCleanup(os.close, master)
            # The test captures stdout and stderr through pipes. Never leave
            # echo queued on the slave for macOS to drain on its last close.
            mode = termios.tcgetattr(slave)
            mode[3] &= ~termios.ECHO
            termios.tcsetattr(slave, termios.TCSANOW, mode)
            os.set_blocking(master, False)
            # Acknowledge TIOCSCTTY before the parent queues terminal input.
            # Keep stdin exclusively for the script piped to /bin/sh -s.
            wrapper = (
                "import fcntl,os,sys,termios;"
                "fcntl.ioctl(int(sys.argv[1]), termios.TIOCSCTTY, 0);"
                "os.close(int(sys.argv[1]));"
                "os.write(1,b'!');"
                "os.execv(sys.argv[2],sys.argv[2:])"
            )
            command = [sys.executable, "-IB", "-c", wrapper, str(slave)] + command
            fds = (slave,)
        timeout = 12
        deadline = time.monotonic() + timeout

        def remaining():
            seconds = deadline - time.monotonic()
            if seconds <= 0:
                raise subprocess.TimeoutExpired(command, timeout)
            return seconds

        process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=self.env, start_new_session=True, pass_fds=fds, cwd=self.home,
        )
        try:
            if tty:
                ready = process.stdout.fileno()
                if not select.select([ready], [], [], remaining())[0]:
                    raise subprocess.TimeoutExpired(command, timeout)
                self.assertEqual(os.read(ready, 1), b"!", "PTY setup failed before shell startup")
                data = tty if isinstance(tty, bytes) else b"from-terminal\n"
                while data:
                    if not select.select([], [master], [], remaining())[1]:
                        raise subprocess.TimeoutExpired(command, timeout)
                    try:
                        data = data[os.write(master, data):]
                    except BlockingIOError:
                        continue
            stdout, stderr = process.communicate(stdin, timeout=remaining())
        except BaseException:
            # A shell descendant can still hold the output pipes after the
            # shell exits. Kill the whole session's group and never drain it.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=2)
            raise
        finally:
            process.stdin.close()
            process.stdout.close()
            process.stderr.close()
        result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result

    def remote(self, doc, data=None, *, bootstrap=False, preview=False, redirect=CDN, **kwargs):
        routes = {API: (200, json.dumps(doc).encode(), "")}
        if data is not None:
            url = doc["assets"][0]["browser_download_url"]
            routes[url] = (302, b"", redirect)
            routes[CDN] = (200, data, "")
        text = (INSTALLER if bootstrap else SCRIPT).read_text()
        text = text.replace(START, START + MOCK + f"routes = {routes!r}\n", 1)
        if bootstrap:
            args = ["--dry-run"] if preview else []
            return self.cli("--", *args, script="-s", stdin=text, **kwargs)
        source = self.home / "mock update.sh"
        source.write_text(text)
        return self.cli("--update", script=source, **kwargs)

    def test_installer_is_synced(self):
        self.assertEqual(INSTALLER.read_text(), synced_installer())

    def test_cli_and_local_install(self):
        self.assertIn(TAG, self.cli("--version").stdout)
        self.assertIn("--dry-run", self.cli("--help").stdout)
        self.assertEqual(self.cli("--install", "--dry-run", success=False).returncode, 2)
        self.assertEqual(self.cli("--update", "url", success=False).returncode, 2)
        self.assertFalse(self.bin.exists())
        source = self.home / "local script.sh"
        source.write_bytes(self.original)
        self.cli("--install", script=source)
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o755)
        inode = self.target.stat().st_ino
        self.cli("--install", script=self.target)
        self.assertEqual(self.target.stat().st_ino, inode)
        self.assertFalse((self.home / "config").exists())

    def test_refuse_conflicts_and_relative_destination(self):
        self.bin.mkdir(parents=True)
        self.target.write_bytes(b"unrelated")
        self.cli("--install", success=False)
        self.assertEqual(self.target.read_bytes(), b"unrelated")
        self.target.unlink()
        self.target.symlink_to(self.home / "missing")
        self.cli("--install", success=False)
        self.assertTrue(self.target.is_symlink())
        self.target.unlink()
        other = self.home / NAME
        other.write_bytes(b"#!/bin/sh\nexit 42\n")
        other.chmod(0o755)
        self.env["PATH"] = str(self.home) + os.pathsep + self.env["PATH"]
        self.assertIn("PATH", self.cli("--install", success=False).stderr)
        self.assertFalse(self.target.exists())
        self.env["OPENCODE_LOCAL_REFRESH_BIN_DIR"] = "relative"
        self.assertIn("绝对路径", self.cli("--install", success=False).stderr)

    def test_concurrent_install_and_legacy_upgrade(self):
        self.bin.mkdir(parents=True)
        self.target.write_bytes(LEGACY)
        self.target.chmod(0o755)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: self.cli("--install"), range(4)))
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual(list(self.bin.iterdir()), [self.target])

    def test_failed_write_removes_stage_and_keeps_previous_command(self):
        self.bin.mkdir(parents=True)
        self.target.write_bytes(LEGACY)
        source = self.home / "limited.sh"
        limit = "import resource\nresource.setrlimit(resource.RLIMIT_FSIZE, (1024, 1024))\n"
        source.write_text(SCRIPT.read_text().replace(START, START + limit, 1))
        result = self.cli("--install", script=source, success=False)
        self.assertIn("写入安装目录失败", result.stderr)
        self.assertEqual(self.target.read_bytes(), LEGACY)
        self.assertEqual(list(self.bin.iterdir()), [self.target])

    def test_no_download_for_same_or_older_release(self):
        self.cli("--install")
        before = self.target.stat().st_ino
        same = self.remote(release(TAG, self.original))
        self.assertIn("最新", same.stdout)
        self.assertEqual(same.stderr.strip(), "GET " + API)
        older = self.remote(release("v1.0.0", LEGACY), success=False)
        self.assertIn("降级", older.stderr)
        self.assertEqual(self.target.stat().st_ino, before)

    def test_numeric_upgrade_then_refuse_local_downgrade(self):
        self.cli("--install")
        before = self.target.stat().st_ino
        self.remote(release("v1.10.0", self.newer), self.newer)
        self.assertNotEqual(self.target.stat().st_ino, before)
        self.assertIn("v1.10.0", self.cli("--version", script=self.target).stdout)
        self.cli("--install", success=False)
        self.assertEqual(self.target.read_bytes(), self.newer)
        self.assertFalse((self.home / "config").exists())
        self.assertEqual(list(self.bin.iterdir()), [self.target])

    def test_bad_release_metadata_refused_before_download(self):
        self.cli("--install")
        doc = release("v1.10.0", self.newer)
        asset = doc["assets"][0]
        for invalid in [
            {"tag_name": "v2.0.0-beta"}, {"tag_name": "v02.0.0"},
            {"draft": True}, {"prerelease": True}, {"assets": [asset, asset]},
            {"assets": [{**asset, "browser_download_url": "https://example.org/file"}]},
            {"assets": [{**asset, "digest": None}]},
        ]:
            with self.subTest(invalid=invalid):
                result = self.remote({**doc, **invalid}, success=False)
                self.assertEqual(result.stderr.count("GET "), 1)
                self.assertEqual(self.target.read_bytes(), self.original)

    def test_reject_wrong_digest_version_and_redirect(self):
        self.cli("--install")
        doc = release("v1.10.0", self.newer)
        before = self.target.stat().st_ino
        for info, payload, redirect in [
            (doc, b"tampered", CDN),
            (release("v1.10.0", self.original), self.original, CDN),
            (doc, self.newer, "http://release-assets.githubusercontent.com/asset"),
            (doc, self.newer, "https://release-assets.githubusercontent.com.example.org/asset"),
        ]:
            self.remote(info, payload, redirect=redirect, success=False)
            self.assertEqual(self.target.stat().st_ino, before)
            self.assertEqual(self.target.read_bytes(), self.original)
            self.assertEqual(list(self.bin.iterdir()), [self.target])

    def test_bootstrap_installs_without_preview_and_keeps_install_without_tty(self):
        self.remote(release(TAG, self.original), self.original, bootstrap=True)
        doc = release("v1.10.0", self.newer)
        result = self.remote(doc, self.newer, bootstrap=True, preview=True, success=False)
        self.assertIn(NAME + " --dry-run", result.stderr)
        self.assertEqual(self.target.read_bytes(), self.newer)
        self.assertEqual(list(self.bin.iterdir()), [self.target])

    def test_truncated_pipe_cannot_start_installation(self):
        truncated = INSTALLER.read_text().split(START)[0] + START + "print('started')\n"
        result = self.cli("--", script="-s", stdin=truncated, success=False)
        self.assertNotIn("started", result.stdout)
        self.assertFalse(self.bin.exists())

    def test_bootstrap_preview_reads_tty_only_after_verified_install(self):
        probe = b"\n".join(self.original.split(b"\n")[:3]) + b"""
set -eu
test "$#" = 1 && test "$1" = --dry-run && test -t 0 || exit 2
read -r value
echo "preview: $value"
"""
        doc = release(TAG, probe)
        result = self.remote(doc, probe, bootstrap=True, preview=True, tty=True)
        self.assertIn("preview: from-terminal", result.stdout)
        self.assertEqual(self.target.read_bytes(), probe)
        self.target.write_bytes(probe + b"exit 0\n")
        result = self.remote(doc, bootstrap=True, preview=True, tty=True, success=False)
        self.assertIn("SHA-256", result.stderr)
        self.assertNotIn("preview:", result.stdout)

    def test_pipe_installs_real_script_and_previews_without_writing_config(self):
        class Service(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"object":"list","data":[{"object":"model","id":"local-test",'
                                 b'"reasoning_levels":["high"]}]}')

            def log_message(self, *args):
                pass

        with HTTPServer(("127.0.0.1", 0), Service) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                result = self.remote(release(TAG, self.original), self.original,
                                     bootstrap=True, preview=True,
                                     tty=f"127.0.0.1\n{server.server_port}\n".encode())
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertIn("[新增] local-test: high", result.stdout)
        self.assertIn("未写入任何文件", result.stdout)
        self.assertFalse((self.home / "config").exists())


if __name__ == "__main__":
    if sys.argv[1:] == ["--sync"]:
        INSTALLER.write_text(synced_installer())
    else:
        unittest.main()
