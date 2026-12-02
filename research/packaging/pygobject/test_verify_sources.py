"""Small offline negative fixtures; signatures mocked, hashes computed for real."""
import hashlib
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import verify_sources as verifier


class RejectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.lists = self.root / "state/lists"
        self.lists.mkdir(parents=True)
        self.downloads = self.root / "downloads"
        self.downloads.mkdir()
        self.artifact = self.downloads / "one_1_all.deb"
        self.artifact.write_bytes(b"package fixture")
        self.keyring = self.root / "keyring.gpg"
        self.keyring.write_bytes(b"mock trust anchor")
        (self.lists / (verifier.PREFIX + "noble_InRelease")).write_bytes(b"mock signed release")
        sha, size = verifier.digest(self.artifact)
        self.index = self.lists / (verifier.PREFIX + "noble_main_binary-amd64_Packages")
        self.index.write_text(f"Package: one\nVersion: 1\nArchitecture: all\nFilename: pool/one_1_all.deb\nSHA256: {sha}\nSize: {size}\n")
        sha, size = verifier.digest(self.index)
        self.release = f"Origin: Ubuntu\nSuite: noble\nSHA256:\n {sha} {size} main/binary-amd64/Packages\n".encode()

    def reject(self, message):
        signed = subprocess.CompletedProcess([], 0, self.release, b"[GNUPG:] VALIDSIG ABCDEF ")
        with patch.object(verifier, "EXPECTED", {self.artifact.name}), patch.object(verifier.subprocess, "run", return_value=signed):
            with self.assertRaisesRegex(ValueError, message):
                verifier.verify(self.root, self.keyring)

    def test_tampered_download(self):
        self.artifact.write_bytes(b"changed package")
        self.reject("Download mismatch")

    def test_tampered_index(self):
        with self.index.open("ab") as stream:
            stream.write(b"\n")
        self.reject("Index SHA256/size mismatch")

    def test_missing_artifact(self):
        self.artifact.unlink()
        self.reject("Download set differs")

    def test_symlink_input(self):
        self.artifact.unlink()
        self.artifact.symlink_to(self.keyring)
        self.reject("Missing or symlink input")

    def test_bad_signature(self):
        signed = subprocess.CompletedProcess([], 1, b"", b"BADSIG")
        with patch.object(verifier, "EXPECTED", {self.artifact.name}), patch.object(verifier.subprocess, "run", return_value=signed):
            with self.assertRaisesRegex(ValueError, "gpgv failed"):
                verifier.verify(self.root, self.keyring)


if __name__ == "__main__":
    unittest.main()
