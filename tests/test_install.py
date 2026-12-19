"""Exercise the shell entry points offline, including the curl | sh form."""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import select
import shlex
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
API = "https://api.github.com/repos/gdrencn/opencode-local-refresh/releases/latest"
CDN = "https://release-assets.githubusercontent.com/asset?token=signed"
TAG = "v1.2.1"
LEGACY = b"#!/bin/sh\n# opencode-local-refresh: standalone Linux installer and refresh command\nset -eu\n"


# Inject an HTTPS transport only into the disposable test copies. Exercise actual
# URL construction, redirects, response parsing and checksum validation.
MOCK = """
import ast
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
        if failures.get(url):
            self.status = failures[url].pop(0)
            if self.status == "timeout":
                raise TimeoutError
            self.payload, self.location = b"", ""
            return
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
        self.sudo_hint = f"[提示] 写入 {self.bin} 需要管理员权限（sudo）。\n"
        # No system PATH fallback, even in the missing-sudo test. The stub
        # accepts only the isolated Python transaction in this temporary tree.
        self.tools = self.home / "tools"
        self.tools.mkdir()
        (self.tools / "python3").symlink_to(sys.executable)
        self.system_python = self.tools / "system-python3"
        self.system_python.symlink_to(sys.executable)
        self.sudo = self.tools / "sudo"
        self.sudo_log = self.home / "sudo.log"
        self.sudo.write_text(f"""#!/bin/sh
set -eu
test "$#" = 8 && test "$1" = -- && test "$2" = {shlex.quote(str(self.system_python))} &&
    test "$3" = -IBS && test "$4" = -c && test "$6" = {shlex.quote(str(self.bin))} || exit 42
echo sudo >> {shlex.quote(str(self.sudo_log))}
shift
exec "$@"
""")
        self.sudo.chmod(0o755)
        self.env = {
            **os.environ, "HOME": str(self.home), "TMPDIR": str(self.home),
            "XDG_CONFIG_HOME": str(self.home / "config"),
            "PATH": str(self.bin) + os.pathsep + str(self.tools),
        }
        self.routes = self.home / "routes"
        self.routes.write_text("({}, {})")
        self.script = self.home / SCRIPT.name
        self.installer = self.home / INSTALLER.name
        for original, copy in ((SCRIPT, self.script), (INSTALLER, self.installer)):
            text = original.read_text()
            for before, after in (
                ('BIN = Path("/usr/local/bin")', f"BIN = Path({str(self.bin)!r})"),
                ('SYSTEM_PYTHON = "/usr/bin/python3"', f"SYSTEM_PYTHON = {str(self.system_python)!r}"),
                (START, START + MOCK + f"with open({str(self.routes)!r}) as stub:\n"
                 "    routes, failures = ast.literal_eval(stub.read())\n"),
            ):
                self.assertEqual(text.count(before), 1, before)
                text = text.replace(before, after)
            copy.write_text(text)
        self.original = self.script.read_bytes()
        self.newer = self.original.replace(f"version={TAG}\n".encode(), b"version=v1.10.0\n", 1)

    def cli(self, *args, script=None, stdin="", tty=False, success=True):
        command = ["/bin/sh", str(script or self.script), *args]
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

    def remote(self, doc, data=None, *, bootstrap=False, preview=False, redirect=CDN,
               failures=None, action="--update", script=None, **kwargs):
        routes = {API: (200, json.dumps(doc).encode(), "")}
        if data is not None:
            url = doc["assets"][0]["browser_download_url"]
            routes[url] = (302, b"", redirect)
            routes[CDN] = (200, data, "")
        self.routes.write_text(repr((routes, failures or {})))
        if bootstrap:
            args = ["--dry-run"] if preview else []
            return self.cli("--", *args, script="-s", stdin=self.installer.read_text(), **kwargs)
        return self.cli(action, script=script or self.target, **kwargs)

    def test_cli_help_version_and_errors(self):
        self.assertEqual(self.cli("--version").stdout, f"{NAME} {TAG}\n")
        help_text = self.cli("--help").stdout
        self.assertTrue(help_text.startswith(f"{NAME} {TAG} · 帮助\n"))
        self.assertIn("无参数时，刷新", help_text)
        options = [line.split()[0].rstrip(",") for line in help_text.splitlines() if line.startswith("  --")]
        self.assertEqual(options, ["--dry-run", "--install", "--update", "--version", "--help"])
        for args in [("--install", "--dry-run"), ("--update", "url")]:
            result = self.cli(*args, success=False)
            self.assertEqual(result.returncode, 2)
            self.assertTrue(result.stderr.startswith("[错误] 参数无效"))
        invalid = self.cli("--update", script=self.installer, success=False)
        self.assertEqual(invalid.returncode, 2)
        self.assertIn("[错误] 安装参数无效", invalid.stderr)
        self.env["PATH"] = str(self.bin)
        for script in (self.script, self.installer):
            missing = self.cli(script=script, success=False)
            self.assertEqual(missing.returncode, 1)
            self.assertIn("[错误] 找不到 python3", missing.stderr)
        self.assertFalse(self.bin.exists())

    def use_old_python(self, path):
        # Replace only the disposable symlink. Let the real probe see Python 3.6.
        path.unlink()
        path.write_text(f"""#!/bin/sh
test "$1" = -IBS && test "$2" = -c || exit 42
exec {shlex.quote(sys.executable)} -IBS -c "import sys; sys.version_info = (3, 6); $3"
""")
        path.chmod(0o755)

    def test_both_entry_points_reject_old_runtime_python(self):
        self.use_old_python(self.tools / "python3")
        for script in (self.script, self.installer):
            result = self.cli(script=script, success=False)
            self.assertIn("[错误]", result.stderr)
            self.assertIn("3.7", result.stderr)
        self.assertFalse(self.sudo_log.exists())
        self.assertFalse(self.bin.exists())

    def test_missing_sudo_or_unusable_system_python_fails_before_writing(self):
        self.use_old_python(self.system_python)
        old = self.cli("--install", success=False)
        self.assertIn("3.7 或更高", old.stderr)
        self.system_python.unlink()
        missing = self.cli("--install", success=False)
        self.assertIn("系统 Python", missing.stderr)
        self.sudo.unlink()
        self.assertIn("找不到 sudo", self.cli("--install", success=False).stderr)
        self.assertFalse(self.sudo_log.exists())
        self.assertFalse(self.bin.exists())

    def test_local_install_and_upgrade(self):
        self.env["OPENCODE_LOCAL_REFRESH_BIN_DIR"] = "relative"
        source = self.home / "local script.sh"
        source.write_bytes(self.original)
        first = self.cli("--install", script=source)
        self.assertEqual(first.stdout, f"{NAME} {TAG} · 安装\n{self.sudo_hint}[完成] 已安装 {TAG}\n安装路径：{self.target}\n")
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o755)
        inode = self.target.stat().st_ino
        same = self.cli("--install", script=self.target)
        self.assertIn(f"[提示] 已安装相同版本 {TAG}", same.stdout)
        self.assertEqual(self.target.stat().st_ino, inode)
        source.write_bytes(self.original + b"\n")
        replaced = self.cli("--install", script=source)
        self.assertIn(f"[完成] 已重新安装 {TAG}", replaced.stdout)
        self.assertEqual(self.target.read_bytes(), source.read_bytes())
        source.write_bytes(self.newer)
        upgrade = self.cli("--install", script=source)
        self.assertIn(f"[完成] 已更新：{TAG} → v1.10.0", upgrade.stdout)
        self.assertEqual(self.target.read_bytes(), self.newer)
        self.assertEqual(self.sudo_log.read_text().splitlines(), ["sudo"] * 3)
        for result in (same, replaced, upgrade):
            self.assertNotIn("SHA-256", result.stdout)
            self.assertIn(f"安装路径：{self.target}", result.stdout)
        self.assertFalse((self.home / "config").exists())

    def test_oversized_local_script_cannot_replace_an_updatable_install(self):
        self.cli("--install")
        with self.script.open("ab") as source:
            source.truncate(2 * 1024 * 1024 + 1)
        result = self.cli("--install", success=False)
        self.assertIn("本地脚本超过 2 MiB", result.stderr)
        self.assertEqual(self.sudo_log.read_text(), "sudo\n")
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_refuse_conflicts_and_missing_path(self):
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
        self.env["PATH"] = str(self.tools)
        self.assertIn("不在 PATH 中", self.cli("--install", success=False).stderr)
        self.assertFalse(self.sudo_log.exists())

    def test_concurrent_install_and_legacy_upgrade(self):
        self.bin.mkdir(parents=True)
        self.target.write_bytes(LEGACY)
        self.target.chmod(0o755)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: self.cli("--install"), range(4)))
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual(list(self.bin.iterdir()), [self.target])

    def test_busy_directory_times_out_without_writes(self):
        self.bin.mkdir(parents=True)
        self.script.write_text(self.script.read_text().replace(
            "LOCK_TIMEOUT = 3.0", "LOCK_TIMEOUT = 0.1", 1))
        lock = os.open(self.bin, os.O_RDONLY)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = self.cli("--install", success=False)
        finally:
            os.close(lock)
        self.assertIn("等待安装目录锁超时", result.stderr)
        self.assertEqual(list(self.bin.iterdir()), [])

    def test_target_changed_before_commit_is_preserved(self):
        self.bin.mkdir(parents=True)
        self.sudo.write_text(self.sudo.read_text().replace(
            "shift\n", f'echo changed > "$6/{NAME}"\nshift\n'))
        result = self.cli("--install", success=False)
        self.assertIn("安装期间目标已改变", result.stderr)
        self.assertEqual(self.target.read_bytes(), b"changed\n")

    def test_failed_write_removes_stage_and_keeps_previous_command(self):
        self.bin.mkdir(parents=True)
        self.target.write_bytes(LEGACY)
        source = self.home / "limited.sh"
        limit = "import resource\nresource.setrlimit(resource.RLIMIT_FSIZE, (1024, 1024))\n"
        source.write_text(self.script.read_text().replace(START, START + limit, 1))
        result = self.cli("--install", script=source, success=False)
        self.assertIn("[错误] 写入安装目录失败", result.stderr)
        self.assertNotIn("[完成]", result.stdout)
        self.assertEqual(self.target.read_bytes(), LEGACY)
        self.assertEqual(list(self.bin.iterdir()), [self.target])

    def test_directory_sync_failure_after_replace_reports_installed_state(self):
        self.script.write_text(self.script.read_text().replace(
            "os.fsync(lock)", "raise OSError(errno.EIO, 'sync failed')"))
        result = self.cli("--install", success=False)
        self.assertIn(f"已安装到 {self.target}，但同步安装目录失败", result.stderr)
        self.assertNotIn("写入安装目录失败", result.stderr)
        self.assertEqual(self.target.read_bytes(), self.script.read_bytes())
        self.assertEqual(list(self.bin.iterdir()), [self.target])

    def test_unsupported_directory_sync_on_macos(self):
        self.script.write_text(self.script.read_text().replace(
            "os.fsync(lock)", "sys.platform = 'darwin'\n    raise OSError(errno.EOPNOTSUPP, 'unsupported')"))
        result = self.cli("--install")
        self.assertIn(f"[完成] 已安装 {TAG}", result.stdout)
        self.assertEqual(self.target.read_bytes(), self.script.read_bytes())

    def test_update_rejects_uninstalled_copies_before_network(self):
        missing = self.cli("--update", success=False)
        self.assertIn("请先使用 --install", missing.stderr)
        self.assertNotIn("GET ", missing.stderr)
        self.cli("--install")
        fake = self.home / NAME
        fake.write_bytes(self.original)
        fake.chmod(0o755)
        self.env["OPENCODE_LOCAL_REFRESH_BIN_DIR"] = str(self.home)
        for action in ("--update", "update"):
            for source in (self.script, fake):
                result = self.cli(action, script=source, success=False)
                self.assertIn("仅可通过已安装的命令", result.stderr)
                self.assertNotIn("GET ", result.stderr)
        self.assertEqual(self.sudo_log.read_text(), "sudo\n")

    def test_update_requires_executable_regular_command_with_matching_version(self):
        self.cli("--install")
        self.target.chmod(0o644)
        blocked = self.cli("--update", script=self.target, success=False)
        self.assertIn("仅可通过已安装的命令", blocked.stderr)
        self.assertNotIn("GET ", blocked.stderr)
        self.target.chmod(0o755)
        for data, reason in (
            (self.original.replace(b"# opencode-local-refresh:", b"# other:", 1), "文件不是"),
            (self.original.replace(b"version=v", b"version=v0", 1), "版本号"),
            (self.original.replace(START.encode(), START.encode() + b"import sys\nsys.argv[3]='v1.0.1'\n", 1),
             "与当前命令不符"),
        ):
            self.target.write_bytes(data)
            result = self.cli("update", script=self.target, success=False)
            self.assertIn(reason, result.stderr)
            self.assertNotIn("GET ", result.stderr)
        self.target.unlink()
        self.target.symlink_to(self.script)
        result = self.cli("update", script=self.target, success=False)
        self.assertIn("目标不是普通文件", result.stderr)
        self.assertNotIn("GET ", result.stderr)
        self.assertEqual(self.sudo_log.read_text(), "sudo\n")

    def test_update_via_symlink_and_same_version_do_not_require_sudo(self):
        self.cli("--install")
        self.sudo.unlink()
        alias = self.home / NAME
        alias.symlink_to(self.target)
        self.env["PATH"] = str(self.home) + os.pathsep + self.env["PATH"]
        self.assertIn("已安装相同版本", self.cli("--install").stdout)
        result = self.remote(release(TAG, self.original), action="update", script=alias)
        self.assertIn("已是最新版本", result.stdout)
        self.assertEqual(result.stderr.strip(), "GET " + API)

    def test_no_download_for_same_or_older_release(self):
        self.cli("--install")
        before = self.target.stat().st_ino
        same = self.remote(release(TAG, self.original))
        self.assertEqual(same.stdout, f"{NAME} {TAG} · 检查更新\n[提示] 已是最新版本。\n")
        self.assertEqual(same.stderr.strip(), "GET " + API)
        older = self.remote(release("v1.0.0", LEGACY), success=False)
        self.assertIn("降级", older.stderr)
        self.assertEqual(self.target.stat().st_ino, before)

    def test_numeric_upgrade_then_refuse_local_downgrade(self):
        self.cli("--install")
        before = self.target.stat().st_ino
        upgrade = self.remote(release("v1.10.0", self.newer), self.newer)
        self.assertEqual(upgrade.stdout, (
            f"{NAME} {TAG} · 检查更新\n[完成] SHA-256 校验通过。\n{self.sudo_hint}"
            f"[完成] 已更新：{TAG} → v1.10.0\n安装路径：{self.target}\n"
        ))
        self.assertNotEqual(self.target.stat().st_ino, before)
        self.assertIn("v1.10.0", self.cli("--version", script=self.target).stdout)
        downgrade = self.cli("--install", success=False)
        self.assertIn("[错误] 安装失败：已安装 v1.10.0，拒绝降级", downgrade.stderr)
        self.assertEqual(self.target.read_bytes(), self.newer)
        self.assertEqual(self.sudo_log.read_text(), "sudo\nsudo\n")
        self.assertFalse((self.home / "config").exists())
        self.assertEqual(list(self.bin.iterdir()), [self.target])

    def test_retry_transient_release_and_asset_failures(self):
        self.cli("--install")
        result = self.remote(release("v1.10.0", self.newer), self.newer,
                             failures={API: [502, 503], CDN: [504, "timeout"]})
        self.assertEqual(result.stderr.count("GET " + API), 3)
        self.assertEqual(result.stderr.count("GET " + CDN), 3)
        self.assertEqual(self.target.read_bytes(), self.newer)

    def test_retry_budget_and_permanent_http_errors(self):
        for status, attempts in ((503, 3), (403, 1), (429, 1)):
            result = self.remote(release(TAG, self.original), bootstrap=True, success=False,
                                 failures={API: [status] * 4})
            self.assertEqual(result.stderr.count("GET " + API), attempts)
            self.assertIn(f"GitHub 请求失败：HTTP {status}", result.stderr)
            self.assertFalse(self.bin.exists())
            self.assertFalse(self.sudo_log.exists())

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
        for info, payload, redirect, reason in [
            (doc, b"tampered", CDN, "SHA-256 校验失败"),
            (release("v1.10.0", self.original), self.original, CDN, "脚本版本与发布版本 v1.10.0 不符"),
            (doc, self.newer, "http://release-assets.githubusercontent.com/asset", "重定向"),
            (doc, self.newer, "https://release-assets.githubusercontent.com.example.org/asset", "重定向"),
        ]:
            result = self.remote(info, payload, redirect=redirect, success=False)
            self.assertIn("[错误] 更新失败：", result.stderr)
            self.assertIn(reason, result.stderr)
            self.assertNotIn("[完成]", result.stdout)
            self.assertEqual(self.target.stat().st_ino, before)
            self.assertEqual(self.target.read_bytes(), self.original)
            self.assertEqual(list(self.bin.iterdir()), [self.target])

    def test_bootstrap_installs_without_preview_and_keeps_install_without_tty(self):
        first = self.remote(release(TAG, self.original), self.original, bootstrap=True)
        self.assertEqual(first.stdout, (
            f"{NAME} · 安装\n[完成] SHA-256 校验通过。\n{self.sudo_hint}[完成] 已安装 {TAG}\n安装路径：{self.target}\n"
        ))
        same = self.remote(release(TAG, self.original), bootstrap=True)
        self.assertIn(f"[提示] 已安装相同版本 {TAG}", same.stdout)
        self.assertNotIn("SHA-256", same.stdout)
        doc = release("v1.10.0", self.newer)
        result = self.remote(doc, self.newer, bootstrap=True, preview=True, success=False)
        self.assertIn(f"[完成] 已更新：{TAG} → v1.10.0", result.stdout)
        self.assertIn("[错误] 无法预演：没有可用终端，已保留安装", result.stderr)
        self.assertIn(f"[提示] 请在终端运行：{NAME} --dry-run", result.stderr)
        self.assertEqual(self.target.read_bytes(), self.newer)
        self.assertEqual(self.sudo_log.read_text(), "sudo\nsudo\n")
        self.assertEqual(list(self.bin.iterdir()), [self.target])

    def test_truncated_pipe_cannot_start_installation(self):
        truncated = self.installer.read_text().split(START)[0] + START + "print('started')\n"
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
        self.assertIn(f"安装路径：{self.target}\n\npreview: from-terminal", result.stdout)
        self.assertEqual(self.target.read_bytes(), probe)
        self.target.write_bytes(probe + b"exit 0\n")
        result = self.remote(doc, bootstrap=True, preview=True, tty=True, success=False)
        self.assertIn("SHA-256 校验失败", result.stderr)
        self.assertNotIn("[完成]", result.stdout)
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
        self.assertIn("未写入配置", result.stdout)
        self.assertFalse((self.home / "config").exists())


if __name__ == "__main__":
    unittest.main()
