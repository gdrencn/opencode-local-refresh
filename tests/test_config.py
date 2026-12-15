"""Exercise configuration changes only inside disposable project directories."""
import errno
import fcntl
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src import config
from src.config import Config, local_provider, plan, save
from src.jsonc import Jsonc


URL = "http://localhost:5555/v1"
MODELS = {"fresh": {"name": "新模型"}}


class ConfigTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=str(ROOT))
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.path = self.directory / "opencode.json"
        self.other = self.directory / "opencode.jsonc"

    def test_first_use_is_read_only_until_save(self):
        directory = self.directory / "missing" / "opencode"
        current = Config(directory)
        result, changes, base = plan(current, URL, MODELS)
        current.check_current()
        self.assertFalse(directory.exists())
        self.assertEqual(changes["新增"], {"fresh"})
        self.assertEqual(base, "新增")
        save(current, result)
        self.assertEqual(stat.S_IMODE(current.path.stat().st_mode), 0o600)
        self.assertEqual(json.loads(current.path.read_bytes())["providers"]["local"], {
            "name": "local", "package": "@opencode/ai/providers/openai-compatible",
            "env": ["LOCAL_API_KEY"], "settings": {"baseURL": URL}, "models": MODELS,
        })

    def test_full_refresh_preserves_unmanaged_bytes_and_repeated_save_is_idle(self):
        self.path.write_bytes(b'{"model":"local/keep"}')
        prefix = b'\xef\xbb\xbf{ // note\r\n"providers": {"other": {}, "local": {\r\n'
        suffix = b', /* keep */ "env":["MY_KEY"], "headers":{"X":"secret"},},},}\r\n'
        self.other.write_bytes(
            prefix + b'"settings":{"baseURL":"old","timeout":100},\r\n'
            b'"models":{"gone":{}, "keep":{"a":1}, "changed":{"enabled":1,"extra":true}}' + suffix
        )
        self.other.chmod(0o640)
        models = {**MODELS, "changed": {"enabled": True}, "keep": {"a": 1}}
        current = Config(self.directory)
        result, changes, base = plan(current, URL, models)
        self.assertEqual(base, "更新")
        self.assertEqual(changes, {"新增": {"fresh"}, "更新": {"changed"},
                                   "移除": {"gone"}, "不变": {"keep"}})
        self.assertTrue(result.startswith(prefix))
        self.assertTrue(result.endswith(suffix))
        self.assertNotIn(b"\n", result.replace(b"\r\n", b""))
        save(current, result)
        self.assertEqual(self.path.read_bytes(), b'{"model":"local/keep"}')
        self.assertEqual(self.other.read_bytes(), result)
        before = self.other.stat()
        self.assertEqual(stat.S_IMODE(before.st_mode), 0o640)
        again = Config(self.directory)
        local = local_provider(again.doc)
        self.assertEqual(local["settings"], {"baseURL": URL, "timeout": 100})
        self.assertEqual(local["models"], models)
        self.assertIs(local["models"]["changed"]["enabled"], True)
        repeated, changes, base = plan(again, URL, dict(reversed(list(models.items()))))
        self.assertEqual(base, "不变")
        self.assertEqual(changes["不变"], set(models))
        self.assertEqual(repeated, result)
        again.check_current()
        save(again, repeated)
        self.assertEqual(self.other.stat().st_ino, before.st_ino)
        self.assertEqual(self.other.stat().st_ctime_ns, before.st_ctime_ns)

    def test_url_only_change_preserves_model_comments(self):
        entry = b'"models":{/* retained */ "fresh":{"name":"\\u65b0\\u6a21\\u578b"},}'
        self.path.write_bytes(b'{"providers":{"local":{' + entry + b'}}}')
        result, _, base = plan(Config(self.directory), URL, MODELS)
        self.assertEqual(base, "新增")
        self.assertIn(entry, result)
        self.assertEqual(local_provider(Jsonc(result.decode()))["settings"]["baseURL"], URL)

    def test_models_only_change_checks_generated_document(self):
        self.path.write_text(json.dumps({"providers": {"local": {"settings": {"baseURL": URL}}}}))
        current = Config(self.directory)
        with mock.patch.object(Jsonc, "put", return_value=current.doc.text):
            with self.assertRaisesRegex(ValueError, "生成的配置校验失败"):
                plan(current, URL, MODELS)
        result, _, base = plan(current, URL, MODELS)
        self.assertEqual(base, "不变")
        self.assertEqual(local_provider(Jsonc(result.decode()))["models"], MODELS)

    def test_changed_candidate_aborts_even_when_no_rewrite_planned(self):
        result, _, _ = plan(Config(self.directory), URL, MODELS)
        self.path.write_bytes(result)
        current = Config(self.directory)
        self.assertEqual(plan(current, URL, MODELS)[0], current.before)
        self.other.write_bytes(b'{"partial":')
        with self.assertRaisesRegex(ValueError, "刷新期间"):
            current.check_current()

    def test_race_after_preflight_leaves_concurrent_edit_intact(self):
        self.path.write_bytes(b"{}")
        current = Config(self.directory)
        result, _, _ = plan(current, URL, MODELS)
        current.check_current()
        with mock.patch.object(os, "fsync", side_effect=lambda fd: self.path.write_bytes(b'{"new":1}')):
            with self.assertRaisesRegex(ValueError, "刷新期间"):
                save(current, result)
        self.assertEqual(self.path.read_bytes(), b'{"new":1}')
        self.assertEqual(list(self.directory.iterdir()), [self.path])

    def test_retargeted_symlink_detected_even_with_identical_bytes(self):
        first, second = self.directory / "first", self.directory / "second"
        for target in (first, second):
            target.write_bytes(b"{}")
        self.path.symlink_to(first)
        current = Config(self.directory)
        result, _, _ = plan(current, URL, MODELS)
        self.path.unlink()
        self.path.symlink_to(second)
        with self.assertRaisesRegex(ValueError, "刷新期间"):
            save(current, result)
        self.assertTrue(self.path.is_symlink())
        self.assertEqual(first.read_bytes(), second.read_bytes())
        self.assertEqual(second.read_bytes(), b"{}")

    def test_oversized_secondary_candidate_is_rejected(self):
        self.path.write_bytes(b'{"providers":{"local":{}}}')
        with self.other.open("wb") as stream:
            stream.truncate(16 * 1024 * 1024 + 1)
        with self.assertRaisesRegex(ValueError, "16 MiB"):
            Config(self.directory)

    def test_size_limit_includes_utf8_and_bom_in_plan_and_save(self):
        self.path.write_bytes(b"\xef\xbb\xbf{}")
        current = Config(self.directory)
        result, _, _ = plan(current, URL, MODELS)
        with mock.patch.object(config, "CONFIG_LIMIT", len(result)):
            self.assertEqual(plan(current, URL, MODELS)[0], result)
        with mock.patch.object(config, "CONFIG_LIMIT", len(result) - 1):
            with self.assertRaisesRegex(ValueError, "16 MiB"):
                plan(current, URL, MODELS)
            with self.assertRaisesRegex(ValueError, "16 MiB"):
                save(current, result)
        self.assertEqual(self.path.read_bytes(), current.before)

    def test_indent_expansion_is_bounded(self):
        self.path.write_bytes(b'{"providers":{"local":\n' + b" " * (1024 * 1024) + b'{}}}')
        with self.assertRaisesRegex(ValueError, "16 MiB"):
            plan(Config(self.directory), URL, {str(i): {} for i in range(20)})
        self.assertEqual(list(self.directory.iterdir()), [self.path])

    def test_failed_file_sync_or_replace_cleans_stage(self):
        self.path.write_bytes(b"{}")
        current = Config(self.directory)
        result, _, _ = plan(current, URL, MODELS)
        for operation in ("fsync", "replace"):
            with self.subTest(operation=operation):
                with mock.patch.object(os, operation, side_effect=OSError(errno.EIO, "I/O error")):
                    with self.assertRaises(OSError):
                        save(current, result)
                self.assertEqual(list(self.directory.iterdir()), [self.path])
                self.assertEqual(self.path.read_bytes(), current.before)

    def test_busy_lock_has_a_deadline(self):
        current = Config(self.directory)
        result, _, _ = plan(current, URL, MODELS)
        lock = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX)
        with mock.patch.object(config, "CONFIG_LOCK_TIMEOUT", 0):
            with self.assertRaisesRegex(ValueError, "锁超时"):
                save(current, result)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_directory_sync_distinguishes_unsupported_from_io_failure(self):
        current = Config(self.directory)
        result, _, _ = plan(current, URL, MODELS)
        with mock.patch.object(os, "fsync", side_effect=[None, OSError(errno.EIO, "I/O error")]):
            with self.assertRaisesRegex(OSError, "已替换"):
                save(current, result)
        self.assertEqual(self.path.read_bytes(), result)
        with mock.patch.object(sys, "platform", "darwin"):
            with mock.patch.object(os, "fsync", side_effect=OSError(errno.EINVAL, "unsupported")):
                config.sync_config_directory(-1)

    @unittest.skipUnless(hasattr(os, "setxattr") and sys.platform == "linux", "Linux xattrs")
    def test_extended_attributes_are_not_silently_lost(self):
        self.path.write_bytes(b"{}")
        try:
            os.setxattr(self.path, "user.refresh_test", b"sticky")
        except OSError as exc:
            if exc.errno == errno.ENOTSUP:
                self.skipTest("filesystem has no xattr support")
            raise
        current = Config(self.directory)
        result, _, _ = plan(current, URL, MODELS)
        with self.assertRaisesRegex(ValueError, "扩展属性"):
            save(current, result)
        self.assertEqual(os.getxattr(self.path, "user.refresh_test"), b"sticky")
        self.assertEqual(self.path.read_bytes(), current.before)
        self.assertEqual(list(self.directory.iterdir()), [self.path])

    @unittest.skipUnless(sys.platform == "darwin", "macOS file metadata")
    def test_macos_preserves_extended_attributes_during_replacement(self):
        self.path.write_bytes(b"{}")
        attr = "com.example.refresh-test"
        subprocess.run(["/usr/bin/xattr", "-w", attr, "keep", str(self.path)], check=True)
        current = Config(self.directory)
        result, _, _ = plan(current, URL, MODELS)
        save(current, result)
        self.assertEqual(self.path.read_bytes(), result)
        self.assertEqual(subprocess.check_output(
            ["/usr/bin/xattr", "-p", attr, str(self.path)]).strip(), b"keep")


if __name__ == "__main__":
    unittest.main()
