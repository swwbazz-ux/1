"""Isolated receiver tests. No services, credentials or production files."""
import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import accounting_github_deploy_receiver as receiver


class FieldReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.app = root / "app"
        self.package = root / "package"
        self.manifest = {"commit": receiver.FIELD_RELEASE_SHA, "mode": "deploy"}
        self.payload = {}
        pins = {}
        for name, (before, _) in receiver.FIELD_RELEASE_FILES.items():
            path = self.app / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if before != "ABSENT":
                path.write_bytes(b"old")
                before = receiver.digest(b"old")
            self.payload[name] = name.encode()
            pins[name] = before, receiver.digest(name.encode())
        self.assertEqual(len(pins), 22)
        self.lock = Mock(LOCK_EX=2)
        self.backup, self.install, self.finish = Mock(), Mock(), Mock()
        env = patch.multiple(
            receiver, APP=self.app, LOCK=root / "lock", FIELD_RELEASE_FILES=pins,
            fcntl=self.lock, pwd=Mock(), grp=Mock(),
            read_package=lambda: self.package,
            load_release=lambda _: (self.manifest, self.payload),
            new_backup=self.backup, install_payload=self.install,
            finish_application_release=self.finish, run=Mock(side_effect=AssertionError),
        )
        env.start()
        self.addCleanup(env.stop)

    def invoke(self, expected):
        self.package.write_bytes(b"fixture")
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            result = receiver.main()
        self.assertEqual(result, expected, output.getvalue())
        self.assertEqual(self.lock.flock.call_args.args[1], self.lock.LOCK_EX)
        if expected or self.manifest["mode"] == "verify":
            for action in (self.backup, self.install, self.finish):
                action.assert_not_called()
        return output.getvalue()

    def test_match(self):
        self.manifest["mode"] = "verify"
        self.assertIn("BASE_OK", self.invoke(0))
        self.manifest["mode"] = "deploy"
        self.assertIn("BASE_OK", self.invoke(0))
        self.backup.assert_called_once()
        self.install.assert_called_once_with(self.payload)

    def test_changed_while_waiting_for_lock(self):
        self.lock.flock.side_effect = lambda *_: (self.app / "core/sse.py").write_bytes(b"other")
        self.assertIn("core/sse.py", self.invoke(1))

    def test_new_file_already_exists(self):
        (self.app / "static/js/excavator-local-shift-v1.js").touch()
        self.assertIn("base mismatch", self.invoke(1))

    def test_missing_file(self):
        (self.app / "users/views.py").unlink()
        self.assertIn("file missing", self.invoke(1))

    def test_wrong_payload(self):
        self.payload["core/realtime.py"] = b"other"
        self.assertIn("payload mismatch", self.invoke(1))

    def test_wrong_scope(self):
        self.payload["unrelated.py"] = self.payload.pop("core/realtime.py")
        self.assertIn("file list mismatch", self.invoke(1))

    def test_unrelated_release_unchanged(self):
        self.manifest["commit"] = "a" * 40
        self.assertNotIn("BASE_OK", self.invoke(0))


if __name__ == "__main__":
    unittest.main()
