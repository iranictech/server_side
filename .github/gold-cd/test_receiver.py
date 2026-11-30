"""Local contract tests; no SSH, service, database or network."""
import hashlib
import importlib.util
import io
from pathlib import Path
import tarfile
import tempfile
import unittest

spec = importlib.util.spec_from_file_location(
    "receiver", Path(__file__).resolve().parents[2] / "ops/gold_staging_receiver.py"
)
receiver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(receiver)
SHA = "a" * 40


def bundle(extra=None):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        for path in ("src/manage.py", "requirements.txt"):
            info = tarfile.TarInfo(path)
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
        if extra:
            tar.addfile(extra)
    return data.getvalue()


class ReceiverTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name)
        self.payload = bundle()

    def receive(self, payload=None, digest=None, sha=SHA):
        payload = self.payload if payload is None else payload
        digest = digest or hashlib.sha256(payload).hexdigest()
        receiver.receive(self.state, f"gold-receive {sha} {digest}", io.BytesIO(payload))

    def test_valid_and_idempotent(self):
        self.receive()
        self.receive()
        self.assertEqual((self.state / "candidate").resolve(),
                         self.state / "releases" / SHA / "source")
        self.assertTrue((self.state / "candidate/src/manage.py").is_file())

    def test_bad_digest_preserves_last_candidate(self):
        self.receive()
        with self.assertRaises(ValueError):
            self.receive(digest="b" * 64, sha="b" * 40)
        self.assertTrue((self.state / "candidate/src/manage.py").exists())

    def test_bad_command(self):
        with self.assertRaises(ValueError):
            receiver.receive(self.state, "gold-receive x; id", io.BytesIO(self.payload))

    def test_traversal_and_symlink_rejected(self):
        for name, kind in (("../outside", tarfile.REGTYPE),
                           ("/absolute", tarfile.REGTYPE),
                           ("link", tarfile.SYMTYPE),
                           ("src/core/settings.py", tarfile.REGTYPE)):
            with self.subTest(name=name):
                info = tarfile.TarInfo(name)
                info.type = kind
                info.linkname = "/etc/passwd"
                with self.assertRaises(ValueError):
                    self.receive(payload=bundle(info))
        self.assertFalse((self.state / "candidate").exists())

    def test_immutable_release_cannot_be_replaced(self):
        self.receive()
        with self.assertRaises(ValueError):
            self.receive(payload=bundle(tarfile.TarInfo("different")))
        self.assertTrue((self.state / "candidate/src/manage.py").exists())


if __name__ == "__main__":
    unittest.main()
